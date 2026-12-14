"""Actual API, style and distribution consumers must bind primary metric identity."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tgfarm.db.models import Base, Channel, ChannelStat, CrosspostLog, Post, PostStat


NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
MATERIAL = "tg:-1001234567890:42"


@pytest.fixture
def isolated_metrics(tmp_path, monkeypatch):
    from tgfarm import api, distribution, style

    engine = create_engine(f"sqlite:///{(tmp_path / 'consumers.db').as_posix()}")
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    for module in (api, distribution, style):
        monkeypatch.setattr(module, "session_scope", scope)
    with scope() as session:
        session.add(Channel(id="metric-primary", title="Primary", platform="telegram",
                            tg_chat_id=-1009999999999, enabled=True, niche="tech"))
        session.add(Post(id=1, public_id="metric-primary-post", channel_id="metric-primary",
                         hook="Primary trusted words", body="Source-backed primary article.",
                         status="published", tg_chat_id=-1001234567890, tg_message_id=42,
                         published_at=NOW - timedelta(hours=2), created_at=NOW - timedelta(hours=3)))
    try:
        yield scope
    finally:
        engine.dispose()


def stat(scope, *, id=1, post_id=1, known=True, platform="telegram", material=MATERIAL,
         collector="tg_mtproto_v1", stamp=NOW, **counters):
    values = dict(impressions=200, opens=50, views=100, reactions=8, comments=1, forwards=1)
    values.update(counters)
    with scope() as session:
        session.add(PostStat(
            id=id, post_id=post_id, collected_at=stamp,
            platform=platform if known else None, material_key=material if known else None,
            collector=collector if known else None,
            observed_day=stamp.astimezone(UTC).date().isoformat() if known else None,
            **values,
        ))


def foreign_latest(scope):
    stat(scope, id=2, platform="vk", material="https://vk.com/wall-12345_42",
         collector="vk_wall_v1", stamp=NOW + timedelta(minutes=2), views=9999)


def test_api_detail_list_and_trace_use_same_primary_whole_snapshot(isolated_metrics):
    from tgfarm import api

    stat(isolated_metrics)
    foreign_latest(isolated_metrics)
    detail = api._post_detail("metric-primary-post")
    with isolated_metrics() as session:
        listed = api._post_view(session, session.get(Post, 1), detail=False)
    trace = api._post_trace("metric-primary-post")
    for payload in (detail, listed):
        assert (payload["views"], payload["impressions"], payload["opens"]) == (100, 200, 50)
        assert payload["metric_provenance"] == {
            "version": "metric-provenance-v1", "status": "known", "evidence": "CODE_VERIFIED",
            "platform": "telegram", "material_key": MATERIAL, "collector": "tg_mtproto_v1",
            "observed_day": "2026-12-13", "collected_at": NOW.isoformat(),
            "known_rows": 2, "legacy_rows": 0, "invalid_rows": 0,
        }
    assert trace["stats"] == {"views": 100, "impressions": 200, "opens": 50}
    assert trace["metric_provenance"] == detail["metric_provenance"]


def test_api_latest_whole_primary_snapshot_preserves_measured_zero(isolated_metrics):
    from tgfarm import api

    stat(isolated_metrics, reactions=99)
    # A new observation day, not a second row violating the storage uniqueness rule.
    stat(isolated_metrics, id=2, stamp=NOW + timedelta(days=1), views=0,
         impressions=0, opens=0, reactions=0, comments=0, forwards=0)
    payload = api._post_detail("metric-primary-post")
    assert (payload["views"], payload["impressions"], payload["opens"], payload["er"]) == (0, 0, 0, 0.0)
    assert payload["metric_provenance"]["status"] == "known"
    assert payload["metric_provenance"]["observed_day"] == "2026-12-14"


def test_api_legacy_display_has_explicit_unknown_origin(isolated_metrics):
    from tgfarm import api

    stat(isolated_metrics, known=False, views=321)
    foreign_latest(isolated_metrics)
    detail = api._post_detail("metric-primary-post")
    assert detail["views"] == 321
    assert detail["metric_provenance"] == {
        "version": "metric-provenance-v1", "status": "legacy", "evidence": "UNKNOWN",
        "platform": None, "material_key": None, "collector": None,
        "observed_day": None, "collected_at": NOW.isoformat(),
        "known_rows": 1, "legacy_rows": 1, "invalid_rows": 0,
    }
    assert api._post_trace("metric-primary-post")["metric_provenance"] == detail["metric_provenance"]


@pytest.mark.parametrize("platform,material,collector", [
    ("dzen", "https://dzen.ru/a/ABCdef_123", "dzen_studio_v1"),
    ("vk", "https://vk.com/wall-12345_42", "vk_wall_v1"),
])
def test_api_binds_nontelegram_primary_to_verified_receipt(isolated_metrics, platform, material, collector):
    from tgfarm import api

    with isolated_metrics() as session:
        session.get(Channel, "metric-primary").platform = platform
        session.add(CrosspostLog(post_public_id="metric-primary-post", platform=platform,
                                 status="posted", url=material, created_at=NOW))
    stat(isolated_metrics, platform=platform, material=material, collector=collector)
    stat(isolated_metrics, id=2, stamp=NOW + timedelta(minutes=2), views=9999)
    payload = api._post_detail("metric-primary-post")
    assert payload["views"] == 100
    assert payload["metric_provenance"]["platform"] == platform
    assert payload["metric_provenance"]["material_key"] == material
    assert payload["metric_provenance"]["status"] == "known"


@pytest.mark.parametrize("platform,material,collector", [
    ("dzen", "https://dzen.ru/a/ABCdef_123", "dzen_studio_v1"),
    ("vk", "https://vk.com/wall-12345_42", "vk_wall_v1"),
])
def test_api_refuses_material_claimed_by_receipt_outside_window(
    isolated_metrics, platform, material, collector,
):
    from tgfarm import api

    with isolated_metrics() as session:
        session.get(Channel, "metric-primary").platform = platform
        session.add(CrosspostLog(post_public_id="metric-primary-post", platform=platform,
                                 status="posted", url=material, created_at=NOW))
        session.add(CrosspostLog(post_public_id="other-outside-window", platform=platform,
                                 status="posted", url=material, created_at=NOW - timedelta(days=400)))
    stat(isolated_metrics, platform=platform, material=material, collector=collector)
    payload = api._post_detail("metric-primary-post")
    assert payload["views"] == 0
    assert payload["metric_provenance"]["status"] == "conflict"


def test_api_cannot_bind_telegram_identity_from_current_channel_settings(isolated_metrics):
    from tgfarm import api

    stat(isolated_metrics)
    with isolated_metrics() as session:
        session.get(Post, 1).tg_chat_id = None
        session.get(Channel, "metric-primary").tg_chat_id = -1001234567890
    payload = api._post_detail("metric-primary-post")
    assert payload["views"] == 0
    assert payload["metric_provenance"]["status"] == "missing"


def test_posts_list_resolves_metric_cohorts_once_for_its_batch(isolated_metrics, monkeypatch):
    from tgfarm import api

    with isolated_metrics() as session:
        session.add(Post(id=2, public_id="other-list-post", channel_id="metric-primary",
                         status="published", tg_chat_id=-1001234567890, tg_message_id=43,
                         published_at=NOW, created_at=NOW))
    stat(isolated_metrics)
    calls = []
    original = api.post_metric_cohorts

    def loader(session, posts):
        posts = list(posts)
        calls.append(sorted(post.id for post in posts))
        return original(session, posts)

    monkeypatch.setattr(api, "post_metric_cohorts", loader)
    result = api._posts(None, "metric-primary", 20)
    assert len(result) == 2
    assert calls == [[1, 2]]


@pytest.mark.parametrize("kind", ["missing", "foreign", "invalid", "conflict"])
def test_api_excludes_unbound_metrics_and_reports_reason(isolated_metrics, kind):
    from tgfarm import api

    if kind == "foreign":
        foreign_latest(isolated_metrics)
    elif kind == "invalid":
        stat(isolated_metrics, collector="tg_mtproto_v999")
    elif kind == "conflict":
        stat(isolated_metrics)
        with isolated_metrics() as session:
            session.add(Post(id=2, public_id="outside-window-conflict", channel_id="metric-primary",
                             status="published", tg_chat_id=-1001234567890, tg_message_id=42,
                             published_at=NOW - timedelta(days=400)))
    payload = api._post_detail("metric-primary-post")
    assert payload["views"] == 0
    evidence = payload["metric_provenance"]
    assert evidence["status"] == ("missing" if kind == "foreign" else kind)
    assert evidence["evidence"] == "UNKNOWN"
    assert evidence["collector"] is None
    assert evidence["collected_at"] is None
    assert evidence["invalid_rows"] == int(kind == "invalid")


def test_preview_reports_same_metric_provenance_as_detail(isolated_metrics, monkeypatch):
    from tgfarm import api, s5_quality

    stat(isolated_metrics)
    foreign_latest(isolated_metrics)
    draft = SimpleNamespace(hook="Preview", body="Body", cta="", hashtags=[], sources=[])
    monkeypatch.setattr(s5_quality, "load_draft", lambda _id: (draft, "metric-primary"))
    monkeypatch.setattr(api, "get_config", lambda: SimpleNamespace(persona=lambda _id: None))
    result = api._preview_post("metric-primary-post")
    assert result["metric_provenance"] == api._post_detail("metric-primary-post")["metric_provenance"]
    assert result["text"] == "Preview\n\nBody"


def dashboard(monkeypatch):
    from tgfarm import api

    monkeypatch.setattr(api.pipeline, "status", lambda: {})
    monkeypatch.setattr(api.pipeline, "collect_alerts", lambda: [])
    monkeypatch.setattr(api, "_capabilities", lambda: {})
    monkeypatch.setattr(api, "get_config", lambda: SimpleNamespace(sources=[]))
    return api._status_payload()["kpis"]


def test_dashboard_labels_old_channel_cache_and_recomputes_trusted_er(isolated_metrics, monkeypatch):
    stat(isolated_metrics)
    foreign_latest(isolated_metrics)
    with isolated_metrics() as session:
        session.add(ChannelStat(channel_id="metric-primary", day="2026-12-12", err=0.99))
        session.add(ChannelStat(channel_id="metric-primary", day="2026-12-13", err=None))
    kpis = dashboard(monkeypatch)
    assert kpis["avg_er"] == 0.99
    assert kpis["avg_er_provenance"] == {
        "status": "unknown", "evidence": "UNKNOWN", "source": "channel_stats",
        "rows": 2, "measured_rows": 1,
    }
    assert kpis["trusted_avg_er"] == 0.1
    assert kpis["trusted_avg_er_provenance"] == {
        "version": "metric-provenance-v1", "status": "known", "evidence": "CODE_VERIFIED",
        "measured_posts": 1, "rate_posts": 1,
    }


def test_dashboard_cannot_promote_cache_or_legacy_to_trusted_average(isolated_metrics, monkeypatch):
    stat(isolated_metrics, known=False)
    with isolated_metrics() as session:
        session.add(ChannelStat(channel_id="metric-primary", day="2026-12-13", err=0.88))
    kpis = dashboard(monkeypatch)
    assert kpis["avg_er"] == 0.88
    assert kpis["trusted_avg_er"] is None
    assert kpis["trusted_avg_er_provenance"] == {
        "version": "metric-provenance-v1", "status": "missing", "evidence": "UNKNOWN",
        "measured_posts": 0, "rate_posts": 0,
    }


@pytest.mark.parametrize("kind", ["legacy", "foreign", "invalid", "missing", "conflict"])
def test_style_uses_no_untrusted_samples_even_with_zero_threshold(isolated_metrics, monkeypatch, kind):
    from tgfarm import style

    monkeypatch.setattr(style, "datetime", SimpleNamespace(now=lambda _tz: NOW))
    if kind == "legacy":
        stat(isolated_metrics, known=False)
    elif kind == "foreign":
        foreign_latest(isolated_metrics)
    elif kind == "invalid":
        stat(isolated_metrics, collector="tg_mtproto_v999")
    elif kind == "conflict":
        stat(isolated_metrics)
        with isolated_metrics() as session:
            session.add(Post(id=2, public_id="other-old-owner", channel_id="metric-primary",
                             tg_chat_id=-1001234567890, tg_message_id=42,
                             published_at=NOW - timedelta(days=400)))
    profile = style.style_profile("metric-primary", min_quality=0.0)
    assert profile.samples == 0
    assert profile.top_tokens == []


def test_style_quality_uses_primary_snapshot_and_ignores_foreign_latest(isolated_metrics, monkeypatch):
    from tgfarm import style

    monkeypatch.setattr(style, "datetime", SimpleNamespace(now=lambda _tz: NOW))
    stat(isolated_metrics)
    foreign_latest(isolated_metrics)
    profile = style.style_profile("metric-primary")
    assert profile.samples == 1
    assert profile.quality == 0.25


@pytest.mark.parametrize("kind", ["known", "legacy", "foreign", "invalid", "conflict"])
def test_distribution_actual_plan_passes_only_primary_trusted_snapshot_to_ranking(
    isolated_metrics, monkeypatch, kind,
):
    from tgfarm import distribution, platforms
    from tgfarm.s9_growth import adapters

    if kind in {"known", "conflict"}:
        stat(isolated_metrics)
        foreign_latest(isolated_metrics)
    elif kind == "legacy":
        stat(isolated_metrics, known=False)
    elif kind == "foreign":
        foreign_latest(isolated_metrics)
    else:
        stat(isolated_metrics, collector="tg_mtproto_v999")
    if kind == "conflict":
        with isolated_metrics() as session:
            session.add(Post(id=2, public_id="old-distribution-owner", channel_id="metric-primary",
                             status="published", tg_chat_id=-1001234567890, tg_message_id=42,
                             published_at=NOW - timedelta(days=400)))
    captured = []

    def score(_post, _platform, **kwargs):
        captured.append(kwargs["stat"])
        return {"eligible": True, "score": 0.8, "topic": "tech", "reason": "test"}

    monkeypatch.setattr(distribution, "score_post_for_platform", score)
    monkeypatch.setattr(distribution, "PLATFORM_RULES", {"x": distribution.PLATFORM_RULES["x"]})
    monkeypatch.setattr(distribution, "get_settings", lambda: SimpleNamespace(
        mode="dry", live=False, approval_required=False, video_enabled=False,
    ))
    monkeypatch.setattr(distribution, "get_config_personas", lambda: [])
    monkeypatch.setattr(platforms, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(platforms, "get_platform_catalog", lambda: {"platforms": [{"id": "x"}]})
    monkeypatch.setattr(adapters, "ADAPTERS", {"x": SimpleNamespace(configured=lambda: True)})
    result = distribution.build_distribution_plan(now=NOW)
    assert len(captured) == 1
    if kind == "known":
        assert captured[0].views == 100
        assert captured[0].material_key == MATERIAL
    else:
        assert captured == [None]
    assert result["platforms"][0]["eligible_count"] == 1
