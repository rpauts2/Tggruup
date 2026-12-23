"""Pipeline orchestrator.

One cycle is the whole farm:

    S1 collect → S2 trends → S4 generate (for ready clusters)
              → S5 quality → S6 visual → S7 schedule+publish
              → S9 crosspost → S8 analytics

Each stage is isolated: a failure is recorded and the cycle continues, because a
dead source or a rate-limited LLM must never stop the other channels.
"""

from __future__ import annotations

import asyncio
import shutil
import time
import uuid
from collections.abc import Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import and_, func, or_, select

from tgfarm import plan_execution, s4_generation
from tgfarm.config import get_config
from tgfarm.core.logging import get_logger
from tgfarm.core.run import StageTimer, counters_state, ensure_utc, to_thread
from tgfarm.core.security import redact_sensitive_text
from tgfarm.core.settings import get_settings
from tgfarm.db.models import Channel, Cluster, CrosspostLog, PipelineRun, Post, RawItem, Source
from tgfarm.db.session import session_scope
from tgfarm.llm.client import stage_scope

log = get_logger(__name__)

MAX_CLUSTERS_PER_CYCLE = 1000

#: How long a live farm may be silent before `farm_stalled` speaks. Three days,
#: not the `alert_no_publish_hours` window: that one is tuned for "a post was
#: due and did not go out" and would fire every weekend. This alert is about the
#: scheduler not existing any more, and the live base sat at 19 days.
FARM_STALL_WINDOW_HOURS = 72

_cycle_started_at: datetime | None = None
_cycle_finished_at: datetime | None = None
_cycle_state = "idle"
_active_cycle_task: asyncio.Task | None = None
_watchdog_recovery_attempts = 0
_watchdog_last_recovery_at: datetime | None = None


def _watchdog_recovery_delay_min(
    attempts: int,
    base_min: int,
    max_min: int,
) -> int:
    """Exponential retry delay, capped so a persistent failure cannot hot-loop."""
    base = max(1, int(base_min))
    cap = max(base, int(max_min))
    exponent = min(max(0, int(attempts) - 1), 10)
    return min(cap, base * (2**exponent))


def cycle_health(now: datetime | None = None) -> dict:
    """Watchdog view of the last cycle.

    `stale` is true only while a cycle is still marked running past the
    threshold: a slow cycle is worth an alert, a finished one is not.
    """
    current = now or datetime.now(UTC)
    started = _cycle_started_at
    finished = _cycle_finished_at
    age = None
    if started is not None:
        if started.tzinfo is None:
            started = started.replace(tzinfo=UTC)
        age = max(0, int((current - started).total_seconds()))
    settings = get_settings()
    stale = (
        _cycle_state == "running"
        and age is not None
        and age >= max(1, settings.cycle_stale_min) * 60
    )
    recovery_next_at = None
    recovery_delay_min = None
    recovery_wait_s = None
    if _watchdog_last_recovery_at is not None:
        recovery_at = _watchdog_last_recovery_at
        if recovery_at.tzinfo is None:
            recovery_at = recovery_at.replace(tzinfo=UTC)
        else:
            recovery_at = recovery_at.astimezone(UTC)
        recovery_delay_min = _watchdog_recovery_delay_min(
            _watchdog_recovery_attempts,
            settings.watchdog_recovery_base_min,
            settings.watchdog_recovery_max_min,
        )
        next_at = recovery_at + timedelta(minutes=recovery_delay_min)
        recovery_next_at = next_at.isoformat(timespec="seconds")
        recovery_wait_s = max(0, int((next_at - current).total_seconds()))

    return {
        "state": _cycle_state,
        "started_at": started.isoformat(timespec="seconds") if started else None,
        "finished_at": finished.isoformat(timespec="seconds") if finished else None,
        "age_s": age,
        "stale": stale,
        "recovery_attempts": _watchdog_recovery_attempts,
        "recovery_delay_min": recovery_delay_min,
        "recovery_next_at": recovery_next_at,
        "recovery_wait_s": recovery_wait_s,
    }


@dataclass
class CycleResult:
    run_id: str
    stages: dict[str, dict] = field(default_factory=dict)
    errors: list[str] = field(default_factory=list)
    duration_ms: int = 0

    def as_dict(self) -> dict:
        return {
            "run_id": self.run_id,
            "stages": self.stages,
            "errors": self.errors,
            "duration_ms": self.duration_ms,
        }


def _record(run_id: str, stage: str, status: str, items_in: int | None = None, items_out: int | None = None,
            duration_ms: int = 0, error: str | None = None, meta: dict | None = None) -> None:
    """Append a stage outcome to the run journal.

    `items_in` / `items_out` are three-state and `None` means "this stage never
    measured it", which is a different fact from "it measured zero". The column
    is `INTEGER NOT NULL` in SQLite and a nullable column cannot be gained in
    place, so an unmeasured counter is stored as 0 with the truth written beside
    it in `meta`: `meta["counters"]` says how much of the row is measurement and
    `meta["unmeasured"]` names the columns whose 0 is a placeholder. A consumer
    that reads only the columns still gets the old zeros; a consumer that needs
    to tell "the stage did nothing" from "nobody looked" can now do it.

    Wrapped in its own try/except on purpose: telemetry must never be able to
    break the pipeline. A failed log row is a missing metric, not a failed post.
    """
    try:
        row_meta = dict(meta or {})
        row_meta["counters"] = counters_state(items_in, items_out)
        unmeasured = [
            name
            for name, value in (("items_in", items_in), ("items_out", items_out))
            if value is None
        ]
        if unmeasured:
            row_meta["unmeasured"] = unmeasured
        with session_scope() as session:
            session.add(
                PipelineRun(
                    run_id=run_id,
                    stage=stage,
                    status=status,
                    items_in=0 if items_in is None else int(items_in),
                    items_out=0 if items_out is None else int(items_out),
                    duration_ms=int(duration_ms),
                    error=redact_sensitive_text(error, limit=1000) if error else None,
                    meta=row_meta,
                )
            )
    except Exception:  # noqa: BLE001 - see docstring
        log.error("could not record pipeline run %s/%s", run_id, stage)


#: The keys `s8_analytics.run()` answers with when it collected nothing. Named
#: here, not copied from the dict, so a new answer has to be added deliberately:
#: a whole payload in the journal would grow with every field the stage returns.
_COLLECTOR_OUTCOME_KEYS = (
    "dzen_status",
    "dzen_reason",
    "vk_status",
    "vk_reason",
    "dzen_saved",
    "vk_saved",
)


def _collector_outcome_meta(value: object) -> dict:
    """The collector diagnosis, ready for the journal row.

    Live base 2026-12-11: every `s8_analytics` row carried only
    `{"counters": "partial", ...}` while `post_stats` covered 16 of 766 published
    posts and all 17 Dzen rows had views=0. The stage knew why — it returns a
    status and a reason per platform — but the row never received them, so the
    matrix could only call it "голодно". A `None` reason is dropped: "collected"
    needs no explanation and an empty string in the journal reads like one.
    """
    if not isinstance(value, dict):
        return {}
    out: dict = {}
    for key in _COLLECTOR_OUTCOME_KEYS:
        if key not in value or value[key] is None:
            continue
        out[key] = value[key]
    return out


def _stage_meta(meta: dict | None, timer: StageTimer) -> dict:
    """Caller metadata plus the sub-stage breakdown the headline counters hide.

    A stage that runs several passes (S2: dedup, cluster, score) has one headline
    pair of numbers and several different measurements; the breakdown is what
    makes the headline readable.
    """
    out = dict(meta or {})
    sub_stages = timer.sub_stages
    if sub_stages:
        out["sub_stages"] = sub_stages
    return out


async def _journal(*args: object, **kwargs: object) -> None:
    """Append a journal row that has to survive the unwinding it is describing.

    Only the cancellation handlers use this, because only they run while the task
    is still being cancelled: the watchdog can call `cancel()` on the same task
    again while it unwinds, and a plain `await to_thread(...)` in the handler would
    then be interrupted before the row landed — losing precisely the trace these
    handlers exist to write. `shield` lets the executor finish the insert while we
    get out, and swallowing the second `CancelledError` is safe because every
    caller re-raises immediately after.
    """
    try:
        await asyncio.shield(to_thread(_record, *args, **kwargs))
    except asyncio.CancelledError:
        pass


async def _stage(
    result: CycleResult,
    name: str,
    coro,
    *,
    meta: dict | None = None,
    meta_of: Callable[[object], dict] | None = None,
) -> object:
    """Run one stage, record its outcome, and never let it kill the cycle.

    `coro` must be an async callable taking no arguments. The counters written to
    the journal are the ones a stage actually measured: `StageTimer` collects the
    numbers from the timers the stage opens inside itself, including the ones that
    exit on a worker thread. `duration_ms` has always been this outer timer's own
    wall time, so it already covers work the stage does outside its sub-timers.

    `meta_of` is for stages that return their own diagnosis rather than taking one:
    `s8_analytics.run()` answers why each platform collected nothing, and that
    answer used to die at the `return` because only the counters reached the row.
    It is applied to the stage's return value, so it can only say what the stage
    actually measured — an exception path still journals `meta` alone.

    Isolation means a failed stage does not stop the other stages; it does not
    mean the cycle is unkillable. A cancellation is journalled on the way out and
    then passed back up.

    The name is also the LLM budget's account. `stage_scope` is what lets the
    per-stage call budget see who is spending; work that never passes through
    here lands in the `unknown` bucket, which still bounds the caller but stops
    one stage's spending from being charged to another's.
    """
    timer = StageTimer(name)
    try:
        with timer, stage_scope(name):
            value = await coro()
        payload = value if isinstance(value, dict) else {"value": value}
        result.stages[name] = {
            "ok": True,
            "duration_ms": timer.duration_ms,
            "items_in": timer.reported_in,
            "items_out": timer.reported_out,
            **payload,
        }
        row_meta = dict(meta or {})
        if meta_of is not None:
            row_meta.update(meta_of(value) or {})
        await to_thread(
            _record, result.run_id, name, "ok",
            timer.reported_in, timer.reported_out, timer.duration_ms, None, _stage_meta(row_meta, timer),
        )
        return value
    except asyncio.CancelledError:
        # Cancellation is a stage outcome like any other, and until now it was the
        # only one that reached no journal at all: `CancelledError` is a
        # `BaseException`, so the clause below never saw it. Live evidence
        # (2026-11-05) was a run journalling nothing for `s5_quality` while the log
        # said the stage had failed. What the timer measured before the cut is all
        # this stage will ever report, so it is written first — and the cancellation
        # is then re-raised, because a stage that swallowed it makes the farm
        # impossible to stop.
        message = f"cancelled after {timer.duration_ms}ms"
        log.warning("stage %s cancelled: %s", name, message)
        result.stages[name] = {
            "ok": False,
            "cancelled": True,
            "error": message,
            "duration_ms": timer.duration_ms,
            "items_in": timer.reported_in,
            "items_out": timer.reported_out,
        }
        result.errors.append(f"{name}: {message}")
        await _journal(
            result.run_id, name, "cancelled",
            timer.reported_in, timer.reported_out, timer.duration_ms, message, _stage_meta(meta, timer),
        )
        raise
    except Exception as exc:  # noqa: BLE001 - stage isolation is the point
        message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=600)
        log.error("stage %s failed: %s", name, message)
        # What the stage measured before it threw is still true, and a stage that
        # measured nothing is recorded as nothing-measured, not as zero items.
        result.stages[name] = {
            "ok": False,
            "error": message,
            "duration_ms": timer.duration_ms,
            "items_in": timer.reported_in,
            "items_out": timer.reported_out,
        }
        result.errors.append(f"{name}: {message}")
        await to_thread(
            _record, result.run_id, name, "error",
            timer.reported_in, timer.reported_out, timer.duration_ms, message, _stage_meta(meta, timer),
        )
        return None


def _recent_draft_provenance(session, current: datetime) -> tuple[int, float]:
    """How many drafts the window holds, and what share of them is offline.

    Reads `posts` only: S4 stamps `generation_provider` on every draft, so this
    is the one place that can tell "the farm wrote nothing" from "the farm wrote
    text its own gates will refuse". A window with no drafts returns
    `(0, 0.0)` rather than dividing by zero or pretending a healthy mix.
    """
    from tgfarm.db.models import Post as PostRow

    cutoff = current - timedelta(hours=6)
    rows = session.execute(
        select(PostRow.generation_provider, func.count())
        .where(PostRow.created_at >= cutoff)
        .group_by(PostRow.generation_provider)
    ).all()
    drafts = sum(int(count) for _provider, count in rows)
    if not drafts:
        return 0, 0.0
    offline = sum(int(count) for provider, count in rows if (provider or "offline") == "offline")
    return drafts, offline / drafts


def _offline_drafting_alert(
    *,
    mode: str,
    offline_share: float,
    drafts: int,
    llm_enabled: bool,
) -> dict | None:
    """Warn when a live farm drafts almost everything with the offline composer.

    The existing generation alert only fires when an `s4_generate` run ends in
    `error`. An offline draft is a *successful* run, so 167,011 offline fallbacks
    against 24 real calls produced no alert at all while the gate stack rejected
    25,481 posts. This names the actual failure: there is a model configured in
    principle, but it is not answering.
    """
    if mode != "live" or not llm_enabled:
        return None
    if int(drafts) < 10:
        # A handful of drafts is a cold start, not a verdict.
        return None
    share = float(offline_share)
    if share < 0.8:
        return None
    return {
        "level": "error",
        "code": "llm_offline_drafting",
        "message": (
            f"{share:.0%} из {int(drafts)} черновиков за 6 ч собраны офлайн-композером. "
            "Ферма пишет, но собственные гейты это отвергают. Проверь LLM-провайдера "
            "(ключ, квоту, LLM_PROVIDERS) — публикации возобновятся только после того, "
            "как отвечать начнёт модель, а не шаблон."
        ),
    }


def _farm_stall_alert(
    *,
    mode: str,
    enabled_channels: int,
    last_published_at: datetime | None,
    last_cycle_at: datetime | None,
    now: datetime,
    window_hours: int = 72,
) -> dict | None:
    """Say so when the farm has stopped producing anything at all.

    Every other alert here watches a stage: one that threw, timed out, or drafted
    offline. A farm whose scheduler stopped writing `cycle` rows produces no
    failing stage, so the live base went 19 days without a publication (last
    2026-11-17 01:47) with nothing raised. Both conditions must hold — no new
    cycle *and* no publication — because a farm that is cycling but cannot
    publish is a different fault with a different fix.
    """
    if mode != "live" or int(enabled_channels) <= 0:
        return None
    if last_cycle_at is None and last_published_at is None:
        # A fresh install has nothing to have stopped.
        return None
    cutoff = now - timedelta(hours=max(1, int(window_hours)))
    last_cycle = ensure_utc(last_cycle_at)
    last_publish = ensure_utc(last_published_at)
    if last_cycle is not None and last_cycle >= cutoff:
        return None
    if last_publish is not None and last_publish >= cutoff:
        return None
    quiet_from = max(
        [value for value in (last_cycle, last_publish) if value is not None]
    )
    days = max(1, int((now - quiet_from).total_seconds() // 86400))
    published = (
        f"последняя публикация {last_publish:%Y-%m-%d %H:%M} UTC"
        if last_publish is not None
        else "публикаций не было"
    )
    cycle = (
        f"последний цикл {last_cycle:%Y-%m-%d %H:%M} UTC"
        if last_cycle is not None
        else "циклов не было"
    )
    return {
        "level": "error",
        "code": "farm_stalled",
        "message": (
            f"Ферма молчит {days} дн. больше окна в {int(window_hours)} ч: {published}, "
            f"{cycle}. Ни одна стадия не падает — планировщик ничего не запускает. "
            "Проверь процесс serve/desktop и свободное место на диске; перезапуск — "
            "решение владельца."
        ),
    }


def _ai_budget_alert(
    charged_calls: int,
    daily_budget: int,
    *,
    online_provider_enabled: bool,
) -> dict | None:
    """Warn only after the configured online pipeline has actually reserved calls."""
    if not online_provider_enabled or int(charged_calls) <= 0:
        return None
    used = max(0, int(charged_calls))
    budget = max(0, int(daily_budget))
    if budget == 0 or used >= budget:
        return {
            "level": "warning",
            "code": "ai_daily_budget_exhausted",
            "message": (
                f"Дневной лимит онлайн-вызовов ИИ исчерпан ({used}/{budget}). "
                "Ферма продолжит доступные офлайн-сценарии; увеличь AI_DAILY_BUDGET "
                "или дождись следующего дня."
            ),
        }
    if used / budget >= 0.8:
        return {
            "level": "warning",
            "code": "ai_daily_budget_near_limit",
            "message": (
                f"Использовано {used} из {budget} дневных онлайн-вызовов ИИ "
                f"({used / budget:.0%}). Проверь лимит до следующего цикла."
            ),
        }
    return None


def _last_gated_gate_counts() -> dict[str, int]:
    """The gates the most recent publish tick reported, straight from the journal.

    A backlog alert that cannot name why the queue is not moving is only a
    counter. The tick already writes the answer (`_publish_decision` →
    `decision.gates`), so this reads it back instead of re-deriving it; an
    unreadable journal yields `{}` and the alert falls back to its generic
    wording rather than inventing a reason.
    """
    try:
        decision = last_publish_decision() or {}
    except Exception:  # noqa: BLE001 - a status read must not fail on telemetry
        log.debug("could not read the last publish decision for the backlog alert")
        return {}
    gates = decision.get("gates")
    if not isinstance(gates, dict):
        return {}
    out: dict[str, int] = {}
    for name, count in gates.items():
        try:
            value = int(count)
        except (TypeError, ValueError):
            continue
        if value:
            out[str(name)] = value
    return out


def _queue_backlog_alerts(
    scheduled_count: int,
    gated_count: int,
    *,
    live: bool,
    scheduled_threshold: int,
    gated_threshold: int,
    approval_required: bool | None = None,
    holding_gates: dict[str, int] | None = None,
    oldest_waiting_age_days: float | None = None,
) -> list[dict]:
    """Report a growing publication queue without leaking post content.

    The gated half used to say "ожидают редакционного одобрения" for every row,
    and that sentence was wrong in the only state the live base has ever been in
    (measured 2026-12-11): 638 gated posts, `TGFARM_APPROVAL_REQUIRED=false`, and
    the last 60 `publish_tick` rows all naming `gates: {daily_cap: …}`. A reader
    who trusts the message goes looking for an approval queue that is switched
    off, while the real holder — the platform's daily cap — stays unnamed.

    So the message names the approval queue only when approval is what holds the
    posts (`approval_required`), prefers the gate the publish tick actually
    journalled (`holding_gates`), and says how long the head of the queue has
    been waiting when that is known: 638 rows piling up is "busy", 638 rows with
    a 39-day-old head is "not draining", and the count alone cannot tell them
    apart. Every argument after `gated_threshold` is optional so a caller that
    knows nothing keeps the old shape rather than receiving an invented reason.
    """
    if not live:
        return []
    alerts: list[dict] = []
    scheduled_limit = max(1, int(scheduled_threshold))
    gated_limit = max(1, int(gated_threshold))
    scheduled = max(0, int(scheduled_count))
    gated = max(0, int(gated_count))
    if scheduled >= scheduled_limit:
        level = "error" if scheduled >= scheduled_limit * 2 else "warning"
        alerts.append({
            "level": level,
            "code": "scheduled_queue_backlog",
            "message": (
                f"В очереди публикации {scheduled} постов (порог {scheduled_limit}). "
                "Проверьте доступность площадок, расписание и причины повторных ошибок."
            ),
        })
    if gated >= gated_limit:
        alerts.append({
            "level": "warning",
            "code": "editorial_review_backlog",
            "message": _gated_backlog_message(
                gated,
                gated_limit,
                approval_required=approval_required,
                holding_gates=holding_gates,
                oldest_waiting_age_days=oldest_waiting_age_days,
            ),
        })
    return alerts


def _gated_backlog_message(
    gated: int,
    limit: int,
    *,
    approval_required: bool | None,
    holding_gates: dict[str, int] | None,
    oldest_waiting_age_days: float | None,
) -> str:
    """One sentence that names the holder of the queue, not a guess at it."""
    if approval_required:
        head = f"{gated} постов ожидают редакционного одобрения (порог {limit})"
        tail = "Проверьте очередь проверки и качество черновиков."
    else:
        gates = {
            str(name): int(count)
            for name, count in (holding_gates or {}).items()
            if int(count)
        }
        head = f"{gated} постов стоят в очереди публикации (порог {limit})"
        if gates:
            named = ", ".join(f"{name} — {count}" for name, count in sorted(gates.items()))
            tail = (
                f"Последний тик публикации назвал причину: {named}. "
                "Согласование не требуется — очередь держит площадка, а не человек."
            )
        else:
            tail = (
                "Согласование не требуется (TGFARM_APPROVAL_REQUIRED выключен): "
                "посты ждут слота публикации, а не проверки."
            )
    if oldest_waiting_age_days is not None and oldest_waiting_age_days > 0:
        head += f"; самый старый ждёт {int(oldest_waiting_age_days)} дн."
    return f"{head}. {tail}"


def _publication_liveness_alert(
    last_published: datetime | None,
    oldest_waiting: datetime | None,
    queued_count: int,
    current: datetime,
    threshold_hours: int,
) -> dict | None:
    """Alert when the queue has been quiet too long, including before first success."""
    if queued_count <= 0:
        return None

    current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
    baseline = last_published or oldest_waiting
    if baseline is None:
        return None
    baseline = baseline.replace(tzinfo=UTC) if baseline.tzinfo is None else baseline.astimezone(UTC)
    quiet_hours = (current - baseline).total_seconds() / 3600
    if quiet_hours < max(1, int(threshold_hours)):
        return None

    if last_published is None:
        return {
            "level": "error",
            "code": "first_publication_missing",
            "message": (
                f"первая публикация ещё не состоялась {quiet_hours:.1f} ч, "
                f"в очереди {queued_count} материал(ов)"
            ),
        }
    return {
        "level": "error",
        "code": "no_publications",
        "message": (
            f"последняя публикация {quiet_hours:.1f} ч назад, "
            f"в очереди {queued_count} материал(ов)"
        ),
    }


def _backup_freshness_alert(
    last_successful_backup_at: datetime | None,
    current: datetime,
    max_age_hours: int,
) -> dict | None:
    """Warn when no verified backup exists or the last one is too old."""
    current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
    threshold_hours = max(1, int(max_age_hours))
    if last_successful_backup_at is None:
        return {
            "level": "warning",
            "code": "backup_missing",
            "message": (
                "Нет ни одной успешной проверенной резервной копии. "
                "TgFarm создаёт резервную копию автоматически раз в сутки; "
                "проверь доступность папки BACKUP_DIR."
            ),
        }

    stamp = (
        last_successful_backup_at.replace(tzinfo=UTC)
        if last_successful_backup_at.tzinfo is None
        else last_successful_backup_at.astimezone(UTC)
    )
    age_hours = max(0.0, (current - stamp).total_seconds() / 3600)
    if age_hours < threshold_hours:
        return None
    return {
        "level": "error",
        "code": "backup_stale",
        "message": (
            f"Последняя успешная резервная копия была {age_hours:.1f} ч назад "
            f"(порог {threshold_hours} ч). Проверь расписание, диск и BACKUP_DIR."
        ),
    }


def _source_freshness_alert(enabled_source_rows, current: datetime, settings=None) -> dict | None:
    """Warn when enabled sources are not being polled within their adaptive cadence."""
    from tgfarm.s1_sources import effective_interval

    current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
    overdue = 0
    total = len(enabled_source_rows)
    for row in enabled_source_rows:
        last_fetched = getattr(row, "last_fetched_at", None)
        created_at = getattr(row, "created_at", None)
        stamp = last_fetched or created_at
        if stamp is None:
            overdue += 1
            continue
        stamp = stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)
        # Honor the collector's adaptive backoff for idle feeds and repeated
        # failures; otherwise a deliberately backed-off source looks falsely stale.
        interval_s = effective_interval(row, settings)
        # Allow three effective intervals, but never flag a source for less
        # than two hours of silence. Long-interval sources retain their cadence.
        threshold_s = max(2 * 60 * 60, interval_s * 3)
        if (current - stamp).total_seconds() >= threshold_s:
            overdue += 1

    if total == 0 or overdue == 0:
        return None
    if overdue == total:
        return {
            "level": "error",
            "code": "source_collection_stale",
            "message": (
                f"Все включённые источники ({total}) давно не проверялись по своему расписанию. "
                "Проверь цикл сбора, scheduler и доступность базы."
            ),
        }
    return {
        "level": "warning",
        "code": "source_collection_degraded",
        "message": (
            f"{overdue} из {total} включённых источников проверялись позже ожидаемого срока. "
            "Часть новостей может поступать с задержкой."
        ),
    }


def _source_health_alert(enabled_source_rows) -> dict | None:
    """Raise a bounded alert when enabled sources have entered repeated-failure cooldown."""
    total = len(enabled_source_rows)
    if total == 0:
        return None

    unhealthy = [
        row
        for row in enabled_source_rows
        if int(getattr(row, "failures", 0) or 0) >= 3
        or str(getattr(row, "last_status", "") or "").lower() == "cooldown"
    ]
    if not unhealthy:
        return None

    count = len(unhealthy)
    if count == total:
        return {
            "level": "error",
            "code": "source_fleet_down",
            "message": (
                f"Все {total} включённых источника находятся в состоянии повторных ошибок "
                "или cooldown. Проверь сеть и доступность источников; коллекция новостей может остановиться."
            ),
        }
    # Name the worst offenders so the operator can act without another query.
    detail = ""
    try:
        from tgfarm.s1_sources.health import source_health

        rows = [
            row
            for row in (source_health().get("sources") or [])
            if row.get("state") in {"cooldown", "failing"}
        ]
        rows.sort(key=lambda row: (row.get("cooldown_until") or "", -int(row.get("failures") or 0)))
        names = [
            f"{row.get('id')} ({row.get('state')}, {str(row.get('reason'))[:80]})" for row in rows[:3]
        ]
        if names:
            detail = " Худшие: " + "; ".join(names) + "."
    except Exception:  # noqa: BLE001 - the alert must exist even without the detail
        detail = ""
    return {
        "level": "warning",
        "code": "source_fleet_degraded",
        "message": (
            f"{count} из {total} включённых источников не прошли несколько попыток и находятся "
            "в cooldown/повторных ошибках. Остальные источники продолжают работать." + detail
        ),
    }


def _platform_auth_monitor_freshness_alert(
    last_check_at: datetime | None,
    current: datetime,
    max_age_hours: int,
    *,
    has_configured_platforms: bool,
) -> dict | None:
    """Report when enabled/configured platform auth monitoring has stopped running."""
    if not has_configured_platforms:
        return None
    current = current.replace(tzinfo=UTC) if current.tzinfo is None else current.astimezone(UTC)
    if last_check_at is None:
        return {
            "level": "warning",
            "code": "platform_auth_monitor_missing",
            "message": (
                "Для настроенных площадок ещё нет ни одной записи проверки авторизации. "
                "Проверь запуск scheduler и задачу platform-auth-health."
            ),
        }
    stamp = last_check_at.replace(tzinfo=UTC) if last_check_at.tzinfo is None else last_check_at.astimezone(UTC)
    age_hours = max(0.0, (current - stamp).total_seconds() / 3600)
    threshold = max(1, int(max_age_hours))
    if age_hours < threshold:
        return None
    return {
        "level": "warning",
        "code": "platform_auth_monitor_stale",
        "message": (
            f"Проверка авторизации не запускалась {age_hours:.1f} ч "
            f"(порог {threshold} ч). Проверь scheduler и журнал platform_auth."
        ),
    }


def _alert_delivery_failure_alert(last_delivery) -> dict | None:
    """Expose failed Telegram alert delivery in status/API without echoing raw errors."""
    if last_delivery is None or str(getattr(last_delivery, "status", "")) != "error":
        return None
    return {
        "level": "warning",
        "code": "alert_delivery_failed",
        "message": (
            "Последняя попытка отправки уведомлений в Telegram завершилась ошибкой. "
            "Проверь токен бота, ALERT_CHAT_ID и сетевое соединение; состояние видно в панели."
        ),
    }


def _platform_auth_alert(platform_rows) -> dict | None:
    """Alert only for explicitly failed auth checks on enabled, configured adapters."""
    failed = [
        row
        for row in platform_rows
        if row.get("supported")
        and row.get("enabled")
        and row.get("configured")
        and (row.get("auth") or {}).get("status") == "failed"
    ]
    if not failed:
        return None

    names = [
        str(row.get("name") or row.get("id") or "неизвестная площадка")
        for row in failed
    ]
    shown = names[:6]
    suffix = f" и ещё {len(names) - len(shown)}" if len(names) > len(shown) else ""
    return {
        "level": "error",
        "code": "platform_auth_failed",
        "message": (
            "Проверка доступа не пройдена для площадок: "
            + ", ".join(shown)
            + suffix
            + ". Переподключи аккаунт или обнови токен; публикация на этих площадках может не работать."
        ),
    }


def _disk_space_alerts(
    mounts: list[tuple[str, str | Path]],
    *,
    warn_free_gb: float,
    critical_free_gb: float,
) -> list[dict]:
    """Check configured storage locations once per filesystem without exposing paths."""
    warn = max(0.0, float(warn_free_gb))
    critical = max(0.0, float(critical_free_gb))
    if warn <= 0 and critical <= 0:
        return []
    if warn > 0 and critical > 0:
        warn = max(warn, critical)

    grouped: dict[int, dict] = {}
    inaccessible: list[str] = []
    for role, raw_path in mounts:
        path = Path(raw_path).expanduser()
        probe = path
        while not probe.exists() and probe != probe.parent:
            probe = probe.parent
        try:
            device = probe.stat().st_dev
            entry = grouped.setdefault(device, {"roles": [], "probe": probe})
            if role not in entry["roles"]:
                entry["roles"].append(role)
        except OSError:
            if role not in inaccessible:
                inaccessible.append(role)

    alerts: list[dict] = []
    for entry in grouped.values():
        try:
            free_gb = shutil.disk_usage(entry["probe"]).free / (1024**3)
        except OSError:
            inaccessible.extend(role for role in entry["roles"] if role not in inaccessible)
            continue
        roles = ", ".join(entry["roles"])
        if critical > 0 and free_gb < critical:
            alerts.append({
                "level": "error",
                "code": "disk_space_critical",
                "message": f"Критически мало свободного места ({free_gb:.1f} ГБ) для: {roles}. Освободи место или перенеси данные.",
            })
        elif warn > 0 and free_gb < warn:
            alerts.append({
                "level": "warning",
                "code": "disk_space_low",
                "message": f"Свободного места осталось {free_gb:.1f} ГБ для: {roles}; порог предупреждения {warn:.1f} ГБ.",
            })
    if inaccessible:
        alerts.append({
            "level": "warning",
            "code": "disk_space_check_failed",
            "message": "Не удалось проверить свободное место для: " + ", ".join(inaccessible) + ". Проверь доступность каталога.",
        })
    return alerts


def _configured_disk_mounts(settings) -> list[tuple[str, str | Path]]:
    """Resolve only storage roles that TgFarm actually uses."""
    data_root = settings.data_root()
    backup_dir = str(getattr(settings, "backup_dir", "") or "").strip()
    mirror_dir = str(getattr(settings, "backup_mirror_dir", "") or "").strip()
    root = Path(__file__).resolve().parents[1]
    mounts: list[tuple[str, str | Path]] = [
        ("данных фермы", data_root),
        ("резервных копий", Path(backup_dir) if backup_dir else root / "backup"),
    ]
    if mirror_dir:
        mounts.append(("зеркала резервных копий", mirror_dir))
    return mounts


def collect_alerts(now: datetime | None = None) -> list[dict]:
    """Operator-facing problems: cheap SQL, no network.

    The watchdog logs these every tick and /api/status carries the same list,
    so a farm that quietly stopped shipping is visible without reading logs.
    Deduplication is deliberately absent: a problem that persists across
    5-minute watchdog ticks *should* keep being reported.
    """
    settings = get_settings()
    current = now or datetime.now(UTC)
    alerts: list[dict] = []

    def _aware(value):
        if value is None:
            return None
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

    with session_scope() as session:
        last_published = _aware(
            session.execute(
                select(Post.published_at)
                .where(Post.status == "published")
                .order_by(Post.published_at.desc())
                .limit(1)
            ).scalar_one_or_none()
        )
        gated = session.execute(
            select(func.count()).select_from(Post).where(Post.status == "gated")
        ).scalar_one()
        # A future slot is not a stall: only posts that are already due
        # count towards "the farm stopped shipping".
        scheduled = session.execute(
            select(func.count()).select_from(Post).where(
                Post.status == "scheduled", Post.scheduled_at <= current
            )
        ).scalar_one()
        oldest_waiting = _aware(
            session.execute(
                select(func.min(func.coalesce(Post.scheduled_at, Post.created_at))).where(
                    Post.status.in_(("gated", "scheduled"))
                )
            ).scalar_one_or_none()
        )
        stuck = session.execute(
            select(func.count()).select_from(Post).where(
                Post.status == "publishing",
                Post.scheduled_at.isnot(None),
                Post.scheduled_at < current - timedelta(minutes=30),
            )
        ).scalar_one()
        publish_unknown = session.execute(
            select(func.count()).select_from(Post).where(Post.status == "publish_unknown")
        ).scalar_one()
        terminal_publish_failures = session.execute(
            select(func.count()).select_from(Post).where(
                Post.status == "failed",
                Post.attempts > 0,
            )
        ).scalar_one()
        latest_crosspost_ids = (
            select(func.max(CrosspostLog.id).label("latest_id"))
            .group_by(CrosspostLog.post_public_id, CrosspostLog.platform)
            .subquery()
        )
        crosspost_attention = session.execute(
            select(func.count())
            .select_from(CrosspostLog)
            .join(latest_crosspost_ids, CrosspostLog.id == latest_crosspost_ids.c.latest_id)
            .where(
                or_(
                    CrosspostLog.status == "unknown",
                    and_(
                        CrosspostLog.status == "publishing",
                        CrosspostLog.created_at <= current - timedelta(minutes=30),
                    ),
                )
            )
        ).scalar_one()
        from tgfarm.s9_growth.adapters import MAX_AUTOMATIC_CROSSPOST_ATTEMPTS

        crosspost_failures = session.execute(
            select(func.count())
            .select_from(CrosspostLog)
            .join(latest_crosspost_ids, CrosspostLog.id == latest_crosspost_ids.c.latest_id)
            .where(
                or_(
                    CrosspostLog.status == "permanent",
                    and_(
                        CrosspostLog.status == "failed",
                        CrosspostLog.attempt >= MAX_AUTOMATIC_CROSSPOST_ATTEMPTS,
                    ),
                )
            )
        ).scalar_one()
        last_generate = session.execute(
            select(PipelineRun.status, PipelineRun.error)
            .where(PipelineRun.stage == "s4_generate")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).first()
        last_backup = session.execute(
            select(PipelineRun.status, PipelineRun.error, PipelineRun.meta)
            .where(PipelineRun.stage == "backup")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).first()
        last_successful_backup_at = session.execute(
            select(PipelineRun.created_at)
            .where(PipelineRun.stage == "backup", PipelineRun.status == "ok")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        enabled_source_health = session.execute(
            select(
                Source.failures,
                Source.last_status,
                Source.last_fetched_at,
                Source.min_interval_s,
                Source.idle_streak,
                Source.created_at,
            ).where(Source.enabled.is_(True))
        ).all()
        last_platform_auth_check_at = session.execute(
            select(PipelineRun.created_at)
            .where(PipelineRun.stage == "platform_auth")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        # When the scheduler last wrote a `cycle` row, and how many channels
        # asked for work at all. Both are the inputs to "the farm is silent":
        # a dead scheduler writes no rows, and a base with every channel
        # disabled is idle by configuration, not broken.
        last_cycle_at = session.execute(
            select(PipelineRun.created_at)
            .where(PipelineRun.stage == "cycle")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).scalar_one_or_none()
        enabled_channels = session.execute(
            select(func.count()).select_from(Channel).where(Channel.enabled.is_(True))
        ).scalar_one()
        last_alert_delivery = session.execute(
            select(PipelineRun.status, PipelineRun.error)
            .where(PipelineRun.stage == "alert_delivery")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).first()
        dzen_auth_fails = session.execute(
            select(func.count()).select_from(Post).where(
                Post.publish_error.isnot(None),
                Post.publish_error.contains("Яндекса"),
                Post.created_at >= current - timedelta(hours=24),
            )
        ).scalar_one()
        failing_posts = session.execute(
            select(Post)
            .where(
                Post.attempts >= 5,
                Post.status.in_(("scheduled", "publishing")),
                Post.publish_error.isnot(None),
            )
            .order_by(Post.attempts.desc())
            .limit(3)
        ).scalars().all()
        dzen_captcha_fails = session.execute(
            select(func.count()).select_from(Post).where(
                Post.publish_error.isnot(None),
                Post.publish_error.contains("капча"),
                Post.created_at >= current - timedelta(hours=24),
            )
        ).scalar_one()

    if settings.live:
        liveness = _publication_liveness_alert(
            last_published,
            oldest_waiting,
            int(gated or 0) + int(scheduled or 0),
            current,
            settings.alert_no_publish_hours,
        )
        if liveness:
            alerts.append(liveness)
    # `no_publications` above only speaks while posts are queued: it reads the
    # oldest waiting post, so a base whose 638 gated posts never become due, or
    # whose scheduler stopped writing `cycle` rows entirely, stays silent. The
    # live farm went 19 days that way (last publication 2026-11-17, last cycle
    # 2026-11-22) and nothing fired. This checks the absence of output directly.
    stalled = _farm_stall_alert(
        mode=str(getattr(settings, "mode", "dry")),
        enabled_channels=int(enabled_channels or 0),
        last_published_at=last_published,
        last_cycle_at=last_cycle_at,
        now=current,
        window_hours=int(getattr(settings, "alert_farm_stall_hours", FARM_STALL_WINDOW_HOURS)),
    )
    if stalled:
        alerts.append(stalled)
    alerts.extend(_queue_backlog_alerts(
        int(scheduled or 0),
        int(gated or 0),
        live=bool(getattr(settings, "live", False)),
        scheduled_threshold=getattr(settings, "queue_backlog_alert_threshold", 100),
        gated_threshold=getattr(settings, "editorial_backlog_alert_threshold", 50),
        approval_required=bool(getattr(settings, "approval_required", False)),
        holding_gates=_last_gated_gate_counts(),
        oldest_waiting_age_days=(
            (current - oldest_waiting).total_seconds() / 86400
            if oldest_waiting is not None
            else None
        ),
    ))
    if stuck:
        alerts.append(
            {
                "level": "warning",
                "code": "publishing_stuck",
                "message": f"{stuck} пост(ов) висят в publishing дольше 30 минут",
            }
        )
    if publish_unknown:
        alerts.append(
            {
                "level": "error",
                "code": "publish_outcome_unknown",
                "message": (
                    f"{publish_unknown} пост(ов) требуют сверки на площадке; "
                    "автоматический повтор остановлен во избежание дублей"
                ),
            }
        )
    if crosspost_attention:
        alerts.append(
            {
                "level": "error",
                "code": "crosspost_outcome_unknown",
                "message": (
                    f"{crosspost_attention} кросспост(ов) требуют сверки на целевой площадке; "
                    "автоматический повтор остановлен во избежание дублей"
                ),
            }
        )

    if crosspost_failures:
        alerts.append(
            {
                "level": "warning",
                "code": "crosspost_delivery_failed",
                "message": (
                    f"{crosspost_failures} кросспост(ов) требуют исправления подключения "
                    "или ручного повторного разрешения после проверки целевой площадки"
                ),
            }
        )

    if terminal_publish_failures:
        alerts.append(
            {
                "level": "error",
                "code": "publish_terminal_failure",
                "message": (
                    f"Остановлено публикаций: {terminal_publish_failures}. Причина: постоянная ошибка "
                    "или исчерпан лимит попыток. Исправь причину и используй «Повторить» в карточке поста."
                ),
            }
        )

    health = cycle_health(current)
    if health.get("stale"):
        alerts.append(
            {
                "level": "error",
                "code": "cycle_stale",
                "message": f"цикл висит уже {health['age_s']} с (state={health['state']})",
            }
        )
    elif health["state"] in ("failed", "timeout"):
        alerts.append(
            {
                "level": "error",
                "code": f"cycle_{health['state']}",
                "message": "последний цикл завершился ошибкой",
            }
        )

    if dzen_auth_fails:
        alerts.append(
            {
                "level": "error",
                "code": "dzen_auth",
                "message": "сессия Дзена слетела — нажми «Дзен: войти» в панели",
            }
        )
    if failing_posts:
        first = failing_posts[0]
        alerts.append(
            {
                "level": "warning",
                "code": "publish_failing",
                "message": (
                    f"{len(failing_posts)}+ пост(ов) не публикуются после "
                    f"{first.attempts} попыток: {(first.publish_error or '')[:120]}"
                ),
            }
        )
    if dzen_captcha_fails:
        # escalation: three captcha stalls in a day means the session is sick,
        # not unlucky — the operator should re-login, not keep clicking
        alerts.append(
            {
                "level": "error" if dzen_captcha_fails >= 3 else "warning",
                "code": "dzen_captcha",
                "message": "Дзен показывал капчу — при следующей публикации нажми "
                "«Я не робот» в окне фермы (или реши через «Дзен: войти»)",
            }
        )

    if last_generate is not None and last_generate.status == "error":
        alerts.append(
            {
                "level": "warning",
                "code": "generation_failing",
                "message": f"генерация падает: {(last_generate.error or '')[:160]}",
            }
        )

    draft_count, offline_share = _recent_draft_provenance(session, current)
    chain = list(getattr(settings, "provider_chain", []) or [])
    offline_alert = _offline_drafting_alert(
        mode=str(getattr(settings, "mode", "dry")),
        offline_share=offline_share,
        drafts=draft_count,
        llm_enabled=any(name != "offline" for name in chain),
    )
    if offline_alert is not None:
        alerts.append(offline_alert)
    if last_backup is not None and last_backup.status == "error":
        backup_meta = last_backup.meta or {}
        if backup_meta.get("local_verified"):
            message = (
                "Локальная резервная копия создана, но зеркало резервных копий "
                "не прошло проверку. Проверь BACKUP_MIRROR_DIR и доступность диска."
            )
        else:
            message = (
                "Последняя резервная копия не прошла проверку: "
                + redact_sensitive_text(last_backup.error or "причина не записана", limit=180)
            )
        alerts.append(
            {
                "level": "error",
                "code": "backup_failed",
                "message": message,
            }
        )
    backup_freshness = _backup_freshness_alert(
        last_successful_backup_at,
        current,
        getattr(settings, "backup_max_age_hours", 36),
    )
    if backup_freshness:
        alerts.append(backup_freshness)
    if getattr(settings, "online", False):
        source_freshness = _source_freshness_alert(enabled_source_health, current, settings)
        if source_freshness:
            alerts.append(source_freshness)
    source_alert = _source_health_alert(enabled_source_health)
    if source_alert:
        alerts.append(source_alert)

    # Auth state is read from the local platform catalog; this path performs
    # no network requests and never includes token values in the alert.
    try:
        from tgfarm.platforms import get_platform_catalog

        platform_rows = get_platform_catalog().get("platforms", [])
        auth_alert = _platform_auth_alert(platform_rows)
        if auth_alert:
            alerts.append(auth_alert)
        configured_auth_monitoring = any(
            row.get("supported")
            and row.get("enabled")
            and row.get("configured")
            and row.get("id") in {
                "telegram", "vk", "max", "x", "reddit", "bluesky",
                "threads", "linkedin", "mastodon",
            }
            for row in platform_rows
        )
        if settings.online:
            freshness_alert = _platform_auth_monitor_freshness_alert(
                last_platform_auth_check_at,
                current,
                getattr(settings, "platform_auth_max_age_hours", 12),
                has_configured_platforms=configured_auth_monitoring,
            )
            if freshness_alert:
                alerts.append(freshness_alert)
    except Exception as exc:  # noqa: BLE001 - health reporting must not break the dashboard
        log.debug("platform auth alert projection failed (%s)", type(exc).__name__)
    delivery_alert = _alert_delivery_failure_alert(last_alert_delivery)
    if delivery_alert:
        alerts.append(delivery_alert)
    try:
        from tgfarm.llm.policy import charged_today, has_online_provider

        budget_alert = _ai_budget_alert(
            charged_today(),
            getattr(settings, "ai_daily_budget", 30),
            online_provider_enabled=bool(settings.online and has_online_provider()),
        )
        if budget_alert:
            alerts.append(budget_alert)
    except Exception as exc:  # noqa: BLE001 - usage telemetry must not stop the watchdog
        log.debug("AI budget alert projection failed (%s)", type(exc).__name__)
    try:
        alerts.extend(_disk_space_alerts(
            _configured_disk_mounts(settings),
            warn_free_gb=getattr(settings, "disk_free_warn_gb", 10.0),
            critical_free_gb=getattr(settings, "disk_free_critical_gb", 3.0),
        ))
    except Exception as exc:  # noqa: BLE001 - disk monitoring must never stop the watchdog
        log.debug("disk-space alert projection failed (%s)", type(exc).__name__)
        alerts.append({
            "level": "warning",
            "code": "disk_space_check_failed",
            "message": "Не удалось проверить свободное место. Проверь доступность каталогов данных и резервных копий.",
        })
    return alerts


_alert_last_sent: dict[str, float] = {}


async def _tg_send_text(text: str) -> bool:
    """One message to the operator chat; False when delivery is unconfigured."""
    import httpx

    settings = get_settings()
    if not (settings.telegram_bot_token and settings.alert_chat_id):
        return False
    async with httpx.AsyncClient(timeout=15) as client:
        resp = await client.post(
            f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
            json={"chat_id": settings.alert_chat_id, "text": text[:4000]},
        )
    return resp.status_code == 200


async def backup_job() -> dict:
    """Create, validate and atomically publish a SQLite backup.

    A same-directory backup protects against operator mistakes and bad
    migrations, but is not an off-machine disaster-recovery plan. The file is
    never added to retention until integrity and disposable-restore checks pass.
    """
    import os
    import sqlite3
    import uuid
    from pathlib import Path

    from sqlalchemy.engine import make_url

    settings = get_settings()

    mirror_config = str(getattr(settings, "backup_mirror_dir", "") or "").strip()

    run_id = f"backup-{uuid.uuid4().hex[:8]}"

    def record_report(report: dict) -> dict:
        verified = bool(report.get("verified"))
        local_verified = bool(report.get("local_verified", verified))
        mirror = report.get("mirror") or {}
        reason = None if verified else str(
            report.get("reason") or mirror.get("reason") or "backup verification failed"
        )
        _record(
            run_id,
            "backup",
            "ok" if verified else "error",
            items_out=1 if local_verified else 0,
            error=reason,
            meta={
                "local_verified": local_verified,
                "mirror_configured": bool(mirror_config),
                "mirror_verified": mirror.get("verified"),
                "restore_tested": bool(report.get("restore_tested")),
            },
        )
        return report

    db_url = make_url(str(get_engine_url()))
    if db_url.get_backend_name() != "sqlite":
        return record_report({
            "backup": None,
            "verified": False,
            "reason": "non-sqlite database; configure an external database backup",
        })

    db_path = db_url.database
    if not db_path or db_path == ":memory:":
        return record_report({
            "backup": None,
            "verified": False,
            "reason": "SQLite database has no persistent file to back up",
        })

    source_path = Path(db_path).expanduser()
    if not source_path.is_absolute():
        source_path = source_path.resolve()
    if not source_path.is_file():
        return record_report({
            "backup": None,
            "verified": False,
            "reason": f"SQLite database file not found: {source_path}",
        })

    dest_dir = (
        Path(settings.backup_dir).expanduser()
        if settings.backup_dir
        else Path(__file__).resolve().parent.parent / "backup"
    )
    dest_dir.mkdir(parents=True, exist_ok=True)
    keep = max(1, int(settings.keep_backups))
    # Microseconds prevent two manual backups in the same minute from
    # silently overwriting one another. A unique temporary file also makes a
    # crashed/failed backup invisible to the retention/pruning logic.
    stamp = datetime.now(UTC).strftime("%Y-%m-%d-%H%M%S-%f")
    dest = dest_dir / f"tgfarm-{stamp}.db"
    temp = dest_dir / f".{dest.name}.{uuid.uuid4().hex}.tmp"

    src = None
    dst = None
    try:
        src = sqlite3.connect(str(source_path), timeout=30)
        dst = sqlite3.connect(str(temp), timeout=30)
        src.backup(dst)
        dst.commit()
        check = dst.execute("PRAGMA integrity_check").fetchone()
        if not check or check[0] != "ok":
            raise sqlite3.DatabaseError(f"backup integrity_check failed: {check!r}")
        dst.close()
        dst = None
        src.close()
        src = None

        # Only a verified, fully closed snapshot receives the public .db name.
        os.replace(temp, dest)

        # Integrity alone proves the file is readable, not that the snapshot can
        # be restored with its schema and data intact. Test the disposable restore
        # before pruning any previous known-good backups or copying the mirror.
        from tgfarm.db.recovery import verify_sqlite_backup_restore

        restore_report = verify_sqlite_backup_restore(dest)
        if not restore_report.get("verified"):
            dest.unlink(missing_ok=True)
            reason = redact_sensitive_text(
                restore_report.get("reason") or "restore verification failed",
                limit=200,
            )
            raise sqlite3.DatabaseError(f"backup restore verification failed: {reason}")

        backups = sorted(dest_dir.glob("tgfarm-*.db"), key=lambda path: path.name)
        for old in backups[: max(0, len(backups) - keep)]:
            old.unlink(missing_ok=True)
        kept = len(list(dest_dir.glob("tgfarm-*.db")))
        size_bytes = dest.stat().st_size
        mirror_report = {"configured": bool(mirror_config), "verified": None, "backup": None}
        if mirror_config:
            from tgfarm.db.backup_mirror import mirror_verified_backup

            try:
                mirror_report = mirror_verified_backup(
                    dest,
                    mirror_config,
                    keep=keep,
                    local_backup_dir=dest_dir,
                )
            except Exception as mirror_exc:  # noqa: BLE001 - local snapshot remains valid
                mirror_report = {
                    "configured": True,
                    "verified": False,
                    "backup": None,
                    "reason": redact_sensitive_text(mirror_exc, limit=240),
                }
            if not mirror_report.get("verified"):
                reason = str(mirror_report.get("reason") or "mirror verification failed")
                log.error(
                    "backup mirror failed; local snapshot verified at %s: %s",
                    dest.name,
                    reason,
                )
                return record_report({
                    "backup": str(dest),
                    "verified": False,
                    "local_verified": True,
                    "integrity_check": "ok",
                    "restore_tested": True,
                    "restore_verification": restore_report,
                    "size_bytes": size_bytes,
                    "kept": kept,
                    "mirror": mirror_report,
                    "reason": "local snapshot verified, but configured backup mirror failed",
                })

        log.info("verified backup written: %s (%s kept; mirror=%s)", dest.name, kept, mirror_report.get("verified"))
        return record_report({
            "backup": str(dest),
            "verified": True,
            "local_verified": True,
            "integrity_check": "ok",
            "restore_tested": True,
            "restore_verification": restore_report,
            "size_bytes": size_bytes,
            "kept": kept,
            "mirror": mirror_report,
        })
    except Exception as exc:
        _record(
            run_id,
            "backup",
            "error",
            error=redact_sensitive_text(exc, limit=240),
            meta={"local_verified": False, "mirror_configured": bool(mirror_config)},
        )
        # Close handles before unlinking the temporary file; Windows refuses
        # to remove an open SQLite file.
        if dst is not None:
            dst.close()
            dst = None
        if src is not None:
            src.close()
            src = None
        temp.unlink(missing_ok=True)
        raise
    finally:
        if dst is not None:
            dst.close()
        if src is not None:
            src.close()


def get_engine_url() -> str:
    from tgfarm.db.session import get_engine

    return str(get_engine().url)


def _weekly_portfolio_insight_lines(report: dict, limit: int = 3) -> list[str]:
    """Format only confidence-gated portfolio recommendations for the weekly digest."""
    labels = {
        "promote": "усилить",
        "reduce": "сократить",
        "test": "проверить экспериментом",
    }
    dimensions = {
        "angle": "угол подачи",
        "hook_style": "стиль захода",
        "format": "формат",
    }
    candidates = []
    for channel in report.get("channels") or []:
        for recommendation in channel.get("recommendations") or []:
            decision = recommendation.get("decision")
            if not recommendation.get("actionable") or decision not in labels:
                continue
            candidates.append({
                **recommendation,
                "channel_title": str(channel.get("title") or channel.get("channel_id") or "канал"),
            })
    priority = {"promote": 0, "reduce": 1, "test": 2}
    candidates.sort(
        key=lambda item: (
            priority.get(item.get("decision"), 9),
            -abs(float(item.get("lift") or 0)),
            -int(item.get("sample_size") or 0),
        )
    )
    lines = []
    for item in candidates[:max(0, int(limit))]:
        lift_pct = float(item.get("lift") or 0) * 100
        dimension = dimensions.get(str(item.get("dimension") or ""), str(item.get("dimension") or "параметр"))
        key = " ".join(str(item.get("key") or "без названия").split())[:55]
        lines.append(
            f"• {item['channel_title']}: {dimension} «{key}» → "
            f"{labels[item['decision']]} ({lift_pct:+.1f} п.п., n={int(item.get('sample_size') or 0)})"
        )
    if not lines:
        lines.append("• Пока недостаточно зрелых данных для надёжных рекомендаций; стратегия не менялась.")
    return lines


async def weekly_report() -> dict:
    """Sunday digest: what shipped and what looked best."""
    settings = get_settings()
    if not (settings.telegram_bot_token and settings.alert_chat_id):
        return {"sent": False, "reason": "ALERT_CHAT_ID / bot token not configured"}

    def _summary() -> dict:
        from tgfarm.s8_analytics import fleet_summary
        from tgfarm.s8_analytics.portfolio import portfolio_report

        cutoff = datetime.now(UTC) - timedelta(days=7)
        with session_scope() as session:
            rows = session.execute(
                select(Post.hook)
                .where(Post.status == "published", Post.published_at >= cutoff)
                .order_by(Post.published_at.desc())
                .limit(3)
            ).scalars().all()
        try:
            portfolio = portfolio_report(30)
        except Exception as exc:  # noqa: BLE001 - digest should survive an analytics failure
            log.warning("weekly portfolio report unavailable (%s)", type(exc).__name__)
            portfolio = {}
        return {"fleet": fleet_summary(7), "recent": list(rows), "portfolio": portfolio}

    data = await to_thread(_summary)
    fleet = data.get("fleet") or {}
    portfolio = data.get("portfolio") or {}
    lines = [
        "📊 Недельный отчёт фермы",
        f"Постов: {fleet.get('posts', 0)} · просмотров: {fleet.get('views_total', 0)}"
        # `avg_er` is None when no post was measured — print the absence, not 0.
        f" · ER: {fleet.get('avg_er') if fleet.get('avg_er') is not None else 'нет замеров'}",
        f"Данные для аналитики: {portfolio.get('measured_posts', 0)} измеренных постов за окно до 30 дней.",
        "Рекомендации по результатам (автоматически настройки не меняются):",
        *_weekly_portfolio_insight_lines(portfolio, limit=3),
    ]
    for hook in data.get("recent") or []:
        lines.append(f"• Недавний пост: {hook[:90]}")
    ok = await _tg_send_text("\n".join(lines))
    return {"sent": ok}


async def deliver_alerts() -> int:
    """Push fresh alerts to Telegram and persist delivery health for the dashboard.

    A per-code cooldown prevents spam. Failed sends are not cooled down, and the
    failure state stays visible in /api/status until a later delivery succeeds.
    """
    import httpx

    settings = get_settings()
    alerts = await to_thread(collect_alerts)
    heartbeat = False
    if not alerts:
        heartbeat_hours = max(1, settings.alert_heartbeat_hours) * 3600
        if time.monotonic() - _alert_last_sent.get("heartbeat", 0.0) >= heartbeat_hours:
            alerts = [{
                "level": "info",
                "code": "heartbeat",
                "message": f"ферма жива: режим {settings.mode}, проблем не обнаружено",
            }]
            heartbeat = True
        else:
            return 0
    if not (settings.telegram_bot_token and settings.alert_chat_id):
        log.debug("alerts pending but delivery not configured: %d", len(alerts))
        return 0

    now = time.monotonic()
    cooldown = max(1, settings.alert_cooldown_min) * 60
    pending = [
        alert for alert in alerts
        if _alert_last_sent.get(alert["code"]) is None
        or now - _alert_last_sent[alert["code"]] >= cooldown
    ]
    if not pending:
        return 0

    sent = 0
    failures: list[str] = []
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            for alert in pending:
                code = str(alert.get("code") or "unknown")
                try:
                    resp = await client.post(
                        f"https://api.telegram.org/bot{settings.telegram_bot_token}/sendMessage",
                        json={
                            "chat_id": settings.alert_chat_id,
                            "text": f"[tgfarm] {code}: {alert['message']}",
                        },
                    )
                except Exception as exc:  # noqa: BLE001 - notification failures must remain observable
                    failures.append(f"{code}:{type(exc).__name__}")
                    log.warning("alert delivery failed for %s (%s)", code, type(exc).__name__)
                    if heartbeat:
                        break
                    continue

                if resp.status_code == 200:
                    _alert_last_sent[code] = now
                    sent += 1
                    if heartbeat:
                        break
                else:
                    failures.append(f"{code}:HTTP{int(resp.status_code)}")
                    log.warning("alert delivery failed for %s (HTTP %s)", code, resp.status_code)
                    if heartbeat:
                        break
    except Exception as exc:  # noqa: BLE001 - client setup/teardown can also fail
        failures.append(f"client:{type(exc).__name__}")
        log.warning("alert delivery client failed (%s)", type(exc).__name__)

    await to_thread(
        _record,
        f"alert-{uuid.uuid4().hex[:8]}",
        "alert_delivery",
        "error" if failures else "ok",
        items_in=len(pending),
        items_out=sent,
        error=("Telegram alert delivery failed: " + ", ".join(failures[:5])) if failures else None,
        meta={"attempted": len(pending), "sent": sent, "failed": len(failures)},
    )
    if heartbeat and sent:
        log.info("heartbeat delivered")
    return sent


async def _maintenance_stage() -> dict:
    from tgfarm.maintenance import run_maintenance

    return await to_thread(run_maintenance)


def _pending_cluster_ids(limit: int) -> list[str]:
    from tgfarm.core.text import detect_lang
    from tgfarm.db.models import Cluster, RawItem

    with session_scope() as session:
        clusters = session.execute(
            select(Cluster)
            .where(Cluster.status == "ready", Cluster.consumed_at.is_(None))
            .order_by(Cluster.heat.desc())
            .limit(max(1, limit) * 10)
        ).scalars().all()
        ids: list[str] = []
        for cluster in clusters:
            items = session.execute(
                select(RawItem).where(RawItem.cluster_id == cluster.id)
            ).scalars().all()
            if not items:
                continue
            distinct_sources = {item.source_id for item in items}
            if len(distinct_sources) < 2:
                continue
            # Only clusters that can actually produce a Russian post offline.
            if not any(
                detect_lang(f"{item.title or ''} {item.text or ''}") == "ru"
                for item in items
            ):
                continue
            ids.append(cluster.public_id)
            if len(ids) >= limit:
                break
        if not ids:
            # Fallback: original ranking if no Russian clusters are available.
            from tgfarm.editorial import rank_cluster_ids

            return rank_cluster_ids(limit)
        return ids


def _route_skip_notes(cluster_ids: list[str]) -> list[str]:
    """Why the router dropped destinations for this cycle's clusters.

    Read from the router's own registry — the decision was made once, during
    `plan_cluster`, and re-planning here would both cost a second routing pass
    and report a decision the cycle never made. A cluster the router never saw
    (because S3 skipped it before `_remember_skips`) simply contributes nothing.
    """
    from tgfarm.s3_router import route_skips

    notes: list[str] = []
    for cluster_id in cluster_ids:
        notes.extend(skip.note() for skip in route_skips(cluster_id))
    return notes


def _passed_post_ids(limit: int = 1000) -> list[str]:
    with session_scope() as session:
        rows = session.execute(
            select(Post.public_id).where(Post.status == "gated").limit(limit)
        ).scalars().all()
        return list(rows)


async def run_cycle(
    *,
    collect: bool = True,
    max_clusters: int = MAX_CLUSTERS_PER_CYCLE,
) -> CycleResult:
    from tgfarm import (
        s1_sources,
        s2_trends,
        s4_generation,
        s5_quality,
        s6_visual,
        s7_publish,
        s8_analytics,
        s9_growth,
        s12_learning,
    )

    global _cycle_started_at, _cycle_finished_at, _cycle_state

    _cycle_started_at = datetime.now(UTC)
    _cycle_finished_at = None
    _cycle_state = "running"

    result = CycleResult(run_id=uuid.uuid4().hex[:10])
    started = time.perf_counter()

    # ---------------------------------------------------------------- S1 + S2
    if collect:
        await _stage(result, "s1_collect", s1_sources.run)

    await _stage(result, "s2_trends", s2_trends.run)

    # ------------------------------------------------------------ S4 generate
    cluster_ids = await to_thread(_pending_cluster_ids, max_clusters)
    generated: dict = {}
    created_ids: list[str] = []
    if cluster_ids:
        async def _generate() -> dict:
            for cluster_id in cluster_ids:
                created_ids.extend(await s4_generation.run(cluster_id))
            return {"clusters": len(cluster_ids), "drafts": len(created_ids)}

        generated = await _stage(result, "s4_generate", _generate) or {}

    # ---------------------------------------------------------------- S3 route
    # S3 has no job of its own — routing happens inside `s4_generation.run` — so
    # the journal used to carry no line for it and the matrix could only INFER
    # that routing happened. The two numbers routing produces are already in
    # hand here (clusters handed to S4, drafts they returned) and the skipped
    # destinations are already recorded by the router; this row just publishes
    # them so A3 prints an attributable S3 line instead of a guess.
    async def _route_row() -> dict:
        return {}

    await _stage(
        result,
        "s3_route",
        _route_row,
        meta={
            "clusters_routed": len(cluster_ids),
            # `_stage` returns None when a cluster raises. Preserve the drafts
            # already persisted by earlier clusters instead of reporting a
            # misleading zero for the whole S4 pass.
            "drafts_generated": int(generated.get("drafts", len(created_ids)) or 0),
            "skipped": _route_skip_notes(cluster_ids),
        },
    )

    # ------------------------------------------------------------ S5 quality
    async def _quality() -> dict:
        return await s5_quality.run()

    quality = await _stage(result, "s5_quality", _quality)

    # --------------------------------------------------------------- S6 visual
    passed_ids: list[str] = []
    if isinstance(quality, dict):
        passed_ids = await to_thread(_passed_post_ids)

    if passed_ids:
        async def _visual() -> dict:
            return await s6_visual.run(passed_ids)

        await _stage(result, "s6_visual", _visual)

    # ------------------------------------------------------------- S7 publish
    await _stage(result, "s7_publish", s7_publish.run)

    # ----------------------------------------------------------- S9 crosspost
    await _stage(result, "s9_crosspost", s9_growth.run_crossposts)

    # ---------------------------------------------------------- S8 analytics
    await _stage(
        result,
        "s8_analytics",
        s8_analytics.run,
        meta_of=_collector_outcome_meta,
    )

    # ---------------------------------------------------------- S12 learning
    await _stage(result, "s12_learning", s12_learning.run)

    # ----------------------------------------------------------- maintenance
    await _stage(result, "maintenance", _maintenance_stage)

    result.duration_ms = int((time.perf_counter() - started) * 1000)
    _cycle_finished_at = datetime.now(UTC)
    _cycle_state = "ok" if not result.errors else "partial"
    await to_thread(_record, result.run_id, "cycle", "ok" if not result.errors else "partial",
                    duration_ms=result.duration_ms, meta={"errors": result.errors})
    log.info(
        "cycle %s finished in %dms errors=%d",
        result.run_id, result.duration_ms, len(result.errors),
    )
    return result


async def _guarded_cycle(
    *,
    collect: bool = True,
    max_clusters: int = MAX_CLUSTERS_PER_CYCLE,
) -> CycleResult | None:
    """Run one full cycle, skipping overlap and bounding its runtime.

    Every way this task can end is journalled, and cancelled is one of them: the
    job must not die on the scheduler, but a cycle that was cut short still has to
    leave a `cycle/cancelled` row that is distinguishable from a timeout or an
    error after the fact.
    """
    global _cycle_finished_at, _cycle_state, _active_cycle_task

    current_task = asyncio.current_task()
    if current_task is not None:
        active = _active_cycle_task
        if active is not None and active is not current_task and not active.done():
            log.warning("cycle skipped: another full cycle is still active")
            return None
        _active_cycle_task = current_task

    settings = get_settings()
    timeout = max(60, settings.cycle_timeout_min * 60)
    try:
        try:
            return await asyncio.wait_for(
                run_cycle(collect=collect, max_clusters=max_clusters),
                timeout=timeout,
            )
        except TimeoutError:
            _cycle_state = "timeout"
            _cycle_finished_at = datetime.now(UTC)
            log.error("cycle exceeded %ss and was cancelled", timeout)
            await to_thread(
                _record,
                f"guard-{uuid.uuid4().hex[:8]}",
                "cycle",
                "timeout",
                error=f"cycle exceeded {timeout}s",
            )
            return None
        except asyncio.CancelledError:
            # `cycle/timeout` says the overran, `cycle/error` says the crashed, and
            # a cycle the watchdog cut short in its sleep said neither: on
            # 2026-11-05 the journal held no `cycle` row at all while the log said
            # `cancelling stale task`, so the farm's commonest ending read as an
            # idle system. `cancelled` is a distinct outcome, not a synonym for
            # either — the work was stopped, not refused — and it is re-raised so
            # the cancellation keeps travelling to whoever asked for it.
            _cycle_state = "cancelled"
            _cycle_finished_at = datetime.now(UTC)
            log.error("cycle cancelled while its %ss limit was in force", timeout)
            await _journal(
                f"guard-{uuid.uuid4().hex[:8]}",
                "cycle",
                "cancelled",
                error=f"cancelled while the {timeout}s cycle limit was in force",
            )
            raise
        except Exception as exc:  # noqa: BLE001 - scheduler jobs must not die
            _cycle_state = "failed"
            _cycle_finished_at = datetime.now(UTC)
            log.error("cycle crashed: %s", redact_sensitive_text(exc, limit=300))
            await to_thread(
                _record,
                f"guard-{uuid.uuid4().hex[:8]}",
                "cycle",
                "error",
                error=redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=600),
            )
            return None
    finally:
        if current_task is not None and _active_cycle_task is current_task:
            _active_cycle_task = None


#: The four numbers a publish tick is expected to report, in the order the
#: decision has always carried them.
PUBLISH_DECISION_FIELDS = ("due", "published", "failed", "scheduled")


def _reported_count(payload: dict, field: str) -> int | None:
    """One publish counter as measured, or None when the tick never reported it.

    `int(payload.get("due") or 0)` could not tell "the queue held nothing" from
    "the stage did not say", and printed an invented zero for the second — the
    same collapse the journal already refuses for `items_in` / `items_out`. The
    decision block therefore carries the same three-state contract as those
    columns: `None` for unreported, plus `counters` and `unmeasured` beside it.
    """
    value = payload.get(field)
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _publish_decision(value: object) -> dict:
    """Reduce one `s7_publish` payload to the reason a tick published what it did.

    `publish_tick: ok 0/0` used to be the whole story the journal told about
    publication, and it was the same story whether the queue was empty, paused
    behind a disabled platform, waiting for a human approval, or blocked on an
    offline model. The reason is what an operator needs, so it is recorded next
    to the counters instead of being inferred from them.

    A counter the tick never reported is `None`, not `0`: "0 due" is a claim
    about the queue, and a tick that said nothing is not entitled to make it.
    """
    if value is None:
        return {"reason": "stage_error", "measured": False}
    payload = value if isinstance(value, dict) else {}
    gates = {
        str(reason): int(count)
        for reason, count in (payload.get("gates") or {}).items()
        if int(count)
    }
    counts = {name: _reported_count(payload, name) for name in PUBLISH_DECISION_FIELDS}
    due = counts["due"]
    published = counts["published"]
    failed = counts["failed"]
    if published:
        reason = "published"
    elif due and failed:
        reason = "publish_failed"
    elif gates:
        # A named blocker outranks "nothing due": an empty delivery window whose
        # posts are held by approval or a switched-off platform is a queue the
        # operator can act on, while a genuinely empty queue is not.
        reason = "gated"
    elif due:
        reason = "attempted_not_sent"
    else:
        reason = "nothing_due"
    unmeasured = [name for name, count in counts.items() if count is None]
    decision = {"reason": reason, **counts}
    decision["counters"] = (
        "not_reported" if len(unmeasured) == len(PUBLISH_DECISION_FIELDS)
        else "partial" if unmeasured
        else "measured"
    )
    if unmeasured:
        decision["unmeasured"] = unmeasured
    if gates:
        decision["gates"] = gates
    return decision


def last_publish_decision() -> dict | None:
    """The reason recorded by the most recent publish tick, straight from the journal.

    Read from the run journal rather than kept in memory so the answer survives a
    restart: "why did the farm publish nothing" is exactly the question an
    operator asks after the process they would have asked it of has exited.
    """
    try:
        with session_scope() as session:
            meta = session.execute(
                select(PipelineRun.meta)
                .where(PipelineRun.stage == "publish_tick")
                .order_by(PipelineRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
    except Exception:  # noqa: BLE001 - status must not fail because of telemetry
        log.error("could not read the last publish decision")
        return None
    if not isinstance(meta, dict):
        return None
    decision = meta.get("decision")
    return decision if isinstance(decision, dict) else None


async def _publish_tick() -> dict:
    """Drain the publication queue without re-running expensive content stages.

    The full cycle collects trends, generates drafts, performs quality checks,
    and learns from analytics. That work must not run every five minutes just
    because the scheduler wants to deliver already-prepared posts.
    """
    from tgfarm import s7_publish

    run_id = f"pub-{uuid.uuid4().hex[:10]}"
    result = CycleResult(run_id=run_id)
    started = time.perf_counter()

    stage_value = await _stage(result, "s7_publish_due", s7_publish.run)
    decision = _publish_decision(stage_value)

    result.duration_ms = int((time.perf_counter() - started) * 1000)
    status = "ok" if not result.errors else "partial"
    await to_thread(
        _record,
        result.run_id,
        "publish_tick",
        status,
        duration_ms=result.duration_ms,
        error="; ".join(result.errors) if result.errors else None,
        meta={"errors": result.errors, "decision": decision},
    )
    log.info(
        "publish tick %s finished in %dms errors=%d reason=%s",
        result.run_id,
        result.duration_ms,
        len(result.errors),
        decision.get("reason"),
    )
    return result.as_dict()


async def _guarded_publish_tick() -> dict:
    """Bound a fast publisher tick independently of the long content cycle."""
    settings = get_settings()
    timeout = max(60, settings.dzen_publish_timeout_s + 60)
    run_id = f"pt-{uuid.uuid4().hex[:8]}"
    try:
        return await asyncio.wait_for(_publish_tick(), timeout=timeout)
    except TimeoutError:
        message = f"publish tick exceeded {timeout}s"
        log.error(message)
        await to_thread(_record, run_id, "publish_tick", "timeout", error=message)
        return {"run_id": run_id, "stages": {}, "errors": [message], "duration_ms": timeout * 1000}
    except Exception as exc:  # noqa: BLE001 - scheduler jobs must not die
        message = f"{type(exc).__name__}: {exc}"
        log.error("publish tick crashed: %s", redact_sensitive_text(exc, limit=300))
        await to_thread(_record, run_id, "publish_tick", "error", error=message)
        return {"run_id": run_id, "stages": {}, "errors": [message], "duration_ms": 0}


async def _guarded_crosspost_tick() -> dict:
    """Drain eligible external deliveries independently of content generation."""
    from tgfarm import s9_growth

    settings = get_settings()
    timeout = max(60, min(900, settings.cycle_timeout_min * 60))
    run_id = f"xpost-{uuid.uuid4().hex[:8]}"
    started = time.perf_counter()
    try:
        result = await asyncio.wait_for(s9_growth.run_crossposts(limit=10), timeout=timeout)
        if result.get("skipped_concurrent"):
            log.info("crosspost tick skipped because another batch is still active")
        return result
    except TimeoutError:
        message = f"crosspost tick exceeded {timeout}s"
        log.error(message)
        await to_thread(_record, run_id, "crosspost_tick", "timeout", error=message)
        return {"posted": 0, "failed": 0, "unknown": 0, "errors": [message]}
    except Exception as exc:  # noqa: BLE001 - periodic work must not kill the scheduler
        message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=300)
        log.error("crosspost tick failed: %s", message)
        await to_thread(_record, run_id, "crosspost_tick", "error", duration_ms=int((time.perf_counter() - started) * 1000), error=message)
        return {"posted": 0, "failed": 0, "unknown": 0, "errors": [message]}


#: How long the same alert text may repeat in the log before it is suppressed.
#: The alert itself stays in /api/status and in the Telegram delivery path; this
#: only stops a static condition (say, 51 posts awaiting manual reconciliation)
#: from writing the same ERROR line every five minutes forever.
ALERT_LOG_REPEAT_S = 3600.0
_ALERT_LOG_SEEN: dict[str, tuple[float, str]] = {}


def _log_alert_once(
    alert: dict,
    *,
    now: float | None = None,
    repeat_s: float = ALERT_LOG_REPEAT_S,
) -> bool:
    """Emit one alert line unless the same text was logged recently."""
    code = str(alert.get("code") or "")
    message = str(alert.get("message") or "")
    moment = time.monotonic() if now is None else float(now)
    previous = _ALERT_LOG_SEEN.get(code)
    if previous is not None:
        logged_at, logged_message = previous
        if logged_message == message and moment - logged_at < repeat_s:
            return False
    _ALERT_LOG_SEEN[code] = (moment, message)
    emit = log.error if alert.get("level") == "error" else log.warning
    emit("alert [%s] %s", code, message)
    return True


def _reset_alert_log_state() -> None:
    """Test hook: forget which alerts were already logged."""
    _ALERT_LOG_SEEN.clear()


async def _watchdog() -> None:
    """Keep the farm alive: alert on stale cycles and schedule a catch-up run.

    A hung cycle is already bounded by ``cycle_timeout_min``; once it exits (or
    times out) we kick a fresh publish tick so the queue keeps draining instead
    of waiting for the next scheduled slot. Operator alerts are re-emitted on
    every tick on purpose: silence is the failure mode this exists to prevent.
    """
    global _cycle_state, _cycle_finished_at
    global _watchdog_recovery_attempts, _watchdog_last_recovery_at

    alerts = await to_thread(collect_alerts)
    suppressed = sum(0 if _log_alert_once(alert) else 1 for alert in alerts)
    if suppressed:
        log.info("watchdog: %d alert(s) unchanged since the last log entry", suppressed)

    try:
        delivered = await deliver_alerts()
        if delivered:
            log.info("watchdog: delivered %d alert(s) to the operator", delivered)
    except Exception as exc:  # noqa: BLE001 - delivery must not kill the watchdog
        log.debug("alert delivery failed: %s", redact_sensitive_text(exc, limit=180))

    health = cycle_health()
    if health["stale"]:
        log.error(
            "watchdog: cycle has been running for %ss (state=%s); cancelling stale task",
            health["age_s"],
            health["state"],
        )
        active = _active_cycle_task
        if active is not None and active is not asyncio.current_task() and not active.done():
            active.cancel()
        _cycle_state = "failed"
        _cycle_finished_at = datetime.now(UTC)
        # Do not start a replacement in the same tick. The cancelled task must
        # unwind and release its active-task slot first; the next watchdog tick
        # can safely schedule catch-up if no newer cycle has started.
        return
    elif health["state"] in ("failed", "timeout", "cancelled", "partial"):
        log.warning("watchdog: last cycle ended as %s; considering catch-up", health["state"])
    elif health["state"] == "ok":
        if _watchdog_recovery_attempts or _watchdog_last_recovery_at is not None:
            log.info("watchdog: healthy cycle observed; resetting recovery backoff")
        _watchdog_recovery_attempts = 0
        _watchdog_last_recovery_at = None
        return
    else:
        log.debug("watchdog: cycle %s", health)
        return

    settings = get_settings()
    now = datetime.now(UTC)
    if _watchdog_last_recovery_at is not None:
        delay_min = _watchdog_recovery_delay_min(
            _watchdog_recovery_attempts,
            settings.watchdog_recovery_base_min,
            settings.watchdog_recovery_max_min,
        )
        next_attempt_at = _watchdog_last_recovery_at + timedelta(minutes=delay_min)
        if now < next_attempt_at:
            remaining_min = max(1, int((next_attempt_at - now).total_seconds() // 60) + 1)
            log.warning(
                "watchdog: recovery backoff active; retry window in ~%d min "
                "(attempt=%d, delay=%d min)",
                remaining_min,
                _watchdog_recovery_attempts,
                delay_min,
            )
            return

    try:
        asyncio.create_task(_guarded_cycle(collect=False))
        _watchdog_recovery_attempts += 1
        _watchdog_last_recovery_at = now
        log.warning(
            "watchdog: scheduled recovery cycle attempt %d",
            _watchdog_recovery_attempts,
        )
    except RuntimeError:  # no running event loop
        log.debug("watchdog: no event loop for catch-up task")


async def _top_groups_tick() -> dict | None:
    settings = get_settings()
    if not settings.telegram_top_groups_enabled:
        return None
    from tgfarm.s1_sources.telegram_top import collect_top_groups

    try:
        return await collect_top_groups()
    except Exception as exc:  # noqa: BLE001 - optional source must not kill the scheduler
        log.info("top groups tick failed: %s", redact_sensitive_text(exc, limit=180))
        return None


async def _dzen_warm_tick() -> dict | None:
    """Hourly headless visit to the Dzen editor.

    Keeps the Yandex cookies fresh — a session that is exercised hourly almost
    never meets the phone-number form — and detects an expired session minutes
    after it happens instead of mid-publish.
    """
    try:
        from tgfarm.dzen_web import DzenWebPublisher

        publisher = DzenWebPublisher()
        if not publisher.profile_ready():
            return None
        state = await publisher.auth_check(timeout_s=30)
        if state.get("authorized") is False:
            log.warning("dzen warm tick: сессия мертва — нужен «Дзен: войти» в панели")
        return state
    except Exception as exc:  # noqa: BLE001 - warming must not kill the scheduler
        log.debug("dzen warm tick failed: %s", redact_sensitive_text(exc, limit=180))
        return None


async def _branding_tick() -> dict | None:
    try:
        from tgfarm.s9_growth.branding import run_branding_tick

        return await run_branding_tick()
    except Exception as exc:  # noqa: BLE001 - optional branding must not kill scheduler
        log.info("branding tick failed: %s", redact_sensitive_text(exc, limit=180))
        return None


async def _platform_auth_tick() -> dict:
    """Periodically verify configured credentials with read-only provider requests."""
    settings = get_settings()
    run_id = f"auth-{uuid.uuid4().hex[:8]}"
    if not settings.online:
        return {"checked": 0, "authorized": 0, "failed": 0, "indeterminate": 0, "skipped": "mode=off"}

    try:
        from tgfarm.platform_auth import check_platform_auth
        from tgfarm.platforms import get_platform_catalog

        catalog = await to_thread(get_platform_catalog)
    except Exception as exc:  # noqa: BLE001 - auth monitoring must not kill the scheduler
        error_type = type(exc).__name__
        log.error("platform auth catalog unavailable (%s)", error_type)
        await to_thread(
            _record,
            run_id,
            "platform_auth",
            "error",
            error=f"platform catalog unavailable ({error_type})",
        )
        return {
            "checked": 0,
            "authorized": 0,
            "failed": 0,
            "indeterminate": 0,
            "error": "platform_catalog_unavailable",
        }

    # These adapters have a read-only auth probe. Dzen has its own browser
    # warm-up, while non-integrated catalog entries are intentionally ignored.
    checkable = {
        "telegram", "vk", "max", "x", "reddit", "bluesky",
        "threads", "linkedin", "mastodon",
    }
    candidates = [
        row
        for row in catalog.get("platforms", [])
        if row.get("supported")
        and row.get("enabled")
        and row.get("configured")
        and row.get("id") in checkable
    ]

    authorized_ids: list[str] = []
    failed_ids: list[str] = []
    indeterminate_ids: list[str] = []
    for item in candidates:
        platform_id = str(item["id"])
        try:
            result = await check_platform_auth(platform_id)
            authorized = result.get("authorized")
            if authorized is True:
                authorized_ids.append(platform_id)
            elif authorized is False:
                failed_ids.append(platform_id)
                log.warning("platform auth check failed for %s", platform_id)
            else:
                indeterminate_ids.append(platform_id)
                log.info("platform auth check was inconclusive for %s", platform_id)
        except Exception as exc:  # noqa: BLE001 - one adapter must not block the others
            indeterminate_ids.append(platform_id)
            log.warning(
                "platform auth check raised for %s (%s)",
                platform_id,
                type(exc).__name__,
            )

    state = "error" if failed_ids else "partial" if indeterminate_ids else "ok"
    report = {
        "checked": len(candidates),
        "authorized": len(authorized_ids),
        "failed": len(failed_ids),
        "indeterminate": len(indeterminate_ids),
        "failed_platforms": failed_ids,
        "indeterminate_platforms": indeterminate_ids,
    }
    await to_thread(
        _record,
        run_id,
        "platform_auth",
        state,
        items_in=len(candidates),
        items_out=len(authorized_ids),
        error=("authorization check failed for: " + ", ".join(failed_ids)) if failed_ids else None,
        meta={
            "checked": len(candidates),
            "failed_platforms": failed_ids,
            "indeterminate_platforms": indeterminate_ids,
        },
    )
    return report


async def _telegraph_metrics_tick() -> dict:
    """Collect page-view snapshots without publishing or modifying articles."""
    settings = get_settings()
    if not settings.online:
        return {"updated": 0, "skipped": 0, "errors": 0, "skipped_reason": "mode=off"}
    if not str(getattr(settings, "telegraph_access_token", "") or "").strip():
        return {"updated": 0, "skipped": 0, "errors": 0, "skipped_reason": "Telegraph token not configured"}

    run_id = f"telegraph-metrics-{uuid.uuid4().hex[:8]}"
    try:
        from tgfarm.s9_growth.telegraph_metrics import refresh_telegraph_metrics

        result = await refresh_telegraph_metrics(limit=50)
        updated = int(result.get("updated", 0))
        skipped = int(result.get("skipped", 0))
        errors = int(result.get("errors", 0))
        await to_thread(
            _record,
            run_id,
            "telegraph_metrics",
            "ok" if errors == 0 else "partial",
            items_in=updated + skipped + errors,
            items_out=updated,
            meta={"updated": updated, "skipped": skipped, "errors": errors},
        )
        return result
    except Exception as exc:  # noqa: BLE001 - analytics must not interrupt publishing
        message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=300)
        log.warning("Telegraph metrics tick failed: %s", message)
        await to_thread(_record, run_id, "telegraph_metrics", "error", error=message)
        return {"updated": 0, "skipped": 0, "errors": 1, "error": message}


#: How often the farm asks Telegram for live post numbers on its own clock.
#: A snapshot is keyed by calendar day, so four reads a day is the most the
#: collector can turn into distinct information.
TELEGRAM_METRICS_INTERVAL_H = 6

#: Machine-readable codes for a telegram metrics tick that never reached the
#: network. They are names, not excuses: each one is a state an operator can fix.
TELEGRAM_METRICS_SKIP_OFF = "mode=off"
TELEGRAM_METRICS_SKIP_NO_SESSION = "no_session"
TELEGRAM_METRICS_SKIP_REASONS = {
    TELEGRAM_METRICS_SKIP_OFF: "ферма в режиме off: планировщик ничего не читает",
    TELEGRAM_METRICS_SKIP_NO_SESSION: (
        "нет авторизованной пользовательской сессии Telegram — выполните "
        "`tgfarm telegram login`"
    ),
}

#: How often the farm re-reads which Telegram chat each persona actually is.
#: `tg_sync.sync_channels` is the only writer of `channels.tg_chat_id`, and that
#: column is the only handle `collect_post_stats` can ask Telegram with, so the
#: two run on one cadence by construction: a chat id older than the read that
#: depends on it starves that read, and the collector would measure nothing while
#: its own job kept firing on time.
CHANNEL_SYNC_INTERVAL_H = TELEGRAM_METRICS_INTERVAL_H

#: Machine-readable codes for a channel sync that never reached the network, in
#: the same three names the collector uses: the gate is the same gate.
CHANNEL_SYNC_SKIP_OFF = TELEGRAM_METRICS_SKIP_OFF
CHANNEL_SYNC_SKIP_NO_SESSION = TELEGRAM_METRICS_SKIP_NO_SESSION
CHANNEL_SYNC_SKIP_REASONS = TELEGRAM_METRICS_SKIP_REASONS


#: Log labels under which a job remembers the skip reasons it has already said.
TELEGRAM_METRICS_SKIP_LABEL = "telegram metrics tick"
CHANNEL_SYNC_SKIP_LABEL = "telegram channel sync tick"

#: Skip codes already announced by this process, per job label. A missing session
#: is a static condition: these ticks run every six hours, so re-warning on every
#: one of them is the same noise repeated slowly. It is said once, then quietly,
#: until the operator logs in or the process restarts. Keyed by job so one job's
#: silence cannot hush another job saying the same code.
_SKIP_ANNOUNCED: dict[str, set[str]] = {}


def _note_skip(label: str, reasons: dict[str, str], code: str, *, announce: bool) -> None:
    """Report a tick that never reached the network: once loudly, then quietly."""
    reason = reasons.get(code, code)
    announced = _SKIP_ANNOUNCED.setdefault(label, set())
    if announce and code not in announced:
        announced.add(code)
        log.warning("%s skipped: %s", label, reason)
    else:
        log.debug("%s skipped: %s", label, reason)


def _note_telegram_metrics_skip(code: str, *, announce: bool) -> None:
    """Report a metrics tick that never reached the network."""
    _note_skip(
        TELEGRAM_METRICS_SKIP_LABEL, TELEGRAM_METRICS_SKIP_REASONS, code, announce=announce
    )


def _note_channel_sync_skip(code: str, *, announce: bool) -> None:
    """Report a channel sync that never reached the network."""
    _note_skip(CHANNEL_SYNC_SKIP_LABEL, CHANNEL_SYNC_SKIP_REASONS, code, announce=announce)


def _reset_telegram_metrics_skip_state() -> None:
    """Test hook: forget which skips this process already announced."""
    _SKIP_ANNOUNCED.pop(TELEGRAM_METRICS_SKIP_LABEL, None)


def _reset_channel_sync_skip_state() -> None:
    """Test hook: forget which channel-sync skips this process already announced."""
    _SKIP_ANNOUNCED.pop(CHANNEL_SYNC_SKIP_LABEL, None)


async def _telegram_metrics_tick() -> dict:
    """Measure Telegram posts on the scheduler's clock instead of a human's.

    Live evidence (2026-11-05): `tg_sync.collect_post_stats` works — `860bbc6`
    stopped it writing a `PostStat.day` column the schema never had — but nothing
    scheduled it, so it ran only when somebody pressed a button. The learning loop
    (S8 formats -> S12 lessons -> S4 planner) is starved by exactly that: a
    read-only query of the live database on that day gave 455 published posts, 22
    `post_stats` rows over 15 distinct posts, and for Telegram 15 published
    against 7 measured — every one of those seven seeded by
    `tools/seed_metrics.py`, never collected.

    The collector needs an authorised *user* session: `fetch_post_stats` opens one
    through `tguser.connect()`, which raises `ProviderUnavailable` when there is
    none. `tguser.is_authorized()` answers the same question from the local session
    file without a network round trip, and the API (`_tguser_ready`), the CLI and
    `s1_sources` already gate on it, so this job reuses that check rather than
    inventing one. Without a session the tick returns a named reason: no stack
    trace, no fabricated zero presented as a measurement, no silent success.

    Nothing here publishes or edits anything: Telethon is wrapped in
    `ReadOnlyClient`, and the only write is our own `post_stats` snapshot.
    """
    settings = get_settings()
    if not settings.online:
        # Off mode is a choice the whole farm obeys, not a fault to complain about.
        _note_telegram_metrics_skip(TELEGRAM_METRICS_SKIP_OFF, announce=False)
        return {"posts": 0, "skipped": TELEGRAM_METRICS_SKIP_OFF}

    from tgfarm import tguser

    if not tguser.is_authorized():
        _note_telegram_metrics_skip(TELEGRAM_METRICS_SKIP_NO_SESSION, announce=True)
        return {
            "posts": 0,
            "skipped": TELEGRAM_METRICS_SKIP_NO_SESSION,
            "reason": TELEGRAM_METRICS_SKIP_REASONS[TELEGRAM_METRICS_SKIP_NO_SESSION],
        }

    run_id = f"tg-metrics-{uuid.uuid4().hex[:8]}"
    try:
        from tgfarm import tg_sync

        result = await tg_sync.collect_post_stats()
        posts = int(result.get("posts", 0) or 0)
        requested = result.get("requested")
        await to_thread(
            _record,
            run_id,
            "telegram_post_metrics",
            "ok" if result.get("ok", True) else "partial",
            items_in=None if requested is None else int(requested),
            items_out=posts,
            meta={
                "posts": posts,
                "coverage": result.get("coverage"),
                "visible": result.get("visible"),
                "requested": requested,
                "missing_count": result.get("missing_count"),
                "without_real_chat_id": result.get("without_real_chat_id"),
                "reason": result.get("reason"),
            },
        )
        return result
    except Exception as exc:  # noqa: BLE001 - analytics must never break the cycle
        message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=300)
        log.warning("telegram metrics tick failed: %s", message)
        await to_thread(_record, run_id, "telegram_post_metrics", "error", error=message)
        return {"posts": 0, "errors": 1, "error": message}


async def _channel_sync_tick() -> dict:
    """Keep `channels.tg_chat_id` true on the scheduler's clock, not by hand.

    `sync_channels` was only ever reachable from the CLI, the desktop menu and
    `/api/telegram/sync` — three human gestures. The collector that consumes what
    it writes already runs on a schedule; a collector that cannot
    resolve a chat id measures nothing, so that schedule was only half a schedule
    until its input got one too.

    The gate is the collector's own: `tguser.list_chats` needs an authorised
    *user* session, and `is_authorized()` answers that from the local session
    file without a network round trip. No session is a state an operator can fix,
    so it is named and returned, not raised and not reported as a measured zero.

    Nothing here publishes or edits anything: `sync_channels` reads Telegram and
    writes only our own `channels` rows.
    """
    settings = get_settings()
    if not settings.online:
        # Off mode is a choice the whole farm obeys, not a fault to complain about.
        _note_channel_sync_skip(CHANNEL_SYNC_SKIP_OFF, announce=False)
        return {"matched": 0, "skipped": CHANNEL_SYNC_SKIP_OFF}

    from tgfarm import tguser

    if not tguser.is_authorized():
        _note_channel_sync_skip(CHANNEL_SYNC_SKIP_NO_SESSION, announce=True)
        return {
            "matched": 0,
            "skipped": CHANNEL_SYNC_SKIP_NO_SESSION,
            "reason": CHANNEL_SYNC_SKIP_REASONS[CHANNEL_SYNC_SKIP_NO_SESSION],
        }

    run_id = f"tg-sync-{uuid.uuid4().hex[:8]}"
    try:
        from tgfarm import tg_sync

        report = await tg_sync.sync_channels()
        matched = int(report.get("matched", 0) or 0)
        configured = report.get("configured")
        # The job's own contract is older than the structured failure list: a
        # consumer reads `errors` as a count and `error` as the first named
        # reason. `sync_channels` now returns failures as data instead of raising,
        # which is what the except branch below used to be the only way to see, so
        # the two shapes are normalised here — the sync keeps owning the detail,
        # the scheduler keeps the shape its journal and its tests already promise.
        failed = list(report.get("failed") or ())
        if failed:
            first = failed[0]
            report = {
                **report,
                "errors": len(failed),
                "error": f"{first.get('reason_code') or 'failed'}: {first.get('detail') or ''}".strip(),
            }
        await to_thread(
            _record,
            run_id,
            "telegram_channel_sync",
            "ok" if report.get("ok", True) else "partial",
            items_in=None if configured is None else int(configured),
            items_out=matched,
            # Counts only: `missing_in_telegram` and `unconfigured_channels` carry
            # titles that came back from Telegram, and a journal is not somewhere
            # for foreign text to be stored as if it were ours.
            meta={
                "matched": matched,
                "configured": configured,
                "telegram_chats": report.get("telegram_chats"),
                "missing_in_telegram": len(report.get("missing_in_telegram") or []),
                "bot_not_admin": len(report.get("bot_not_admin") or []),
            },
        )
        return report
    except Exception as exc:  # noqa: BLE001 - a stale chat id must not stop the farm
        message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=300)
        log.warning("telegram channel sync failed: %s", message)
        await to_thread(_record, run_id, "telegram_channel_sync", "error", error=message)
        return {"matched": 0, "errors": 1, "error": message}


async def _metrics_learning_tick() -> dict:
    """Measure and learn on the scheduler's own clock, not at the tail of a cycle.

    Live evidence (2026-11-04): cycles spent their whole budget generating and
    gating drafts, were cancelled at 2700 s while still in S5, and therefore never
    reached S8 or S12 — metrics were last collected on 29.10 and learning never
    ran at all. Publishing has its own job for the same reason; measurement needs
    one too, since a farm that never measures cannot feed the format and angle
    decisions it is supposed to be learning from.

    Nothing here sends anything anywhere: S8 reads platform statistics and S12
    turns them into lessons.
    """
    from tgfarm import s8_analytics, s12_learning

    settings = get_settings()
    if not settings.online:
        return {"skipped": "mode=off"}

    run_id = f"metrics-{uuid.uuid4().hex[:8]}"
    out: dict[str, object] = {}
    for stage, call in (("s8_analytics", s8_analytics.run), ("s12_learning", s12_learning.run)):
        try:
            value = await call()
            out[stage] = value if isinstance(value, dict) else {"value": value}
            # The tick is the job that actually collects metrics on this farm
            # (measured 2026-11-22: `s8_analytics` rows carry the counters and
            # nothing else). Without this the cycle row is the only one that
            # could explain a starving `post_stats`, and it is the one that runs
            # least often under the cycle timeout.
            tick_meta = _collector_outcome_meta(value) if stage == "s8_analytics" else {}
            await to_thread(
                _record, run_id, stage, "ok", items_out=len(out[stage]), meta=tick_meta
            )
        except Exception as exc:  # noqa: BLE001 - one unread platform must not stop learning
            message = redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=300)
            out[stage] = {"error": message}
            log.warning("%s tick failed: %s", stage, message)
            await to_thread(_record, run_id, stage, "error", error=message)
    return out


async def _startup_backup_check() -> dict | None:
    """Create a verified snapshot on startup when none is fresh or the last attempt failed."""
    settings = get_settings()
    try:
        with session_scope() as session:
            last_successful = session.execute(
                select(PipelineRun.created_at)
                .where(PipelineRun.stage == "backup", PipelineRun.status == "ok")
                .order_by(PipelineRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()
            last_attempt = session.execute(
                select(PipelineRun.status)
                .where(PipelineRun.stage == "backup")
                .order_by(PipelineRun.id.desc())
                .limit(1)
            ).scalar_one_or_none()

        stale = _backup_freshness_alert(
            last_successful,
            datetime.now(UTC),
            getattr(settings, "backup_max_age_hours", 36),
        )
        if stale is None and last_attempt != "error":
            log.info("startup backup check: a recent verified snapshot exists")
            return None

        reason = stale["code"] if stale else "the last backup attempt failed"
        log.warning("startup backup check: creating a snapshot (%s)", reason)
        report = await backup_job()
        if report.get("verified"):
            log.info("startup backup check: verified snapshot created")
        else:
            log.error(
                "startup backup check: snapshot still needs attention (%s)",
                redact_sensitive_text(report.get("reason") or "verification failed", limit=180),
            )
        return report
    except Exception as exc:  # noqa: BLE001 - recovery must not prevent the scheduler from starting
        log.error(
            "startup backup check failed: %s",
            redact_sensitive_text(f"{type(exc).__name__}: {exc}", limit=200),
        )
        return None


# ------------------------------------------------- scheduled collector registry
#: A registered job is not yet a job that can do anything: `_metrics_learning_tick`
#: no-ops unless `settings.online` (pipeline.py:2361 in this file), its Дзен/VK
#: collectors are further gated inside `s8_analytics.run()`
#: (s8_analytics/__init__.py:438 and :453), and the Telegram collector additionally
#: needs an authorised user session (pipeline.py:2242). The specs below carry those
#: gates next to the registration so `s8_analytics.coverage` can tell "scheduled and
#: able to run" from "scheduled but stopped by a named flag" from "never scheduled"
#: without re-copying prose - the hand-copied dicts are exactly what drifted twice.
@dataclass(frozen=True)
class CollectorGate:
    """One configuration fact that can stop an already-registered collector tick.

    `ready` reads process configuration only (the cached `get_settings()`, or the
    existence of the Telegram session file - never its contents), so the coverage
    audit can answer "why did this write nothing?" without opening a credential and
    without any network call. `description` is the operator-facing sentence: it
    names the tunable, because "scheduled but stopped" must say which flag stops it.
    """

    code: str
    flag: str
    description: str
    kind: str  # "mode" | "config" | "credential" | "session"
    ready: Callable[[], bool]


def _telegram_session_present() -> bool:
    """Session-file existence, contents never opened.

    Mirrors the first clause of `tguser.is_authorized()` (tguser/__init__.py:134,
    name from :47) - the tick itself re-checks properly at run time; this variant
    is the one the coverage audit may call without touching a credential.
    """
    from tgfarm import tguser

    return (get_settings().data_root() / "telegram" / tguser.SESSION_NAME).exists()


GATE_MODE_ONLINE = CollectorGate(
    code="mode_off",
    flag="TGFARM_MODE",
    description="ферма в режиме off (`TGFARM_MODE`): тик не выходит в сеть и ничего не читает",
    kind="mode",
    ready=lambda: get_settings().online,
)
GATE_MODE_LIVE = CollectorGate(
    code="mode_not_live",
    flag="TGFARM_MODE=live",
    description="счётчики читаются только в режиме live (`TGFARM_MODE`)",
    kind="mode",
    ready=lambda: get_settings().live,
)
GATE_DZEN_STATS = CollectorGate(
    code="dzen_stats_disabled",
    flag="DZEN_STATS_ENABLED",
    description="сбор Дзена выключен флагом `DZEN_STATS_ENABLED`",
    kind="config",
    ready=lambda: bool(get_settings().dzen_stats_enabled),
)
GATE_VK_TOKEN = CollectorGate(
    code="vk_user_token_missing",
    flag="VK_USER_TOKEN",
    description="нужен VK_USER_TOKEN: wall.getById читается только пользовательским "
    "токеном, групповой отвечает ошибкой 27",
    kind="credential",
    ready=lambda: bool(str(get_settings().vk_user_token or "").strip()),
)
GATE_TELEGRAPH_TOKEN = CollectorGate(
    code="telegraph_token_missing",
    flag="TELEGRAPH_ACCESS_TOKEN",
    description="нужен TELEGRAPH_ACCESS_TOKEN: без него тик отвечает "
    "`Telegraph token not configured` и ничего не пишет",
    kind="credential",
    ready=lambda: bool(str(get_settings().telegraph_access_token or "").strip()),
)
GATE_TELEGRAM_SESSION = CollectorGate(
    code="no_session",
    flag="сессия пользователя Telegram",
    description="нужна авторизованная пользовательская сессия Telegram: без неё "
    "задача честно отвечает `no_session` и ничего не записывает "
    "(выполните `tgfarm telegram login`)",
    kind="session",
    ready=_telegram_session_present,
)


@dataclass(frozen=True)
class CollectorTarget:
    """One platform's reader inside a registered collector job.

    `module` is the farm-owned module whose function reads the platform (the value
    `coverage.COLLECTORS` shows), `entry` the dotted call the schedule actually
    makes - the same text `s8_analytics.freshness` quotes - and `gates` the
    per-platform flags that stop this reader while the job itself still fires.
    """

    platform: str
    module: str
    entry: str
    gates: tuple[CollectorGate, ...] = ()


@dataclass(frozen=True)
class CollectorDestination:
    """A second dated table written by the same tick as a spec's own job.

    `module` is the farm-owned module holding that function and `entry` the dotted
    call, in the same style as ``CollectorTarget.module``/``CollectorTarget.entry``:
    the registry says which call lands rows in which table, so a report can name
    the writer instead of guessing that a table "has no collector". A destination
    here is not a job - it inherits the owning spec's `job_id`, `interval_hours`
    and `run_stages`, because it *is* that job.
    """

    snapshot_table: str
    module: str
    entry: str


@dataclass(frozen=True)
class CollectorJobSpec:
    """One metrics-collector job pair exactly as the scheduler registers it.

    The spec is not a description of a job, it *is* the job: `_build_scheduler`
    adds these through `_register_collector_jobs`, and `s8_analytics.coverage`
    imports `collector_job_specs()` to answer "is this platform scheduled, under
    which job id, gated by what". A collector cannot become "scheduled" in the
    report before it is scheduled in code, because the report has no other way to
    learn about it - that duplication was the drift behind P52.
    """

    job_id: str
    startup_job_id: str
    name: str
    startup_name: str
    interval_hours: int
    tick: Callable[[], Any]
    targets: tuple[CollectorTarget, ...]
    job_gates: tuple[CollectorGate, ...] = ()
    #: False when the tick's snapshots land in a table of their own - telegraph
    #: writes `telegraph_metric_snapshots` (s9_growth/telegraph_metrics.py:235),
    #: never `post_stats`, the only table S8 formats and S12 lessons read. The
    #: flag records which sentence about the platform is true.
    feeds_post_stats: bool = True
    snapshot_table: str = "post_stats"
    #: The `pipeline_runs.stage` values this job's tick appends once it gets far
    #: enough to record an attempt (`_record` inside `_metrics_learning_tick`,
    #: `_telegram_metrics_tick` and `_telegraph_metrics_tick`). A destination table
    #: that has no new row has two entirely different causes - the tick never
    #: reached the recording point (off mode, no session, no token), or it ran and
    #: read nothing - and only the journal can tell them apart. The names live with
    #: the registration for the same reason the job ids do: `s8_analytics.freshness`
    #: must not hand-copy them and drift. An empty tuple means the job keeps no
    #: journal row at all, which the report reads as "unknowable", never as
    #: "zero runs".
    run_stages: tuple[str, ...] = ()
    #: Dated tables this same tick also writes, besides `snapshot_table`. Not a
    #: second job and not a second cadence: `metrics-and-learning` is one hour
    #: interval whose `s8_analytics` stage rebuilds `channel_stats`
    #: (`s8_analytics.write_daily_stats`, called at the top of `s8_analytics.run`,
    #: pipeline.py:2366) and, through its dzen reader, refreshes the subscriber
    #: count there too (`dzen_web.collect_and_record` -> `record_subscribers`,
    #: dzen_web.py:1023). Before this field existed the registry could name only
    #: one destination per spec, so a table with hundreds of live rows was
    #: reported as one "no registered collector fills it" - false, and unfalsifiable
    #: from the registry alone.
    #: A destination belongs here only when an already-registered tick writes it;
    #: a table written on demand from the API (e.g. `reddit_metric_snapshots`)
    #: must NOT be added, or the report would claim a schedule that does not run.
    additional_destinations: tuple[CollectorDestination, ...] = ()
    #: platform -> manual entry point an operator can press instead
    #: (wording only; the schedule text stays derived).
    manual: dict[str, str] = field(default_factory=dict)

    @property
    def platforms(self) -> tuple[str, ...]:
        return tuple(target.platform for target in self.targets)

    @property
    def destination_tables(self) -> tuple[str, ...]:
        """Every dated table this job is responsible for filling, primary first."""
        return (self.snapshot_table, *(item.snapshot_table for item in self.additional_destinations))

    def target(self, platform: str) -> CollectorTarget:
        return next(item for item in self.targets if item.platform == platform)

    def gates_for(self, platform: str) -> tuple[CollectorGate, ...]:
        """Every flag that stands between this job and a written row."""
        return self.job_gates + self.target(platform).gates


def collector_job_specs() -> tuple[CollectorJobSpec, ...]:
    """The metrics collectors living on the scheduler's clock, as registered.

    Traced on 2026-11-05 from `0e70eff`, and pinned by `tests/test_collector_registry.py`:

    * `metrics-and-learning` (hourly) runs `s8_analytics.run()`,
      which calls `dzen_web.collect_and_record` when `settings.live` and
      `settings.dzen_stats_enabled` (s8_analytics/__init__.py:438) and
      `vk_stats.collect_and_record` when `settings.live` (:453); the tick itself
      no-ops unless `settings.online` (pipeline.py:2361).
    * `telegram-post-metrics` (every `TELEGRAM_METRICS_INTERVAL_H` hours)
      runs `tg_sync.collect_post_stats` when `settings.online`
      (:2235) and an authorised Telegram user session exists (:2242).
    * `telegraph-metrics` (every 6 hours) runs
      `refresh_telegraph_metrics` when `settings.online` (:2104) and
      `telegraph_access_token` is set (:2106) - into its own table, not
      `post_stats`.


    Every job also gets a one-shot `startup-*` twin so a fresh boot does not wait
    out the interval - both twins are registered from the same spec.

    The specs whose ticks fill more than one dated table carry the rest in
    `additional_destinations`, which `s8_analytics.freshness` reports under the
    owning job's own cadence and journal stage. `channel_stats` is one of them;
    `reddit_metric_snapshots` is deliberately not, because nothing on this
    schedule writes it.
    """
    return (
        CollectorJobSpec(
            job_id="metrics-and-learning",
            startup_job_id="startup-metrics-and-learning",
            name="metrics collection and learning",
            startup_name="initial metrics collection and learning",
            interval_hours=1,
            tick=_metrics_learning_tick,
            job_gates=(GATE_MODE_ONLINE,),
            targets=(
                CollectorTarget(
                    "dzen",
                    "tgfarm.s8_analytics.dzen_web",
                    "dzen_web.collect_and_record",
                    (GATE_MODE_LIVE, GATE_DZEN_STATS),
                ),
                CollectorTarget(
                    "vk",
                    "tgfarm.s8_analytics.vk_stats",
                    "vk_stats.collect_and_record",
                    (GATE_MODE_LIVE, GATE_VK_TOKEN),
                ),
            ),
            # s8_analytics/__init__.py:436 - the CLI can force a Dzen read in any mode.
            manual={"dzen": "`tgfarm dzen-stats`"},
            run_stages=("s8_analytics",),
            # The same hourly `s8_analytics` stage rebuilds the per-channel-per-day
            # aggregate, so `channel_stats` is a collector destination of this job
            # and not an orphan table: its newest row is this tick's newest number.
            additional_destinations=(
                CollectorDestination(
                    "channel_stats", "tgfarm.s8_analytics", "s8_analytics.write_daily_stats"
                ),
            ),
        ),
        CollectorJobSpec(
            job_id="telegram-post-metrics",
            startup_job_id="startup-telegram-post-metrics",
            name="telegram post statistics",
            startup_name="initial telegram post statistics",
            interval_hours=TELEGRAM_METRICS_INTERVAL_H,
            tick=_telegram_metrics_tick,
            job_gates=(GATE_MODE_ONLINE, GATE_TELEGRAM_SESSION),
            targets=(
                CollectorTarget(
                    "telegram", "tgfarm.tg_sync", "tg_sync.collect_post_stats"
                ),
            ),
            manual={"telegram": "`tgfarm telegram stats` и POST /api/telegram/stats"},
            run_stages=("telegram_post_metrics",),
        ),
        CollectorJobSpec(
            job_id="telegraph-metrics",
            startup_job_id="startup-telegraph-metrics",
            name="Telegraph page-view analytics",
            startup_name="initial Telegraph page-view analytics",
            interval_hours=6,
            tick=_telegraph_metrics_tick,
            job_gates=(GATE_MODE_ONLINE, GATE_TELEGRAPH_TOKEN),
            targets=(
                CollectorTarget(
                    "telegraph",
                    "tgfarm.s9_growth.telegraph_metrics",
                    "telegraph_metrics.refresh_telegraph_metrics",
                ),
            ),
            feeds_post_stats=False,
            snapshot_table="telegraph_metric_snapshots",
            run_stages=("telegraph_metrics",),
        ),
    )


def metrics_collector_jobs() -> dict[str, tuple[CollectorJobSpec, ...]]:
    """platform -> the collector specs whose ticks measure it.

    A grouping of `collector_job_specs()`, not a second list to maintain - this is
    the function `s8_analytics.coverage` calls.
    """
    grouped: dict[str, list[CollectorJobSpec]] = {}
    for spec in collector_job_specs():
        for platform in spec.platforms:
            grouped.setdefault(platform, []).append(spec)
    return {platform: tuple(specs) for platform, specs in grouped.items()}


def _register_collector_jobs(scheduler) -> None:
    """Add each spec's recurring tick and its startup twin, nothing else.

    Registration reads the same list the coverage audit reads: a job that is in
    the registry is on the scheduler, and a job on the scheduler is in the
    report. Trigger ids, names and intervals are exactly the ones the
    hand-written `_build_scheduler` used before P52.
    """
    from apscheduler.triggers.interval import IntervalTrigger

    for spec in collector_job_specs():
        scheduler.add_job(
            spec.tick,
            IntervalTrigger(hours=spec.interval_hours),
            id=spec.job_id,
            name=spec.name,
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        scheduler.add_job(
            spec.tick,
            "date",
            run_date=datetime.now(UTC),
            id=spec.startup_job_id,
            name=spec.startup_name,
            max_instances=1,
            misfire_grace_time=3600,
        )


# ------------------------------------------------------------------- scheduler

def _build_scheduler():
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from apscheduler.triggers.interval import IntervalTrigger

    settings = get_settings()
    scheduler = AsyncIOScheduler(timezone=settings.tz)

    scheduler.add_job(
        _guarded_cycle,
        IntervalTrigger(minutes=settings.collect_interval_min),
        id="cycle",
        name="farm cycle",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
        kwargs={"collect": True},
    )

    scheduler.add_job(
        _guarded_publish_tick,
        IntervalTrigger(minutes=5),
        id="publish-tick",
        name="publish tick",
        max_instances=1,
        coalesce=True,
    )

    scheduler.add_job(
        _guarded_crosspost_tick,
        IntervalTrigger(minutes=10),
        id="crosspost-tick",
        name="crosspost retry and delivery",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )

    scheduler.add_job(
        _watchdog,
        IntervalTrigger(minutes=max(1, settings.watchdog_interval_min)),
        id="watchdog",
        name="cycle watchdog",
        max_instances=1,
        coalesce=True,
    )

    if settings.telegram_top_groups_enabled:
        scheduler.add_job(
            _top_groups_tick,
            IntervalTrigger(minutes=max(30, settings.telegram_top_groups_interval_min)),
            id="telegram-top-groups",
            name="top public groups",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )

    if settings.plan_execution_enabled:
        # The editorial plan had a builder and three HTTP readers but no
        # consumer, so on a live database it held zero rows and no planned slot
        # ever reached a post. Three jobs, registered only behind the flag: the
        # refresh, the hand-off of a qualifying `schedule` entry to the
        # existing scheduling path, and the pass that writes the planned minute
        # itself on the draft. Nothing here publishes — a hand-off queues, a
        # booking writes one column.
        scheduler.add_job(
            plan_execution.build_plan_tick,
            IntervalTrigger(hours=plan_execution.BUILD_INTERVAL_HOURS),
            id=plan_execution.PLAN_BUILD_JOB_ID,
            name="editorial plan refresh",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=3600,
        )
        scheduler.add_job(
            plan_execution.apply_plan_tick,
            IntervalTrigger(minutes=plan_execution.APPLY_INTERVAL_MINUTES),
            id=plan_execution.PLAN_APPLY_JOB_ID,
            name="editorial plan execution",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )
        # The third pass, and the reason the two above were not enough on their
        # own: `apply_plan` hands a *due* entry to `unpublish`, which stamps
        # `scheduled_at = now`, and holds a future one — so neither path ever put
        # the plan's own minute on the row. `s4_generation.book_plan_slots` did
        # that work since `15afbe1`, but its only caller was the offline chain's
        # stage, so a live farm left `posts.plan_slot_at` NULL and let
        # `schedule_ready_posts` re-derive a slot the plan had already decided.
        # This registration is what makes that pass run on the clock. It writes
        # one column and publishes nothing.
        scheduler.add_job(
            s4_generation.book_plan_tick,
            IntervalTrigger(minutes=s4_generation.BOOKING_INTERVAL_MINUTES),
            id=s4_generation.PLAN_BOOKING_JOB_ID,
            name="editorial plan slot booking",
            max_instances=1,
            coalesce=True,
            misfire_grace_time=600,
        )

    from apscheduler.triggers.cron import CronTrigger

    scheduler.add_job(
        backup_job,
        CronTrigger(hour=4, minute=0, timezone=settings.tz),
        id="daily-backup",
        name="daily verified sqlite backup",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        weekly_report,
        CronTrigger(day_of_week="sun", hour=20, minute=30, timezone=settings.tz),
        id="weekly-report",
        name="weekly digest",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _dzen_warm_tick,
        IntervalTrigger(hours=1),
        id="dzen-warm",
        name="dzen session warm-up",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=600,
    )

    scheduler.add_job(
        _branding_tick,
        IntervalTrigger(hours=24),
        id="branding-rotation",
        name="brand cover rotation",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )

    # The weekly/daily cron is not enough for a new install or a machine that
    # was powered off during the scheduled time. Check freshness once at boot.
    scheduler.add_job(
        _startup_backup_check,
        "date",
        run_date=datetime.now(UTC),
        id="startup-backup-check",
        name="ensure a recent backup on startup",
        max_instances=1,
        misfire_grace_time=3600,
    )

    scheduler.add_job(
        _platform_auth_tick,
        IntervalTrigger(hours=6),
        id="platform-auth-health",
        name="read-only platform auth health",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _platform_auth_tick,
        "date",
        run_date=datetime.now(UTC),
        id="startup-platform-auth-check",
        name="initial read-only platform auth check",
        max_instances=1,
        misfire_grace_time=3600,
    )
    # Telegraph, Telegram and the Dzen/VK learning pair are registered from one
    # list - `collector_job_specs` - so the coverage audit reads the same facts
    # the scheduler does; a collector job added anywhere else is the drift the
    # registry guard test fails on.
    _register_collector_jobs(scheduler)
    scheduler.add_job(
        _channel_sync_tick,
        IntervalTrigger(hours=CHANNEL_SYNC_INTERVAL_H),
        id="telegram-channel-sync",
        name="telegram channel chat ids",
        max_instances=1,
        coalesce=True,
        misfire_grace_time=3600,
    )
    scheduler.add_job(
        _channel_sync_tick,
        "date",
        run_date=datetime.now(UTC),
        id="startup-telegram-channel-sync",
        name="initial telegram channel chat ids",
        max_instances=1,
        misfire_grace_time=3600,
    )
    return scheduler



_scheduler = None


@asynccontextmanager
async def running():
    """Async context manager for `tgfarm serve` — owns the scheduler lifecycle."""
    global _scheduler
    await to_thread(_ensure_bootstrapped)
    _scheduler = _build_scheduler()
    _scheduler.start()
    log.info(
        "scheduler started: cycle every %d min, publish tick every 5 min",
        get_settings().collect_interval_min,
    )
    try:
        yield _scheduler
    finally:
        _scheduler.shutdown(wait=False)
        _scheduler = None
        log.info("scheduler stopped")


def _ensure_bootstrapped() -> None:
    from tgfarm.db.bootstrap import ensure_bootstrapped

    ensure_bootstrapped()


async def bootstrap() -> None:
    await to_thread(_ensure_bootstrapped)


def status() -> dict:
    settings = get_settings()
    config = get_config()
    with session_scope() as session:
        counts = {
            "raw_items": session.execute(select(func.count()).select_from(RawItem)).scalar_one(),
            "clusters": session.execute(select(func.count()).select_from(Cluster)).scalar_one(),
            "posts": session.execute(select(func.count()).select_from(Post)).scalar_one(),
            "published": session.execute(
                select(func.count()).select_from(Post).where(Post.status == "published")
            ).scalar_one(),
        }

    return {
        "mode": settings.mode,
        "tz": settings.tz,
        "channels": len(config.enabled_personas),
        "configured_channels": len(config.personas),
        "sources": len([s for s in config.sources if s.enabled]),
        "llm_providers": settings.provider_chain,
        "embedder": settings.embedding_provider,
        "can_publish": settings.can_publish(),
        "scheduler_running": _scheduler is not None and _scheduler.running,
        "cycle_health": cycle_health(),
        "publication": last_publish_decision(),
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        **{k: int(v) for k, v in counts.items()},
    }
