"""S8 — analytics and the feedback loop.

Collects per-post performance (via MTProto read-only when a read session is
available, otherwise from Bot API updates the bot already receives) and closes
the loop: post performance feeds back into the heat weights in S2 and into slot
selection in S7, so the farm gets measurably better instead of just louder.

Metrics are also reported in the shapes that matter commercially — ERR, ER and
CPA — because those are the numbers a channel is actually bought for.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select

from tgfarm.config import get_config
from tgfarm.core.logging import get_logger
from tgfarm.core.run import StageTimer, ensure_utc, to_thread
from tgfarm.core.security import redact_sensitive_text
from tgfarm.core.text import content_tokens
from tgfarm.db.models import Channel as ChannelRow
from tgfarm.db.models import ChannelStat, CrosspostLog, PostStat
from tgfarm.db.models import Post as PostRow
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics.measurement_provenance import (
    PROVENANCE_VERSION, classify_snapshot, select_latest_snapshots,
)

log = get_logger(__name__)

# Match formats.py: stay below SQLite's historical bound for IN parameters.
_IN_CHUNK = 500


@dataclass
class PostMetrics:
    post_public_id: str
    channel_id: str
    angle: str
    published_at: datetime | None
    hook_style: str | None = None
    variant: str = "a"
    impressions: int = 0
    opens: int = 0
    views: int = 0
    reactions: int = 0
    comments: int = 0
    forwards: int = 0
    #: Was a `post_stats` snapshot ever collected for this post? Absence is not
    #: zero: a post nobody measured and a post that earned nothing are different
    #: facts, and the fields below used to divide by every published row, which
    #: averaged the first kind into the second.
    measured: bool = False
    trusted: bool = False
    provenance: str = "UNKNOWN"
    platform: str | None = None
    material_key: str | None = None
    known_count: int = 0
    legacy_count: int = 0
    invalid_count: int = 0

    @property
    def engagement(self) -> int:
        return self.reactions + self.comments + self.forwards

    @property
    def er(self) -> float | None:
        return round(self.engagement / self.views, 4) if self.views > 0 else None

    @property
    def ctr(self) -> float | None:
        return round(min(1.0, self.opens / self.impressions), 4) if self.impressions > 0 else None

    @property
    def read_rate(self) -> float | None:
        return round(min(1.0, self.views / self.opens), 4) if self.opens > 0 else None

    @property
    def quality(self) -> float | None:
        """One comparable score for channels that expose a feed.

        Dzen often has impressions and openings before it has any reactions, so
        CTR x read-through is a better early signal than ER alone. Telegram-style
        channels without impressions keep using ER.
        """
        if self.impressions >= 100:
            ctr, read_rate = self.ctr, self.read_rate
            if ctr == 0.0:
                return 0.0  # No opens is a real feed zero, even without read-through.
            if ctr is not None and read_rate is not None:
                return round(ctr * read_rate, 4)
            return None
        return self.er

    def as_dict(self) -> dict:
        data = asdict(self)
        data |= {
            "er": self.er,
            "ctr": self.ctr,
            "read_rate": self.read_rate,
            "quality": self.quality,
        }
        return data


@dataclass
class ChannelReport:
    channel_id: str
    title: str
    posts_7d: int = 0
    #: How many of ``posts_7d`` ever got a ``post_stats`` snapshot — the
    #: denominator of ``avg_views``; each rate needs its own valid denominator.
    measured_7d: int = 0
    #: A rate is ``None`` when its own denominator is empty: an unmeasured post
    #: did not earn zero views, it never reported any (see ``_rate`` in
    #: ``s8_analytics.formats`` and the P34 rule «absence is not zero»).
    avg_views: float | None = None
    avg_er: float | None = None
    avg_ctr: float | None = None
    avg_read_rate: float | None = None
    impressions_total: int = 0
    by_angle: dict[str, float] = field(default_factory=dict)
    by_hour: dict[int, float] = field(default_factory=dict)
    best_hour: int | None = None
    best_angle: str | None = None
    subs: int | None = None
    err: float | None = None
    provenance: dict[str, Any] = field(default_factory=lambda: {
        "version": PROVENANCE_VERSION, "status": "UNKNOWN", "trusted_posts": 0,
        "legacy_posts": 0, "invalid_snapshots": 0,
    })


def _rate(total: float, size: int) -> float | None:
    """A mean over ``size``, or ``None`` when there is nothing to mean over.

    Same rule as ``s8_analytics.formats._rate`` and the P34 directive: «absence
    is not zero». A published post nobody collected stats for did not earn zero
    views — it never reported any, and averaging it in with measured posts drags
    every average toward zero by exactly the share of unmeasured rows.
    """
    if size <= 0:
        return None
    return round(total / size, 4)


@dataclass
class MetricCohort:
    """Bound primary evidence and explicitly unknown compatibility history."""

    trusted: PostStat | None = None
    legacy: PostStat | None = None
    # Raw classifier counts: known includes valid identities from foreign
    # destinations or conflicting owners; only `trusted` is primary evidence.
    known_count: int = 0
    legacy_count: int = 0
    invalid_count: int = 0
    platform: str | None = None
    material_key: str | None = None
    conflict: bool = False

    @property
    def display(self) -> PostStat | None:
        return self.trusted if self.trusted is not None else self.legacy


def _telegram_material(post: Any) -> str | None:
    chat, message = post.tg_chat_id, post.tg_message_id
    if (
        not isinstance(chat, int) or isinstance(chat, bool) or chat in (0, -1)
        or not isinstance(message, int) or isinstance(message, bool) or message <= 0
    ):
        return None
    return f"tg:{chat}:{message}"


def _snapshot_order(row: PostStat) -> tuple[datetime, int]:
    return ensure_utc(row.collected_at) or datetime.min.replace(tzinfo=UTC), int(row.id)


def post_metric_cohorts(session: Any, posts: Any) -> dict[int, MetricCohort]:
    """Select primary whole snapshots with global material ownership checks.

    Destination settings filter a requested primary platform; they never assign
    origin to historical rows. Known Telegram metrics bind to the *post's*
    persisted receipt pair. Dzen/VK bind to one canonical posted journal material.
    Competing receipts or known observations anywhere, including outside the
    report window, veto trust. Legacy NULL identity stays separately UNKNOWN.
    No database writes or per-counter maxima are performed here.
    """
    posts = list(posts)
    if not posts:
        return {}
    channels = sorted({post.channel_id for post in posts})
    platforms = {}
    for start in range(0, len(channels), _IN_CHUNK):
        platforms.update(session.execute(
            select(ChannelRow.id, ChannelRow.platform).where(
                ChannelRow.id.in_(channels[start:start + _IN_CHUNK])
            )
        ).all())
    cohorts = {
        int(post.id): MetricCohort(platform=str(platforms.get(post.channel_id) or "").lower())
        for post in posts
    }
    by_public = {str(post.public_id): post for post in posts}
    ids = list(cohorts)
    for start in range(0, len(ids), _IN_CHUNK):
        for row in session.scalars(select(PostStat).where(
            PostStat.post_id.in_(ids[start:start + _IN_CHUNK])
        )).all():
            cohort = cohorts[int(row.post_id)]
            kind = classify_snapshot(row).kind
            if kind == "legacy":
                cohort.legacy_count += 1
                if cohort.legacy is None or _snapshot_order(row) > _snapshot_order(cohort.legacy):
                    cohort.legacy = row
            elif kind == "known":
                cohort.known_count += 1
            else:
                cohort.invalid_count += 1

    from tgfarm.s7_publish import _verified_material_url

    # Read receipt claims globally: a time-windowed join could hide another
    # owner and falsely turn a material into training evidence.
    receipt_owners: dict[tuple[str, str], set[str]] = defaultdict(set)
    primary_receipts: dict[tuple[str, str], set[str]] = defaultdict(set)
    for public_id, platform, url in session.execute(select(
        CrosspostLog.post_public_id, CrosspostLog.platform, CrosspostLog.url
    ).where(CrosspostLog.status == "posted", CrosspostLog.platform.in_(("dzen", "vk")))):
        material = _verified_material_url(platform, url)
        if material is None:
            continue
        receipt_owners[(platform, material)].add(str(public_id))
        if str(public_id) in by_public:
            primary_receipts[(str(public_id), platform)].add(material)

    wanted: set[tuple[str, str]] = set()
    for post in posts:
        cohort = cohorts[int(post.id)]
        if cohort.platform == "telegram":
            cohort.material_key = _telegram_material(post)
        elif cohort.platform in {"dzen", "vk"}:
            materials = primary_receipts.get((str(post.public_id), cohort.platform), set())
            if len(materials) == 1:
                cohort.material_key = next(iter(materials))
            elif len(materials) > 1:
                cohort.conflict = True
        if cohort.material_key:
            wanted.add((cohort.platform, cohort.material_key))

    # Persisted Telegram receipt pairs are independent of mutable Channel chat
    # settings; ownership across all Post rows also catches owners without stats.
    if any(platform == "telegram" for platform, _ in wanted):
        for post in session.scalars(select(PostRow).where(
            PostRow.tg_chat_id.isnot(None), PostRow.tg_message_id.isnot(None)
        )):
            material = _telegram_material(post)
            if ("telegram", material) in wanted:
                receipt_owners[("telegram", material)].add(str(post.public_id))

    global_stats: list[PostStat] = []
    material_keys = sorted({material for _, material in wanted})
    for start in range(0, len(material_keys), _IN_CHUNK):
        global_stats.extend(session.scalars(select(PostStat).where(
            PostStat.material_key.in_(material_keys[start:start + _IN_CHUNK])
        )).all())
    selected = {
        (row.platform, row.material_key, int(row.post_id)): row
        for row in select_latest_snapshots(global_stats)
    }
    stat_owners: dict[tuple[str, str], set[int]] = defaultdict(set)
    for row in global_stats:
        if classify_snapshot(row).kind == "known":
            stat_owners[(row.platform, row.material_key)].add(int(row.post_id))
    for post in posts:
        cohort = cohorts[int(post.id)]
        key = (cohort.platform, cohort.material_key)
        owners = receipt_owners.get(key, set())
        cohort.conflict = cohort.conflict or len(owners) > 1 or len(stat_owners.get(key, set())) > 1
        if cohort.material_key and not cohort.conflict and owners == {str(post.public_id)}:
            cohort.trusted = selected.get((*key, int(post.id)))
    return cohorts


def recent_metrics(days: int = 7, *, trusted_only: bool = False) -> list[PostMetrics]:
    cutoff = datetime.now(UTC) - timedelta(days=days)
    with session_scope() as session:
        rows = session.execute(
            select(PostRow).where(PostRow.status == "published", PostRow.published_at >= cutoff)
        ).scalars().all()
        cohorts = post_metric_cohorts(session, rows)

        out: list[PostMetrics] = []
        for row in rows:
            cohort = cohorts[int(row.id)]
            stat = cohort.trusted if trusted_only else cohort.display
            out.append(
                PostMetrics(
                    post_public_id=row.public_id,
                    channel_id=row.channel_id,
                    angle=row.angle,
                    published_at=ensure_utc(row.published_at),
                    hook_style=row.hook_style,
                    variant=row.variant or "a",
                    impressions=stat.impressions if stat else 0,
                    opens=stat.opens if stat else 0,
                    views=stat.views if stat else 0,
                    reactions=stat.reactions if stat else 0,
                    comments=stat.comments if stat else 0,
                    forwards=stat.forwards if stat else 0,
                    measured=stat is not None,
                    trusted=cohort.trusted is not None,
                    provenance=PROVENANCE_VERSION if cohort.trusted is not None else "UNKNOWN",
                    platform=cohort.platform,
                    material_key=cohort.material_key,
                    known_count=cohort.known_count,
                    legacy_count=cohort.legacy_count,
                    invalid_count=cohort.invalid_count,
                )
            )
    return out


def metric_trust(metric: Any) -> bool:
    """Validate the in-process marker emitted by the bound snapshot loader.

    This is a consumer contract, not independent live observation. A bare
    boolean or legacy constructor cannot manufacture a trusted metric cohort.
    """
    return (
        getattr(metric, "trusted", False) is True
        and getattr(metric, "measured", False) is True
        and getattr(metric, "provenance", None) == PROVENANCE_VERSION
        and getattr(metric, "platform", None) in {"telegram", "dzen", "vk"}
        and isinstance(getattr(metric, "material_key", None), str)
        and bool(metric.material_key)
    )


def _metric_summary(metrics: list[PostMetrics]) -> dict[str, Any]:
    trusted = sum(metric_trust(metric) for metric in metrics)
    return {
        "version": PROVENANCE_VERSION,
        "status": "known" if metrics and trusted == len(metrics) else "UNKNOWN",
        "trusted_posts": trusted,
        "legacy_posts": sum(metric.measured and not metric_trust(metric) for metric in metrics),
        "invalid_snapshots": sum(metric.invalid_count for metric in metrics),
    }


def _aggregate_marker(metrics: list[PostMetrics]) -> dict[str, Any]:
    return {"version": PROVENANCE_VERSION, "cohort": "trusted_primary",
            "materials": len({(metric.platform, metric.material_key) for metric in metrics})}


def channel_report(channel_id: str, days: int = 7) -> ChannelReport:
    config = get_config()
    persona = config.persona(channel_id)
    report = ChannelReport(
        channel_id=channel_id, title=persona.title if persona else channel_id
    )
    metrics = [m for m in recent_metrics(days) if m.channel_id == channel_id]
    if not metrics:
        return report

    report.posts_7d = len(metrics)
    report.provenance = _metric_summary(metrics)
    # Counts and totals still cover every published post. Average views includes
    # measured zeroes, but each rate averages only its own defined values.
    measured = [m for m in metrics if m.measured]
    report.measured_7d = len(measured)
    report.avg_views = _rate(sum(m.views for m in measured), len(measured))
    ers = [m.er for m in metrics if m.er is not None]
    ctrs = [m.ctr for m in metrics if m.ctr is not None]
    read_rates = [m.read_rate for m in metrics if m.read_rate is not None]
    report.avg_er = _rate(sum(ers), len(ers))
    report.impressions_total = sum(m.impressions for m in metrics)
    report.avg_ctr = _rate(sum(ctrs), len(ctrs))
    report.avg_read_rate = _rate(sum(read_rates), len(read_rates))

    angles: dict[str, list[float]] = defaultdict(list)
    hours: dict[int, list[float]] = defaultdict(list)
    for m in metrics:
        if not metric_trust(m):
            continue
        quality = m.quality
        if quality is None:
            continue
        angles[m.angle].append(quality)
        published = ensure_utc(m.published_at)
        if m.measured and published:
            hours[published.hour].append(quality)

    report.by_angle = {k: round(sum(v) / len(v), 4) for k, v in angles.items() if v}
    report.by_hour = {k: round(sum(v) / len(v), 4) for k, v in hours.items() if v}
    report.best_angle = max(report.by_angle, key=report.by_angle.get) if report.by_angle else None
    report.best_hour = max(report.by_hour, key=report.by_hour.get) if report.by_hour else None
    return report


def fleet_summary(days: int = 7) -> dict:
    """Per-channel and fleet totals over the window.

    Counts (``posts``, ``views_total``, ``engagement_total``) keep covering every
    published post. ``avg_views`` uses measured posts; ``avg_er`` uses only defined
    ERs (positive views). An empty subset yields ``None``, not a fabricated zero.
    ``measured`` and ``unmeasured_posts`` retain the snapshot coverage alongside
    those rates.
    """
    metrics = recent_metrics(days)
    by_channel: dict[str, list[PostMetrics]] = defaultdict(list)
    for m in metrics:
        by_channel[m.channel_id].append(m)

    channels = []
    for channel_id, items in by_channel.items():
        measured = [i for i in items if i.measured]
        ers = [i.er for i in items if i.er is not None]
        channels.append(
            {
                "channel_id": channel_id,
                "posts": len(items),
                "measured": len(measured),
                "unmeasured_posts": len(items) - len(measured),
                "views_total": sum(i.views for i in items),
                "avg_views": _rate(sum(i.views for i in measured), len(measured)),
                "avg_er": _rate(sum(ers), len(ers)),
                "provenance": _metric_summary(items),
            }
        )
    channels.sort(key=lambda c: c["views_total"], reverse=True)

    measured_all = [m for m in metrics if m.measured]
    ers_all = [m.er for m in metrics if m.er is not None]
    return {
        "window_days": days,
        "posts": len(metrics),
        "measured": len(measured_all),
        "unmeasured_posts": len(metrics) - len(measured_all),
        "views_total": sum(m.views for m in metrics),
        "engagement_total": sum(m.engagement for m in metrics),
        "avg_er": _rate(sum(ers_all), len(ers_all)),
        "channels": channels,
        "provenance": _metric_summary(metrics),
    }


# ------------------------------------------------------------- feedback loop
def angle_performance(
    days: int = 14, channel_id: str | None = None
) -> dict[str, dict[str, float | int | None]]:
    """Aggregate a comparable quality score by angle.

    Dzen exposes impressions long before it has enough views for a stable ER,
    so measured angles combine CTR and read-through. Channels without a feed
    still fall back to ER. Very small samples are ignored.
    """
    buckets: dict[str, list[PostMetrics]] = defaultdict(list)
    for m in recent_metrics(days):
        if not metric_trust(m):
            continue
        if channel_id and m.channel_id != channel_id:
            continue
        if m.impressions >= 100 or m.views >= 30:
            buckets[m.angle].append(m)
    out: dict[str, dict[str, float | int | None]] = {}
    for angle, values in buckets.items():
        ers = [v.er for v in values if v.er is not None]
        qualities = [v.quality for v in values if v.quality is not None]
        reported = [v for v in values if v.ctr is not None]
        impressions = sum(v.impressions for v in reported)
        opens = sum(v.opens for v in reported)
        out[angle] = {
            "n": len(values),
            "er": _rate(sum(ers), len(ers)),
            "ctr": _rate(opens, impressions),
            "quality": _rate(sum(qualities), len(qualities)),
            "provenance": _aggregate_marker(values),
        }
    return out


def hook_style_performance(
    days: int = 14, channel_id: str | None = None
) -> dict[str, dict[str, float | int | None]]:
    """Same aggregation as angles, keyed by the learned hook style.

    Hook patterns compete for the same reader attention, so the reward is the
    same blend of CTR, read-through and ER that angles use.
    """
    buckets: dict[str, list[PostMetrics]] = defaultdict(list)
    for m in recent_metrics(days):
        if not metric_trust(m):
            continue
        if channel_id and m.channel_id != channel_id:
            continue
        if not m.hook_style:
            continue
        if m.impressions >= 100 or m.views >= 30:
            buckets[m.hook_style].append(m)
    out: dict[str, dict[str, float | int | None]] = {}
    for style, values in buckets.items():
        ers = [v.er for v in values if v.er is not None]
        qualities = [v.quality for v in values if v.quality is not None]
        reported = [v for v in values if v.ctr is not None]
        impressions = sum(v.impressions for v in reported)
        opens = sum(v.opens for v in reported)
        out[style] = {
            "n": len(values),
            "er": _rate(sum(ers), len(ers)),
            "ctr": _rate(opens, impressions),
            "quality": _rate(sum(qualities), len(qualities)),
            "provenance": _aggregate_marker(values),
        }
    return out


def holdout_report(days: int = 30) -> dict[str, dict[str, float | int | None]]:
    """Treatment vs holdout: is the few-shot voice actually better?

    Holdout posts are generated without the examples; comparing their quality
    and views against the treatment bucket is the only honest read on whether
    the machinery helps rather than merely changes the text.
    """
    buckets: dict[str, list[PostMetrics]] = defaultdict(list)
    for m in recent_metrics(days):
        buckets[m.variant or "a"].append(m)
    out: dict[str, dict[str, float | int | None]] = {}
    for variant, values in buckets.items():
        qualities = [v.quality for v in values if v.quality is not None]
        trusted = [v for v in values if metric_trust(v)]
        trusted_qualities = [v.quality for v in trusted if v.quality is not None]
        out[variant] = {
            "n": len(values),
            "quality": _rate(sum(qualities), len(qualities)),
            "views": round(sum(v.views for v in values) / len(values), 1),
            "trusted_measured": len(trusted),
            "trusted_views": round(sum(v.views for v in trusted) / len(trusted), 1) if trusted else None,
            "trusted_quality": _rate(sum(trusted_qualities), len(trusted_qualities)),
            "provenance": _metric_summary(values),
        }
    return out


NGRAM_SIZE = 6


def style_diversity(days: int = 7) -> dict[str, float | int]:
    """Share of repeated 6-grams across recent hooks.

    This is the guardrail metric: an optimizer that keeps picking the winning
    pattern eventually rewrites the same hook every time, and Dzen punishes
    exactly that template feel.
    """
    cutoff = datetime.now(UTC) - timedelta(days=max(1, days))
    with session_scope() as session:
        hooks = list(
            session.execute(
                select(PostRow.hook)
                .where(PostRow.status == "published", PostRow.published_at >= cutoff)
                .order_by(PostRow.published_at.asc())
            ).scalars().all()
        )
    seen: set[tuple[str, ...]] = set()
    repeated = total = 0
    for hook in hooks:
        tokens = content_tokens(hook or "")
        grams = {
            tuple(tokens[i : i + NGRAM_SIZE])
            for i in range(max(0, len(tokens) - NGRAM_SIZE + 1))
        }
        if not grams:
            continue
        repeated += len(grams & seen)
        total += len(grams)
        seen |= grams
    return {
        "posts": len(hooks),
        "grams": total,
        "duplicate_gram_share": round(repeated / total, 4) if total else 0.0,
    }


def platform_health(days: int = 7) -> dict[str, dict[str, int | str | None]]:
    """Where publishing hurts right now: platform failures and queue errors.

    VK answers flood control with an error code, Dzen fails silently inside the
    browser; grouping the last week of failures by platform is the fastest way
    to see which surface is the bottleneck.
    """
    cutoff = datetime.now(UTC) - timedelta(days=max(1, days))
    out: dict[str, dict[str, int | str | None]] = {}
    with session_scope() as session:
        logs = session.execute(
            select(CrosspostLog)
            .where(CrosspostLog.status == "failed", CrosspostLog.created_at >= cutoff)
            .order_by(CrosspostLog.created_at.desc())
        ).scalars().all()
        for entry in logs:
            bucket = out.setdefault(entry.platform, {"failed": 0, "last_error": None})
            bucket["failed"] = int(bucket["failed"]) + 1
            if not bucket["last_error"]:
                bucket["last_error"] = (entry.error or "")[:200]
        queue_errors = session.execute(
            select(PostRow)
            .where(PostRow.publish_error.isnot(None), PostRow.created_at >= cutoff)
            .order_by(PostRow.id.desc())
        ).scalars().all()
        if queue_errors:
            out["queue"] = {
                "failed": len(queue_errors),
                "last_error": (queue_errors[0].publish_error or "")[:200],
            }
    return out


def slot_performance(days: int = 14) -> dict[int, float]:
    buckets: dict[int, list[float]] = defaultdict(list)
    for m in recent_metrics(days):
        published = ensure_utc(m.published_at)
        quality = m.quality
        if (
            metric_trust(m)
            and published
            and quality is not None
            and (m.impressions >= 100 or m.views >= 30)
        ):
            buckets[published.hour].append(quality)
    return {hour: round(sum(v) / len(v), 4) for hour, v in buckets.items() if v}


def write_daily_stats() -> int:
    """Materialise per-channel per-day aggregates for dashboards and alerting."""
    config = get_config()
    metrics = recent_metrics(1, trusted_only=True)
    grouped: dict[tuple[str, str], list[PostMetrics]] = defaultdict(list)
    for m in metrics:
        if ensure_utc(m.published_at):
            published = ensure_utc(m.published_at)
            grouped[(m.channel_id, published.strftime("%Y-%m-%d"))].append(m)

    written = 0
    with session_scope() as session:
        for (channel_id, day), items in grouped.items():
            row = session.execute(
                select(ChannelStat).where(ChannelStat.channel_id == channel_id, ChannelStat.day == day)
            ).scalar_one_or_none()
            if row is None:
                row = ChannelStat(channel_id=channel_id, day=day)
                session.add(row)
            row.posts = len(items)
            trusted = [item for item in items if metric_trust(item)]
            row.views_sum = sum(i.views for i in trusted)
            row.reactions_sum = sum(i.reactions for i in trusted)
            row.err = (
                round(sum(i.engagement for i in trusted) / row.views_sum, 4)
                if row.views_sum else None
            )
            persona = config.persona(channel_id)
            row.er = (
                round(row.views_sum / max(1, persona.posts_per_day), 1)
                if persona and trusted else None
            )
            written += 1
    return written


def record_post_stat(
    post_public_id: str,
    *,
    impressions: int = 0,
    opens: int = 0,
    views: int = 0,
    reactions: int = 0,
    comments: int = 0,
    forwards: int = 0,
) -> bool:
    with session_scope() as session:
        post = session.execute(
            select(PostRow).where(PostRow.public_id == post_public_id)
        ).scalar_one_or_none()
        if post is None:
            return False
        session.add(
            PostStat(
                post_id=post.id,
                impressions=impressions,
                opens=opens,
                views=views,
                reactions=reactions,
                comments=comments,
                forwards=forwards,
            )
        )
        return True


def record_known_post_stat(
    post_public_id: str,
    *,
    platform: str,
    collector: str,
    material_key: str,
    observed_day: str,
    observed_at: datetime | None = None,
    impressions: int = 0,
    opens: int = 0,
    views: int = 0,
    reactions: int = 0,
    comments: int = 0,
    forwards: int = 0,
) -> str:
    """Upsert one trusted platform snapshot without reassigning its material."""
    with session_scope() as session:
        stamp = observed_at or datetime.now(UTC)
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=UTC)
        else:
            stamp = stamp.astimezone(UTC)
        if observed_day != stamp.date().isoformat():
            return "invalid_day"
        post = session.execute(
            select(PostRow).where(PostRow.public_id == post_public_id)
        ).scalar_one_or_none()
        if post is None:
            return "missing"
        if post.status != "published":
            return "unpublished"
        owners = list(session.execute(
            select(PostStat.post_id).where(
                PostStat.platform == platform,
                PostStat.material_key == material_key,
            ).distinct()
        ).scalars())
        if any(owner != post.id for owner in owners):
            return "conflict"
        row = session.execute(
            select(PostStat).where(
                PostStat.platform == platform,
                PostStat.material_key == material_key,
                PostStat.collector == collector,
                PostStat.observed_day == observed_day,
            ).order_by(PostStat.collected_at.desc(), PostStat.id.desc()).limit(1)
        ).scalar_one_or_none()
        if row is None:
            row = PostStat(
                post_id=post.id,
                platform=platform,
                collector=collector,
                material_key=material_key,
                observed_day=observed_day,
            )
            session.add(row)
        elif row.post_id != post.id:
            return "conflict"
        before = (
            row.impressions, row.opens, row.views,
            row.reactions, row.comments, row.forwards,
        )
        values = (impressions, opens, views, reactions, comments, forwards)
        row.impressions, row.opens, row.views, row.reactions, row.comments, row.forwards = values
        row.collected_at = stamp
        return "unchanged" if before == values else "saved"


async def run() -> dict[str, Any]:
    from tgfarm.core.settings import get_settings

    settings = get_settings()
    dzen_result: dict = {}
    vk_result: dict = {}
    with StageTimer("s8_analytics") as timer:
        written = await to_thread(write_daily_stats)
        angles = await to_thread(angle_performance)
        # Dzen metrics live behind the authenticated Studio page. They are only
        # collected during live operation; `tgfarm dzen-stats` can force a run
        # in any mode. Failure here must not fail the rest of analytics.
        if settings.live and settings.dzen_stats_enabled:
            from tgfarm.s8_analytics.dzen_web import collect_and_record

            try:
                dzen_result = await collect_and_record()
            except Exception as exc:  # noqa: BLE001 - analytics is best-effort
                message = redact_sensitive_text(exc, limit=200)
                log.warning("s8: Dzen metrics unavailable: %s", message)
                dzen_result = {
                    "status": "blocked",
                    "error": message,
                    "reason": f"сбор Дзена не выполнился: {message}",
                }
        # VK is the volume channel and has no browser fallback: wall.getById is
        # the only honest source of its views/likes/comments/reposts.
        if settings.live:
            from tgfarm.s8_analytics.vk_stats import collect_and_record as collect_vk

            try:
                vk_result = await collect_vk()
            except Exception as exc:  # noqa: BLE001 - analytics is best-effort
                message = redact_sensitive_text(exc, limit=200)
                log.warning("s8: VK metrics unavailable: %s", message)
                vk_result = {
                    "status": "blocked",
                    "error": message,
                    "reason": f"сбор ВК не выполнился: {message}",
                }
        timer.items_out = (
            written
            + int(dzen_result.get("saved", 0) or 0)
            + int(vk_result.get("saved", 0) or 0)
        )
    log.info(
        "s8: %d channel-days written, angles measured: %s, dzen: %s, vk: %s",
        written,
        list(angles),
        dzen_result or "skipped",
        vk_result or "skipped",
    )
    return {
        "channel_days": written,
        "angles": len(angles),
        "dzen_saved": int(dzen_result.get("saved", 0) or 0),
        "vk_saved": int(vk_result.get("saved", 0) or 0),
        # A stage that collected nothing must say why; `saved: 0` alone cannot
        # be told apart from a platform with nothing to measure.
        "dzen_status": dzen_result.get("status") or ("skipped" if not dzen_result else "collected"),
        "dzen_reason": dzen_result.get("reason"),
        "vk_status": vk_result.get("status") or ("skipped" if not vk_result else "collected"),
        "vk_reason": vk_result.get("reason"),
    }


def channel_inventory() -> list[dict]:
    config = get_config()
    with session_scope() as session:
        rows = session.execute(select(ChannelRow)).scalars().all()
        today = datetime.now(UTC).date()
        inventory: list[dict] = []
        for row in rows:
            todays = session.execute(
                select(func.count(PostRow.id)).where(
                    PostRow.channel_id == row.id,
                    PostRow.status.in_(("scheduled", "publishing", "published")),
                    func.date(PostRow.created_at) == today.isoformat(),
                )
            ).scalar_one()
            persona = config.persona(row.id)
            inventory.append(
                {
                    "id": row.id,
                    "title": row.title or (persona.title if persona else row.id),
                    "niche": row.niche,
                    "platform": row.platform or "telegram",
                    "catch_all": bool(persona.catch_all) if persona else False,
                    "enabled": row.enabled,
                    "tg_chat_id": row.tg_chat_id,
                    "posts_today": int(todays or 0),
                    "posts_per_day": persona.posts_per_day if persona else 0,
                    "timezone": row.timezone,
                }
            )

        # External crosspost destinations (VK, MAX, X) are not Telegram channels,
        # but operators want to see them alongside the channel fleet and how much
        # was published there today.
        try:
            from tgfarm.core.settings import get_settings
            from tgfarm.s9_growth.adapters import ADAPTERS

            settings = get_settings()
            platform_titles = {
                "vk": "VK группа",
                "max": "MAX канал",
                "x": "X (Twitter)",
            }
            for platform, adapter in ADAPTERS.items():
                if not adapter.configured():
                    continue
                todays = session.execute(
                    select(func.count(CrosspostLog.id)).where(
                        CrosspostLog.platform == platform,
                        CrosspostLog.status == "posted",
                        func.date(CrosspostLog.created_at) == today.isoformat(),
                    )
                ).scalar_one()
                inventory.append(
                    {
                        "id": f"cp:{platform}",
                        "title": platform_titles.get(platform, platform.upper()),
                        "niche": "crosspost",
                        "platform": platform,
                        "catch_all": False,
                        "enabled": True,
                        "tg_chat_id": None,
                        "posts_today": int(todays or 0),
                        "posts_per_day": 0,
                        "timezone": settings.timezone or "Europe/Moscow",
                    }
                )
        except Exception:  # noqa: BLE001 - crosspost inventory is optional
            pass
    return inventory

