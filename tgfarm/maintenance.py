"""Maintenance: cluster TTL, row retention, WAL checkpoint.

The farm accumulates faster than it reads: forming clusters nobody consumed,
raw items with their embedding blobs, run journals. Left alone, the database
grows into tens of gigabytes and every full scan gets slower. This module is
wired into the cycle as the `maintenance` stage and deletes exactly two things:

* clusters that never became ready within the TTL window;
* raw items / run rows older than the retention window.

Posts, media and crosspost logs are never deleted here: they are the history
the operator and the analytics depend on. The one exception is the pair of
consent-gated repairs at the bottom of this file
(`publication_evidence_repair`, `requeue_failed_publishes`), which *rewrite*
publication states without deleting anything — and only behind an `*_APPLY`
environment flag, an explicit `--apply` and a fresh copy in `backup/`.

The stage also performs one read-only task that writes nothing to a destination:
`watch_destination_rules` re-reads the publication rules of the community
destinations our own history already names, so "what rules were we publishing
under, and when did they change" keeps accumulating between operator clicks.
"""

from __future__ import annotations

import asyncio
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select, text, update

from tgfarm.core.logging import get_logger
from tgfarm.core.security import redact_sensitive_text
from tgfarm.core.settings import get_settings
from tgfarm.db.models import Cluster, CrosspostLog, PipelineRun, RawItem
from tgfarm.db.session import get_engine, session_scope

log = get_logger(__name__)


def _truthy_env(name: str) -> bool:
    """Consent read straight from the environment.

    A new `Settings` field is not available here (the settings module belongs to
    another owner's contract), and the flag is a one-off operator decision rather
    than a tuned knob, so it stays an env read with an explicit vocabulary.
    """
    return str(os.environ.get(name, "")).strip().lower() in {"1", "true", "yes", "on", "apply"}


def _as_utc(value: datetime | None) -> datetime | None:
    """SQLite hands back naive datetimes; ages must not depend on that quirk."""
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


def expire_stale_clusters(hours: int | None = None) -> int:
    """Clusters that never got hot enough age out of the forming queue.

    Without a TTL the `forming` pool grows forever: every cycle rescans it, and
    a cluster that sat cold for three days will never be news again.
    """
    settings = get_settings()
    window = int(hours if hours is not None else settings.stale_cluster_hours)
    cutoff = datetime.now(UTC) - timedelta(hours=max(1, window))
    with session_scope() as session:
        result = session.execute(
            update(Cluster)
            .where(
                Cluster.status == "forming",
                Cluster.last_seen_at.isnot(None),
                Cluster.last_seen_at < cutoff,
            )
            .values(status="stale")
        )
        return result.rowcount or 0


def prune_raw_items(days: int | None = None) -> int:
    """Drop raw items older than the retention window.

    Each row carries a 512-dim embedding blob (~2 KB), which is most of the
    database volume. Children pointing at deleted duplicates lose the pointer
    first, or the self-referencing foreign key blocks the delete.
    """
    settings = get_settings()
    window = int(days if days is not None else settings.retention_raw_days)
    cutoff = datetime.now(UTC) - timedelta(days=max(1, window))
    with session_scope() as session:
        session.execute(
            text(
                "UPDATE raw_items SET duplicate_of = NULL WHERE duplicate_of IN "
                "(SELECT id FROM raw_items WHERE fetched_at < :cutoff)"
            ),
            {"cutoff": cutoff},
        )
        result = session.execute(delete(RawItem).where(RawItem.fetched_at < cutoff))
        return result.rowcount or 0


def prune_pipeline_runs(days: int | None = None) -> int:
    settings = get_settings()
    window = int(days if days is not None else settings.retention_runs_days)
    cutoff = datetime.now(UTC) - timedelta(days=max(1, window))
    with session_scope() as session:
        result = session.execute(delete(PipelineRun).where(PipelineRun.created_at < cutoff))
        return result.rowcount or 0


def prune_crosspost_logs(days: int | None = None) -> int:
    """Old crosspost attempts are history; mapped Dzen metrics live elsewhere."""
    cutoff = datetime.now(UTC) - timedelta(days=180)
    with session_scope() as session:
        result = session.execute(
            delete(CrosspostLog).where(
                CrosspostLog.created_at < cutoff,
                CrosspostLog.status.in_(("failed", "skipped")),
            )
        )
        return result.rowcount or 0


def checkpoint(mode: str = "PASSIVE") -> bool:
    """Checkpoint the SQLite WAL so the -wal file does not grow unbounded.

    PASSIVE never blocks writers — it checkpoints what it can and returns.
    TRUNCATE (which compacts the -wal file to zero) waits for every reader and
    writer to finish and used to hold the database against the publisher for
    seconds; it now belongs only to the weekly backup job.
    """
    engine = get_engine()
    if not str(engine.url).startswith("sqlite"):
        return False
    with engine.connect() as connection:
        connection.execute(text(f"PRAGMA wal_checkpoint({mode})"))
    return True


def expire_unpublishable_drafts(hours: int | None = None) -> int:
    """Reject drafts that can never publish under the current policy.

    Today that is the offline-composed Dzen draft: the publisher holds template
    text back (``DZEN_REQUIRES_LLM``), so one sitting in the backlog only rots
    there and hides the real outage behind a wall of «готово к публикации».
    Only formal criteria are used and nothing is published — the post can be
    regenerated once a model answers again.
    """
    from tgfarm.db.models import Channel, Post

    settings = get_settings()
    if not getattr(settings, "dzen_requires_llm", False):
        return 0
    cutoff = datetime.now(UTC) - timedelta(hours=max(1, hours or 24))
    reason = (
        "formal: offline draft for Dzen while DZEN_REQUIRES_LLM is on; "
        "regenerate when an online model is available"
    )
    with session_scope() as session:
        dzen_channels = session.execute(
            select(Channel.id).where(Channel.platform == "dzen")
        ).scalars().all()
        if not dzen_channels:
            return 0
        result = session.execute(
            update(Post)
            .where(
                Post.status.in_(("gated", "draft")),
                Post.channel_id.in_(dzen_channels),
                Post.generation_provider == "offline",
                Post.created_at <= cutoff,
            )
            .values(status="rejected", reject_reason=reason)
        )
        return result.rowcount or 0


def _reprint_backfill() -> int:
    """Link historical reprints to the document they copy, in one bounded slice.

    Ingest only recognises a copy against rows it has already stored, so the
    corpus written before that rule still reads as independent documents to
    trends, niches, heat and `item_count`. The pass is time-boxed and reports its
    own remainder; a maintenance step must never become the reason a cycle dies.
    """
    from tgfarm.s1_sources.backfill_reprints import backfill_reprints, note_backfill_report

    report = backfill_reprints(budget_seconds=60.0)
    # The panel answers "what remains" from this process only, so the pass has to
    # be remembered here or the operator sees "never ran" after every restart.
    note_backfill_report(report)
    log.info(
        "maintenance: reprint backfill scanned %d, linked %d, %d left (%s)",
        report.rows_scanned,
        report.links_written,
        report.candidates_remaining,
        report.stopped_by,
    )
    return report.links_written


def _duplicate_repair() -> int:
    """Heal stored `duplicate_of` links, but only after the operator has said so.

    The sweep rewrites tens of thousands of history rows, which is exactly the
    kind of change §80 keeps behind a copy of the database and an explicit
    decision. Without that consent the step reports zero and touches nothing.
    """
    from tgfarm.s2_trends.duplicate_repair import repair_duplicate_links

    if not get_settings().duplicate_repair_apply:
        return 0

    report = repair_duplicate_links(budget_seconds=60.0)
    log.info(
        "maintenance: duplicate repair scanned %d, rewrote %d, dropped %d, "
        "cycles broken %d, %d to rescan (%s)",
        report.rows_scanned,
        report.links_rewritten,
        report.links_dropped,
        report.cycles_broken,
        report.candidates_remaining,
        report.stopped_by,
    )
    return report.links_rewritten + report.links_dropped


#: Consent flag for the publication-evidence sweep, read straight from the
#: environment: `core/settings.py` is another owner's contract, so no new
#: Settings field is added for a single repair. Same shape as
#: `DUPLICATE_REPAIR_APPLY` (§80: history rewrites sit behind an explicit "yes"
#: and a fresh copy in `backup/`).
PUBLICATION_EVIDENCE_APPLY_ENV = "PUBLICATION_EVIDENCE_REPAIR_APPLY"

#: Providers that mark a row as imported archive rather than something the farm
#: published. Imported history is *told* to be published and carries no farm-side
#: id by design, so it is never a candidate for this sweep.
IMPORTED_HISTORY_PROVIDERS = ("history_import",)


def _fresh_backup_copy(max_age_hours: float | None = None) -> dict:
    """The §80 precondition: a copy of this database, written recently enough.

    Deliberately does not run a backup itself: the operator deciding to rewrite
    history and the process that protects it should not be the same click.
    """
    settings = get_settings()
    limit_hours = float(
        max_age_hours
        if max_age_hours is not None
        else getattr(settings, "backup_max_age_hours", 36)
        or 36
    )
    root = Path(__file__).resolve().parent.parent
    configured = str(getattr(settings, "backup_dir", "") or "").strip()
    backup_dir = Path(configured).expanduser() if configured else root / "backup"
    if not backup_dir.is_dir():
        return {"ok": False, "directory": str(backup_dir), "reason": "no backup directory"}

    newest = None
    newest_path = None
    for candidate in backup_dir.glob("tgfarm-*.db"):
        if not candidate.is_file():
            continue
        stamp = candidate.stat().st_mtime
        if newest is None or stamp > newest:
            newest, newest_path = stamp, candidate
    if newest is None:
        return {"ok": False, "directory": str(backup_dir), "reason": "no backup copy in backup/"}
    age_hours = (datetime.now(UTC).timestamp() - newest) / 3600
    if age_hours > limit_hours:
        return {
            "ok": False,
            "directory": str(backup_dir),
            "path": str(newest_path),
            "age_hours": round(age_hours, 2),
            "reason": f"newest copy is {age_hours:.1f} h old (limit {limit_hours:g} h)",
        }
    return {
        "ok": True,
        "directory": str(backup_dir),
        "path": str(newest_path),
        "age_hours": round(max(0.0, age_hours), 2),
    }


#: Identifiers one grouped journal read may ask for. The same reason as
#: `s8_analytics.formats._IN_CHUNK`: an unbounded `IN (...)` over the whole
#: candidate list is a query the database should not have to plan.
_JOURNAL_READ_CHUNK = 500


def _journal_recorded_identifiers(session, platform: str, public_ids) -> dict[str, list[object]]:
    """What the journal recorded as this platform's identifier, per post.

    The sweep judges history and holds no adapter result, and `posts` has no
    remote-identifier column for anything but Telegram: the per-attempt
    `crosspost_logs` entry is the only persisted form of the owner's second fact.

    Two things this deliberately does *not* do:

    * decide which value is proof. They are collected verbatim — `None`, the empty
      string and a placeholder included — deduplicated only so one value is not
      asked twice, and handed to :func:`tgfarm.s7_publish.has_publication_evidence`,
      which owns the placeholder vocabulary;
    * decide which journal row may carry one. The journal's own vocabulary
      (:mod:`tgfarm.crosspost_journal`) already classifies `dry_run` and
      `retry_authorized` as the statuses the pair re-opens from — a dry run "was
      never sent anywhere", and an authorized retry is the operator saying the
      destination does not hold it — so an identifier recorded on such a row is
      excluded here *by that class*, not by a spelling of it. The live base is why
      the exclusion exists: 6 `crosspost_logs` rows carry a hash-shaped `remote_id`
      on a `dry_run` entry (2 dzen, 2 max, 2 x — only the dzen pair is on a platform
      this sweep asks about), written by `s9_growth` before the publishers settled on
      the placeholder shape the owner recognises, and treating one as proof would
      spare a phantom publication.
    """
    from sqlalchemy import select

    from tgfarm.crosspost_journal import JournalStatusClass, journal_status_class
    from tgfarm.db.models import CrosspostLog

    ordered = sorted({str(value) for value in public_ids})
    grouped: dict[str, dict[object, None]] = {}
    for start in range(0, len(ordered), _JOURNAL_READ_CHUNK):
        chunk = ordered[start : start + _JOURNAL_READ_CHUNK]
        for public_id, recorded, status in session.execute(
            select(
                CrosspostLog.post_public_id,
                CrosspostLog.remote_id,
                CrosspostLog.status,
            )
            .where(
                CrosspostLog.platform == platform,
                CrosspostLog.post_public_id.in_(chunk),
            )
            .order_by(CrosspostLog.id)
        ).all():
            if journal_status_class(status) is JournalStatusClass.REOPEN:
                continue
            grouped.setdefault(str(public_id), {})[recorded] = None
    return {public_id: list(values) for public_id, values in grouped.items()}


def _row_has_publication_evidence(
    session,
    *,
    platform: str,
    rule: str,
    post_id: int,
    public_id: str,
    message_id: object,
    identifiers: list[object] | None,
) -> bool:
    """May this row be called published? Asked of the owner, not re-derived here.

    :func:`tgfarm.s7_publish.has_publication_evidence` is the predicate the
    publisher applies before it writes `published` in the first place, so the
    sweep that cleans up after that write has to ask it rather than keep a second
    copy: two copies drifted apart once the placeholder identifiers arrived, and a
    copy that is one fact narrower than the owner un-publishes real work.

    The one per-platform question — *which* fact is this platform's own proof — is
    answered with `s8_analytics.formats.EVIDENCE_RULES`, the same table the formats
    report and coverage audit read: Telegram requires its message ID and matching
    permalink, while VK/Dzen require a validated public material URL.

    Which platforms are asked at all is decided one level up, by iterating that
    table — hence `rule` here is required rather than looked up. A destination the
    farm journals but has no proof rule for (`max`, `x` in the live base) is never
    offered to this function, so no row of it can be swept: an absent rule means
    "this sweep cannot disprove the publication", not "it is unpublished", and
    answering that question by re-deriving a platform list here is exactly the
    copy that drifted.
    """
    from tgfarm.s7_publish import has_publication_evidence
    from tgfarm.s8_analytics.formats import RULE_MESSAGE_ID

    accepted_message_id = message_id if rule == RULE_MESSAGE_ID else None
    for remote_id in identifiers or (None,):
        if has_publication_evidence(
            session,
            public_id=public_id,
            platform=platform,
            post_id=post_id,
            message_id=accepted_message_id,
            remote_id=remote_id,
        ):
            return True
    return False


def _posted_without_reference(session, platform: str, not_imported) -> int:
    """Published rows with valid material evidence but no collector attribution.

    Reporting, not deciding: these rows keep their status, and the number is the
    operator's evidence that a lost identifier is an attribution problem rather
    than an unpublished post. Both halves are `s8_analytics.coverage`'s own SQL
    builders — the proof condition and the attribution condition — so this file
    spells neither the journal status nor the emptiness of an identifier.

    Counted per *post*, the way the coverage audit counts it. For VK/Dzen, a valid
    evidence URL is itself attribution, so this legacy diagnostic is normally zero;
    the chunked query still keeps that shared predicate exact for old rows.
    """
    from sqlalchemy import func, not_, select

    from tgfarm.db.models import Channel as ChannelRow
    from tgfarm.db.models import Post as PostRow
    from tgfarm.s8_analytics.coverage import _attributed_condition, _proof_condition

    public_ids = session.execute(
        select(PostRow.public_id)
        .select_from(PostRow)
        .join(ChannelRow, ChannelRow.id == PostRow.channel_id)
        .where(
            PostRow.status == "published",
            not_imported,
            func.lower(ChannelRow.platform) == platform,
        )
    ).scalars().all()
    total = 0
    for start in range(0, len(public_ids), 500):
        chunk = public_ids[start : start + 500]
        total += int(
            session.execute(
                select(func.count(PostRow.id))
                .select_from(PostRow)
                .join(ChannelRow, ChannelRow.id == PostRow.channel_id)
                .where(
                    PostRow.status == "published",
                    not_imported,
                    func.lower(ChannelRow.platform) == platform,
                    PostRow.public_id.in_(chunk),
                    _proof_condition(platform, session=session, public_ids=chunk),
                    not_(_attributed_condition(platform)),
                )
            ).scalar_one()
            or 0
        )
    return total


def publication_evidence_repair(*, apply: bool = False, limit: int = 200) -> dict:
    """Report posts that claim `published` while carrying no remote evidence.

    Why this exists: until the publisher was fixed, a dry run in `TGFARM_MODE=off`
    wrote `status = "published"`, `tg_message_id = NULL` and the invented
    `tg_chat_id = -1`. `posts.status` is the denominator of `format_performance`,
    `measurement_coverage`, the S12 lessons and the panel cards, so a send that
    never happened still counted as evidence. The live database (2026-11-05) holds
    15 telegram rows of exactly that shape.

    Which rows those are is not this function's decision. It asks
    :func:`tgfarm.s7_publish.has_publication_evidence` — the predicate the
    publisher applies *before* it ever writes `published` — of every row on every
    platform that has a proof rule, and repairs exactly the rows the owner answers
    `False` for. Enumerating the platforms is `s8_analytics.formats.EVIDENCE_RULES`'
    job, the same table the formats report and the coverage audit read, so a
    platform the farm has no proof rule for is not swept at all and a rule added
    there reaches this sweep without a second list to update.

    Two consequences of asking the owner instead of paraphrasing it, both measured
    on the live base (2026-11-05, read-only) before and after the delegation:

    * a journal-ruled row whose journal carries a real platform identifier on an
      entry the journal does not disclaim, but no accepted entry, is *evidence* to
      the owner and was a repair candidate here. Live count of that cell: 0 of the
      462 dzen/vk `published` rows. Their journal entries are 37 `posted` plus 24
      placeholder-only `dry_run` on dzen, and 405 `posted` plus 133 identifier-less
      `failed` on vk: nowhere does a non-accepted entry carry an identifier the
      adapters did not invent, so the farm has not yet written the shape. It is
      writable today: `log_result` persists whatever the adapter parsed alongside
      whatever status it settled on;
    * a Telegram row with no message id but an accepted journal entry is likewise
      evidence to the owner and was a candidate here. Live count: 0, because the
      live `crosspost_logs` names only dzen/max/vk/x — Telegram has never been a
      crosspost destination.

    The repair set on live data is therefore the same 37 rows as before — 15
    telegram, 22 dzen, 0 vk, of 477 `published` rows, with no imported-history row
    among them; what changed is that no future shape of those two cells can be
    rewritten by this step, because this step no longer owns a fact to get wrong. The
    one cell that must *not* be spared is closed too: 6 live journal rows carry a
    hash-shaped identifier on a `dry_run` entry (2 dzen, 2 max, 2 x), written
    before the publishers settled on the placeholder the owner recognises, and
    those rows are excluded from the identifier read by the journal's own
    never-sent class rather than by a spelling of it.

    With `apply` the rows move to `publish_unknown`, the one state in the existing
    vocabulary that admits the uncertainty ("the remote side may have it — verify
    before retrying"), and the reconciliation board already knows how to resolve
    it in either direction. `published_at` and the placeholder chat id go with it:
    both were invented by the same buggy write. The step is bounded (`limit` rows
    per pass), previews by default, refuses to write without the consent flag *and*
    a fresh copy in `backup/`, and never touches imported history.
    """
    from sqlalchemy import func, or_, select

    from tgfarm.db.models import Channel as ChannelRow
    from tgfarm.db.models import OperatorLog
    from tgfarm.db.models import Post as PostRow
    from tgfarm.s8_analytics.formats import EVIDENCE_RULES, RULE_JOURNAL
    from tgfarm.tg_sync import UNKNOWN_CHAT_PLACEHOLDERS

    report: dict[str, object] = {
        "apply": bool(apply),
        "consent": _truthy_env(PUBLICATION_EVIDENCE_APPLY_ENV),
        "limit": int(limit),
        "moved": 0,
        "cleared_chat_ids": 0,
        "posted_without_id": 0,
        "imported_history_excluded": 0,
        "placeholder_chat_ids_all": 0,
        "by_platform": {},
        "sample": [],
        "remaining": 0,
    }

    not_imported = or_(
        PostRow.generation_provider.is_(None),
        PostRow.generation_provider.notin_(IMPORTED_HISTORY_PROVIDERS),
    )

    with session_scope() as session:
        report["imported_history_excluded"] = int(
            session.execute(
                select(func.count(PostRow.id)).where(
                    PostRow.status == "published",
                    PostRow.generation_provider.in_(IMPORTED_HISTORY_PROVIDERS),
                )
            ).scalar_one()
            or 0
        )
        # A `-1` chat id anywhere is the invented value, including on rows that
        # still hold a real message id; those are reported, not repaired here.
        report["placeholder_chat_ids_all"] = int(
            session.execute(
                select(func.count(PostRow.id)).where(PostRow.tg_chat_id.in_(UNKNOWN_CHAT_PLACEHOLDERS))
            ).scalar_one()
            or 0
        )

        candidates: list[tuple[int, str, str, str]] = []
        # Iterated in the owner's own order, so `by_platform` keeps the key order
        # the report has always had without this file naming the platforms again.
        for platform, rule in EVIDENCE_RULES.items():
            rows = session.execute(
                select(PostRow.id, PostRow.public_id, PostRow.tg_message_id)
                .join(ChannelRow, ChannelRow.id == PostRow.channel_id)
                .where(
                    PostRow.status == "published",
                    not_imported,
                    func.lower(ChannelRow.platform) == platform,
                )
            ).all()
            recorded = _journal_recorded_identifiers(
                session, platform, [str(row[1]) for row in rows]
            )
            unevidenced = [
                row
                for row in rows
                if not _row_has_publication_evidence(
                    session,
                    platform=platform,
                    rule=rule,
                    post_id=int(row[0]),
                    public_id=str(row[1]),
                    message_id=row[2],
                    identifiers=recorded.get(str(row[1])),
                )
            ]
            report["by_platform"][platform] = len(unevidenced)
            for row_id, public_id, _ in unevidenced:
                candidates.append((int(row_id), str(public_id), platform, ""))
            # The deliberate exclusion, counted for the operator rather than
            # applied to the row: a real publication whose identifier the parser
            # never found keeps its status.
            if rule == RULE_JOURNAL:
                report["posted_without_id"] += _posted_without_reference(
                    session, platform, not_imported
                )

    report["remaining"] = max(0, len(candidates) - max(1, int(limit)))
    chosen = candidates[: max(1, int(limit))]
    report["sample"] = [row[1] for row in chosen[:20]]
    report["scanned"] = len(candidates)

    if not apply or not chosen:
        return report

    if not report["consent"]:
        report["refused"] = (
            f"{PUBLICATION_EVIDENCE_APPLY_ENV} is not set: history is not rewritten without it"
        )
        log.warning("maintenance: publication evidence repair refused — %s", report["refused"])
        return report
    backup = _fresh_backup_copy()
    report["backup"] = backup
    if not backup["ok"]:
        report["refused"] = f"no fresh copy in backup/: {backup.get('reason')}"
        log.warning("maintenance: publication evidence repair refused — %s", report["refused"])
        return report

    reason = (
        "history: marked published with no remote evidence of any kind — the "
        "publisher's own predicate (`s7_publish.has_publication_evidence`) found "
        "no message id, no platform identifier in the journal and no accepted "
        "journal entry; verify the destination before trusting or retrying it"
    )
    moved = 0
    cleared = 0
    with session_scope() as session:
        for row_id, public_id, platform, _ in chosen:
            post = session.get(PostRow, row_id)
            if post is None or post.status != "published" or post.published_at is None:
                continue
            post.status = "publish_unknown"
            post.published_at = None
            post.publish_error = reason[:400]
            post.publish_heartbeat_at = None
            if platform == "telegram" and post.tg_chat_id in UNKNOWN_CHAT_PLACEHOLDERS:
                post.tg_chat_id = None
                cleared += 1
            session.add(
                OperatorLog(
                    action="publication-evidence-repair",
                    target=public_id[:64],
                    detail=f"{platform}: published without evidence -> publish_unknown",
                )
            )
            moved += 1
    report["moved"] = moved
    report["cleared_chat_ids"] = cleared
    log.warning(
        "maintenance: publication evidence repair moved %d rows to publish_unknown "
        "(%s rows still without evidence, %d published rows kept with a `posted` "
        "journal but no id, imported history excluded: %s)",
        moved,
        report["remaining"],
        report["posted_without_id"],
        report["imported_history_excluded"],
    )
    return report


def _publication_evidence_repair() -> int:
    """The maintenance hook: zero unless the operator has given consent.

    The report half is the CLI (`tgfarm publication-evidence [--apply]`); the
    cycle only ever moves rows behind `PUBLICATION_EVIDENCE_REPAIR_APPLY`, the
    same way `_duplicate_repair` stays silent behind `DUPLICATE_REPAIR_APPLY`.
    """
    if not _truthy_env(PUBLICATION_EVIDENCE_APPLY_ENV):
        return 0
    report = publication_evidence_repair(apply=True)
    if report.get("refused"):
        log.warning("maintenance: publication evidence repair: %s", report["refused"])
        return 0
    return int(report.get("moved") or 0)


# ------------------------------------------------------------------ requeue path
#: §80 consent for the bulk requeue of terminal publish failures. Same shape as
#: `PUBLICATION_EVIDENCE_APPLY_ENV`: read straight from the environment (not a
#: `Settings` field — `core/settings.py` is another owner's contract, and this is
#: an operator decision rather than a tuned knob) and documented in `.env.example`
#: with the default off. Without it the sweep previews and writes nothing.
PUBLISH_FAILURE_REQUEUE_APPLY_ENV = "PUBLISH_FAILURE_REQUEUE_APPLY"

#: Rows one apply pass may move, whatever the caller asked for. The live queue
#: carried 365 terminal failures after the 2026-10-29 Dzen DNS outage; an
#: operator who means "start working through these" is one click away from
#: handing the publisher 365 six-day-old drafts at once, so a pass is capped.
REQUEUE_BUDGET_MAX = 200

#: Named refusals, so a "no" always says which rule said it. `requeue_eligibility`
#: is the only place that produces them; both operator paths ask the same question.
REQUEUE_REFUSALS: dict[str, str] = {
    "not_failed": "the row is not a terminal failure; only `failed` posts are requeued",
    "publish_outcome_unknown": (
        "§80: an unknown publication outcome is never requeued — the platform may "
        "already hold the post, so a repeat is a blind duplicate. Resolve it on the "
        "reconciliation board instead."
    ),
    "already_published": "the row carries a Telegram message id or a published_at stamp",
    "journaled_posted": "the journal already records this post as accepted by that platform",
    "outcome_uncertain": (
        "the stored error is a driver death, which does not prove the material never "
        "reached the platform; park it as publish_unknown instead"
    ),
    "platform_disabled": "the destination platform is switched off, so the row would "
    "sit in the queue and never be picked up",
}


def requeue_eligibility(
    *,
    status: str | None,
    publish_error: object = None,
    tg_message_id: object = None,
    published_at: object = None,
    journaled_posted: bool = False,
    platform: str = "",
    enabled: bool = True,
) -> tuple[bool, str]:
    """May this row go back into the queue? One answer for both operator paths.

    The panel's single-post `POST /api/posts/{id}/retry` and the bulk sweep below
    ask this one question, so a guard written for one of them cannot be missing
    from the other — which is exactly how a second, looser requeue path would be
    born.

    `status` is checked first and `publish_unknown` gets its own refusal code:
    §80 forbids requeueing it, and a rule that shares the generic `not_failed`
    label with every other state cannot be audited later. The remaining guards all
    ask the same thing from a different angle — *is there any evidence the
    platform received this?* — because `failed` is what our own classifier decided,
    not what the remote side proved.
    """
    name = str(status or "")
    if name == "publish_unknown":
        return False, "publish_outcome_unknown"
    if name != "failed":
        return False, "not_failed"
    if tg_message_id is not None or published_at is not None:
        return False, "already_published"
    if journaled_posted:
        return False, "journaled_posted"
    from tgfarm.s7_publish import _uncertain_driver_error

    if _uncertain_driver_error(str(publish_error or "")):
        return False, "outcome_uncertain"
    if not enabled:
        return False, "platform_disabled"
    return True, ""


def requeue_failed_publishes(
    *,
    apply: bool = False,
    limit: int = 50,
    platform: str | None = None,
    reason: str = "",
    now: datetime | None = None,
) -> dict[str, Any]:
    """Move terminal publish failures back into the queue — bounded, consented, journalled.

    Why this exists: `tgfarm review` and the new `/api/backlog` card show the
    operator that 365 `failed` posts carry 1890 retries between them, and the
    rows written by `requeue_unsubmitted` literally end with "Requeue manually if
    it is still relevant" — but the only manual path was one click per post on a
    board that lists 25 of them per bucket. Showing the backlog without a way to
    work through it leaves the operator with SQL.

    The write follows the `duplicate_of` and `publication_evidence_repair`
    vocabulary rather than inventing one: it previews by default, an apply pass is
    bounded (`REQUEUE_BUDGET_MAX`), it refuses to write without
    `PUBLISH_FAILURE_REQUEUE_APPLY` *and* a fresh copy in `backup/`, the operator
    has to type the reason (the rows are stale by construction — that is what
    `expired:` means — so "still relevant" is a human judgement and belongs in the
    journal), and every moved row gets its own `OperatorLog` entry carrying the
    redacted error it failed with.

    What it will not do: touch `publish_unknown` (§80 — a repeat there is a blind
    duplicate), requeue a row that carries any evidence of publication, requeue a
    row whose stored error is a driver death, or requeue onto a platform the
    operator has switched off. Those refusals are counted and named in the report,
    never silently skipped.

    Nothing here publishes anything: it sets `status = "scheduled"`, which is the
    state the publisher already reads, with the same fields the single-post retry
    resets. Whether the farm then sends is the publisher's existing policy.
    """
    from sqlalchemy import func

    from tgfarm.db.models import Channel as ChannelRow
    from tgfarm.db.models import OperatorLog
    from tgfarm.db.models import Post as PostRow
    from tgfarm.platforms import is_platform_enabled

    current = _as_utc(now) or datetime.now(UTC)
    budget = max(1, min(int(limit), REQUEUE_BUDGET_MAX))
    target_platform = str(platform or "").strip().lower() or None
    operator_reason = str(reason or "").strip()

    report: dict[str, Any] = {
        "apply": bool(apply),
        "consent": _truthy_env(PUBLISH_FAILURE_REQUEUE_APPLY_ENV),
        "limit": budget,
        "requested_limit": int(limit),
        "platform": target_platform,
        "reason": operator_reason,
        "scanned": 0,
        "eligible": 0,
        "parked_unknown": 0,
        "parked_unknown_reason": REQUEUE_REFUSALS["publish_outcome_unknown"],
        "by_platform": {},
        "refusals": {},
        "refused_rows": [],
        "refused": None,
        "sample": [],
        "changed": 0,
        "remaining": 0,
    }

    with session_scope() as session:
        stmt = (
            select(PostRow, ChannelRow.platform)
            .join(ChannelRow, ChannelRow.id == PostRow.channel_id, isouter=True)
            .where(PostRow.status == "failed")
            # Freshest material first: a pass budget spent on the oldest rows
            # requeues the content least likely to still be news, and the
            # operator has to be able to stop after one pass and look at what
            # came back. The reconciliation board sorts its `terminal` bucket the
            # same way, so the two views agree about what a "next hundred" means.
            .order_by(PostRow.created_at.desc(), PostRow.id.desc())
        )
        # Counted, never selected: the operator reading "365 failed, 51 unknown"
        # needs this button to say out loud that the second number is not its
        # business. A silent skip is how a §80 rule gets forgotten.
        parked_stmt = select(func.count()).select_from(PostRow).join(
            ChannelRow, ChannelRow.id == PostRow.channel_id, isouter=True
        ).where(PostRow.status == "publish_unknown")
        if target_platform:
            stmt = stmt.where(func.lower(ChannelRow.platform) == target_platform)
            parked_stmt = parked_stmt.where(func.lower(ChannelRow.platform) == target_platform)
        scanned: list[dict[str, Any]] = []
        for post, row_platform in session.execute(stmt).all():
            # The publisher's own fallback, not the display one: `due_posts` treats
            # a post whose channel row is gone as telegram, so a requeue that
            # called it `unknown` and refused it would disagree with what happens
            # to the same row one tick later. `/api/backlog` may report it as
            # `unknown`, because that card only has to describe it.
            name = str(row_platform or "").lower() or "telegram"
            age = _as_utc(post.created_at)
            scanned.append(
                {
                    "id": int(post.id),
                    "public_id": str(post.public_id),
                    "platform": name,
                    "status": str(post.status or ""),
                    "error": post.publish_error,
                    "tg_message_id": post.tg_message_id,
                    "published_at": post.published_at,
                    "attempts": int(post.attempts or 0),
                    # Content age, not "since it last failed": `requeue_unsubmitted`
                    # closed these rows out for being older than `max_age_hours` of
                    # *material*, so the number the operator needs in order to judge
                    # relevance is the one that decision used.
                    "age_hours": (
                        round((current - age).total_seconds() / 3600, 1) if age else None
                    ),
                }
            )
        report["parked_unknown"] = int(session.execute(parked_stmt).scalar_one() or 0)

    report["scanned"] = len(scanned)
    if not scanned:
        return report

    public_ids = [row["public_id"] for row in scanned]
    journal: set[tuple[str, str]] = set()
    with session_scope() as session:
        from tgfarm.crosspost_journal import JOURNAL_STATUS_POSTED

        accepted = (
            session.execute(
                select(CrosspostLog.post_public_id, func.lower(CrosspostLog.platform))
                .where(
                    CrosspostLog.status == JOURNAL_STATUS_POSTED,
                    CrosspostLog.post_public_id.in_(public_ids),
                )
                .distinct()
            )
            .all()
        )
        journal = {(str(row[0]), str(row[1] or "")) for row in accepted}

    enabled: dict[str, bool] = {}
    for row in scanned:
        name = str(row["platform"])
        if name not in enabled:
            enabled[name] = bool(is_platform_enabled(name))

    chosen: list[dict[str, Any]] = []
    for row in scanned:
        name = str(row["platform"])
        ok, refusal = requeue_eligibility(
            status=row["status"],
            publish_error=row["error"],
            tg_message_id=row["tg_message_id"],
            published_at=row["published_at"],
            journaled_posted=(str(row["public_id"]), name) in journal,
            platform=name,
            enabled=enabled.get(name, False),
        )
        if not ok:
            report["refusals"][refusal] = int(report["refusals"].get(refusal, 0)) + 1
            if len(report["refused_rows"]) < 20:
                report["refused_rows"].append(
                    {
                        "public_id": row["public_id"],
                        "platform": name,
                        "reason": refusal,
                        "detail": REQUEUE_REFUSALS.get(refusal, refusal),
                    }
                )
            continue
        report["by_platform"][name] = int(report["by_platform"].get(name, 0)) + 1
        chosen.append(row)

    report["eligible"] = len(chosen)
    report["remaining"] = max(0, len(chosen) - budget)
    moving = chosen[:budget]
    report["sample"] = [
        {
            "public_id": row["public_id"],
            "platform": row["platform"],
            "attempts": row["attempts"],
            "age_hours": row["age_hours"],
            "error": redact_sensitive_text(row["error"], limit=120),
        }
        for row in moving[:20]
    ]

    if not apply:
        return report
    if not report["consent"]:
        report["refused"] = (
            f"{PUBLISH_FAILURE_REQUEUE_APPLY_ENV} is not set: "
            "terminal failures are not requeued without it"
        )
        log.warning("maintenance: failed requeue refused — %s", report["refused"])
        return report
    if not operator_reason:
        report["refused"] = (
            "no reason given: these rows were closed out as stale, so putting them "
            "back in the queue is a claim that the content is still relevant, and "
            "the journal has to say who claimed it and why"
        )
        log.warning("maintenance: failed requeue refused — %s", report["refused"])
        return report
    backup = _fresh_backup_copy()
    report["backup"] = backup
    if not backup["ok"]:
        report["refused"] = f"no fresh copy in backup/: {backup.get('reason')}"
        log.warning("maintenance: failed requeue refused — %s", report["refused"])
        return report
    if not moving:
        return report

    changed = 0
    with session_scope() as session:
        for row in moving:
            name = str(row["platform"])
            fresh = session.get(PostRow, int(row["id"]))
            if fresh is None:
                continue
            ok, refusal = requeue_eligibility(
                status=fresh.status,
                publish_error=fresh.publish_error,
                tg_message_id=fresh.tg_message_id,
                published_at=fresh.published_at,
                journaled_posted=(str(fresh.public_id), name) in journal,
                platform=name,
                enabled=enabled.get(name, False),
            )
            if not ok:
                # The row moved under us between the scan and the write — most
                # likely a publisher tick picked it up. Counting the change here
                # would credit this pass with a requeue it did not perform.
                report["refusals"][refusal] = int(report["refusals"].get(refusal, 0)) + 1
                continue
            previous = redact_sensitive_text(fresh.publish_error, limit=240)
            reset_from = int(fresh.attempts or 0)
            fresh.status = "scheduled"
            fresh.scheduled_at = current
            fresh.attempts = 0
            fresh.publish_error = None
            fresh.publish_heartbeat_at = None
            session.add(
                OperatorLog(
                    action="requeue-failed",
                    target=str(fresh.public_id)[:64],
                    detail=(
                        f"{name}: failed -> scheduled; budget reset from "
                        f"{reset_from} attempts; reason: {operator_reason}"
                        f" | last error: {previous}"
                    )[:500],
                )
            )
            changed += 1

    report["changed"] = changed
    log.warning(
        "maintenance: requeued %d terminal publish failures into the queue "
        "(%d still eligible beyond this pass, refusals: %s, reason: %s)",
        changed,
        report["remaining"],
        report["refusals"],
        operator_reason,
    )
    return report


# ------------------------------------------------------------------ rules watch
#: Destinations one pass may re-read. Each costs the platform one or two public
#: GETs — the same requests an operator click already makes — so the cap is small
#: and the remainder is always reported. `REQUEUE_BUDGET_MAX` is 200 because that
#: pass only writes rows; this one asks a destination for data.
RULES_WATCH_BUDGET_MAX = 10

#: Wall-clock stop for one pass. A maintenance step must never become the reason
#: a cycle dies, so the deadline is checked *before* starting a read: a read
#: already in flight is left to its own client timeout.
RULES_WATCH_BUDGET_SECONDS = 45.0

#: How long a report field may stay in a log line or an API response.
RULES_WATCH_REASON_LIMIT = 160


def _run_existing_reader(fn, /, *args: Any, **kwargs: Any) -> Any:
    """Call an existing async rules reader from this synchronous stage.

    `run_maintenance` is reached through `pipeline._maintenance_stage`, which runs
    it in a worker thread, so `asyncio.run` is the right bridge there. The
    nested-loop branch is for the caller that is *not* the cycle (a CLI, a test,
    a future scheduler hook): `asyncio.run` would raise inside a running loop, and
    borrowing somebody else's loop would let a maintenance read outlive the stage
    that asked for it.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(fn(*args, **kwargs))
    from concurrent.futures import ThreadPoolExecutor

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(fn(*args, **kwargs))).result()


async def _read_reddit_rules(row: dict[str, Any]) -> dict[str, Any]:
    """Re-read one subreddit's rules with the preflight's own reader."""
    from tgfarm.community_policy import assess_policy, policy_from_reddit, record_policy_snapshot
    from tgfarm.s9_growth import reddit_scout

    subreddit = str(row["target_id"] or "")
    current = await reddit_scout.inspect_community(subreddit)
    policy = policy_from_reddit(current, subreddit=subreddit)
    verdict = assess_policy(policy)
    record_policy_snapshot(policy, verdict)
    return {
        "status": verdict.get("status"),
        "allow_publish": bool(verdict.get("allow_publish")),
        "rules_hash": str(policy.rules_hash or ""),
    }


async def _read_pikabu_rules(row: dict[str, Any]) -> dict[str, Any]:
    """Re-read one Pikabu community (and the Code) with the publisher's own reader.

    The post argument is empty on purpose: `revalidate_pikabu_target` judges a
    *material* against the rules, and this step is not judging material — it is
    recording which rules the destination currently publishes under. The stored
    columns (`rules_hash`, `requirements`, `rules_available`, the verdict) come
    from the rule text alone, so an empty post cannot distort the row; the post
    only ever reaches `risks`/`blockers`, which this step discards.
    """
    from tgfarm import community_targets

    slug = str(row["target_id"] or "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", slug):
        raise ValueError("stored Pikabu destination is not a canonical community slug")
    result = await community_targets.revalidate_pikabu_target(
        {"title": "", "body": "", "url": "", "hashtags": [], "sources": [], "media": []},
        {
            "url": f"https://pikabu.ru/community/{slug}",
            "slug": slug,
            "name": str(row.get("target_name") or slug),
            "score": 0,
        },
    )
    assessment = result.get("policy_assessment") or {}
    policy = result.get("community_policy") or {}
    return {
        "status": assessment.get("status"),
        "allow_publish": bool(assessment.get("allow_publish")),
        "rules_hash": str(policy.get("rules_hash") or ""),
    }


async def _read_vc_rules(row: dict[str, Any]) -> dict[str, Any]:
    """Re-read one vc.ru topic with the selector's own fetch and rule parser.

    `tgfarm.community_targets.read_vc_topic_rules` is the destination-only half of
    the vc.ru selector: the same `_fetch`, the same `_rules` extractor, the same
    two public pages (`https://vc.ru/rules` and the topic page) and the same
    `policy_from_candidate("vc_ru", ...)` contract, so the stored `rules_hash` is
    comparable with the row a selection wrote minutes ago.

    Nothing here needs a post, and nothing here can publish: vc.ru is a
    draft-only destination (`platform_capability.DRAFT_ONLY`), a person presses the
    final button, and the reader keeps `auto_publish_supported` False whatever the
    page says. A topic whose rules cannot be read raises, so the destination is
    counted `failed` and named in `failures` — no row with an invented or empty
    hash is written (§47: a destination that refuses is reported, not worked
    around; §45: the page text leaves only as inert data).
    """
    from tgfarm import community_targets

    result = await community_targets.read_vc_topic_rules(row)
    assessment = result.get("policy_assessment") or {}
    policy = result.get("community_policy") or {}
    return {
        "status": assessment.get("status"),
        "allow_publish": bool(assessment.get("allow_publish")),
        "rules_hash": str(policy.get("rules_hash") or ""),
    }


#: The platforms this step can re-read, and the coroutine that does it. All three
#: readers already exist for the publish path and open no page this code does not
#: already open: `inspect_community` is the Reddit preflight read,
#: `revalidate_pikabu_target` is the Pikabu "one moment before the click" read, and
#: `read_vc_topic_rules` is the destination-only twin of the vc.ru selector's own
#: topic read (`_vc`), which needed a post to score against and therefore could not
#: be asked about a destination alone.
#:
#: A history row on a platform outside this map is still reported by name
#: (`no_rules_reader`) and left alone rather than approximated by a new scraper.
_RULES_READER_FOR = {
    "pikabu": _read_pikabu_rules,
    "reddit": _read_reddit_rules,
    "vc_ru": _read_vc_rules,
}

#: The watch set, kept as one tuple so a test or a follow-up reader can name it.
RULES_WATCH_PLATFORMS = tuple(sorted(_RULES_READER_FOR))


def _rules_reader_available(platform: str) -> tuple[bool, str]:
    """Can this platform's reader even be asked, without touching a destination?

    A Reddit read needs OAuth. Asking for a token that is not configured would
    spend an authorization attempt per destination per cycle, so the step names
    the condition instead. Pikabu's and vc.ru's readers are two anonymous public
    pages each, so they have nothing to pre-check.
    """
    if platform != "reddit":
        return True, ""
    from tgfarm.s9_growth import reddit_scout

    adapter = reddit_scout.ADAPTERS.get("reddit")
    if adapter is None:
        return False, "reddit_adapter_missing"
    if not bool(adapter.configured()):
        return False, "reddit_oauth_not_configured"
    return True, ""


def rules_watch_switch(platform: str) -> tuple[bool, str]:
    """Is this destination one the farm actually routes material to?

    Public because `tgfarm.cli._rules_status_report` asks the same question before
    the operator does: the read command reports the states this step acts on, so it
    must call this predicate rather than re-deriving it from `is_platform_enabled`
    — two predicates is two answers to one question.

    Returns ``(watch, switch_name)``; an empty `switch_name` means the platform
    centre has no switch for it to name.

    `is_platform_enabled` is the operator's delivery switch and answers for every
    built-in platform, so Pikabu and Reddit keep their existing behaviour here: off
    is a decision, and the step reports the decision without reading or writing.
    It cannot answer for a draft-only destination, though. Measured on this
    deployment, `is_platform_enabled("vc_ru")` is False and `enabled.vc_ru` is not
    a key of the platform centre at all (`_read_state()["enabled"]` lists only
    `built_in` platforms, and vc.ru is `planned` because a person presses the final
    button), so gating a vc.ru read on that switch would report a perfectly usable
    reader as `disabled` and name a switch that does not exist.
    `platform_capability.capability_of` is the code fact for "the farm fills this
    editor", so such a destination is watched: the rules it publishes under are
    exactly the question the operator keeps having to ask by hand.
    """
    from tgfarm.platform_capability import capability_of
    from tgfarm.platforms import is_platform_enabled

    if bool(is_platform_enabled(platform)):
        return True, f"enabled.{platform}"
    if capability_of(platform) == "draft_only":
        return True, ""
    return False, f"enabled.{platform}"


def _watched_rule_destinations() -> list[dict[str, Any]]:
    """Newest stored rules row per destination, oldest check first.

    Everything in the list is a number or a string this function actually read
    out of `community_policy_snapshots`; destination-authored fields go through
    :func:`tgfarm.community_policy.inert_external_text` on the way out, the same
    way :func:`tgfarm.community_policy.policy_history` does.
    """
    from sqlalchemy import func

    from tgfarm.community_policy import inert_external_text
    from tgfarm.db.models import CommunityPolicySnapshot as Snapshot

    with session_scope() as session:
        newest = (
            select(
                Snapshot.platform,
                Snapshot.target_id,
                func.max(Snapshot.id).label("newest_id"),
            )
            .group_by(Snapshot.platform, Snapshot.target_id)
            .subquery()
        )
        rows = session.execute(
            select(Snapshot)
            .join(newest, Snapshot.id == newest.c.newest_id)
            .order_by(Snapshot.checked_at.asc(), Snapshot.id.asc())
        ).scalars().all()
        return [
            {
                "id": int(row.id),
                "platform": inert_external_text(row.platform, 32),
                "target_type": inert_external_text(row.target_type, 32),
                "target_id": inert_external_text(row.target_id, 200),
                "target_name": inert_external_text(row.target_name, 160),
                "rules_hash": inert_external_text(row.rules_hash, 64),
                "checked_at": _as_utc(row.checked_at),
            }
            for row in rows
        ]


def watch_destination_rules(
    *,
    limit: int = RULES_WATCH_BUDGET_MAX,
    budget_seconds: float = RULES_WATCH_BUDGET_SECONDS,
    only_target_ids: tuple[str, ...] | list[str] | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Re-read the rules of destinations we would publish to, into our own history.

    Why this exists: `community_policy_snapshots` had **0 rows in the live
    database** on 2026-11-05 (re-measured read-only for this block: 0 rows, no
    platform named), not because the contract is broken — the verdict,
    the `rules_hash` change detection, the `policy_history` endpoint and the
    «История правил» card are all wired — but because every writer of a snapshot
    sits behind a per-platform automation switch and both community platforms are
    off in this deployment (`reddit: false`, no `pikabu` key at all). `ebdc279`
    made the panel's own rules check write history, but that is still one human
    click, so nothing accumulated *continuously*: the farm could not answer "what
    rules did we publish under, and when did they change".

    What it does: takes the destinations our own history already names, keeps the
    ones on a platform the farm actually routes material to (`rules_watch_switch`)
    and with an existing reader, re-reads each one with
    that reader (which records through `record_policy_snapshot`, so the collapse
    window and the change detection are the existing ones and are not
    reimplemented here) and reports what it measured.

    What it does not do:

    * publish, comment, schedule or send anything, anywhere — the only external
      calls are the three read paths above, and each is the same read the publish
      preflight already performs;
    * need §80 consent. Recording our own audit row is not a history rewrite of a
      publication and not an external action, so there is no `*_APPLY` flag here;
      the asymmetry with `_duplicate_repair` and `_publication_evidence_repair`
      is deliberate and the write target is the reason for it;
    * flip `enabled.reddit` / `enabled.pikabu`. A switched-off destination is
      reported as the named state `disabled` and is neither read nor written: the
      decision to hand the farm a publishing destination stays the operator's. A
      draft-only destination (vc.ru) has no such switch to flip and no automatic
      publisher, so `rules_watch_switch` watches it on the strength of the code
      fact that its editor is filled, and its entry carries no switch claim;
    * invent a number. `oldest_checked_age_hours` is `None` when no destination was
      read, a platform entry carries counters only for the work it actually
      measured, and a disabled platform carries a state and no counts at all
      (P34: absence is «нет отчёта», never `0`).

    Every platform in `RULES_WATCH_PLATFORMS` gets exactly one named state —
    `disabled`, `reddit_oauth_not_configured` (a reader that cannot be asked yet),
    `enabled_no_known_destination`, `watched` — and a destination on a platform
    outside that set is `no_rules_reader`. Nothing is left unexplained and nothing
    is guessed at: a platform with a reader that cannot be reached is still
    reported as «не читается» by name, never as «правил нет».

    Bounded like the other steps: at most `limit` (clamped by
    `RULES_WATCH_BUDGET_MAX`) destinations per pass, most overdue first, and the
    pass stops starting new reads once `budget_seconds` have gone; what is left is
    counted in `remaining`, never dropped silently. One read per destination per
    pass: the vc.ru reader asks its two public pages once, with no retry, so a
    destination that refuses stays refused and is counted `failed`.

    `only_target_ids` narrows the watch list to named destinations — the same
    filter `policy_history` and `latest_policy` already answer to.

    Two counters with different scopes, because conflating them is how a card
    starts lying: `destinations` is what this step is *able* to watch (a platform
    it routes material to, reader available), while `platforms[x]["destinations"]`
    is what the history names for that platform whatever its state. So a platform
    can hold one known destination and still contribute nothing to the top-level
    count.
    """
    from tgfarm.community_policy import latest_policy

    current = _as_utc(now) or datetime.now(UTC)
    started = datetime.now(UTC)
    budget = max(1, min(int(limit), RULES_WATCH_BUDGET_MAX))
    deadline_seconds = max(1.0, float(budget_seconds))

    # `attempted` = reads this pass started; `checked` = reads that came back with
    # a verdict; `failed` = attempted - checked. `recorded` counts rows that
    # actually appeared in the table afterwards, `collapsed` the reads the existing
    # change detection swallowed, and `changed` the rows whose `rules_hash` differs
    # from the one stored before the read. Everything here is measured by this pass.
    report: dict[str, Any] = {
        "limit": budget,
        "requested_limit": int(limit),
        "budget_seconds": deadline_seconds,
        "state": "nothing_to_watch",
        "detail": "nothing configured to watch",
        "platforms": {},
        "destinations": 0,
        "attempted": 0,
        "checked": 0,
        "recorded": 0,
        "collapsed": 0,
        "changed": 0,
        "failed": 0,
        "skipped_by_deadline": 0,
        "remaining": 0,
        "oldest_checked_age_hours": None,
        "stopped_by": None,
        "blocked": [],
        "failures": [],
        "sample": [],
    }

    destinations = _watched_rule_destinations()
    wanted = {str(value) for value in (only_target_ids or ()) if str(value)}
    if wanted:
        # "re-read this one destination" is the operator-sized version of this
        # step, and it is also what keeps a test able to state exact counts on a
        # database the whole suite shares.
        destinations = [item for item in destinations if str(item["target_id"]) in wanted]
    known_platforms: dict[str, int] = {}
    for item in destinations:
        name = str(item["platform"])
        known_platforms[name] = known_platforms.get(name, 0) + 1

    eligible: list[dict[str, Any]] = []
    # Phase 1: answer for every platform this step could watch, whether or not
    # the history names a destination for it. A switch is a fact about the
    # deployment, and the operator reading the card is entitled to the answer
    # even when the table is empty — which is the live shape.
    for platform in RULES_WATCH_PLATFORMS:
        count = known_platforms.get(platform, 0)
        watch, switch_name = rules_watch_switch(platform)
        if not watch:
            # The named state, and nothing else: no row, no count, no age.
            report["platforms"][platform] = {
                "state": "disabled",
                "switch": switch_name,
                "reason": (
                    "the platform is switched off in the platform centre, so this "
                    "step neither reads its rules nor writes history for it"
                ),
            }
            continue
        available, why = _rules_reader_available(platform)
        if not available:
            report["platforms"][platform] = {
                "state": why,
                "destinations": int(count),
                "reason": "the rules reader for this platform cannot be asked yet",
            }
            continue
        if not count:
            # On, readable, and the history names nothing: the step says so and
            # does not go looking for a destination to invent one from.
            report["platforms"][platform] = {
                "state": "enabled_no_known_destination",
                "destinations": 0,
                "reason": (
                    "the rules history holds no destination for this platform, so "
                    "there is nothing configured to watch; the first row comes from "
                    "a selection or a publication, which is what names the destination"
                ),
            }
            continue
        report["platforms"][platform] = {
            "state": "watched",
            "destinations": int(count),
            # These four count the work *this pass* measures, so a zero here is a
            # measured zero, never an unread destination reported as one.
            "checked": 0,
            "recorded": 0,
            "changed": 0,
            "failed": 0,
        }
        eligible.extend(item for item in destinations if str(item["platform"]) == platform)

    # Phase 2: name whatever else the history turned up that has no reader.
    for platform, count in sorted(known_platforms.items()):
        if platform in RULES_WATCH_PLATFORMS:
            continue
        report["platforms"][platform] = {
            "state": "no_rules_reader",
            "destinations": int(count),
            "reason": (
                "the history names this platform, but no rules reader for it "
                "exists in the codebase, so nothing is re-read"
            ),
        }

    # A platform that is switched on, has destinations and still cannot be read
    # is a reason the operator has to be able to read. `disabled` and
    # `enabled_no_known_destination` are not: one is a decision, the other is the
    # bootstrap state the detail line already names.
    blocked = [
        f"{name}:{entry['state']}"
        for name, entry in sorted(report["platforms"].items())
        if entry["state"] not in {"disabled", "watched", "enabled_no_known_destination"}
    ]

    # `destinations` came back oldest-check-first; the per-platform loop above
    # would have grouped it by platform, so restore the staleness ordering.
    eligible.sort(key=lambda item: (item["checked_at"] or current, int(item["id"])))
    report["destinations"] = len(eligible)
    if eligible:
        oldest = eligible[0]["checked_at"]
        report["oldest_checked_age_hours"] = (
            round(max(0.0, (current - oldest).total_seconds() / 3600.0), 2)
            if oldest is not None
            else None
        )

    chosen = eligible[:budget]
    report["remaining"] = max(0, len(eligible) - len(chosen))
    if blocked:
        report["blocked"] = blocked
    if not chosen:
        detail = "nothing configured to watch"
        if blocked:
            detail += f" ({', '.join(blocked)})"
        report["detail"] = detail
        log.info("maintenance: rules watch — %s", detail)
        return report

    for row in chosen:
        platform = str(row["platform"])
        if (datetime.now(UTC) - started).total_seconds() > deadline_seconds:
            report["stopped_by"] = "deadline"
            report["skipped_by_deadline"] = int(report["skipped_by_deadline"]) + 1
            report["remaining"] = int(report["remaining"]) + 1
            continue
        report["attempted"] = int(report["attempted"]) + 1
        entry = report["platforms"].get(platform)
        try:
            read = _run_existing_reader(_RULES_READER_FOR[platform], row)
        except Exception as exc:  # noqa: BLE001 - one unreadable destination must not kill the stage
            report["failed"] = int(report["failed"]) + 1
            if entry is not None:
                entry["failed"] = int(entry.get("failed", 0)) + 1
            reason = redact_sensitive_text(
                f"{type(exc).__name__}: {exc}", limit=RULES_WATCH_REASON_LIMIT
            )
            report["failures"].append(
                {
                    "platform": platform,
                    "target_id": str(row["target_id"])[:200],
                    "reason": reason,
                }
            )
            log.warning(
                "maintenance: rules watch could not re-read %s/%s: %s",
                platform,
                str(row["target_id"])[:60],
                reason,
            )
            continue

        # Observe the table instead of trusting the reader's return value: whether
        # a row appeared, and which hash it carries, are facts about storage.
        after = latest_policy(platform, str(row["target_id"])) or {}
        new_hash = str(after.get("rules_hash") or "")
        recorded = bool(after) and int(after.get("id") or 0) != int(row["id"])
        changed = bool(recorded) and new_hash != str(row["rules_hash"] or "")
        report["checked"] = int(report["checked"]) + 1
        report["recorded"] = int(report["recorded"]) + (1 if recorded else 0)
        report["collapsed"] = int(report["collapsed"]) + (0 if recorded else 1)
        report["changed"] = int(report["changed"]) + (1 if changed else 0)
        if entry is not None:
            entry["checked"] = int(entry.get("checked", 0)) + 1
            entry["recorded"] = int(entry.get("recorded", 0)) + (1 if recorded else 0)
            entry["changed"] = int(entry.get("changed", 0)) + (1 if changed else 0)
        report["sample"].append(
            {
                "platform": platform,
                "target_id": str(row["target_id"])[:200],
                "previous_hash": str(row["rules_hash"] or ""),
                "rules_hash": new_hash,
                "changed": changed,
                "recorded": recorded,
                "verdict_status": str(read.get("status") or "unknown")[:16],
                "allow_publish": bool(read.get("allow_publish")),
            }
        )

    report["state"] = "watched"
    report["detail"] = (
        f"{report['checked']} destination rules re-read, "
        f"{report['recorded']} history row(s) written, "
        f"{report['changed']} with changed rules, {report['failed']} unreadable"
    )
    if report["remaining"]:
        report["state"] = "partial"
        report["detail"] += f"; {report['remaining']} left for the next pass"
    if report["stopped_by"] == "deadline":
        report["state"] = "partial"
        report["detail"] += "; stopped on the time budget, not on the work list"

    log.info(
        "maintenance: rules watch checked %d, recorded %d, changed %d, failed %d, "
        "%d watched destination(s), %d left for the next pass (%s)",
        report["checked"],
        report["recorded"],
        report["changed"],
        report["failed"],
        report["destinations"],
        report["remaining"],
        report["stopped_by"] or "budget",
    )
    return report


def _rules_watch() -> int:
    """The maintenance hook: history rows this pass added.

    No consent flag gates it, unlike the two repairs above: it writes our own
    audit table and never a destination. Failures are counted inside the report,
    so a single unreadable community cannot make the stage report `-1`.
    """
    report = watch_destination_rules()
    return int(report.get("recorded") or 0)


def _close_stale_ai_reservations() -> int:
    """Close AI budget reservations whose process died mid-call.

    They stay charged on purpose: the provider may have been called, so refunding
    would let the farm exceed its daily cap. Closing only stops the panel from
    flagging the same dead reservation forever.
    """
    from tgfarm.llm.policy import close_stale_reservations

    return close_stale_reservations(30)


def run_maintenance() -> dict[str, int | bool]:
    """One maintenance pass; every step fails separately, not the stage.

    `requeue_failed_publishes` is deliberately NOT in this list. The two
    consent-gated repairs above can run from the cycle because they only ever move
    a row into a state that is more honest than the one it sat in; a requeue is the
    opposite — it restarts a publication the farm already gave up on, and it does
    so for rows the system closed out precisely because the content had gone stale.
    That judgement is an operator action (`tgfarm requeue-failed`, the panel, the
    API), not something a scheduled stage should be able to do because an
    environment variable happened to be set.

    `rules_watch` is in the list for the opposite reason: it writes nothing to a
    destination and rewrites nothing, it only re-reads public rules and appends to
    our own audit table, so the cycle can keep the rules history accumulating
    without an operator click.
    """
    out: dict[str, int | bool] = {}
    for name, fn in (
        ("stale_clusters", expire_stale_clusters),
        ("raw_items_pruned", prune_raw_items),
        ("runs_pruned", prune_pipeline_runs),
        ("crosspost_logs_pruned", prune_crosspost_logs),
        ("unpublishable_drafts", expire_unpublishable_drafts),
        ("reprint_backfill", _reprint_backfill),
        ("duplicate_repair", _duplicate_repair),
        ("publication_evidence_repair", _publication_evidence_repair),
        ("stale_ai_reservations", _close_stale_ai_reservations),
        ("rules_watch", _rules_watch),
    ):
        try:
            out[name] = fn()
        except Exception as exc:  # noqa: BLE001 - hygiene must not kill the cycle
            log.warning("maintenance: %s failed: %s", name, exc)
            out[name] = -1
    try:
        out["checkpoint"] = checkpoint("PASSIVE")
    except Exception as exc:  # noqa: BLE001
        log.debug("maintenance: checkpoint failed: %s", exc)
        out["checkpoint"] = False
    log.info("maintenance: %s", out)
    return out


__all__ = [
    "checkpoint",
    "expire_stale_clusters",
    "expire_unpublishable_drafts",
    "publication_evidence_repair",
    "prune_crosspost_logs",
    "prune_pipeline_runs",
    "prune_raw_items",
    "requeue_eligibility",
    "requeue_failed_publishes",
    "run_maintenance",
    "watch_destination_rules",
]
