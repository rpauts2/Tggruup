"""Primary metric identity is separate from legacy compatibility readouts."""

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from tgfarm import s8_analytics as analytics
from tgfarm.db.models import Channel, ChannelStat, CrosspostLog, Post, PostStat
from tgfarm.db.session import session_scope

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)


class Clock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz else NOW.replace(tzinfo=None)


@pytest.fixture
def seeded(monkeypatch):
    monkeypatch.setattr(analytics, "datetime", Clock)
    channels, posts = [], []

    def make(platform="telegram", *, chat=-100901, message=17, age=1, fmt="news"):
        suffix = uuid4().hex[:12]
        with session_scope() as session:
            channel = Channel(id=f"prov_{suffix}", title="Provenance", niche="tech",
                              platform=platform, tg_chat_id=-100999)
            session.add(channel)
            post = Post(public_id=f"prov_{suffix}", channel_id=channel.id,
                        status="published", published_at=NOW - timedelta(days=age),
                        hook="Title", body="Body", angle="news", hook_style="fact",
                        post_format=fmt, tg_chat_id=chat, tg_message_id=message)
            session.add(post)
            session.flush()
            channels.append(channel.id)
            posts.append(post.id)
            return post

    yield make
    with session_scope() as session:
        public_ids = list(session.scalars(select(Post.public_id).where(Post.id.in_(posts))))
        session.execute(delete(CrosspostLog).where(CrosspostLog.post_public_id.in_(public_ids)))
        session.execute(delete(PostStat).where(PostStat.post_id.in_(posts)))
        session.execute(delete(ChannelStat).where(ChannelStat.channel_id.in_(channels)))
        session.execute(delete(Post).where(Post.id.in_(posts)))
        session.execute(delete(Channel).where(Channel.id.in_(channels)))


def add_stat(post, *, views=100, reactions=10, comments=0, forwards=0,
             when=NOW, platform=None, material=None, collector=None, day=None):
    with session_scope() as session:
        row = PostStat(post_id=post.id, views=views, reactions=reactions,
                       comments=comments, forwards=forwards, collected_at=when,
                       platform=platform, material_key=material, collector=collector,
                       observed_day=day)
        session.add(row)
        session.flush()
        return row


def known(post, **kwargs):
    when = kwargs.pop("when", NOW)
    return add_stat(post, when=when, platform="telegram", collector="tg_mtproto_v1",
                    material=f"tg:{post.tg_chat_id}:{post.tg_message_id}",
                    day=when.date().isoformat(), **kwargs)


def metric(post, **kwargs):
    return next(row for row in analytics.recent_metrics(7, **kwargs)
                if row.post_public_id == post.public_id)


def receipt(post, platform, url):
    with session_scope() as session:
        session.add(CrosspostLog(post_public_id=post.public_id, platform=platform,
                                 status="posted", url=url))


def test_legacy_display_stays_unknown_and_cannot_steer(seeded):
    post = seeded()
    add_stat(post, views=150)
    row = metric(post)
    assert (row.views, row.measured, row.trusted, row.provenance) == (150, True, False, "UNKNOWN")
    assert metric(post, trusted_only=True).measured is False
    assert analytics.angle_performance(7, channel_id=post.channel_id) == {}
    assert analytics.hook_style_performance(7, channel_id=post.channel_id) == {}


def test_primary_known_snapshot_beats_newer_legacy_or_foreign_crosspost(seeded):
    post = seeded()
    known(post, views=123, when=NOW - timedelta(hours=2))
    add_stat(post, views=999, when=NOW - timedelta(hours=1))
    add_stat(post, views=9999, platform="dzen", material="https://dzen.ru/a/abcdef12",
             collector="dzen_studio_v1", day=NOW.date().isoformat())
    row = metric(post)
    assert (row.views, row.trusted, row.platform, row.material_key) == (
        123, True, "telegram", "tg:-100901:17")
    assert row.provenance == "metric-provenance-v1"
    assert row.legacy_count == 1
    assert analytics.angle_performance(7, channel_id=post.channel_id)["news"]["n"] == 1


def test_current_channel_chat_cannot_repair_absent_post_receipt(seeded):
    post = seeded(chat=None)
    add_stat(post, platform="telegram", material="tg:-100999:17",
             collector="tg_mtproto_v1", day=NOW.date().isoformat())
    assert metric(post).measured is False
    assert metric(post).trusted is False


def test_partial_identity_is_not_legacy_fallback(seeded):
    post = seeded()
    add_stat(post, platform="telegram")
    row = metric(post)
    assert (row.views, row.measured, row.invalid_count) == (0, False, 1)


def test_latest_is_whole_snapshot_and_equal_time_uses_id(seeded):
    post = seeded()
    known(post, views=900, reactions=90, comments=1, when=NOW - timedelta(days=1))
    known(post, views=200, reactions=2, comments=20)
    # Duplicate same collector/day is prohibited by the storage contract;
    # the legacy compatibility selector still needs a deterministic equal-time tie.
    add_stat(post, views=6, reactions=3, comments=4)
    latest = add_stat(post, views=7, reactions=4, comments=3)
    row = metric(post)
    assert (row.views, row.reactions, row.comments) == (200, 2, 20)
    with session_scope() as session:
        cohort = analytics.post_metric_cohorts(session, [session.get(Post, post.id)])[post.id]
    assert cohort.legacy.id == latest.id
    assert (cohort.legacy.views, cohort.legacy.reactions, cohort.legacy.comments) == (7, 4, 3)


@pytest.mark.parametrize("conflict_kind", ["snapshot", "post_receipt"])
def test_outside_window_material_owner_conflict_blocks_trust(seeded, conflict_kind):
    post = seeded()
    other = seeded(age=50, message=18 if conflict_kind == "snapshot" else 17)
    known(post)
    if conflict_kind == "snapshot":
        when = NOW - timedelta(days=40)
        add_stat(other, platform="telegram", material="tg:-100901:17", collector="tg_mtproto_v1",
                 day=when.date().isoformat(), when=when)
    row = metric(post)
    assert (row.trusted, row.measured) == (False, False)


@pytest.mark.parametrize("platform,material,collector", [
    ("dzen", "https://dzen.ru/a/abcdef12", "dzen_studio_v1"),
    ("vk", "https://vk.com/wall-91_17", "vk_wall_v1"),
])
def test_canonical_receipt_required_and_binds_material(seeded, platform, material, collector):
    post = seeded(platform, chat=None, message=None)
    add_stat(post, platform=platform, material=material, collector=collector,
             day=NOW.date().isoformat())
    assert metric(post).trusted is False
    receipt(post, platform, material)
    assert (metric(post).trusted, metric(post).views) == (True, 100)
    receipt(post, platform, material)  # same material repeated is not ambiguous
    assert metric(post).trusted is True
    receipt(post, platform, material.replace("abcdef12", "abcdef34").replace("_17", "_18"))
    assert metric(post).trusted is False


@pytest.mark.parametrize("platform,material,collector,alias", [
    ("dzen", "https://dzen.ru/a/abcdef12", "dzen_studio_v1", "https://dzen.ru/a/abcdef12?from=feed"),
    ("vk", "https://vk.com/wall-91_17", "vk_wall_v1", "https://www.vk.com/wall-91_17?from=feed"),
])
def test_global_receipt_conflict_blocks_even_without_competing_stat(seeded, platform, material, collector, alias):
    post = seeded(platform, chat=None, message=None)
    other = seeded(platform, chat=None, message=None, age=60)
    for owner in (post, other):
        receipt(owner, platform, alias)
    add_stat(post, platform=platform, material=material, collector=collector,
             day=NOW.date().isoformat())
    assert metric(post).trusted is False


def test_canonicalized_receipt_alias_can_bind_exact_stored_material(seeded):
    post = seeded("vk", chat=None, message=None)
    receipt(post, "vk", "https://www.vk.com/wall-91_17?from=feed")
    add_stat(post, platform="vk", material="https://vk.com/wall-91_17", collector="vk_wall_v1",
             day=NOW.date().isoformat())
    assert metric(post).trusted is True


def test_known_measured_zero_survives_and_daily_cache_ignores_legacy(seeded):
    post = seeded(age=0.25)
    known(post, views=0, reactions=0)
    add_stat(post, views=999, reactions=999)
    assert (metric(post, trusted_only=True).measured, metric(post).views) == (True, 0)
    analytics.write_daily_stats()
    with session_scope() as session:
        row = session.scalars(select(ChannelStat).where(ChannelStat.channel_id == post.channel_id)).one()
        assert (row.posts, row.views_sum, row.reactions_sum, row.err) == (1, 0, 0, None)


@pytest.mark.parametrize("snapshot", ["missing", "legacy", "invalid"])
def test_daily_cache_clears_stale_rates_without_trusted_measurement(seeded, snapshot):
    post = seeded(age=0.25)
    if snapshot == "legacy":
        add_stat(post, views=900, reactions=90)
    elif snapshot == "invalid":
        add_stat(post, views=900, reactions=90, platform="telegram")
    day = post.published_at.date().isoformat()
    with session_scope() as session:
        session.add(ChannelStat(channel_id=post.channel_id, day=day, posts=9,
                                views_sum=900, reactions_sum=90, err=0.5, er=90.0))

    assert analytics.write_daily_stats() == 1
    with session_scope() as session:
        row = session.scalars(select(ChannelStat).where(
            ChannelStat.channel_id == post.channel_id, ChannelStat.day == day)).one()
        assert (row.posts, row.views_sum, row.reactions_sum, row.err, row.er) == (
            1, 0, 0, None, None)


def test_daily_cache_counts_all_publications_but_aggregates_trusted_subset(seeded, monkeypatch):
    from types import SimpleNamespace

    first = seeded(age=0.25)
    second = seeded(age=0.25, message=18)
    third = seeded(age=0.25, message=19)
    with session_scope() as session:
        for post in (second, third):
            session.get(Post, post.id).channel_id = first.channel_id
        session.add(ChannelStat(channel_id=first.channel_id,
                                day=first.published_at.date().isoformat(), er=90.0))
    monkeypatch.setattr(analytics, "get_config", lambda: SimpleNamespace(persona=lambda _: None))
    known(first, views=100, reactions=10)
    add_stat(second, views=900, reactions=90)

    assert analytics.write_daily_stats() == 1
    with session_scope() as session:
        row = session.scalars(select(ChannelStat).where(
            ChannelStat.channel_id == first.channel_id)).one()
        assert (row.posts, row.views_sum, row.reactions_sum, row.err, row.er) == (
            3, 100, 10, 0.1, None)


def test_portfolio_production_loader_requests_trusted_cohort(monkeypatch):
    from tgfarm.s8_analytics.portfolio import portfolio_report
    calls = []

    def load(days, **kwargs):
        calls.append((days, kwargs))
        return []

    monkeypatch.setattr(analytics, "recent_metrics", load)
    assert portfolio_report(30)["measured_posts"] == 0
    assert calls == [(30, {"trusted_only": True})]


def test_legacy_summary_names_unknown_and_cannot_recommend(seeded):
    post = seeded()
    add_stat(post, views=100, reactions=80)
    report = analytics.channel_report(post.channel_id)
    assert (report.best_angle, report.best_hour, report.by_angle, report.by_hour) == (None, None, {}, {})
    assert report.provenance == {
        "version": "metric-provenance-v1", "status": "UNKNOWN", "trusted_posts": 0,
        "legacy_posts": 1, "invalid_snapshots": 0,
    }
    fleet = analytics.fleet_summary()
    channel = next(row for row in fleet["channels"] if row["channel_id"] == post.channel_id)
    assert channel["provenance"] == report.provenance
    assert fleet["provenance"]["status"] == "UNKNOWN"


def test_known_nonzero_recommendation_cache_and_aggregate_marker(seeded):
    post = seeded(age=0.25)
    known(post, views=100, reactions=15, comments=2, forwards=3)
    report = analytics.channel_report(post.channel_id)
    assert (report.best_angle, report.best_hour, report.by_angle) == ("news", 6, {"news": 0.2})
    assert report.provenance["trusted_posts"] == 1
    angle = analytics.angle_performance(channel_id=post.channel_id)["news"]
    assert angle["provenance"] == {"version": "metric-provenance-v1", "cohort": "trusted_primary", "materials": 1}
    assert analytics.metric_trust(metric(post)) is True
    analytics.write_daily_stats()
    with session_scope() as session:
        row = session.scalars(select(ChannelStat).where(ChannelStat.channel_id == post.channel_id)).one()
        assert (row.posts, row.views_sum, row.reactions_sum, row.err) == (1, 100, 15, 0.2)


def test_boolean_trust_without_version_identity_does_not_steer(monkeypatch):
    row = analytics.PostMetrics(post_public_id="fake", channel_id="fake", angle="news",
                                published_at=NOW, views=100, reactions=80, trusted=True)
    monkeypatch.setattr(analytics, "recent_metrics", lambda days: [row])
    assert analytics.metric_trust(row) is False
    assert analytics.angle_performance() == {}


def test_holdout_preserves_publication_count_with_separate_trusted_rates(seeded):
    first = seeded()
    second = seeded(message=18)
    third = seeded(message=19)
    add_stat(first, views=300, reactions=90)
    known(second, views=100, reactions=10)
    report = analytics.holdout_report()["a"]
    assert (report["n"], report["views"], report["quality"]) == (3, 133.3, 0.2)
    assert (report["trusted_measured"], report["trusted_views"], report["trusted_quality"]) == (1, 100.0, 0.1)
    assert report["provenance"]["status"] == "UNKNOWN"
    assert report["provenance"]["trusted_posts"] == 1
