"""S9 — crossposting orchestration and the growth engine's safe half.

This module owns *only* the parts of growth that are legitimate and safe:
crossposting through official APIs, SEO article generation, and crosspost logs.

Deliberately absent, and enforced by `assert_safe_growth()`: mass-adding users to
groups, unsolicited DMs, automated comment/reply posting from owned accounts,
and fake engagement. Those are spam under the Telegram User Agreement and carry
no realistic upside — see RUNBOOK for the measured comparison.
"""

from __future__ import annotations

import asyncio
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from typing import Any

from tgfarm import crosspost_journal
from tgfarm.config import get_config
from tgfarm.core.logging import get_logger
from tgfarm.core.run import StageTimer, to_thread
from tgfarm.core.security import redact_sensitive_text
from tgfarm.core.schemas import CrosspostPayload, CrosspostResult
from tgfarm.core.settings import get_settings
from tgfarm.db.models import Post as PostRow
from tgfarm.db.session import session_scope
from tgfarm.s9_growth.adapters import (
    ADAPTERS,
    already_done,
    begin_crosspost,
    build_payload,
    latest_crosspost,
    log_result,
    primary_image_path,
    primary_video_path,
)
log = get_logger(__name__)

# Growth primitives the farm will never execute. Kept as code, not just prose,
# so any attempt to wire one in fails review.
FORBIDDEN_GROWTH_PRIMITIVES = frozenset(
    {
        "mass_invite",
        "scrape_members",
        "unsolicited_dm",
        "auto_comment",
        "auto_react_from_owned_accounts",
        "buy_subscribers",
        "fake_reactions",
        "userbot_posting",
    }
)


class UnsafeGrowthPrimitive(RuntimeError):
    """Raised when something tries to register a forbidden growth primitive."""


def assert_safe_growth(primitive: str) -> None:
    if primitive in FORBIDDEN_GROWTH_PRIMITIVES:
        raise UnsafeGrowthPrimitive(
            f"{primitive!r} is spam under the Telegram User Agreement and is not implemented"
        )


# ---------------------------------------------------------------- crossposting
def _crosspost_sampled(
    public_id: str,
    sample_rate: float,
    rng=None,
) -> bool:
    """Legacy stable sampler retained for compatibility and regression tests.

    The live S9 scheduler no longer calls this lottery: current publishing uses
    the deterministic post/platform editorial planner below. Keeping the pure
    helper avoids breaking old integrations and lets us verify its historical
    semantics independently.
    """
    import hashlib
    import math

    try:
        rate = float(sample_rate)
    except (TypeError, ValueError):
        rate = 0.0
    if not math.isfinite(rate):
        rate = 0.0
    rate = min(1.0, max(0.0, rate))
    if rate <= 0.0:
        return False
    if rate >= 1.0:
        return True
    if rng is not None:
        return rng.random() < rate
    digest = hashlib.sha256(str(public_id).encode("utf-8")).digest()
    bucket = int.from_bytes(digest[:8], byteorder="big") / (2**64)
    return bucket < rate


def _retryable_journal_statuses() -> tuple[str, ...]:
    """The journal statuses that leave a pair open for another delivery attempt.

    Which posts growth may pick up as retryable is the *re-offer* question, and
    the re-offer question has exactly one owner: `tgfarm/crosspost_journal.py`.
    So this reads the declared classes through that module instead of spelling
    the tokens a second time — `TIME_BOUNDED` (failed, skipped: open again once
    their timing condition passed) union `REOPEN` (dry_run, retry_authorized:
    re-opened outright). The lookup is through the module attribute and not a
    name bound at import, so widening a class there moves this reader with it,
    which is the coupling the vocabulary was made for — and the coupling
    `tests/test_journal_readers_shared.py` pins to an explicit literal set so a
    widened class cannot silently move an operator-facing gate.

    Everything the vocabulary suppresses — `posted`, `scheduled`, `publishing`,
    `unknown`, `permanent` — and every token it does not know stays out, so a
    row nobody can explain is never handed to a blind retry. The failure mode of
    this reader's half of that mistake is "growth offers nothing", never "growth
    double-publishes".
    """
    return tuple(
        sorted(
            crosspost_journal.JOURNAL_TIME_BOUNDED_STATUSES
            | crosspost_journal.JOURNAL_REOPEN_STATUSES
        )
    )


def _pending_crossposts(
    sample_rate: float,
    window_minutes: int = 720,
    rng=None,
    platforms: list[str] | None = None,
) -> list[tuple[int, str]]:
    """Legacy candidate reader retained for compatibility; unused by live S9.

    Only Telegram-origin posts are eligible, and older retryable delivery
    records remain discoverable after a long outage.
    """
    from datetime import UTC, datetime, timedelta

    from sqlalchemy import func, or_, select

    from tgfarm.core.run import ensure_utc
    from tgfarm.db.models import Channel as ChannelRow
    from tgfarm.db.models import CrosspostLog, Post as PostRow
    from tgfarm.distribution import exclude_imported_history

    cutoff = datetime.now(UTC) - timedelta(minutes=window_minutes)
    target_platforms = list(platforms if platforms is not None else ADAPTERS.keys())
    retryable_public_ids = None
    if target_platforms:
        latest_ids = (
            select(func.max(CrosspostLog.id).label("latest_id"))
            .where(CrosspostLog.platform.in_(target_platforms))
            .group_by(CrosspostLog.post_public_id, CrosspostLog.platform)
            .subquery()
        )
        retryable_public_ids = (
            select(CrosspostLog.post_public_id)
            .join(latest_ids, CrosspostLog.id == latest_ids.c.latest_id)
            .where(CrosspostLog.status.in_(_retryable_journal_statuses()))
        )

    with session_scope() as session:
        where_retry = (
            PostRow.public_id.in_(retryable_public_ids)
            if retryable_public_ids is not None
            else False
        )
        rows = session.execute(
            select(PostRow)
            .join(ChannelRow, ChannelRow.id == PostRow.channel_id)
            .where(
                PostRow.status == "published",
                *exclude_imported_history(),
                or_(PostRow.published_at >= cutoff, where_retry),
                or_(ChannelRow.platform.is_(None), ChannelRow.platform == "telegram"),
                ChannelRow.enabled.is_(True),
            )
            .order_by(PostRow.published_at.asc(), PostRow.id.asc())
        ).scalars().all()

        candidates: list[tuple[int, str]] = []
        for row in rows:
            if row.public_id is None or row.published_at is None:
                continue
            published_at = ensure_utc(row.published_at)
            if published_at < cutoff:
                candidates.append((row.id, row.public_id))
            elif _crosspost_sampled(row.public_id, sample_rate, rng):
                candidates.append((row.id, row.public_id))
        return candidates


def _load_post(post_pk: int) -> PostRow | None:
    with session_scope() as session:
        return session.get(PostRow, post_pk)


def record_platform_editor_trace(
    post_pk: int,
    platform_id: str,
    adaptation: dict,
    native: dict,
    *,
    destination: str = "",
) -> bool:
    """Merge a metadata-only S9 editor decision into the shared agent-team memory."""
    platform_id = str(platform_id or "").strip().lower()
    if not platform_id:
        return False
    adaptation = adaptation if isinstance(adaptation, dict) else {}
    native = native if isinstance(native, dict) else {}
    event = {
        "role": "platform_editor",
        "platform": platform_id,
        "status": str(adaptation.get("status") or "unknown")[:48],
        "used_ai": bool(adaptation.get("used_ai")),
        "format": str(native.get("format") or "")[:100],
        "format_eligible": bool(native.get("eligible")),
        "target_type": str(native.get("target_type") or "")[:48],
        "destination": str(destination or "")[:120],
        "provider": str(adaptation.get("provider") or "")[:48],
        "model": str(adaptation.get("model") or "")[:100],
        "reason": redact_sensitive_text(adaptation.get("reason") or "", limit=320),
        "updated_at": datetime.now(UTC).isoformat(timespec="seconds"),
    }
    with session_scope() as session:
        post = session.get(PostRow, int(post_pk))
        if post is None:
            return False
        quality = dict(post.quality or {})
        team = dict(quality.get("agent_team") or {})
        edits = dict(team.get("platform_edits") or {})
        previous = edits.get(platform_id) if isinstance(edits.get(platform_id), dict) else {}
        previous_history = previous.get("history") if isinstance(previous.get("history"), list) else []
        history = [
            item for item in previous_history[-9:]
            if isinstance(item, dict)
        ]
        history.append(dict(event))
        event["history"] = history[-10:]
        edits[platform_id] = event
        team["platform_edits"] = edits
        team.setdefault("version", 1)
        quality["agent_team"] = team
        post.quality = quality
    return True


async def _reddit_preflight(
    payload: CrosspostPayload,
    submission: dict[str, Any],
) -> CrosspostResult | None:
    """Read the subreddit again immediately before an automatic submit.

    Returns ``None`` when the live rules still allow the post, otherwise the
    ``skipped`` result the caller must log instead of publishing. Nothing here can
    reach Reddit: the only network call is the read-only inspector, and every
    failure — rate limit, unreadable rules, a newly required flair, a vanished
    permission — ends as a skip with the reason recorded.

    The flair selected during scouting is passed in as the community's chosen
    template: ``validate_submission`` asks whether a required flair is actually
    set, and the fresh ``/about`` payload does not know what we intend to send.
    """
    from tgfarm.community_policy import assess_policy, policy_from_reddit, record_policy_snapshot
    from tgfarm.s9_growth.adapters import crosspost_retry_after_seconds
    from tgfarm.s9_growth.reddit_scout import (
        RedditScoutError,
        inspect_community,
        validate_submission,
    )

    subreddit = str(submission.get("subreddit") or "").strip()
    try:
        current = await inspect_community(subreddit)
        policy = policy_from_reddit(current, subreddit=subreddit)
        verdict = assess_policy(policy)
        await to_thread(record_policy_snapshot, policy, verdict)
        if not verdict.get("allow_publish"):
            raise RedditScoutError(
                "свежая перечитка правил не разрешила публикацию: "
                f"{verdict.get('reason') or 'unknown'}"
            )
        current["selected_flair"] = submission.get("flair") or {}
        problems = validate_submission(
            str(payload.title or ""),
            str(payload.text or ""),
            current,
        )
        if problems:
            raise RedditScoutError("; ".join(problems[:3]))
    except Exception as exc:  # noqa: BLE001 - no read may turn into a publish
        return CrosspostResult(
            platform="reddit",
            status="skipped",
            error=redact_sensitive_text(
                f"Reddit rules recheck before submit blocked delivery: {exc}", limit=300
            ),
            retry_after_seconds=crosspost_retry_after_seconds(exc) or 6 * 60 * 60,
        )
    payload.meta = {
        **(payload.meta or {}),
        "community_policy": policy.to_dict(),
        "community_policy_assessment": verdict,
    }
    return None


_publish_budget_seconds: ContextVar[float] = ContextVar("crosspost_publish_budget", default=60.0)
_publish_tasks: set[asyncio.Task] = set()

#: The optional AI adaptation gets at most this share of the per-delivery budget,
#: so a stalled LLM cannot consume the window the publish itself still needs.
AI_ADAPTATION_BUDGET_SHARE = 0.5


def _remaining_budget(deadline: float) -> float:
    return max(0.0, deadline - asyncio.get_running_loop().time())


async def _journal_cancelled_preparation(
    public_id: str, platform: str, attempt: int, budget_s: float
) -> None:
    """Resolve a claimed attempt when the batch stops before any publish request.

    No external action happened, so the outcome is a retryable ``failed``, not
    ``unknown``. Shielded like pipeline._journal: a second cancel while unwinding
    must not erase the row this handler exists to write.
    """
    result = CrosspostResult(
        platform=platform,
        status="failed",
        error=(
            f"Delivery cancelled during preparation ({budget_s:.0f}s budget); "
            "no publish request was made."
        ),
        retry_after_seconds=30 * 60,
    )
    try:
        await asyncio.shield(to_thread(log_result, public_id, result, attempt))
    except asyncio.CancelledError:
        pass


def _consume_publish_task(task: asyncio.Task) -> None:
    _publish_tasks.discard(task)
    if not task.cancelled():
        task.exception()


async def _publish_with_deadline(
    adapter: Any, payload: CrosspostPayload, *, timeout_s: float | None = None
) -> CrosspostResult:
    task = asyncio.create_task(adapter.publish(payload))
    # Retain abandoned sends until cleanup finishes without letting late outcomes rewrite the journal.
    _publish_tasks.add(task)
    task.add_done_callback(_consume_publish_task)
    budget = _publish_budget_seconds.get() if timeout_s is None else timeout_s
    try:
        done, _pending = await asyncio.wait({task}, timeout=budget)
    except asyncio.CancelledError:
        task.cancel()
        raise
    if not done:
        task.cancel()
        return CrosspostResult(
            platform=payload.platform,
            status="unknown",
            error="Publish deadline expired; reconcile the destination before retrying.",
        )
    return task.result()


async def crosspost_post(post_pk: int, platforms: list[str]) -> list[CrosspostResult]:
    from tgfarm.platforms import MANUAL_ONLY_AUTOMATION, is_platform_enabled

    # Defense in depth: neither a manual retry nor a future caller may bypass
    # the global switch or route a consent-required platform into background sends.
    platforms = [
        name for name in platforms
        if name in ADAPTERS
        and name not in MANUAL_ONLY_AUTOMATION
        and is_platform_enabled(name)
    ]
    if not platforms:
        return []

    settings = get_settings()
    delivery_budget = _publish_budget_seconds.get()
    post = await to_thread(_load_post, post_pk)
    if post is None:
        return []

    image_path = (
        await to_thread(primary_image_path, post_pk)
        if any(name in {"vk", "instagram", "pinterest", "odnoklassniki", "facebook"} for name in platforms)
        else None
    )
    wechat_cover_path = None
    if "wechat" in platforms:
        from tgfarm.s9_growth.adapters import primary_wechat_cover_path

        wechat_cover_path = await to_thread(primary_wechat_cover_path, post_pk)
    video_targets = {"youtube", "tiktok", "vk_clips", "instagram", "pinterest", "odnoklassniki", "facebook"}
    video_render_error = None
    video_requested = any(name in video_targets for name in platforms)
    video_path = (
        await to_thread(primary_video_path, post_pk)
        if video_requested
        else None
    )
    # Once the operator enables a live video publisher, produce an original
    # text-led short on demand. Dry-run never spends time rendering or invoking
    # FFmpeg. If rendering fails, each video target receives a clear permanent
    # result rather than silently publishing text as if it were a video.
    if video_requested and settings.live and not video_path:
        # Don't generate large files for a platform whose OAuth/credentials
        # haven't been configured yet. The target will remain a skipped delivery
        # until its connection is ready; rendering starts only when upload could run.
        video_adapter_ready = any(
            ADAPTERS.get(name) is not None and ADAPTERS[name].configured()
            for name in platforms
            if name in video_targets
        )
        if video_adapter_ready:
            try:
                from tgfarm.s11_video.renderer import render_post_short

                artifact = await to_thread(render_post_short, post.public_id)
                video_path = artifact.path
            except Exception as exc:  # noqa: BLE001 - fail the media stage transparently
                video_render_error = redact_sensitive_text(
                    f"{type(exc).__name__}: {exc}", limit=240
                ) or "video rendering failed"
                log.error("video render failed for post %s (%s)", post.public_id, type(exc).__name__)
    results: list[CrosspostResult] = []
    for name in platforms:
        adapter = ADAPTERS.get(name)
        if adapter is None:
            log.warning("unknown crosspost platform %s", name)
            continue
        # One deadline per destination covers selection, adaptation, the rules
        # recheck and the publish wait, so a slow preparation cannot spend the
        # window the publish needs and push the batch into the outer guard.
        deadline = asyncio.get_running_loop().time() + delivery_budget
        if await to_thread(already_done, post.public_id, name):
            continue
        if not adapter.configured():
            # Missing credentials are a durable state, not a new failure event
            # on every scheduler tick. Keep one skipped row until the adapter
            # becomes configured; then the normal claim path can resume.
            previous = await to_thread(latest_crosspost, post.public_id, name)
            results.append(CrosspostResult(platform=name, status="skipped"))
            if previous is None or previous.status != "skipped":
                await to_thread(log_result, post.public_id, results[-1])
            continue

        reddit_submission = None
        if name == "reddit" and settings.live:
            # Pick exactly one destination after reading its current community
            # rules and adapting the post. No fixed subreddit is required.
            from tgfarm.s9_growth.reddit_scout import (
                RedditScoutError,
                build_automatic_submission,
            )

            try:
                reddit_submission = await asyncio.wait_for(
                    build_automatic_submission(post.public_id),
                    timeout=_remaining_budget(deadline),
                )
            except TimeoutError:
                reddit_submission = {
                    "ok": False,
                    "reason": (
                        f"Community selection exceeded the {delivery_budget:.0f}s delivery "
                        "budget; no submit was made."
                    ),
                }
            except RedditScoutError as exc:
                reddit_submission = {
                    "ok": False,
                    "reason": f"Reddit community selection failed: {str(exc)[:220]}",
                }
            if not reddit_submission.get("ok"):
                previous = await to_thread(latest_crosspost, post.public_id, name)
                skipped = CrosspostResult(
                    platform=name,
                    status="skipped",
                    error=redact_sensitive_text(
                        reddit_submission.get("reason") or "No suitable Reddit community was found.",
                        limit=300,
                    ),
                    retry_after_seconds=6 * 60 * 60,
                )
                results.append(skipped)
                if previous is None or previous.status != "skipped":
                    await to_thread(log_result, post.public_id, skipped)
                try:
                    await to_thread(
                        record_platform_editor_trace,
                        post.id,
                        name,
                        {
                            "status": "special_workflow",
                            "used_ai": False,
                            "reason": skipped.error or "Не удалось выбрать подходящий subreddit.",
                        },
                        {
                            "format": "community_submission",
                            "eligible": False,
                            "target_type": "subreddit",
                        },
                    )
                except Exception as trace_exc:  # noqa: BLE001 - trace persistence must not block other destinations
                    log.warning(
                        "platform editor trace could not be saved for %s/%s (%s)",
                        post.public_id, name, type(trace_exc).__name__,
                    )
                continue

        attempt = await to_thread(begin_crosspost, post.public_id, name)
        if attempt is None:
            continue
        payload = build_payload(
            post,
            image_path=(
                wechat_cover_path if name == "wechat"
                else image_path if name in {"vk", "instagram", "pinterest", "odnoklassniki", "facebook"}
                else None
            ),
            video_path=video_path if name in video_targets else None,
        )
        from tgfarm.distribution import adapt_payload_for_platform

        payload = adapt_payload_for_platform(payload, name)
        payload.platform = name
        from tgfarm.platform_editorial import (
            adapt_payload_with_ai,
            choose_native_format,
            get_editorial_profile,
        )

        media_kinds = set()
        if payload.image_path:
            media_kinds.add("image")
        if payload.video_path:
            media_kinds.add("video")
        native = choose_native_format(
            name,
            media_kinds,
            content_chars=len(str(payload.title or "")) + len(str(payload.text or "")),
        )
        payload.meta = {
            **(payload.meta or {}),
            "post_public_id": post.public_id,
            "editorial_plan": {
                "format": native["format"],
                "eligible": native["eligible"],
                "reason": native["reason"],
                "target_type": get_editorial_profile(name)["target_type"],
            },
        }
        if not native["eligible"]:
            try:
                await to_thread(
                    record_platform_editor_trace,
                    post.id,
                    name,
                    {
                        "status": "blocked_missing_media",
                        "used_ai": False,
                        "reason": native["reason"],
                    },
                    {
                        **native,
                        "target_type": get_editorial_profile(name)["target_type"],
                    },
                )
            except Exception as trace_exc:  # noqa: BLE001 - trace persistence must not block delivery state
                log.warning(
                    "platform editor trace could not be saved for %s/%s (%s)",
                    post.public_id, name, type(trace_exc).__name__,
                )
            skipped = CrosspostResult(
                platform=name,
                status="skipped",
                error=redact_sensitive_text(native["reason"], limit=280),
                retry_after_seconds=6 * 60 * 60,
            )
            await to_thread(log_result, post.public_id, skipped, attempt)
            results.append(skipped)
            continue

        if name in {"reddit", "tiktok", "douyin"}:
            adaptation = {
                "status": "special_workflow",
                "used_ai": False,
                "reason": "Площадка использует отдельный workflow выбора цели или согласия.",
            }
        else:
            adaptation_timed_out = False
            try:
                adaptation_result = await asyncio.wait_for(
                    adapt_payload_with_ai(payload, allow_ai=settings.live),
                    timeout=min(
                        _remaining_budget(deadline),
                        delivery_budget * AI_ADAPTATION_BUDGET_SHARE,
                    ),
                )
            except TimeoutError:
                adaptation_timed_out = True
                adaptation_result = None
            except asyncio.CancelledError:
                await _journal_cancelled_preparation(
                    post.public_id, name, attempt, delivery_budget
                )
                raise
            adaptation = (
                dict(adaptation_result)
                if isinstance(adaptation_result, dict)
                else {
                    "status": "timeout_fallback" if adaptation_timed_out else "deterministic",
                    "used_ai": False,
                    "reason": (
                        (
                            f"AI adaptation exceeded its share of the {delivery_budget:.0f}s "
                            "delivery budget; kept the deterministic adaptation."
                        )
                        if adaptation_timed_out
                        else "Нативный редактор не вернул результат; сохранена базовая адаптация."
                    ),
                }
            )
            adaptation_meta = (payload.meta or {}).get("editorial_adaptation") or {}
            adaptation = {
                **adaptation,
                "provider": adaptation_meta.get("provider") or adaptation.get("provider") or "",
                "model": adaptation_meta.get("model") or adaptation.get("model") or "",
            }
            payload = adapt_payload_for_platform(payload, name)

        if name == "reddit" and reddit_submission:
            payload.title = reddit_submission["title"]
            payload.text = reddit_submission["body"]
            payload.meta = {
                **(payload.meta or {}),
                "subreddit": reddit_submission["subreddit"],
                "reddit_kind": reddit_submission.get("reddit_kind", "self"),
                # Forward the scout-selected flair (id + text) so the Reddit
                # adapter can send it; an unset flair is passed through empty.
                "flair": reddit_submission.get("flair") or {},
            }
        final_native = choose_native_format(
            name,
            media_kinds,
            content_chars=len(str(payload.title or "")) + len(str(payload.text or "")),
        )
        payload.meta = {
            **(payload.meta or {}),
            "editorial_plan": {
                "format": final_native["format"],
                "eligible": final_native["eligible"],
                "reason": final_native["reason"],
                "target_type": get_editorial_profile(name)["target_type"],
            },
        }
        destination = str(
            (reddit_submission or {}).get("subreddit") or ""
        ) if name == "reddit" else str(
            (payload.meta or {}).get("target_name")
            or (payload.meta or {}).get("destination")
            or ""
        )
        if not final_native["eligible"]:
            adaptation = {
                **adaptation,
                "status": "blocked_missing_media",
                "used_ai": False,
                "reason": final_native["reason"],
            }
        try:
            await to_thread(
                record_platform_editor_trace,
                post.id,
                name,
                adaptation,
                {
                    **final_native,
                    "target_type": get_editorial_profile(name)["target_type"],
                },
                destination=destination,
            )
        except Exception as trace_exc:  # noqa: BLE001 - trace persistence must not block delivery
            log.warning(
                "platform editor trace could not be saved for %s/%s (%s)",
                post.public_id, name, type(trace_exc).__name__,
            )
        if not final_native["eligible"]:
            skipped = CrosspostResult(
                platform=name,
                status="skipped",
                error=redact_sensitive_text(final_native["reason"], limit=280),
                retry_after_seconds=6 * 60 * 60,
            )
            await to_thread(log_result, post.public_id, skipped, attempt)
            results.append(skipped)
            continue
        if name in video_targets and video_render_error:
            payload.meta = {
                **(payload.meta or {}),
                "video_render_error": video_render_error,
            }
        publish_cancelled = False
        if settings.live:
            if name == "reddit" and reddit_submission:
                # Selection, tailoring and the first rules check all happened
                # before this attempt was claimed. An external action is
                # authorised by the rules as they are now, not as they were
                # twenty minutes ago, so the live facts are read again here.
                try:
                    blocked = await asyncio.wait_for(
                        _reddit_preflight(payload, reddit_submission),
                        timeout=_remaining_budget(deadline),
                    )
                except TimeoutError:
                    blocked = CrosspostResult(
                        platform=name,
                        status="skipped",
                        error=(
                            f"Rules recheck exceeded the {delivery_budget:.0f}s delivery "
                            "budget; no submit was made."
                        ),
                        retry_after_seconds=6 * 60 * 60,
                    )
                except asyncio.CancelledError:
                    await _journal_cancelled_preparation(
                        post.public_id, name, attempt, delivery_budget
                    )
                    raise
                if blocked is not None:
                    await to_thread(log_result, post.public_id, blocked, attempt)
                    results.append(blocked)
                    continue
            # Recheck the operator's switch after every awaited preparation and
            # immediately before the external side effect. The durable claim
            # makes this a terminal skipped attempt, not a reason to submit.
            if not is_platform_enabled(name):
                result = CrosspostResult(
                    platform=name,
                    status="skipped",
                    error="Destination was disabled before delivery; no request was sent.",
                )
                await to_thread(log_result, post.public_id, result, attempt)
                results.append(result)
                continue
            remaining = _remaining_budget(deadline)
            if remaining <= 0:
                # Preparation spent the whole window. Nothing was sent, so this
                # is a retryable failure, not an unknown publication.
                result = CrosspostResult(
                    platform=name,
                    status="failed",
                    error=(
                        f"Delivery budget ({delivery_budget:.0f}s) exhausted during "
                        "preparation; no publish request was made."
                    ),
                    retry_after_seconds=30 * 60,
                )
                await to_thread(log_result, post.public_id, result, attempt)
                results.append(result)
                continue
            try:
                result = await _publish_with_deadline(adapter, payload, timeout_s=remaining)
            except asyncio.CancelledError:
                publish_cancelled = True
                result = CrosspostResult(
                    platform=name,
                    status="unknown",
                    error="Publish await cancelled; reconcile the destination before retrying.",
                )
            except Exception as exc:  # noqa: BLE001 - leave a durable state after adapter faults
                from tgfarm.s9_growth.adapters import ambiguous_crosspost_error, crosspost_retry_after_seconds

                result = CrosspostResult(
                    platform=name,
                    status="unknown" if ambiguous_crosspost_error(exc) else "failed",
                    error=redact_sensitive_text(exc, limit=300),
                    retry_after_seconds=crosspost_retry_after_seconds(exc),
                )
        else:
            result = CrosspostResult(
                platform=name,
                status="dry_run",
                remote_id=uuid.uuid4().hex[:8],
            )
            log.info("[dry-run] crosspost %s -> %s", post.public_id, name)
        await to_thread(log_result, post.public_id, result, attempt)
        if publish_cancelled:
            raise asyncio.CancelledError
        results.append(result)
    return results


async def _run_crossposts_once(limit: int = 20) -> dict[str, int]:
    """Execute the deterministic editorial distribution plan.

    One best-fit post per automatic destination is selected per tick. The plan
    already accounts for each platform's 24-hour budget, minimum gap, enabled
    switch, configured credentials, age, topic fit and near-duplicate history.
    """
    settings = get_settings()
    empty = {
        "posted": 0,
        "scheduled": 0,
        "skipped": 0,
        "failed": 0,
        "permanent_failure": 0,
        "unknown": 0,
        "considered": 0,
    }
    if settings.mode == "off":
        return empty

    from tgfarm.distribution import build_distribution_plan

    with StageTimer("s9_crosspost") as timer:
        plan = await to_thread(
            build_distribution_plan,
            max_selected_per_platform=1,
        )
        # Group destinations by source post so one DB load/heartbeat/claim
        # handles multiple independent destination claims for the same post.
        by_post: dict[int, list[tuple[str, float]]] = {}
        for item in plan.get("platforms", []):
            for chosen in item.get("selected", []):
                by_post.setdefault(int(chosen["post_id"]), []).append(
                    (str(item["platform"]), float(chosen.get("score") or 0))
                )

        due = sorted(
            by_post.items(),
            key=lambda entry: (-max(score for _name, score in entry[1]), entry[0]),
        )
        max_targets = max(0, int(limit))
        posted = scheduled = skipped = failed = permanent_failure = unknown = considered = 0
        sent_targets = 0
        for post_pk, targets in due:
            if sent_targets >= max_targets:
                break
            # The UI toggle is checked again inside crosspost_post immediately
            # before the adapter call, protecting against a switch-off race.
            from tgfarm.platforms import MANUAL_ONLY_AUTOMATION

            available = [
                name for name, _score in sorted(targets, key=lambda value: -value[1])
                if name in ADAPTERS and name not in MANUAL_ONLY_AUTOMATION
            ][: max_targets - sent_targets]
            if not available:
                continue
            considered += len(available)
            outcomes = await crosspost_post(post_pk, available)
            sent_targets += len(outcomes)
            for result in outcomes:
                if result.status == "posted":
                    posted += 1
                elif result.status == "scheduled":
                    scheduled += 1
                elif result.status == "skipped":
                    skipped += 1
                elif result.status == "failed":
                    failed += 1
                elif result.status == "permanent":
                    permanent_failure += 1
                elif result.status == "unknown":
                    unknown += 1

        timer.items_in = sum(
            int(item.get("eligible_count") or 0)
            for item in plan.get("platforms", [])
            if item.get("automation") == "automatic"
        )
        timer.items_out = posted + scheduled

    log.info(
        "s9 editorial distribution: selected=%d posted=%d scheduled=%d skipped=%d failed=%d permanent=%d unknown=%d",
        considered,
        posted,
        scheduled,
        skipped,
        failed,
        permanent_failure,
        unknown,
    )
    return {
        "posted": posted,
        "scheduled": scheduled,
        "skipped": skipped,
        "failed": failed,
        "permanent_failure": permanent_failure,
        "unknown": unknown,
        "considered": considered,
    }

# Serialize the background crosspost tick against the full farm cycle.
_active_crosspost_task: asyncio.Task | None = None


async def run_crossposts(limit: int = 20) -> dict[str, int]:
    """Run one crosspost batch at a time, even when the full cycle and retry tick overlap."""
    global _active_crosspost_task

    current = asyncio.current_task()
    active = _active_crosspost_task
    if active is not None and active is not current and not active.done():
        log.info("s9: crosspost batch skipped because another batch is still running")
        return {
            "posted": 0,
            "skipped": 0,
            "failed": 0,
            "permanent_failure": 0,
            "unknown": 0,
            "considered": 0,
            "skipped_concurrent": 1,
        }

    outer_seconds = max(60, min(900, getattr(get_settings(), "cycle_timeout_min", 60) * 60))
    # Task-local sharing preserves two-argument callers and bounds only adapter awaits, not preparation or DB work.
    budget_token = _publish_budget_seconds.set(outer_seconds / max(1, int(limit)))
    if current is not None:
        _active_crosspost_task = current
    try:
        return await _run_crossposts_once(limit)
    finally:
        _publish_budget_seconds.reset(budget_token)
        if current is not None and _active_crosspost_task is current:
            _active_crosspost_task = None


# --------------------------------------------------------------- SEO articles
SEO_SYSTEM = """Ты — SEO-редактор. Из телеграм-поста напиши статью для vc.ru / Дзен.
Правила: 1200–2000 слов, подзаголовки, ноль воды, ноль выдумки — только то, что
есть в исходном материале. В конце — естественный переход к Telegram-каналу.
Ответ — ТОЛЬКО JSON: {"title": "...", "slug": "...", "body": "...", "excerpt": "..."}"""

SEO_OFFLINE = {
    "title": "",
    "slug": "",
    "body": "",
    "excerpt": "",
}


async def seo_article(post_pk: int) -> dict | None:
    """Expand one post into a long-form article for external search traffic."""
    from tgfarm.llm.client import get_llm

    post = await to_thread(_load_post, post_pk)
    if post is None:
        return None

    links = "\n".join(f"- {s.get('title')} :: {s.get('url')}" for s in (post.sources or [])[:3])
    prompt = (
        f"ПОСТ:\n{post.hook}\n{post.body}\n\nИСТОЧНИКИ:\n{links}\n\n"
        "Напиши статью. Обязательно упомяни канал в конце одним абзацем."
    )
    payload, response = await get_llm().complete_json(
        SEO_SYSTEM, prompt, max_tokens=4000, offline_fallback=SEO_OFFLINE
    )
    if response.provider == "offline" or not payload.get("body"):
        return None
    return payload


async def run(limit: int = 20) -> dict[str, int]:
    return await run_crossposts(limit=limit)


async def gather_all() -> asyncio.Task:  # pragma: no cover - convenience
    return asyncio.create_task(run_crossposts())

