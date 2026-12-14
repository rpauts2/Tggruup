"""Legacy metric caches remain visible but cannot steer the farm."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete

from tgfarm import s12_learning as learning, s3_router, s4_generation, s7_publish
from tgfarm.config import Persona
from tgfarm.db.models import Channel, LearningMemory
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics import PostMetrics

VERSION = "metric-provenance-v1"


def marker(materials=3, **overrides):
    return {"version": VERSION, "cohort": "trusted_primary", "materials": materials, **overrides}


def envelope(value, provenance=None):
    return {**value, "_metric_provenance": marker() if provenance is None else provenance}


@pytest.fixture
def channel():
    name = f"lessonprov_{uuid4().hex[:12]}"
    with session_scope() as session:
        session.add(Channel(id=name, title="Lesson provenance", niche="tech", platform="telegram"))
    yield name
    with session_scope() as session:
        session.execute(delete(LearningMemory).where(LearningMemory.channel_id == name))
        session.execute(delete(Channel).where(Channel.id == name))


def seed(channel, kind, key, value, *, score=0.8, n=3, note="metric note"):
    learning._upsert(channel, kind, key, value, score, n, 0.5, note)


@pytest.mark.parametrize("kind,key,reader,value", [
    ("strategy", "angle_weights", learning.best_angle_weights, {"news": 1.0}),
    ("strategy", "hook_style_weights", learning.best_hook_style_weights, {"fact": 1.0}),
    ("slot", "12", learning.best_hours, {"hour": 12, "n": 3}),
])
def test_legacy_metric_reader_refuses_even_with_no_new_cohort(channel, kind, key, reader, value):
    seed(channel, kind, key, value)
    assert reader(channel) == ([] if kind == "slot" else None)
    row = learning.lessons(channel, kind=kind)[0]
    assert row["provenance"] == "UNKNOWN"


@pytest.mark.parametrize("bad", [
    marker(version="old"), marker(cohort="legacy"), marker(0), marker(True), marker(-1), marker("3"), {},
])
def test_invalid_envelopes_never_activate_weights(channel, bad):
    seed(channel, "strategy", "angle_weights", envelope({"weights": {"story": 1.0}}, bad))
    assert learning.best_angle_weights(channel) is None


def test_valid_weight_envelope_reads_nested_weights_and_rejects_invalid_numbers(channel):
    seed(channel, "strategy", "angle_weights", envelope({"weights": {"story": 0.7, "news": 0.3}}))
    assert learning.best_angle_weights(channel) == {"story": 0.7, "news": 0.3}
    seed(channel, "strategy", "hook_style_weights", envelope({"weights": {"fact": float("nan")}}))
    assert learning.best_hook_style_weights(channel) is None


def test_s4_prompt_filters_metric_tactics_and_mistakes_but_preserves_operations(channel):
    seed(channel, "tactic", "best_angle", {"angle": "news"}, note="legacy tactic")
    seed(channel, "mistake", "worst_angle", {"angle": "news"}, note="legacy metric mistake")
    seed(channel, "mistake", "gate:fact", {"occurrences": 3}, note="keep gate fact")
    seed(channel, "mistake", "pipeline:s4", {"occurrences": 3}, note="keep pipeline")
    seed(channel, "mistake", "crosspost:vk", {"occurrences": 3}, note="keep crosspost")
    block = s4_generation._persona_block(Persona(id=channel, title="P", niche="tech"), "news")
    assert "legacy tactic" not in block
    assert "legacy metric mistake" not in block
    assert all(note in block for note in ("keep gate fact", "keep pipeline", "keep crosspost"))
    seed(channel, "tactic", "best_angle", envelope({"angle": "story"}), note="known tactic")
    assert "known tactic" in s4_generation._persona_block(Persona(id=channel, title="P", niche="tech"), "news")


def test_unmarked_aggregate_and_metric_cannot_be_laundered_into_lessons(channel, monkeypatch):
    monkeypatch.setattr(learning, "_record_recent_failures", lambda channel_id: 0)
    monkeypatch.setattr(learning, "angle_performance", lambda *a, **k: {"story": {"n": 3, "quality": 0.9}})
    monkeypatch.setattr(learning, "hook_style_performance", lambda *a, **k: {"question": {"n": 3, "quality": 0.9}})
    monkeypatch.setattr(learning, "learn_format_lessons", lambda *a, **k: {"written": 0})
    metric = PostMetrics(post_public_id="legacy", channel_id=channel, angle="news",
                         published_at=datetime(2026, 12, 12, 12, tzinfo=UTC), measured=True, views=100)
    monkeypatch.setattr(learning, "recent_metrics", lambda days: [metric] * 3)
    learning._learn_channel(channel)
    assert learning.lessons(channel) == []


def test_known_producers_write_versioned_strategy_tactic_and_slots(channel, monkeypatch):
    monkeypatch.setattr(learning, "_record_recent_failures", lambda channel_id: 0)
    performance = {"story": {"n": 3, "quality": 0.9, "provenance": marker()}}
    monkeypatch.setattr(learning, "angle_performance", lambda *a, **k: performance)
    monkeypatch.setattr(learning, "hook_style_performance", lambda *a, **k: performance)
    monkeypatch.setattr(learning, "learn_format_lessons", lambda *a, **k: {"written": 0})
    metrics = [PostMetrics(post_public_id=f"known{i}", channel_id=channel, angle="story",
                           published_at=datetime(2026, 12, 12, 12, tzinfo=UTC), measured=True,
                           trusted=True, provenance=VERSION, platform="telegram",
                           material_key=f"tg:-100123:{i + 1}", views=100, reactions=10) for i in range(3)]
    monkeypatch.setattr(learning, "recent_metrics", lambda days: metrics)
    learning._learn_channel(channel)
    rows = learning.lessons(channel)
    assert {(row["kind"], row["key"]) for row in rows} == {
        ("strategy", "angle_weights"), ("strategy", "hook_style_weights"),
        ("tactic", "best_angle"), ("slot", "12"),
    }
    assert all(row["value"]["_metric_provenance"] == marker() for row in rows)
    assert learning.best_angle_weights(channel) is not None
    assert learning.best_hook_style_weights(channel) is not None
    assert learning.best_hours(channel) == [12]
    assert "weights" in next(row["value"] for row in rows if row["key"] == "angle_weights")


class ChoiceRecorder:
    def __init__(self):
        self.weights = None

    def choices(self, options, *, weights, k):
        self.weights = list(weights)
        return [options[0]]

    def randint(self, first, last):
        return first


def test_s3_direct_aggregate_requires_provenance():
    persona = Persona(id="p", title="P", niche="tech", angle_weights={"story": 0.5, "analysis": 0.5})
    rng = ChoiceRecorder()
    s3_router._sample_angle(persona, rng, {"story": {"n": 3, "quality": 0.9}})
    assert rng.weights == [0.5, 0.5]
    s3_router._sample_angle(persona, rng, {"story": {"n": 3, "quality": 0.9, "provenance": marker()}})
    assert rng.weights == [0.625, 0.5]


def test_s3_mismatched_material_count_is_not_known_feedback():
    persona = Persona(id="p", title="P", niche="tech", angle_weights={"story": 0.5, "analysis": 0.5})
    rng = ChoiceRecorder()
    s3_router._sample_angle(persona, rng, {"story": {"n": 30, "quality": 0.9, "provenance": marker(3)}})
    assert rng.weights == [0.5, 0.5]


def test_s7_plan_slot_only_doubles_trusted_cached_hours(channel, monkeypatch):
    schedule = SimpleNamespace(hours=lambda: [12, 15], hour_probability=lambda h: 1.0,
                               day_probability=lambda d: 1.0, jitter_min=0, jitter_max=0)
    monkeypatch.setattr(s7_publish, "get_config", lambda: SimpleNamespace(schedule=schedule))
    seed(channel, "slot", "12", {"hour": 12})
    rng = ChoiceRecorder()
    now = datetime(2026, 12, 13, 8, tzinfo=UTC)
    s7_publish.plan_slot(now=now, rng=rng, channel_id=channel)
    assert rng.weights == [1.0, 1.0]
    seed(channel, "slot", "12", envelope({"hour": 12}))
    s7_publish.plan_slot(now=now, rng=rng, channel_id=channel)
    assert rng.weights == [2.0, 1.0]


def test_legacy_format_lesson_visible_but_never_best(channel):
    value = {"format": "story", "platform": "telegram", "measured": 3,
             "reliable": True, "state": "reliable", "avg_engagement": 50.0}
    seed(channel, "format", "telegram/story", value)
    assert learning.format_lessons(channel, platform="telegram")[0]["provenance"] == "UNKNOWN"
    assert learning.best_format_lesson(channel, platform="telegram") is None
    assert s4_generation.durable_format_preference(channel, "telegram")["state"] == "provenance_unknown"
    seed(channel, "format", "telegram/story", envelope(value))
    assert learning.best_format_lesson(channel, platform="telegram")["format"] == "story"


def test_mismatched_cache_count_remains_unknown_in_reporting(channel):
    seed(channel, "strategy", "angle_weights", envelope({"weights": {"story": 1.0}}), n=30)
    row = learning.lessons(channel, kind="strategy")[0]
    assert row["provenance"] == "UNKNOWN"
    assert learning.best_angle_weights(channel) is None


def test_format_producer_requests_trusted_path(channel, monkeypatch):
    calls = []

    def report(days, **kwargs):
        calls.append(kwargs)
        return {"formats": {}, "measurement": {}}

    monkeypatch.setattr(learning, "format_performance", report)
    assert learning.learn_format_lessons(channel)["written"] == 0
    assert calls == [{"platform": "telegram", "now": None, "trusted_only": True}]


def test_format_producer_cannot_mix_unmarked_report_into_known_baseline(channel, monkeypatch):
    def report(days, **kwargs):
        return {"formats": {
            "story": {"measured": 3, "trusted_measured": 3, "published": 3,
                      "avg_engagement": 10.0, "provenance": VERSION},
            "legacy": {"measured": 300, "published": 300, "avg_engagement": 9999.0},
        }, "measurement": {"story": {"fresh": 3, "fresh_avg_engagement": 10.0, "evidence_status": "ok"}}}

    monkeypatch.setattr(learning, "format_performance", report)
    result = learning.learn_format_lessons(channel)
    row = learning.lessons(channel, kind="format")[0]
    assert (result["measured_total"], result["baseline_engagement"]) == (3, 10.0)
    assert row["value"]["_metric_provenance"] == marker()
    assert row["value"]["relative_quality"] == 0.5


@pytest.mark.parametrize("key", ["-1", "24", "x", "012"])
def test_bad_cached_hour_does_not_break_or_steer_scheduling(channel, key):
    seed(channel, "slot", key, envelope({"hour": key}))
    assert learning.best_hours(channel) == []


def test_empty_learning_cycle_keeps_legacy_visible_and_readers_refuse(channel, monkeypatch):
    monkeypatch.setattr(learning, "_record_recent_failures", lambda channel_id: 0)
    seed(channel, "strategy", "angle_weights", {"story": 1.0})
    monkeypatch.setattr(learning, "angle_performance", lambda *a, **k: {})
    monkeypatch.setattr(learning, "hook_style_performance", lambda *a, **k: {})
    monkeypatch.setattr(learning, "recent_metrics", lambda *a, **k: [])
    monkeypatch.setattr(learning, "learn_format_lessons", lambda *a, **k: {"written": 0})
    assert learning._learn_channel(channel) == {"lessons": 0}
    assert len(learning.lessons(channel, kind="strategy")) == 1
    assert learning.best_angle_weights(channel) is None


def test_aggregate_count_mismatch_cannot_be_laundered_into_known_lessons(channel, monkeypatch):
    monkeypatch.setattr(learning, "_record_recent_failures", lambda channel_id: 0)
    perf = {"story": {"n": 30, "quality": 0.9, "provenance": marker(3)}}
    monkeypatch.setattr(learning, "angle_performance", lambda *a, **k: perf)
    monkeypatch.setattr(learning, "hook_style_performance", lambda *a, **k: {})
    monkeypatch.setattr(learning, "recent_metrics", lambda *a, **k: [])
    monkeypatch.setattr(learning, "learn_format_lessons", lambda *a, **k: {"written": 0})
    learning._learn_channel(channel)
    assert learning.lessons(channel) == []


def test_duplicate_metric_material_cannot_top_up_slot_sample(channel, monkeypatch):
    monkeypatch.setattr(learning, "_record_recent_failures", lambda channel_id: 0)
    metric = PostMetrics(post_public_id="same", channel_id=channel, angle="news",
                         published_at=datetime(2026, 12, 12, 12, tzinfo=UTC), measured=True,
                         trusted=True, provenance=VERSION, platform="telegram",
                         material_key="tg:-100123:17", views=100, reactions=10)
    monkeypatch.setattr(learning, "angle_performance", lambda *a, **k: {})
    monkeypatch.setattr(learning, "hook_style_performance", lambda *a, **k: {})
    monkeypatch.setattr(learning, "recent_metrics", lambda *a, **k: [metric] * 3)
    monkeypatch.setattr(learning, "learn_format_lessons", lambda *a, **k: {"written": 0})
    learning._learn_channel(channel)
    assert learning.lessons(channel) == []


def test_cached_format_cannot_expand_measured_beyond_provenance(channel):
    value = {
        "format": "flash", "platform": "telegram", "measured": 30,
        "published": 30, "state": "reliable", "avg_engagement": 50.0,
    }
    seed(channel, "format", "telegram/flash", envelope(value))
    row = learning.lessons(channel, kind="format")[0]
    assert row["provenance"] == "UNKNOWN"
    assert learning.lesson_trusted(row) is False
    assert learning.best_format_lesson(channel, platform="telegram") is None
    preference = s4_generation.durable_format_preference(channel, "telegram")
    assert (preference["state"], preference["history"]) == ("provenance_unknown", {})


@pytest.mark.parametrize("field", [
    "measured", "measured_evidenced", "measured_unevidenced", "fresh_measured",
    "stale_measured", "evidenced_sample_size", "unevidenced_fresh",
])
@pytest.mark.parametrize("bad", [True, -1, 4, 1.5, "3", None])
def test_cached_format_counts_are_strict_subsets_of_known_sample(field, bad):
    value = envelope({"format": "flash", "platform": "telegram", "measured": 3, field: bad})
    row = {"kind": "format", "key": "telegram/flash", "sample_size": 3, "value": value}
    assert learning.lesson_trusted(row) is False


@pytest.mark.parametrize("counts", [
    {"fresh_measured": 2, "stale_measured": 2},
    {"measured_evidenced": 2, "measured_unevidenced": 2},
    {"fresh_measured": 1, "evidenced_sample_size": 2},
    {"fresh_measured": 1, "unevidenced_fresh": 2},
    {"measured_evidenced": 1, "evidenced_sample_size": 2},
    {"measured_unevidenced": 1, "unevidenced_fresh": 2},
    {"fresh_measured": 2, "evidenced_sample_size": 2, "unevidenced_fresh": 1},
])
def test_cached_format_subset_counts_cannot_contradict_each_other(counts):
    row = {"kind": "format", "key": "telegram/flash", "sample_size": 3,
           "value": envelope({"measured": 3, **counts})}
    assert learning.lesson_trusted(row) is False


@pytest.mark.parametrize("counts", [
    {},
    {"measured": 3},
    {"measured": 3, "fresh_measured": 2, "stale_measured": 1,
     "measured_evidenced": 2, "measured_unevidenced": 1,
     "evidenced_sample_size": 1, "unevidenced_fresh": 1},
    {"measured": 3, "fresh_measured": 0, "stale_measured": 3,
     "measured_evidenced": 0, "measured_unevidenced": 3,
     "evidenced_sample_size": 0, "unevidenced_fresh": 0},
])
def test_cached_format_absent_optional_counts_and_valid_subsets_stay_trusted(counts):
    row = {"kind": "format", "key": "telegram/flash", "sample_size": 3,
           "value": envelope(counts)}
    assert learning.lesson_trusted(row) is True


@pytest.mark.parametrize("field", ["measured", "measured_evidenced", "measured_unevidenced"])
@pytest.mark.parametrize("bad", ["x", {"bad": 3}, [3]])
def test_actual_format_readers_report_malformed_count_as_unknown(channel, field, bad):
    value = {"format": "flash", "platform": "telegram", "measured": 3,
             "state": "reliable", "avg_engagement": 50.0, field: bad}
    seed(channel, "format", "telegram/flash", envelope(value))
    row = learning.format_lessons(channel, platform="telegram")[0]
    assert row["value"][field] == bad
    assert row[field] is None
    assert (row["provenance"], row["state"], row["reliable"]) == (
        "UNKNOWN", "provenance_unknown", False,
    )
    assert learning.best_format_lesson(channel, platform="telegram") is None
    preference = s4_generation.durable_format_preference(channel, "telegram")
    assert (preference["state"], preference["history"]) == ("provenance_unknown", {})
