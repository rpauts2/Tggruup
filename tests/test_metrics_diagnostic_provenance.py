"""Diagnostic provenance stays distinct from legacy channel-based inference."""

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy import event

from tgfarm.db.models import Base, Channel, CrosspostLog, Post, PostStat
from tgfarm.s8_analytics import attribution, coverage, dzen_web, freshness


NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
DZEN = "https://dzen.ru/a/DiagnosticArticle123"
TG = "tg:-1001234567890:42"


@pytest.fixture
def diagnostic_db(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'diagnostics.db').as_posix()}")
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    for module in (attribution, coverage, freshness, dzen_web):
        monkeypatch.setattr(module, "session_scope", scope)
    monkeypatch.setattr(dzen_web, "_read_state", lambda: {})
    with scope() as session:
        session.add(Channel(id="tg-source", title="Source", platform="telegram"))
        session.add(Post(id=1, public_id="diagnostic-source", channel_id="tg-source",
                         status="published", published_at=NOW, tg_chat_id=-1001234567890,
                         tg_message_id=42))
        session.add(CrosspostLog(id=1, post_public_id="diagnostic-source", platform="dzen",
                                 status="posted", url=DZEN, remote_id="DiagnosticArticle123",
                                 created_at=NOW))
    try:
        yield scope
    finally:
        engine.dispose()


def add(scope, *, id=1, post_id=1, platform="dzen", material=DZEN,
        collector="dzen_studio_v1", known=True, stamp=NOW, **values):
    counts = dict(views=30, impressions=100, opens=40, reactions=1)
    counts.update(values)
    with scope() as session:
        session.add(PostStat(id=id, post_id=post_id, platform=platform if known else None,
                             material_key=material if known else None,
                             collector=collector if known else None,
                             observed_day=stamp.date().isoformat() if known else None,
                             collected_at=stamp, **counts))


def load(scope):
    with scope() as session:
        return attribution.load_metric_provenance(session)


def test_raw_counts_are_disjoint_and_include_orphans_without_inventing_origin(diagnostic_db):
    add(diagnostic_db)
    add(diagnostic_db, id=2, known=False)
    add(diagnostic_db, id=3, collector="dzen_studio_v99")
    add(diagnostic_db, id=4, post_id=999, platform="vk", material="https://vk.com/wall-999_77",
        collector="vk_wall_v1")
    report = load(diagnostic_db)
    assert {key: report[key] for key in (
        "snapshots_total", "known", "legacy", "invalid", "orphan_snapshots"
    )} == {"snapshots_total": 4, "known": 2, "legacy": 1, "invalid": 1, "orphan_snapshots": 1}
    assert report["snapshots_total"] == report["known"] + report["legacy"] + report["invalid"]
    assert report["platforms"]["dzen"]["known"] == 1
    assert report["platforms"]["telegram"]["legacy_inferred"] == 1
    assert report["platforms"]["telegram"]["inferred_origin"] == "Channel.platform: UNKNOWN"
    assert report["platforms"]["vk"]["known"] == 1
    assert report["platforms"]["vk"]["trusted_measured"] == 0


def test_stored_crosspost_origin_reaches_all_actual_diagnostic_readers(diagnostic_db):
    add(diagnostic_db)
    cov = coverage.measurement_coverage(now=NOW)
    fresh = freshness.metrics_freshness(now=NOW)
    status = dzen_web.metrics_status()
    for report in (cov, fresh, status):
        assert report["provenance"]["known"] == 1
        assert report["provenance"]["legacy"] == 0
    assert cov["platforms"]["telegram"]["stat_rows"] == 0
    assert cov["platforms"]["dzen"]["stat_rows"] == 1
    assert cov["platforms"]["dzen"]["trusted_coverage"] == 1.0
    assert fresh["platforms"]["telegram"]["snapshots"] == 0
    assert fresh["platforms"]["dzen"]["snapshots"] == 1
    assert fresh["platforms"]["dzen"]["age_hours"] == 0.0
    assert status["snapshots"] == 1
    assert status["trusted_measured"] == 1
    collector = next(row for row in fresh["collectors"] if row.get("platform") == "dzen")
    assert collector["rows"] == 1
    telegram = next(row for row in fresh["collectors"] if row.get("platform") == "telegram")
    assert telegram["rows"] == 0


def test_attribution_foreign_known_cannot_inflate_telegram_measurement(diagnostic_db):
    add(diagnostic_db)
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW - timedelta(days=1))
    report = attribution.summarize_attribution(refs, measurements)
    assert report["platforms"]["telegram"]["with_stats"] == 0
    assert report["platforms"]["dzen"]["with_stats"] == 1


@pytest.mark.parametrize("case", ["wrong_material", "receipt_conflict", "wrong_tg_pair"])
def test_attribution_known_rows_require_exact_unambiguous_material_binding(diagnostic_db, case):
    if case == "wrong_tg_pair":
        add(diagnostic_db, platform="telegram", material="tg:-1001234567890:99",
            collector="tg_mtproto_v1")
    else:
        add(diagnostic_db, material=(DZEN + "Wrong") if case == "wrong_material" else DZEN)
    if case == "receipt_conflict":
        with diagnostic_db() as session:
            session.add(CrosspostLog(
                id=2, post_public_id="old-conflicting-owner", platform="dzen",
                status="posted", url=DZEN, created_at=NOW - timedelta(days=400),
            ))
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW - timedelta(days=1))
    report = attribution.summarize_attribution(refs, measurements)
    platform = "telegram" if case == "wrong_tg_pair" else "dzen"
    assert report["platforms"][platform]["with_stats"] == 0
    assert report["platforms"][platform]["trusted_coverage"] == 0.0


def test_attribution_report_labels_legacy_and_adds_separate_trusted_coverage(diagnostic_db):
    add(diagnostic_db, known=False)
    report = attribution.attribution_report(days=30)
    assert report["provenance"]["legacy"] == 1
    assert report["platforms"]["telegram"]["measurement_evidence"] == "UNKNOWN"
    assert report["platforms"]["dzen"]["trusted_coverage"] == 0.0


def test_duplicates_do_not_multiply_materials_and_known_zero_is_successful_observation(diagnostic_db):
    with diagnostic_db() as session:
        session.add(CrosspostLog(id=2, post_public_id="diagnostic-source", platform="dzen",
                                 status="posted", url=DZEN.replace("/a/", "/b/"), created_at=NOW))
    add(diagnostic_db, views=0, impressions=0, opens=0, reactions=0)
    report = load(diagnostic_db)["platforms"]["dzen"]
    assert report["published_materials"] == 1
    assert report["trusted_measured"] == 1
    assert report["trusted_with_signal"] == 0
    assert report["trusted_coverage"] == 1.0
    assert coverage.measurement_coverage(now=NOW)["platforms"]["dzen"]["trusted_measured"] == 1


@pytest.mark.parametrize("conflict_kind", ["receipt", "snapshot", "missing_owner"])
def test_conflicts_outside_window_and_orphan_receipts_stay_in_denominator(diagnostic_db, conflict_kind):
    add(diagnostic_db)
    with diagnostic_db() as session:
        if conflict_kind == "missing_owner":
            session.get(Post, 1).status = "draft"
        elif conflict_kind == "receipt":
            session.add(CrosspostLog(id=2, post_public_id="unknown-old-owner", platform="dzen",
                                     status="posted", url=DZEN, created_at=NOW - timedelta(days=400)))
    if conflict_kind == "snapshot":
        add(diagnostic_db, id=2, post_id=99, stamp=NOW - timedelta(days=400))
    report = load(diagnostic_db)["platforms"]["dzen"]
    assert report["published_materials"] == 1
    assert report["trusted_measured"] == 0
    assert report["trusted_coverage"] == 0.0
    assert report["conflicting_materials"] == int(conflict_kind != "missing_owner")


def test_known_telegram_zero_needs_persisted_pair_and_stays_fresh(diagnostic_db):
    add(diagnostic_db, platform="telegram", material=TG, collector="tg_mtproto_v1",
        views=0, impressions=0, opens=0, reactions=0)
    report = load(diagnostic_db)["platforms"]["telegram"]
    assert report["published_materials"] == 1
    assert report["trusted_measured"] == 1
    assert report["trusted_with_signal"] == 0
    assert report["trusted_coverage"] == 1.0
    fresh = freshness.metrics_freshness(now=NOW + timedelta(hours=25))
    assert fresh["platforms"]["telegram"]["age_hours"] == 25.0
    assert fresh["platforms"]["telegram"]["stale"] is True


def test_invalid_identity_is_never_grouped_as_legacy_platform(diagnostic_db):
    add(diagnostic_db, collector="dzen_studio_v99")
    fresh = freshness.metrics_freshness(now=NOW)
    assert fresh["snapshots_total"] == 1
    assert fresh["platforms"]["telegram"]["snapshots"] == 0
    assert fresh["platforms"]["dzen"]["snapshots"] == 0
    assert coverage.measurement_coverage(now=NOW)["totals"]["stat_rows"] == 0
    assert dzen_web.metrics_status()["snapshots"] == 0


def test_latest_whole_snapshot_signal_does_not_reuse_older_counter_maximum(diagnostic_db):
    add(diagnostic_db, views=999)
    add(diagnostic_db, id=2, stamp=NOW + timedelta(days=1),
        views=0, impressions=0, opens=0, reactions=0)
    row = load(diagnostic_db)["platforms"]["dzen"]
    assert (row["known"], row["trusted_measured"], row["trusted_with_signal"]) == (2, 1, 0)
    assert row["last_trusted_at"] == (NOW + timedelta(days=1)).isoformat()


def test_empty_denominator_is_none_for_every_trusted_platform(diagnostic_db):
    with diagnostic_db() as session:
        session.delete(session.get(CrosspostLog, 1))
        session.get(Post, 1).tg_chat_id = None
    report = load(diagnostic_db)
    assert report["snapshots_total"] == 0
    for row in report["platforms"].values():
        assert row["published_materials"] == 0
        assert row["trusted_coverage"] is None


def test_draft_receipt_owner_cannot_hide_telegram_material_conflict(diagnostic_db):
    add(diagnostic_db, platform="telegram", material=TG, collector="tg_mtproto_v1")
    with diagnostic_db() as session:
        session.add(Post(id=2, public_id="draft-pair-owner", channel_id="tg-source", status="draft",
                         tg_chat_id=-1001234567890, tg_message_id=42))
    row = load(diagnostic_db)["platforms"]["telegram"]
    assert row["published_materials"] == 1
    assert row["conflicting_materials"] == 1
    assert row["trusted_measured"] == 0


def test_known_zero_vk_is_a_successful_fresh_observation(diagnostic_db, monkeypatch):
    from types import SimpleNamespace

    material = "https://vk.com/wall-12345_42"
    with diagnostic_db() as session:
        session.add(CrosspostLog(post_public_id="diagnostic-source", platform="vk", status="posted",
                                 url=material, created_at=NOW))
    add(diagnostic_db, platform="vk", material=material, collector="vk_wall_v1",
        views=0, impressions=0, opens=0, reactions=0)
    monkeypatch.setattr(freshness, "get_settings", lambda: SimpleNamespace(vk_user_token=""))
    row = freshness.metrics_freshness(now=NOW)["platforms"]["vk"]
    assert row["trusted_measured"] == 1
    assert row["trusted_with_signal"] == 0
    assert row["status"] == "ok"


def test_scoped_attribution_does_not_use_global_trusted_denominator(diagnostic_db):
    add(diagnostic_db, platform="telegram", material=TG, collector="tg_mtproto_v1")
    with diagnostic_db() as session:
        session.add(Channel(id="other-scope", title="Other", platform="telegram"))
        session.add(Post(id=2, public_id="other-scope-post", channel_id="other-scope",
                         status="published", published_at=NOW, tg_chat_id=-1001234567890,
                         tg_message_id=43))
    report = attribution.attribution_report(channel_ids=["other-scope"])
    assert report["platforms"]["telegram"]["publications"] == 1
    assert report["platforms"]["telegram"]["trusted_coverage"] == 0.0


def test_missing_analytics_table_returns_structured_errors(diagnostic_db):
    with diagnostic_db() as session:
        PostStat.__table__.drop(session.get_bind())
    assert coverage.measurement_coverage(now=NOW)["error"]
    assert freshness.metrics_freshness(now=NOW)["error"]


def test_channel_lookup_is_chunked_under_sqlite_historical_bind_limit(diagnostic_db):
    with diagnostic_db() as session:
        for index in range(501):
            channel = f"extra-{index}"
            session.add(Channel(id=channel, title=channel, platform="telegram"))
            session.add(Post(public_id=channel, channel_id=channel, status="draft"))
        session.flush()
        connection = session.connection()

        def limit_parameters(_conn, _cursor, _statement, parameters, _context, _many):
            assert len(parameters) <= 500

        event.listen(connection, "before_cursor_execute", limit_parameters)
        try:
            assert attribution.load_metric_provenance(session)["snapshots_total"] == 0
        finally:
            event.remove(connection, "before_cursor_execute", limit_parameters)


def test_old_material_cannot_measure_different_in_window_receipt_same_owner(diagnostic_db):
    add(diagnostic_db)
    with diagnostic_db() as session:
        session.get(CrosspostLog, 1).created_at = NOW - timedelta(days=400)
        session.add(CrosspostLog(id=2, post_public_id="diagnostic-source", platform="dzen",
                                 status="posted", url=DZEN + "Different", created_at=NOW))
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW - timedelta(days=1))
    report = attribution.summarize_attribution(refs, measurements)
    assert report["platforms"]["dzen"]["with_stats"] == 0


@pytest.mark.parametrize("platform,material,collector", [
    ("dzen", DZEN, "dzen_studio_v1"),
    ("vk", "https://vk.com/wall-12345_42", "vk_wall_v1"),
])
def test_known_crosspost_materials_not_primary_channel_and_duplicate_receipts_count_once(
    diagnostic_db, platform, material, collector,
):
    with diagnostic_db() as session:
        original = session.get(CrosspostLog, 1)
        original.platform, original.url = platform, material
        session.add(CrosspostLog(id=2, post_public_id="diagnostic-source", platform=platform,
                                 status="posted", url=material, created_at=NOW))
    add(diagnostic_db, platform=platform, material=material, collector=collector)
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW - timedelta(days=1))
    report = attribution.summarize_attribution(refs, measurements)
    assert report["platforms"][platform]["publications"] == 1
    assert report["platforms"][platform]["with_stats"] == 1
    assert report["platforms"][platform]["trusted_coverage"] == 1.0


def test_two_distinct_known_dzen_materials_for_same_owner_are_independent(diagnostic_db):
    add(diagnostic_db)
    with diagnostic_db() as session:
        session.add(CrosspostLog(id=2, post_public_id="diagnostic-source", platform="dzen",
                                 status="posted", url=DZEN + "Second", created_at=NOW))
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW - timedelta(days=1))
    report = attribution.summarize_attribution(refs, measurements)["platforms"]["dzen"]
    assert (report["publications"], report["with_stats"], report["trusted_coverage"]) == (2, 1, 0.5)


def _telegram_receipt(scope):
    with scope() as session:
        session.add(CrosspostLog(
            post_public_id="diagnostic-source", platform="telegram", status="posted",
            url="https://t.me/c/1234567890/42", remote_id="42", created_at=NOW,
        ))


def test_foreign_known_snapshot_cannot_cover_primary_publication(diagnostic_db):
    _telegram_receipt(diagnostic_db)
    add(diagnostic_db)
    report = coverage.measurement_coverage(now=NOW)
    primary = report["platforms"]["telegram"]
    assert (primary["published"], primary["measured_posts"],
            primary["measured_published"], primary["measured_evidenced"]) == (1, 0, 0, 0)
    assert (report["coverage"], report["coverage_evidenced"]) == (0.0, 0.0)
    assert report["platforms"]["dzen"]["trusted_coverage"] == 1.0


def test_destination_snapshots_do_not_multiply_primary_coverage(diagnostic_db):
    _telegram_receipt(diagnostic_db)
    add(diagnostic_db)
    add(diagnostic_db, id=2, platform="telegram", material=TG, collector="tg_mtproto_v1")
    with diagnostic_db() as session:
        session.add(CrosspostLog(
            post_public_id="diagnostic-source", platform="vk", status="posted",
            url="https://vk.com/wall-12345_42", remote_id="42", created_at=NOW,
        ))
    add(diagnostic_db, id=3, platform="vk", material="https://vk.com/wall-12345_42",
        collector="vk_wall_v1")
    report = coverage.measurement_coverage(now=NOW)
    assert report["totals"]["measured_posts"] == 3
    assert (report["totals"]["published"], report["totals"]["measured_published"]) == (1, 1)
    assert (report["coverage"], report["coverage_evidenced"]) == (1.0, 1.0)
    assert [report["platforms"][name]["trusted_coverage"]
            for name in ("telegram", "dzen", "vk")] == [1.0, 1.0, 1.0]


def test_known_telegram_attribution_survives_current_channel_platform_change(diagnostic_db):
    add(diagnostic_db, platform="telegram", material=TG, collector="tg_mtproto_v1")
    with diagnostic_db() as session:
        session.get(Channel, "tg-source").platform = "vk"
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW)
    report = attribution.summarize_attribution(refs, measurements, platforms=("telegram",))
    assert (report["platforms"]["telegram"]["publications"],
            report["platforms"]["telegram"]["with_stats"],
            report["platforms"]["telegram"]["trusted_coverage"]) == (1, 1, 1.0)


def test_legacy_telegram_attribution_does_not_gain_trust_after_channel_change(diagnostic_db):
    add(diagnostic_db, known=False)
    with diagnostic_db() as session:
        session.get(Channel, "tg-source").platform = "vk"
    refs, measurements = attribution.collect_refs_and_measurements(cutoff=NOW)
    report = attribution.summarize_attribution(refs, measurements, platforms=("telegram",))
    assert (report["platforms"]["telegram"]["publications"],
            report["platforms"]["telegram"]["with_stats"],
            report["platforms"]["telegram"]["trusted_coverage"]) == (0, 0, None)


def test_published_crosspost_outside_primary_population_is_not_called_a_draft(diagnostic_db):
    add(diagnostic_db)
    with diagnostic_db() as session:
        session.add(Channel(id="dzen-primary", title="Dzen primary", platform="dzen"))
        for post_id in (2, 3):
            public_id = f"primary-dzen-{post_id}"
            session.add(Post(id=post_id, public_id=public_id, channel_id="dzen-primary",
                             status="published", published_at=NOW))
            session.add(CrosspostLog(post_public_id=public_id, platform="dzen",
                                     status="posted", url=DZEN + str(post_id), created_at=NOW))
    add(diagnostic_db, id=2, post_id=2, material=DZEN + "2")
    row = coverage.measurement_coverage(now=NOW)["platforms"]["dzen"]
    assert (row["published"], row["measured_published"], row["measured_posts"],
            row["trusted_measured"], row["published_materials"], row["status"]) == (
                2, 1, 2, 2, 3, "partial")
    assert row["reason"] == (
        "измерено 1 из 2 основных публикаций; постов со снимками "
        "вне выборки основных опубликованных постов: 1"
    )
