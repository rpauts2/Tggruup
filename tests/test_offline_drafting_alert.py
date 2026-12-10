"""Offline drafting must be reported, not left to pile up as gate rejects.

The live farm measured 167,011 offline fallbacks against 24 real model calls.
Every one of those drafts went through S4, S5 and the gate stack and came out
`rejected`: 20,197 on length, 3,421 on copyright. The watchdog showed nothing —
its only generation alert depends on a `s4_generate` run ending in `error`, and
an offline draft is a *successful* run producing unpublishable text.

The signal belongs to the alert list rather than to a new pipeline stage: it is
one cheap query over rows S4 already writes.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from tgfarm import pipeline


def _alert(**overrides):
    base = {
        "mode": "live",
        "offline_share": 0.0,
        "drafts": 0,
        "llm_enabled": True,
    }
    base.update(overrides)
    return pipeline._offline_drafting_alert(**base)


def test_a_live_farm_that_only_drafts_offline_is_an_error():
    alert = _alert(mode="live", offline_share=1.0, drafts=120)

    assert alert is not None
    assert alert["code"] == "llm_offline_drafting"
    assert alert["level"] == "error"
    assert "120" in alert["message"]


def test_a_healthy_mix_does_not_alert():
    assert _alert(mode="live", offline_share=0.2, drafts=120) is None


def test_dry_mode_is_not_an_outage():
    """Dry runs and CI synth data are offline on purpose."""
    assert _alert(mode="dry", offline_share=1.0, drafts=120) is None
    assert _alert(mode="off", offline_share=1.0, drafts=120) is None


def test_a_farm_configured_without_a_provider_is_not_blamed_twice():
    """An operator who never configured a model already knows; no repeating error."""
    assert _alert(mode="live", offline_share=1.0, drafts=120, llm_enabled=False) is None


def test_a_handful_of_drafts_is_noise_not_a_verdict():
    assert _alert(mode="live", offline_share=1.0, drafts=3) is None


def test_the_message_names_the_consequence_and_the_fix():
    alert = _alert(mode="live", offline_share=0.95, drafts=40)

    assert alert is not None
    message = alert["message"]
    assert "95%" in message or "offline" in message.lower()
    # The operator must be told what to do, not only that something is wrong.
    assert "LLM" in message or "провайдер" in message.lower()


def test_the_query_counts_recent_drafts_and_their_provenance():
    """The alert is built from `posts`, so the read must be bounded and honest."""
    source = pipeline._recent_draft_provenance.__wrapped__ if hasattr(
        pipeline._recent_draft_provenance, "__wrapped__"
    ) else pipeline._recent_draft_provenance
    assert callable(source)

    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def all(self):
            return self._rows

    class _Session:
        def __init__(self, rows):
            self._rows = rows
            self.statements = []

        def execute(self, stmt):
            self.statements.append(stmt)
            return _Result(self._rows)

    session = _Session([("offline", 30), ("compatible", 2)])
    drafts, offline_share = pipeline._recent_draft_provenance(session, datetime.now(UTC))

    assert drafts == 32
    assert abs(offline_share - 30 / 32) < 1e-9
    statement = str(session.statements[0])
    assert "posts" in statement
    assert "created_at" in statement


def test_an_empty_window_is_not_a_divide_by_zero():
    class _Result:
        def all(self):
            return []

    class _Session:
        def execute(self, stmt):
            return _Result()

    drafts, offline_share = pipeline._recent_draft_provenance(_Session(), datetime.now(UTC))
    assert drafts == 0
    assert offline_share == 0.0
