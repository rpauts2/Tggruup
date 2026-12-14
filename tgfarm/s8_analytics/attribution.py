"""W24-M: can collected statistics actually be tied back to publications?

Two measured facts motivate this module (live DB, read-only, 2026-11-0x):
``post_stats`` stopped growing while publishing continued, and every Telegram
publish row has ``tg_message_id IS NULL`` — so whatever is collected cannot be
joined back to whatever was published. This module makes that gap *computable*
instead of papering over it.

The collector reality this must match (do not invent a schema):

* Telegram — known observations bind a stored material identity to the persisted
  Post chat/message pair, even if its channel platform later changes. All-NULL
  legacy observations retain channel-based UNKNOWN reporting. A published post
  without ``tg_message_id`` is *unknowable* to the Telegram collector.
* Crosspost platforms — ``crosspost_logs`` with ``status == "posted"`` carry
  the external id in ``remote_id``; that is the key the Dzen collector
  (``dzen_web.record_publication_metrics``) matches on, and Reddit/Telegraph
  snapshot tables reference ``crosspost_log_id`` directly.

Honesty rule (the pattern the project already applies elsewhere): a missing
measurement is reported as ``None``/absent, never as ``0``. Coverage is
``None`` when the denominator is empty — "we have no publications here" is not
the same claim as "none of them were measured".
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from tgfarm.db.models import (
    Channel,
    CrosspostLog,
    Post,
    PostStat,
    RedditMetricSnapshot,
    TelegraphMetricSnapshot,
)
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics.formats import _verified_material_url
from tgfarm.s8_analytics.measurement_provenance import (
    PROVENANCE_VERSION, classify_snapshot, select_latest_snapshots,
)

TELEGRAM = "telegram"


def _ratio(numerator: int, denominator: int) -> float | None:
    return round(numerator / denominator, 4) if denominator else None


def _bound_metric_rows(session: Any) -> tuple[list[PostStat], dict[tuple[str, str], set[str]], set[tuple[str, str]], dict[int, Post]]:
    """Global owner claims and bound whole rows; no window can hide conflicts."""
    from tgfarm.s8_analytics import _telegram_material

    posts = list(session.scalars(select(Post)).all())
    post_by_id = {int(post.id): post for post in posts}
    post_by_public = {str(post.public_id): post for post in posts}
    owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    published: set[tuple[str, str]] = set()
    for post in posts:
        material = _telegram_material(post)
        if material is not None:
            key = ("telegram", material)
            owners[key].add(str(post.public_id))
            if post.status == "published":
                published.add(key)
    for platform, public_id, url in session.execute(select(
        CrosspostLog.platform, CrosspostLog.post_public_id, CrosspostLog.url,
    ).where(CrosspostLog.status == "posted", CrosspostLog.platform.in_(("dzen", "vk")))):
        material = _verified_material_url(platform, url)
        if material is not None:
            key = (platform, material)
            owners[key].add(str(public_id))
            published.add(key)
    all_stats = list(session.scalars(select(PostStat)).all())
    known = [row for row in all_stats if classify_snapshot(row).kind == "known"]
    stat_owners: dict[tuple[str, str], set[int]] = defaultdict(set)
    for row in known:
        stat_owners[(row.platform, row.material_key)].add(int(row.post_id))
    bound = []
    for row in select_latest_snapshots(known):
        key = (row.platform, row.material_key)
        post = post_by_id.get(int(row.post_id))
        if (
            key in published and post is not None and post.status == "published"
            and owners.get(key) == {str(post.public_id)}
            and stat_owners.get(key) == {int(post.id)}
        ):
            bound.append(row)
    return bound, owners, published, post_by_id


def load_metric_provenance(session: Any) -> dict[str, Any]:
    """Classify every PostStat and measure material-bound trusted coverage.

    Raw rows have exactly one class: known stored identity, all-NULL legacy, or
    invalid. Legacy platform buckets use the owning Channel setting only as an
    explicitly UNKNOWN inference. Known material coverage uses stored platform,
    canonical published receipts, global receipt/stat owner checks, and one whole
    latest snapshot per material. Conflicts stay in the denominator and never
    increase the numerator. An orphan receipt likewise stays visible in that
    denominator but cannot be measured. This function is read-only.
    """
    from collections import defaultdict

    from tgfarm.tg_sync import real_tg_chat_id

    stats = list(session.scalars(select(PostStat)).all())
    posts = list(session.scalars(select(Post)).all())
    post_by_id = {int(post.id): post for post in posts}
    post_by_public_id = {str(post.public_id): post for post in posts}
    channel_ids = sorted({post.channel_id for post in posts})
    channels = {}
    for start in range(0, len(channel_ids), 500):
        channels.update(session.execute(
            select(Channel.id, Channel.platform).where(Channel.id.in_(channel_ids[start:start + 500]))
        ).all())

    counts: dict[str, dict[str, Any]] = defaultdict(lambda: {
        "known": 0, "legacy_inferred": 0, "known_posts": set(),
        "legacy_posts": set(), "known_signal_posts": set(),
        "legacy_signal_posts": set(), "last_known_at": None,
        "last_legacy_at": None,
    })
    known_rows: list[PostStat] = []
    legacy_by_post: dict[int, PostStat] = {}
    known_total = legacy_total = invalid_total = orphan_total = 0
    for row in stats:
        kind = classify_snapshot(row).kind
        post = post_by_id.get(int(row.post_id)) if isinstance(row.post_id, int) else None
        if post is None:
            orphan_total += 1
        if kind == "known":
            known_total += 1
            known_rows.append(row)
            bucket = counts[str(row.platform).lower()]
            bucket["known"] += 1
            bucket["known_posts"].add(int(row.post_id))
            if row.collected_at is not None and (
                bucket["last_known_at"] is None or row.collected_at > bucket["last_known_at"]
            ):
                bucket["last_known_at"] = row.collected_at
        elif kind == "legacy":
            legacy_total += 1
            if post is None:
                continue
            platform = str(channels.get(post.channel_id) or "").strip().lower()
            if not platform:
                continue
            bucket = counts[platform]
            bucket["legacy_inferred"] += 1
            bucket["legacy_posts"].add(int(row.post_id))
            previous = legacy_by_post.get(int(row.post_id))
            if previous is None or (
                _aware(row.collected_at) or datetime.min.replace(tzinfo=UTC), int(row.id)
            ) > (
                _aware(previous.collected_at) or datetime.min.replace(tzinfo=UTC), int(previous.id)
            ):
                legacy_by_post[int(row.post_id)] = row
            if row.collected_at is not None and (
                bucket["last_legacy_at"] is None or row.collected_at > bucket["last_legacy_at"]
            ):
                bucket["last_legacy_at"] = row.collected_at
        else:
            invalid_total += 1

    def has_signal(row: PostStat) -> bool:
        return any(int(getattr(row, name, 0) or 0) > 0 for name in (
            "impressions", "opens", "views", "reactions", "comments", "forwards",
        ))

    selected_known = select_latest_snapshots(known_rows)
    for row in selected_known:
        if has_signal(row):
            counts[str(row.platform).lower()]["known_signal_posts"].add(int(row.post_id))
    for row in legacy_by_post.values():
        post = post_by_id.get(int(row.post_id))
        if post is not None and has_signal(row):
            platform = str(channels.get(post.channel_id) or "").strip().lower()
            if platform:
                counts[platform]["legacy_signal_posts"].add(int(row.post_id))

    # A key maps to receipt owners, never to today's mutable channel setting.
    receipt_owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    published_keys: set[tuple[str, str]] = set()
    for post in posts:
        chat_id = real_tg_chat_id(post.tg_chat_id)
        message_id = post.tg_message_id
        if chat_id is not None and isinstance(message_id, int) and not isinstance(message_id, bool) and message_id > 0:
            key = ("telegram", f"tg:{chat_id}:{message_id}")
            receipt_owners[key].add(str(post.public_id))
            if post.status == "published":
                published_keys.add(key)
    for platform, public_id, url in session.execute(
        select(CrosspostLog.platform, CrosspostLog.post_public_id, CrosspostLog.url).where(
            CrosspostLog.status == "posted", CrosspostLog.platform.in_(("dzen", "vk"))
        )
    ).all():
        material = _verified_material_url(str(platform).lower(), url)
        if material is not None:
            key = (str(platform).lower(), material)
            receipt_owners[key].add(str(public_id))
            published_keys.add(key)

    stat_owners: dict[tuple[str, str], set[int]] = defaultdict(set)
    stats_for_material: dict[tuple[str, str], list[PostStat]] = defaultdict(list)
    for row in known_rows:
        key = (str(row.platform).lower(), str(row.material_key))
        stat_owners[key].add(int(row.post_id))
        stats_for_material[key].append(row)
    material_keys = published_keys
    trusted_rows: list[PostStat] = []
    conflict_keys: dict[str, set[str]] = defaultdict(set)
    for key in material_keys:
        platform, material = key
        receipt_claims = receipt_owners[key]
        measurement_claims = stat_owners.get(key, set())
        owners_conflict = len(receipt_claims) > 1 or len(measurement_claims) > 1
        owner = next(iter(receipt_claims)) if len(receipt_claims) == 1 else None
        owner_post = post_by_public_id.get(owner) if owner is not None else None
        if owners_conflict:
            conflict_keys[platform].add(material)
        if owner_post is None or owner_post.status != "published" or owners_conflict:
            continue
        if measurement_claims and measurement_claims != {int(owner_post.id)}:
            conflict_keys[platform].add(material)
            continue
        latest = select_latest_snapshots(stats_for_material.get(key, ()))
        if latest and int(latest[0].post_id) == int(owner_post.id):
            trusted_rows.append(latest[0])

    trusted_by_platform: dict[str, list[PostStat]] = defaultdict(list)
    for row in trusted_rows:
        trusted_by_platform[str(row.platform).lower()].append(row)
    platforms = set(counts) | {platform for platform, _material in material_keys}
    platform_reports: dict[str, dict[str, Any]] = {}
    for platform in sorted(platforms):
        bucket = counts[platform]
        trusted = trusted_by_platform.get(platform, [])
        materials = {material for candidate, material in material_keys if candidate == platform}
        known_latest = [row for row in selected_known if str(row.platform).lower() == platform]
        latest_known = max((row.collected_at for row in known_latest if row.collected_at), default=None)
        latest_trusted = max((row.collected_at for row in trusted if row.collected_at), default=None)
        platform_reports[platform] = {
            "known": bucket["known"],
            "legacy_inferred": bucket["legacy_inferred"],
            "inferred_origin": "Channel.platform: UNKNOWN" if bucket["legacy_inferred"] else None,
            "evidence": "UNKNOWN" if bucket["legacy_inferred"] else "CODE_VERIFIED",
            "known_posts": len(bucket["known_posts"]),
            "legacy_posts": len(bucket["legacy_posts"]),
            "measured_posts": len(bucket["known_posts"] | bucket["legacy_posts"]),
            "measured_with_signal": len(bucket["known_signal_posts"] | bucket["legacy_signal_posts"]),
            "last_known_at": _aware(latest_known).isoformat() if latest_known else None,
            "last_legacy_at": _aware(bucket["last_legacy_at"]).isoformat() if bucket["last_legacy_at"] else None,
            "last_trusted_at": _aware(latest_trusted).isoformat() if latest_trusted else None,
            "published_materials": len(materials),
            "conflicting_materials": len(conflict_keys.get(platform, set())),
            "trusted_measured": len(trusted),
            "trusted_with_signal": sum(1 for row in trusted if has_signal(row)),
            "trusted_coverage": _ratio(len(trusted), len(materials)),
        }
    return {
        "version": PROVENANCE_VERSION, "evidence": "CODE_VERIFIED",
        "scope": "all_history",
        "snapshots_total": len(stats), "known": known_total, "legacy": legacy_total,
        "invalid": invalid_total, "orphan_snapshots": orphan_total,
        "platforms": platform_reports,
    }


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)

# Crosspost platforms whose collectors we know how to join back to a
# crosspost_logs row. Anything else can only ever report with_stats == 0.
_CROSSPOST_MEASUREMENTS: dict[str, str] = {
    "dzen": "post_stats_via_post",
    "reddit": "crosspost_log_id",
    "telegraph": "crosspost_log_id",
}


@dataclass(frozen=True)
class PublicationRef:
    """One publication as the attribution problem sees it.

    ``key`` is the join target a collector would have to hit (``"tg:<post_id>"``
    or ``"cp:<log_id>"``); ``has_external_id`` says whether the external
    identifier that collector needs exists at all.
    """

    platform: str
    key: str
    has_external_id: bool


@dataclass(frozen=True)
class Measurement:
    """One collected stat row, addressed by the publication key it matches."""

    key: str
    collected_at: datetime | None
    trusted: bool | None = None


def summarize_attribution(
    refs: Iterable[PublicationRef],
    measurements: Iterable[Measurement],
    *,
    platforms: Iterable[str] = (),
) -> dict:
    """Pure, offline aggregation of attribution coverage per platform.

    Returns ``{"platforms": {...}, "orphan_measurements": N}``. Per platform:

    * ``publications`` — rows that were published on it,
    * ``with_external_id`` — the subset a collector could address at all,
    * ``unknowable`` — publications without that id (never folded into 0),
    * ``with_stats`` — publications a measurement actually matched,
    * ``coverage`` — ``with_stats / publications`` or ``None`` when there are
      no publications (empty denominator is unknown, not zero),
    * ``share_unknowable`` — same None rule,
    * ``last_measurement_at`` — ISO timestamp or ``None`` when nothing was
      ever collected for the platform.

    ``platforms`` forces extra buckets into the output even when they have no
    publications; such a bucket carries ``coverage = None``, which is exactly
    the honesty rule: "we have nothing here" is not "0 % measured".
    Measurements whose key matches no publication are counted once, globally,
    as ``orphan_measurements`` — they inflate nobody's coverage.
    """
    refs = list(refs)
    by_platform: dict[str, list[PublicationRef]] = defaultdict(list)
    key_to_platform: dict[str, str] = {}
    for ref in refs:
        by_platform[ref.platform].append(ref)
        key_to_platform[ref.key] = ref.platform
    for extra in platforms:
        by_platform.setdefault(extra, [])

    measured_keys: dict[str, datetime | None] = {}
    trusted_keys: set[str] = set()
    orphans = 0
    for m in measurements:
        if m.key in key_to_platform:
            prior = measured_keys.get(m.key)
            if m.collected_at is not None and (prior is None or m.collected_at > prior):
                measured_keys[m.key] = m.collected_at
            if m.trusted is True:
                trusted_keys.add(m.key)
        else:
            orphans += 1

    platforms: dict[str, dict] = {}
    for platform, rows in sorted(by_platform.items()):
        publications = len(rows)
        with_external_id = sum(1 for r in rows if r.has_external_id)
        with_stats = sum(1 for r in rows if r.key in measured_keys)
        stamps = [measured_keys[r.key] for r in rows if measured_keys.get(r.key)]
        coverage = round(with_stats / publications, 4) if publications else None
        share_unknowable = (
            round((publications - with_external_id) / publications, 4) if publications else None
        )
        platforms[platform] = {
            "publications": publications,
            "with_external_id": with_external_id,
            "with_stats": with_stats,
            "unknowable": publications - with_external_id,
            "coverage": coverage,
            "trusted_coverage": (
                round(sum(1 for r in rows if r.key in trusted_keys) / publications, 4)
                if publications else None
            ),
            "share_unknowable": share_unknowable,
            "last_measurement_at": max(stamps).isoformat() if stamps else None,
        }

    return {"platforms": platforms, "orphan_measurements": orphans}


def _tg_key(post_id: int) -> str:
    return f"tg:{post_id}"


def _cp_key(log_id: int) -> str:
    return f"cp:{log_id}"


def collect_refs_and_measurements(
    *,
    days: int = 30,
    channel_ids: Sequence[str] | None = None,
    cutoff: datetime | None = None,
) -> tuple[list[PublicationRef], list[Measurement]]:
    """Read-only load of publications and measurements from the farm database.

    ``channel_ids`` scopes the Telegram side so an operator (or a test) can
    look at one fleet slice without importing the whole history.
    """
    if cutoff is None:
        cutoff = datetime.now(UTC) - timedelta(days=max(1, days))

    refs: list[PublicationRef] = []
    measurements: list[Measurement] = []
    with session_scope() as session:
        bound, _owners, _published, _posts = _bound_metric_rows(session)
        known_telegram_posts = {int(row.post_id) for row in bound if row.platform == TELEGRAM}
        tg_stmt = (
            select(Post)
            .join(Channel, Channel.id == Post.channel_id)
            .where(
                Channel.platform == TELEGRAM,
                Post.status == "published", Post.published_at.isnot(None), Post.published_at >= cutoff,
            )
        )
        if channel_ids is not None:
            tg_stmt = tg_stmt.where(Post.channel_id.in_(list(channel_ids)))
        tg_posts = list(session.execute(tg_stmt).scalars().all())
        existing_ids = {int(post.id) for post in tg_posts}
        for post_id in sorted(known_telegram_posts - existing_ids):
            post = _posts[post_id]
            if (post.status == "published" and _aware(post.published_at) is not None
                    and _aware(post.published_at) >= _aware(cutoff)
                    and (channel_ids is None or post.channel_id in channel_ids)):
                tg_posts.append(post)
        for p in tg_posts:
            refs.append(
                PublicationRef(
                    platform=TELEGRAM,
                    key=_tg_key(p.id),
                    has_external_id=p.tg_message_id is not None,
                )
            )

        # Every Telegram stat is loaded, not only those matching an in-window post:
        # a stat that addresses no current publication is the fact this module
        # exists to report (the W24-M measured case: collection stopped while
        # publishing continued), so it must land in orphan_measurements. VK/Dzen
        # also write post_stats; their snapshots cannot invent Telegram keys.
        stats = session.execute(
            select(PostStat)
            .join(Post, Post.id == PostStat.post_id)
            .join(Channel, Channel.id == Post.channel_id)
            .where(Channel.platform == TELEGRAM)
        ).scalars().all()
        for stat in stats:
            kind = classify_snapshot(stat).kind
            if kind == "legacy":
                measurements.append(Measurement(
                    _tg_key(stat.post_id), stat.collected_at,
                    trusted=None,
                ))
        for stat in bound:
            if stat.platform == TELEGRAM:
                measurements.append(Measurement(_tg_key(stat.post_id), stat.collected_at, trusted=True))

        raw_cp_logs = list(
            session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.status == "posted",
                    CrosspostLog.created_at >= cutoff,
                )
            ).scalars().all()
        )
        # Identity and ownership are evaluated within this report's posted
        # receipt window. S7's validator canonicalizes /a, /b and /media aliases
        # to one article URL; remote_id alone is not publication evidence.
        dzen_materials: dict[str, list[CrosspostLog]] = defaultdict(list)
        vk_materials: dict[str, list[CrosspostLog]] = defaultdict(list)
        cp_logs = []
        for log in sorted(raw_cp_logs, key=lambda row: row.id):
            if log.platform == TELEGRAM:
                # This receipt refers to the primary Post counted above.
                continue
            if log.platform == "dzen":
                material = _verified_material_url("dzen", log.url)
                if material is not None:
                    dzen_materials[material].append(log)
            elif log.platform == "vk" and _verified_material_url("vk", log.url) is not None:
                vk_materials[_verified_material_url("vk", log.url)].append(log)
            else:
                cp_logs.append(log)
        for receipts in vk_materials.values():
            cp_logs.append(receipts[0])

        materials_by_owner: dict[str, set[str]] = defaultdict(set)
        for material, receipts in dzen_materials.items():
            for log in receipts:
                materials_by_owner[log.post_public_id].add(material)

        dzen_public_ids: dict[str, int] = {}
        dzen_material_by_id: dict[int, str] = {}
        dzen_external_ids: dict[int, bool] = {}
        for receipts in dzen_materials.values():
            canonical = receipts[0]  # smallest persisted id, independent of query order/time
            cp_logs.append(canonical)
            dzen_material_by_id[int(canonical.id)] = _verified_material_url("dzen", canonical.url)
            dzen_external_ids[canonical.id] = any(bool(log.remote_id) for log in receipts)
            owners = {log.post_public_id for log in receipts}
            # A shared snapshot cannot identify which material it measures.
            # Missing ownership is ambiguity too, even beside a known owner.
            if len(owners) == 1:
                owner = next(iter(owners))
                if owner and owner.strip() and len(materials_by_owner[owner]) == 1:
                    dzen_public_ids[owner] = canonical.id

        for log in sorted(cp_logs, key=lambda row: row.id):
            refs.append(
                PublicationRef(
                    platform=log.platform or "unknown",
                    key=_cp_key(log.id),
                    has_external_id=dzen_external_ids.get(log.id, bool(log.remote_id)),
                )
            )

        # Known rows address their exact receipt material, independently of the
        # owning post's primary channel and of other materials by that owner.
        bound_by_material = {(row.platform, row.material_key): row for row in bound}
        for log in cp_logs:
            material = _verified_material_url(log.platform, log.url)
            stat = bound_by_material.get((log.platform, material))
            owner = _posts.get(int(stat.post_id)) if stat is not None else None
            if owner is not None and str(owner.public_id) == str(log.post_public_id):
                measurements.append(Measurement(_cp_key(log.id), stat.collected_at, trusted=True))

        # Retain the legacy PostStat join only for unambiguous material/owner
        # pairs. Only all-NULL rows use this compatibility path; their historical
        # collector and platform remain UNKNOWN.
        if dzen_public_ids:
            rows = session.execute(
                select(Post.public_id, PostStat)
                .join(PostStat, PostStat.post_id == Post.id)
                .join(Channel, Channel.id == Post.channel_id)
                .where(Post.public_id.in_(list(dzen_public_ids)))
            ).all()
            for public_id, stat in rows:
                log_id = dzen_public_ids.get(public_id)
                kind = classify_snapshot(stat).kind
                owner_platform = session.execute(
                    select(Channel.platform).join(Post, Post.channel_id == Channel.id)
                    .where(Post.public_id == public_id)
                ).scalar_one_or_none()
                if log_id is not None and (
                    kind == "legacy" and str(owner_platform or "").lower() == "dzen"
                ):
                    measurements.append(Measurement(
                        _cp_key(log_id), stat.collected_at,
                        trusted=True if kind == "known" else None,
                    ))

        for snapshot in session.execute(select(RedditMetricSnapshot)).scalars():
            measurements.append(Measurement(_cp_key(snapshot.crosspost_log_id), snapshot.collected_at, trusted=False))
        for snapshot in session.execute(select(TelegraphMetricSnapshot)).scalars():
            measurements.append(Measurement(_cp_key(snapshot.crosspost_log_id), snapshot.collected_at, trusted=False))

    return refs, measurements


def attribution_report(
    *, days: int = 30, channel_ids: Sequence[str] | None = None, platforms: Sequence[str] = ()
) -> dict:
    """The panel-facing view: per-platform attribution of stats to publications.

    ``platforms`` forces buckets for platforms that may have published nothing
    in the window — they come back with ``coverage = None``, not 0. Served as
    ``GET /api/metrics/attribution``; nothing here writes or needs network.
    """
    refs, measurements = collect_refs_and_measurements(days=days, channel_ids=channel_ids)
    report = summarize_attribution(refs, measurements, platforms=platforms)
    with session_scope() as session:
        provenance = load_metric_provenance(session)
    report["provenance"] = provenance
    for platform, bucket in report["platforms"].items():
        metric = provenance["platforms"].get(platform) or {}
        bucket["measurement_evidence"] = (
            "UNKNOWN" if metric.get("legacy_inferred") else "CODE_VERIFIED"
        )
        bucket["legacy_inferred"] = int(metric.get("legacy_inferred", 0))
    report["window_days"] = max(1, days)
    report["generated_at"] = datetime.now(UTC).isoformat()
    return report


__all__ = [
    "Measurement",
    "PublicationRef",
    "attribution_report",
    "collect_refs_and_measurements",
    "summarize_attribution",
]
