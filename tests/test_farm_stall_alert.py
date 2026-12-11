"""A farm that stopped producing must say so instead of looking merely quiet.

Measured read-only on the live base (2026-12-11): the newest published post is
2026-11-17 01:47:28 and the newest `cycle` row is 2026-11-22 07:44:30 — 19 days
of silence with 766 published posts behind it, on a disk that is 99% full
(4.4 GB free of 238 GB). No alert fired, because every existing watchdog alert
watches a *stage*: a stage that throws, a stage that times out, a stage that
drafts offline. A farm whose scheduler stopped producing new `cycle` rows at all
raises nothing, and that is exactly the failure the owner cannot see from the
dashboard.

The rule is deliberately narrow: live mode, at least one enabled channel, and
*both* no publication and no new cycle inside the window. Dry/off runs and an
empty base must stay silent — a fresh install is not an outage.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from tgfarm import pipeline

#: Pinned, because `_farm_stall_alert` is pure: it takes `now` from its caller
#: and never reads the clock itself. A test that used `datetime.now()` would
#: stop testing the arithmetic it claims to test as soon as the month rolls.
NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)


def _alert(**overrides):
    base = {
        "mode": "live",
        "enabled_channels": 2,
        "last_published_at": NOW - timedelta(days=19),
        "last_cycle_at": NOW - timedelta(days=19),
        "now": NOW,
        "window_hours": 72,
    }
    base.update(overrides)
    return pipeline._farm_stall_alert(**base)


def test_a_live_farm_silent_for_19_days_is_an_error():
    alert = _alert()

    assert alert is not None, "19 days without a publication must not be silent"
    assert alert["code"] == "farm_stalled"
    assert alert["level"] == "error"
    assert "19" in alert["message"], alert["message"]


def test_a_farm_that_published_recently_is_healthy():
    assert _alert(last_published_at=NOW - timedelta(hours=2)) is None


def test_a_cycle_that_keeps_running_while_publication_is_stuck_is_not_this_alert():
    """A running but non-publishing farm has a different cause; this alert is silence."""
    alert = _alert(
        last_published_at=NOW - timedelta(days=19),
        last_cycle_at=NOW - timedelta(minutes=5),
    )
    assert alert is None


def test_dry_and_off_modes_are_not_outages():
    for mode in ("dry", "off"):
        assert _alert(mode=mode) is None, mode


def test_an_empty_base_is_not_an_outage():
    assert _alert(last_published_at=None, last_cycle_at=None) is None


def test_a_farm_with_no_enabled_channel_is_not_an_outage():
    assert _alert(enabled_channels=0) is None


def test_the_message_names_the_last_known_publication_and_the_window():
    alert = _alert()

    assert alert is not None
    message = alert["message"]
    # 19 days before the pinned `now` is 2026-11-22.
    assert "2026-11-22" in message, message
    assert "72" in message, message


# ------------------------------------------------------- the seam itself (§4)
# A correct predicate nobody calls is dead code. `collect_alerts` is the one
# function the watchdog and `/api/status` both read, so the rule has to reach
# the list from there — with the two inputs it needs taken from the database,
# not handed in by the caller. These tests run against a private SQLite file so
# the shared test database is never silenced for the tests that follow.


def _settings_for_alerts(**overrides):
    base = dict(
        live=True,
        mode="live",
        online=False,
        alert_no_publish_hours=3,
        cycle_timeout_min=60,
        cycle_stale_min=45,
        alert_cooldown_min=60,
        alert_heartbeat_hours=24,
        queue_backlog_alert_threshold=10**6,
        editorial_backlog_alert_threshold=10**6,
        backup_max_age_hours=10**6,
        platform_auth_max_age_hours=10**6,
        disk_free_warn_gb=0.0,
        disk_free_critical_gb=0.0,
        ai_daily_budget=10**6,
        provider_chain=["offline"],
    )
    base.update(overrides)
    return SimpleNamespace(**base)


@pytest.fixture()
def farm(tmp_path, monkeypatch):
    """A private schema, wired in where `collect_alerts` expects the real one."""
    from sqlalchemy import create_engine
    from sqlalchemy.orm import sessionmaker

    from tgfarm.db.models import Base

    engine = create_engine(f"sqlite:///{(tmp_path / 'farm.db').as_posix()}")
    Base.metadata.create_all(engine)
    factory = sessionmaker(bind=engine, expire_on_commit=False, future=True)

    @contextmanager
    def scope():
        session = factory()
        try:
            yield session
            session.commit()
        except Exception:
            session.rollback()
            raise
        finally:
            session.close()

    monkeypatch.setattr(pipeline, "session_scope", scope)
    try:
        yield factory
    finally:
        engine.dispose()


def _silence_farm(factory, *, days: int = 19) -> None:
    """Published long ago, and the scheduler stopped writing `cycle` rows then.

    An enabled channel is part of the shape on purpose: the live base has 60 of
    them, and without one the rule would be answering a different question.
    """
    from tgfarm.db.models import Channel, PipelineRun, Post

    with factory() as session:
        session.add(Channel(id="zen_misc_ru", platform="dzen", enabled=True))
        session.add(
            Post(
                public_id="stall-old",
                channel_id="zen_misc_ru",
                hook="хук",
                body="тело",
                status="published",
                published_at=NOW - timedelta(days=days),
            )
        )
        session.add(
            PipelineRun(
                run_id="stallrun",
                stage="cycle",
                status="ok",
                created_at=NOW - timedelta(days=days),
            )
        )
        session.commit()


def test_collect_alerts_reports_a_stalled_farm(farm, monkeypatch):
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings_for_alerts())
    _silence_farm(farm)

    alerts = pipeline.collect_alerts(NOW)
    stalled = [a for a in alerts if a["code"] == "farm_stalled"]

    assert stalled, "a farm silent for 19 days must raise it from collect_alerts"
    assert stalled[0]["level"] == "error"
    assert "19" in stalled[0]["message"], stalled[0]["message"]


def test_collect_alerts_stays_silent_while_the_cycle_keeps_running(farm, monkeypatch):
    """Cycling but not publishing is a different fault — this alert must not fire."""
    from tgfarm.db.models import PipelineRun

    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings_for_alerts())
    _silence_farm(farm)
    with farm() as session:
        session.add(PipelineRun(run_id="freshrun", stage="cycle", status="ok", created_at=NOW))
        session.commit()

    codes = [a["code"] for a in pipeline.collect_alerts(NOW)]

    assert "farm_stalled" not in codes


def test_the_window_is_configurable_through_the_setting(farm, monkeypatch):
    """72 h is a default, not a constant baked into the call site."""
    monkeypatch.setattr(
        pipeline,
        "get_settings",
        lambda: _settings_for_alerts(alert_farm_stall_hours=24 * 40),
    )
    _silence_farm(farm, days=19)

    codes = [a["code"] for a in pipeline.collect_alerts(NOW)]

    assert "farm_stalled" not in codes, "19 days of silence is inside a 40-day window"


def test_collect_alerts_does_not_call_a_stall_in_dry_mode(farm, monkeypatch):
    monkeypatch.setattr(
        pipeline,
        "get_settings",
        lambda: _settings_for_alerts(live=False, mode="dry"),
    )
    _silence_farm(farm)

    codes = [a["code"] for a in pipeline.collect_alerts(NOW)]

    assert "farm_stalled" not in codes


def test_collect_alerts_counts_enabled_channels_from_the_database(farm, monkeypatch):
    """A base with no enabled channel is not an outage, even when it is silent."""
    from tgfarm.db.models import Channel

    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings_for_alerts())
    _silence_farm(farm)
    with farm() as session:
        session.execute(update(Channel).values(enabled=False))
        session.commit()

    codes = [a["code"] for a in pipeline.collect_alerts(NOW)]

    assert "farm_stalled" not in codes


def test_the_backlog_alert_reads_the_gate_the_publish_tick_journalled(farm, monkeypatch):
    """Seam: `collect_alerts` passes the tick's own reason, not a guess.

    A gated queue whose only refusal is the platform's daily cap must not be
    described to the operator as waiting for approval. The gate is already in the
    journal (`publish_tick` → `decision.gates`), so the alert has to read it.
    """
    from tgfarm.db.models import Channel, PipelineRun, Post

    monkeypatch.setattr(
        pipeline,
        "get_settings",
        lambda: _settings_for_alerts(
            approval_required=False,
            queue_backlog_alert_threshold=10**6,
            editorial_backlog_alert_threshold=1,
        ),
    )
    with farm() as session:
        session.add(Channel(id="vk_misc_ru", platform="vk", enabled=True))
        for index in range(3):
            session.add(
                Post(
                    public_id=f"gated-{index}",
                    channel_id="vk_misc_ru",
                    hook="хук",
                    body="тело",
                    status="gated",
                    created_at=NOW - timedelta(days=39 - index),
                )
            )
        session.add(
            PipelineRun(
                run_id="tick-gate",
                stage="publish_tick",
                status="ok",
                created_at=NOW - timedelta(hours=1),
                meta={"decision": {"reason": "gated", "gates": {"daily_cap": 3}}},
            )
        )
        session.commit()

    alerts = pipeline.collect_alerts(NOW)
    backlog = [a for a in alerts if a["code"] == "editorial_review_backlog"]

    assert backlog, [a["code"] for a in alerts]
    message = backlog[0]["message"]
    assert "daily_cap" in message, message
    assert "одобрен" not in message, message
    assert "39" in message, message
