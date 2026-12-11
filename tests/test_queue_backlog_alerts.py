from __future__ import annotations


def test_queue_backlog_alerts_are_quiet_when_live_mode_is_disabled():
    from tgfarm.pipeline import _queue_backlog_alerts

    assert _queue_backlog_alerts(
        500,
        500,
        live=False,
        scheduled_threshold=100,
        gated_threshold=50,
    ) == []


def test_queue_backlog_alerts_warn_for_scheduled_and_editorial_queues():
    from tgfarm.pipeline import _queue_backlog_alerts

    alerts = _queue_backlog_alerts(
        120,
        60,
        live=True,
        scheduled_threshold=100,
        gated_threshold=50,
    )

    assert [item["code"] for item in alerts] == [
        "scheduled_queue_backlog",
        "editorial_review_backlog",
    ]
    assert all(item["level"] == "warning" for item in alerts)
    assert "120 постов" in alerts[0]["message"]
    assert "60 постов" in alerts[1]["message"]


def test_queue_backlog_alert_escalates_a_severely_overloaded_publish_queue():
    from tgfarm.pipeline import _queue_backlog_alerts

    alerts = _queue_backlog_alerts(
        250,
        0,
        live=True,
        scheduled_threshold=100,
        gated_threshold=50,
    )

    assert len(alerts) == 1
    assert alerts[0]["level"] == "error"
    assert alerts[0]["code"] == "scheduled_queue_backlog"


def test_queue_backlog_alert_thresholds_are_clamped_and_messages_expose_no_post_text():
    from tgfarm.pipeline import _queue_backlog_alerts

    alerts = _queue_backlog_alerts(
        1,
        1,
        live=True,
        scheduled_threshold=0,
        gated_threshold=-5,
    )

    assert [item["code"] for item in alerts] == [
        "scheduled_queue_backlog",
        "editorial_review_backlog",
    ]
    assert all("secret title" not in repr(item) for item in alerts)


def test_editorial_backlog_names_approval_only_when_approval_is_what_holds_it():
    """A queue nobody approved is not a queue awaiting approval.

    Live base 2026-12-11: 638 gated posts, `TGFARM_APPROVAL_REQUIRED=false`, and
    the last 60 `publish_tick` rows all carried `reason: gated` with
    `gates: {daily_cap: …}`. The alert still said "638 постов ожидают
    редакционного одобрения", which names a blocker that is switched off and
    hides the one that is actually holding them.
    """
    from tgfarm.pipeline import _queue_backlog_alerts

    awaiting_approval = _queue_backlog_alerts(
        0,
        638,
        live=True,
        scheduled_threshold=600,
        gated_threshold=50,
        approval_required=True,
    )
    held_by_cap = _queue_backlog_alerts(
        0,
        638,
        live=True,
        scheduled_threshold=600,
        gated_threshold=50,
        approval_required=False,
    )

    assert awaiting_approval[0]["code"] == "editorial_review_backlog"
    assert "одобрен" in awaiting_approval[0]["message"]
    assert held_by_cap[0]["code"] == "editorial_review_backlog"
    assert "одобрен" not in held_by_cap[0]["message"], held_by_cap[0]["message"]


def test_editorial_backlog_can_name_the_gate_the_publish_tick_reported():
    """The reason the tick journalled is the reason the operator should read."""
    from tgfarm.pipeline import _queue_backlog_alerts

    alerts = _queue_backlog_alerts(
        0,
        638,
        live=True,
        scheduled_threshold=600,
        gated_threshold=50,
        approval_required=False,
        holding_gates={"daily_cap": 638},
    )

    assert alerts[0]["code"] == "editorial_review_backlog"
    assert "daily_cap" in alerts[0]["message"], alerts[0]["message"]
    assert "одобрен" not in alerts[0]["message"], alerts[0]["message"]


def test_a_queue_that_never_drains_says_how_long_it_has_waited():
    """Backlog size alone cannot tell "busy" from "rotting".

    Measured 2026-12-11: of 638 gated posts, 196 were already older than 30 days
    and none had ever been given a `scheduled_at` — the queue was not draining at
    all, while the alert only counted rows.
    """
    from tgfarm.pipeline import _queue_backlog_alerts

    alerts = _queue_backlog_alerts(
        0,
        638,
        live=True,
        scheduled_threshold=600,
        gated_threshold=50,
        approval_required=False,
        oldest_waiting_age_days=39,
    )

    assert "39" in alerts[0]["message"], alerts[0]["message"]
    assert "дн" in alerts[0]["message"], alerts[0]["message"]
