"""VK wall metrics for published posts.

The farm publishes most of its volume to VK, but ``post_stats`` had no VK rows at
all: only Dzen (browser Studio) and Telegram were measured, so the learning layer
was blind to its main channel. ``wall.getById`` returns views, likes, comments and
reposts for up to a hundred posts per call, which is enough to keep the whole
recent feed measured without a per-post request.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
import re
from typing import Any

import httpx
from sqlalchemy import func, select

from tgfarm.core.logging import get_logger
from tgfarm.core.security import redact_sensitive_text
from tgfarm.core.settings import get_settings
from tgfarm.db.models import CrosspostLog, Post
from tgfarm.db.session import session_scope

log = get_logger(__name__)

API_URL = "https://api.vk.com/method/wall.getById"
API_VERSION = "5.199"
BATCH_SIZE = 50
_VK_WALL_RE = re.compile(r"https://vk\.com/wall(-?\d+)_([1-9]\d*)\Z")


def _owner_id(group_id: str) -> str:
    """Normalize a configured VK group id for legacy callers and diagnostics."""
    raw = str(group_id or "").strip()
    if not raw:
        return ""
    return raw if raw.startswith("-") else f"-{raw}"


def _receipt_identity(url: Any, remote_id: Any) -> tuple[str, str, str] | None:
    """Return ``(canonical_url, owner_id, post_id)`` for one VK receipt."""
    from tgfarm.s7_publish import _verified_material_url

    canonical = _verified_material_url("vk", url)
    if canonical is None:
        return None
    match = _VK_WALL_RE.fullmatch(canonical)
    if match is None:
        return None
    owner_id, post_id = match.groups()
    if str(remote_id or "").strip() != post_id:
        return None
    return canonical, owner_id, post_id


def _recent_vk_receipts(days: int = 14, limit: int = 100) -> tuple[list[tuple[str, str, str, str]], set[str]]:
    cutoff = datetime.now(UTC) - timedelta(days=max(1, days))
    with session_scope() as session:
        all_rows = session.execute(
            select(CrosspostLog).join(Post, Post.public_id == CrosspostLog.post_public_id).where(
                CrosspostLog.platform == "vk",
                CrosspostLog.status == "posted",
                CrosspostLog.remote_id.isnot(None),
                CrosspostLog.url.isnot(None),
                Post.status == "published",
            )
        ).scalars().all()
        global_owners: dict[str, set[str]] = {}
        for row in all_rows:
            identity = _receipt_identity(row.url, row.remote_id)
            if identity is not None:
                global_owners.setdefault(identity[0], set()).add(row.post_public_id)
        rows = session.execute(
            select(CrosspostLog).join(
                Post, Post.public_id == CrosspostLog.post_public_id,
            ).where(
                CrosspostLog.platform == "vk",
                CrosspostLog.status == "posted",
                CrosspostLog.remote_id.isnot(None),
                CrosspostLog.url.isnot(None),
                CrosspostLog.created_at >= cutoff,
                Post.status == "published",
            ).order_by(CrosspostLog.created_at.desc(), CrosspostLog.id.desc())
            .limit(max(1, limit) * 4)
        ).scalars().all()
        candidates: dict[str, tuple[str, str, str, str]] = {}
        for row in rows:
            identity = _receipt_identity(row.url, row.remote_id)
            if identity is None:
                continue
            canonical, owner_id, post_id = identity
            candidates.setdefault(row.post_public_id, (row.post_public_id, canonical, owner_id, post_id))
        conflicts = {material for material, public_ids in global_owners.items() if len(public_ids) > 1}
        receipts = list(candidates.values())
        return receipts[: max(1, limit)], conflicts


def recent_vk_posts(days: int = 14, limit: int = 100) -> list[tuple[str, str]]:
    """``(post_public_id, remote_id)`` for recently posted VK wall items.

    Remote ids come from the crosspost log: the publisher stores the wall post id
    ('406', with the group wall id in the url), not a Telegram message id.
    """
    receipts, _conflicts = _recent_vk_receipts(days=days, limit=limit)
    return [(public_id, post_id) for public_id, _url, _owner, post_id in receipts]


def attributable_vk_posts() -> int:
    """The whole VK backlog: every posted publication that carries a wall id.

    This is deliberately *not* filtered by the sampling window. Live data
    (2026-12-11) has 676 posted VK rows with a wall id, but the newest is
    2026-11-17 - the wall has been idle longer than the 14-day scan. Filtering
    this count by the same cutoff made an empty window answer 0 and read as
    "nothing to measure" when the truth was "676 to measure, none inside the
    window". ``recent_vk_posts`` reports what the scan saw; this reports what is
    there to see.
    """
    with session_scope() as session:
        return int(
            session.execute(
                select(func.count(func.distinct(CrosspostLog.post_public_id))).where(
                    CrosspostLog.platform == "vk",
                    CrosspostLog.status == "posted",
                    CrosspostLog.remote_id.isnot(None),
                    CrosspostLog.remote_id != "",
                )
            ).scalar_one()
            or 0
        )


def _empty_window_reason(days: int, attributable: int) -> str:
    """Say whether an empty window means "nothing" or "measured 0 of many".

    ``attributable`` is the whole backlog, not the window, so the two cases are
    distinguishable: a farm that never posted to VK vs a wall that went idle
    with hundreds of unmeasured publications still sitting in the log.
    """
    if attributable:
        return (
            f"за последние {days} дней нет опубликованных записей ВК с remote id; "
            f"измерено 0 из {attributable} сопоставимых публикаций в базе "
            f"(окно {days} дн. пустое, хвост не бэкфилится)"
        )
    return (
        f"за последние {days} дней нет опубликованных записей ВК с remote id "
        f"и в базе нет сопоставимых публикаций: нечего измерять"
    )


def _items(payload: Any) -> list[dict[str, Any]]:
    """Normalise ``wall.getById`` across response shapes (list or items wrapper)."""
    body = payload.get("response") if isinstance(payload, dict) else payload
    if isinstance(body, dict):
        body = body.get("items")
    if not isinstance(body, list):
        return []
    return [item for item in body if isinstance(item, dict)]


async def _fetch(items_ids: list[str], *, token: str, timeout: float = 20.0) -> list[dict[str, Any]]:
    params = {
        "posts": ",".join(items_ids),
        "access_token": token,
        "v": API_VERSION,
        "extended": "0",
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        response = await client.get(API_URL, params=params)
    if response.status_code != 200:
        raise RuntimeError(f"vk wall.getById HTTP {response.status_code}")
    payload = response.json()
    if isinstance(payload, dict) and payload.get("error"):
        code = payload["error"].get("error_code")
        raise RuntimeError(f"vk wall.getById error {code}")
    return _items(payload)


def _metric(item: dict[str, Any], key: str) -> int:
    block = item.get(key)
    if isinstance(block, dict):
        return int(block.get("count") or 0)
    if isinstance(block, int):
        return block
    return 0


async def collect_and_record(*, days: int = 14, limit: int = 100) -> dict[str, Any]:
    """Read VK metrics for recent posts and append one snapshot per post.

    ``status`` is one of ``blocked`` (a precondition is missing or VK rejects
    the token), ``collected`` (at least one snapshot written), ``failed`` (fetch
    errors and no snapshots written) or ``empty`` (nothing to fetch or a successful
    read with nothing to write). ``reason`` explains zero-snapshot outcomes so an
    operator never has to guess whether zero means failure.
    """
    settings = get_settings()
    # A user token is the only supported reader for wall metrics: group tokens
    # are rejected by VK with error 27. The publisher token (wall,photos,groups,
    # offline) works for posting but must not be assumed to be a user token.
    token = str(getattr(settings, "vk_user_token", "") or "").strip()
    if not getattr(settings, "live", False):
        return {
            "status": "blocked",
            "checked": 0,
            "saved": 0,
            "reason": "режим не live: метрики ВК не собираются",
            "skipped": "vk metrics are only collected in live mode",
        }
    if not token:
        missing = ", ".join(
            name
            for name, present in (("VK_USER_TOKEN", bool(token)),)
            if not present
        )
        return {
            "status": "blocked",
            "checked": 0,
            "saved": 0,
            "reason": f"нужен {missing}: групповой токен ВК читает wall.getById с ошибкой 27",
            "skipped": "vk metrics need VK_USER_TOKEN (a user token with the wall scope)",
        }

    receipts, receipt_conflicts = _recent_vk_receipts(days=days, limit=limit)
    attributable = attributable_vk_posts()
    scanned = len(receipts)
    if not receipts:
        return {
            "status": "empty",
            "checked": 0,
            "saved": 0,
            "scanned": 0,
            "attributable": attributable,
            "window_days": days,
            "reason": _empty_window_reason(days, attributable),
            "skipped": "no recent vk publications",
        }
    by_wall_id = {
        f"{owner_id}_{post_id}": (public_id, canonical, owner_id, post_id)
        for public_id, canonical, owner_id, post_id in receipts
    }
    wall_ids = list(by_wall_id)
    observed_at = datetime.now(UTC)
    observed_day = observed_at.date().isoformat()
    saved = 0
    observed = 0
    checked = 0
    unattributed = 0
    errors: list[str] = []
    for start in range(0, len(wall_ids), BATCH_SIZE):
        chunk = wall_ids[start : start + BATCH_SIZE]
        try:
            items = await _fetch(chunk, token=token)
        except Exception as exc:  # noqa: BLE001 - metrics must not break the cycle
            message = str(exc)
            errors.append(f"{type(exc).__name__}: {redact_sensitive_text(exc, limit=120)}")
            if "error 27" in message:
                return {
                    "status": "collected" if saved else "blocked",
                    "checked": checked,
                    "saved": saved,
                    "scanned": scanned,
                    "unattributed": unattributed,
                    "attributable": attributable,
                    "window_days": days,
                    "planned": len(wall_ids),
                    "errors": errors,
                    "reason": (
                        "ВК отклонил токен ошибкой 27: wall.getById читается только "
                        "пользовательским токеном (VK_USER_TOKEN), групповой не может"
                    ),
                    "skipped": (
                        "vk rejected the token with error 27: wall metrics need a "
                        "user token (VK_USER_TOKEN), a group token cannot read them"
                    ),
                }
            continue
        for item in items:
            checked += 1
            raw_id = str(item.get("id") or "")
            try:
                response_owner = str(int(item.get("owner_id")))
            except (TypeError, ValueError):
                response_owner = ""
            material = by_wall_id.get(f"{response_owner}_{raw_id}")
            if material is None:
                # The wall answered with a post we do not own the id of. Guessing
                # from the text would attach someone else's numbers to our post.
                unattributed += 1
                continue
            public_id, material_key, owner_id, post_id = material
            if material_key in receipt_conflicts:
                unattributed += 1
                continue
            from tgfarm.s8_analytics import record_known_post_stat

            outcome = record_known_post_stat(
                public_id, platform="vk", collector="vk_wall_v1",
                material_key=material_key, observed_day=observed_day, observed_at=observed_at,
                views=_metric(item, "views"), reactions=_metric(item, "likes"),
                comments=_metric(item, "comments"), forwards=_metric(item, "reposts"),
            )
            if outcome == "saved":
                saved += 1
                observed += 1
            elif outcome == "unchanged":
                observed += 1
            elif outcome in {"conflict", "invalid_day", "missing", "unpublished"}:
                unattributed += 1
    if errors:
        log.warning("s8: vk metrics partially failed: %s", "; ".join(errors[:3]))
    log.info("s8: vk metrics checked=%d saved=%d unattributed=%d", checked, saved, unattributed)
    payload: dict[str, Any] = {
        "status": "collected" if observed else ("failed" if errors else "empty"),
        "checked": checked,
        "saved": saved,
        "observed": observed,
        "scanned": scanned,
        "unattributed": unattributed,
        "attributable": attributable,
        "window_days": days,
        "planned": len(wall_ids),
        "errors": errors,
    }
    if not saved:
        if errors:
            payload["reason"] = (
                f"сбор метрик ВК не выполнился: {'; '.join(errors[:3])}; снимков не записано"
            )
        else:
            payload["reason"] = (
                f"ВК вернул {checked} записей, из них {unattributed} не сопоставлены с "
                f"нашими публикациями; снимков не записано"
            )
    return payload


__all__ = ["attributable_vk_posts", "collect_and_record", "recent_vk_posts"]
