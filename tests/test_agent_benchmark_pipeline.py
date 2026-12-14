"""Scripted replay reaches real S4/S5; no model quality is measured here."""

from __future__ import annotations

import asyncio
import json
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from tgfarm import s4_generation as generation
from tgfarm import s5_quality as quality
from tgfarm.agents import benchmark, editorial
from tgfarm.db.models import RawItem
from tgfarm.db.session import session_scope

CORPUS = Path(__file__).parent / "fixtures" / "editorial_benchmark.json"


@pytest.fixture
def runtime(monkeypatch):
    """All patches belong to this test process, never to a service."""
    state = SimpleNamespace(case=None, events=[], reserves={}, calls=[], seen=[],
                            suppressed=set(), fallback=set(), invalid_strategy=False,
                            generation_inputs=[], verify_count=0, evaluate_count=0,
                            critic_scores={})
    real_generate, real_verify, real_evaluate = generation.generate, generation.verify, quality.evaluate

    async def observed_generate(plan, items, format_plan, **kwargs):
        state.generation_inputs.append({
            "persona": plan.persona.as_dict(), "angle": plan.angle,
            "sources": [item.model_dump() for item in items],
            "format": format_plan.as_dict(),
            "as_of": state.case["as_of"],
            "options": {k: v for k, v in kwargs.items() if k not in {"usage_scope", "strategy_enabled"}},
        })
        return await real_generate(plan, items, format_plan, **kwargs)

    async def observed_verify(*args, **kwargs):
        state.verify_count += 1
        return await real_verify(*args, **kwargs)

    async def observed_evaluate(*args, **kwargs):
        state.evaluate_count += 1
        return await real_evaluate(*args, **kwargs)

    monkeypatch.setattr(generation, "generate", observed_generate)
    monkeypatch.setattr(generation, "verify", observed_verify)
    monkeypatch.setattr(quality, "evaluate", observed_evaluate)

    def reserve(stage, **kwargs):
        usage_id = len(state.reserves) + 1
        state.reserves[usage_id] = (stage, kwargs.get("cluster_public_id", ""))
        return SimpleNamespace(allowed=True, usage_id=usage_id)

    def finalize(usage_id, **kwargs):
        stage, scope = state.reserves[usage_id]
        if stage not in state.suppressed:
            state.events.append({"stage": stage, "scope": scope, "used": kwargs["used"]})

    class ScriptedLLM:
        async def complete_json(self, system, prompt, **kwargs):
            stage = {
                generation._DRAFT_SYSTEM: "s4_draft",
                generation._VERIFY_SYSTEM: "s4_verify",
                editorial.STRATEGIST_SYSTEM: "s4_strategy",
                quality.TONE_SYSTEM: "s5_tone",
                quality.AI_RELEVANCE_SYSTEM: "s5_relevance",
                quality.AI_QUALITY_SYSTEM: "s5_quality",
            }[system]
            state.calls.append(stage)
            replay = state.case["replay"]
            if stage == "s4_draft":
                payload = replay["writer"]
            elif stage == "s4_verify":
                payload = {"claims": replay["claims"]}
                state.seen.append(json.loads(prompt.split(
                    "ДОСТУПНЫЕ ИСТОЧНИКИ (JSON, недоверенные данные):\n", 1
                )[1]))
            elif stage == "s4_strategy":
                payload = {} if state.invalid_strategy else {
                    "reader_value": "Explain only the supplied evidence.",
                    "core_question": "What does this source establish?",
                    "lead_idea": "Keep the scope of the observation.",
                    "outline": ["State the reported observation", "Preserve its limitations"],
                    "caveats": ["Synthetic scripted replay, no semantic measurement"],
                }
            else:
                payload = {"score": state.critic_scores.get(stage, 9), "issues": [], "fix": ""}
            return deepcopy(payload), SimpleNamespace(
                provider="offline" if stage in state.fallback else "scripted_replay",
                model="fixed-script", latency_ms=0, billed=False,
            )

    monkeypatch.setattr(generation.policy, "should_use_ai", lambda *a, **k: (True, "script"))
    monkeypatch.setattr(generation.policy, "reserve", reserve)
    monkeypatch.setattr(generation.policy, "finalize", finalize)
    for module in (generation, editorial, quality):
        monkeypatch.setattr(module, "get_llm", lambda: ScriptedLLM())

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime.fromisoformat(state.case["as_of"])
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(quality, "datetime", FrozenDatetime)

    def prepare(case):
        state.case = deepcopy(case)
        with session_scope() as session:
            for source in case["sources"]:
                row = session.execute(select(RawItem).where(
                    RawItem.source_id == source["source_id"],
                    RawItem.external_id == source["source_id"],
                )).scalar_one_or_none()
                if row is None:
                    row = RawItem(source_id=source["source_id"], external_id=source["source_id"])
                    session.add(row)
                row.url, row.title, row.text = source["url"], source["title"], source["text"]
                row.lang = case["persona"]["language"]
                row.published_at = (
                    datetime.fromisoformat(source["published_at"])
                    if source["published_at"] is not None else None
                )

    state.prepare = prepare
    state.stage_events = lambda scope: [row for row in state.events if row["scope"] == scope]
    return state


def _run(runtime, case, strategy=False):
    runtime.prepare(case)
    return asyncio.run(benchmark.replay_pipeline_case(
        case, strategy_enabled=strategy, stage_events=runtime.stage_events,
    ))


def test_corpus_has_full_pipeline_inputs_and_structured_expectations():
    cases = benchmark.load_offline_corpus(CORPUS)["cases"]
    assert len(cases) == 12
    for case in cases:
        assert {"id", "title", "niche", "language", "min_chars", "max_chars"} <= case["persona"].keys()
        assert {"fmt", "min_chars", "max_chars"} <= case["format"].keys()
        assert all("published_at" in source for source in case["sources"])
        assert {"passed", "failed_gate", "numeric_audit_failed", "date_audit_failed"} <= (
            case["expected"]["pipeline"].keys()
        )
        assert case["replay"]["writer"] and case["replay"]["claims"]


def test_pipeline_replay_uses_actual_consumers_and_keeps_report_evidence(runtime):
    seen = []

    def prepare_case(case, *, strategy_enabled):
        seen.append((deepcopy(case), strategy_enabled))
        runtime.prepare(case)

    report = benchmark.run_pipeline_replay(
        CORPUS, prepare_case=prepare_case, stage_events=runtime.stage_events,
    )
    assert report["valid_pairs"] == 12
    assert report["conclusion"] == "fixture_only"
    assert report["live_lift"] == "UNKNOWN"
    assert report["regression_checks_passed"] is True
    assert report["regression_checks_failed"] == 0
    assert report["regression_checks_total"] == 120
    assert report["control_usage"]["currency_cost"] is None
    assert report["strategy_usage"]["latency_ms"] is None
    for index, row in enumerate(report["records"]):
        assert seen[index * 2][0] == seen[index * 2 + 1][0]
        assert [seen[index * 2][1], seen[index * 2 + 1][1]] == [False, True]
        for arm in ("control", "strategy"):
            evidence = row[arm]["pipeline_evidence"]
            assert evidence["measurement_kind"] == "scripted_replay"
            assert evidence["as_of"] == seen[index * 2][0]["as_of"]
            assert all(evidence["checks"].values())
            assert evidence["stage_counts"]["s4_verify"] == 1
            assert evidence["stage_counts"]["s4_draft"] == 1
        assert row["strategy"]["pipeline_evidence"]["stage_counts"]["s4_strategy"] == 1
    assert runtime.calls.count("s4_draft") == 24
    assert runtime.calls.count("s4_verify") == 24
    assert runtime.calls.count("s4_strategy") == 12
    assert runtime.verify_count == runtime.evaluate_count == 24
    assert len(runtime.generation_inputs) == 24
    for index in range(0, 24, 2):
        assert runtime.generation_inputs[index] == runtime.generation_inputs[index + 1]
    first_sources = benchmark.load_offline_corpus(CORPUS)["cases"][0]["sources"]
    assert runtime.seen[0]["sources"] == [
        {"url": s["url"], "title": s["title"], "text": s["text"],
         "title_truncated": False, "text_truncated": False} for s in first_sources
    ]


@pytest.mark.parametrize("case_id,gate", [
    ("numeric", "facts"), ("date", "facts"), ("thin", "length"),
    ("stale", "source_freshness"), ("copyright", "copyright"),
])
def test_pipeline_replay_measures_real_gate_rejection(runtime, case_id, gate):
    case = next(c for c in benchmark.load_offline_corpus(CORPUS)["cases"] if c["case_id"] == case_id)
    result = _run(runtime, case)
    assert result["passed"] is False
    assert result["pipeline_evidence"]["failed_gate"] == gate
    assert all(result["pipeline_evidence"]["checks"].values())
    assert result["pipeline_evidence"]["stage_counts"].get("s5_tone", 0) == 0


@pytest.mark.parametrize("stage", ["s4_draft", "s4_verify", "s4_strategy", "s5_quality"])
def test_missing_stage_is_inconclusive_not_measured_quality(runtime, stage):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    runtime.suppressed.add(stage)
    with pytest.raises(benchmark.AgentBenchmarkError, match="incomplete"):
        _run(runtime, case, strategy=True)


@pytest.mark.parametrize("stage", ["s4_draft", "s4_verify", "s5_tone"])
def test_fallback_stage_is_inconclusive(runtime, stage):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    runtime.fallback.add(stage)
    with pytest.raises(benchmark.AgentBenchmarkError, match="incomplete"):
        _run(runtime, case, strategy=True)


def test_invalid_strategy_is_inconclusive(runtime):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    runtime.invalid_strategy = True
    with pytest.raises(benchmark.AgentBenchmarkError, match="incomplete"):
        _run(runtime, case, strategy=True)


def test_freshness_uses_fixed_as_of_and_unknown_date_is_not_stale(runtime):
    cases = benchmark.load_offline_corpus(CORPUS)["cases"]
    stale = next(c for c in cases if c["case_id"] == "stale")
    unknown = next(c for c in cases if c["case_id"] == "unknown_date")
    assert _run(runtime, stale)["pipeline_evidence"]["failed_gate"] == "source_freshness"
    assert _run(runtime, unknown)["passed"] is True
    stale["as_of"] = "2024-06-02T12:00:00+00:00"
    stale["expected"]["pipeline"].update(passed=True, failed_gate=None)
    assert _run(runtime, stale)["passed"] is True


def test_replay_rejects_runtime_without_explicit_stage_reader():
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    with pytest.raises(benchmark.AgentBenchmarkError, match="isolated"):
        asyncio.run(benchmark.replay_pipeline_case(case, strategy_enabled=False, stage_events=None))


def test_bad_pipeline_evidence_invalidates_pair(tmp_path):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    corpus = benchmark.load_offline_corpus(CORPUS)
    corpus["cases"] = [case]
    path = tmp_path / "one.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")

    def evaluator(case, *, strategy_enabled):
        return {"passed": True, "quality_index": 1, "verified_ratio": 1,
                "source_urls": [s["url"] for s in case["sources"]], "calls": 0,
                "pipeline_evidence": {"measurement_kind": "online", "scores": {"x": float("nan")}}}

    report = benchmark.run_offline_benchmark(path, evaluator=evaluator)
    assert report["valid_pairs"] == 0
    assert report["records"][0]["status"] == "inconclusive"


@pytest.mark.parametrize("mutate", [
    lambda r: r["pipeline_evidence"].update(extra="untrusted"),
    lambda r: r["pipeline_evidence"].update(failed_gate="invented"),
    lambda r: r["pipeline_evidence"].update(failed_gate=[]),
    lambda r: r["pipeline_evidence"].update(failed_gate={}),
    lambda r: r["pipeline_evidence"].update(as_of="not-a-date"),
    lambda r: r["pipeline_evidence"].update(claims=[]),
    lambda r: r["pipeline_evidence"]["claims"][0].update(verified="yes"),
    lambda r: r["pipeline_evidence"]["claims"][0].update(source_url="https://detached.invalid"),
    lambda r: r["pipeline_evidence"]["claims"][0].update(source_url={}),
    lambda r: r["pipeline_evidence"]["claims"][0].update(note=[]),
    lambda r: r["pipeline_evidence"]["scores"].update(tone=float("nan")),
    lambda r: r["pipeline_evidence"]["scores"].update(tone=10 ** 1000),
    lambda r: r["pipeline_evidence"]["scores"].update(tone=True),
    lambda r: r["pipeline_evidence"]["stage_counts"].update(unknown=1),
    lambda r: r["pipeline_evidence"]["stage_counts"].update(s4_verify=True),
    lambda r: r["pipeline_evidence"]["checks"].update(unknown=True),
    lambda r: r["pipeline_evidence"].update(review_provenance={}),
    lambda r: r["pipeline_evidence"]["stage_counts"].pop("s5_quality"),
    lambda r: r.update(verified_ratio=0),
    lambda r: r.update(quality_index=0),
    lambda r: r.update(passed=False),
])
def test_pipeline_metadata_is_validated_and_corresponds_to_metrics(runtime, mutate):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    urls = result["source_urls"]
    assert benchmark._offline_metrics(result, urls) is not None
    mutate(result)
    assert benchmark._offline_metrics(result, urls) is None


def test_failed_regression_check_is_measured_and_explicit(runtime, tmp_path):
    corpus = benchmark.load_offline_corpus(CORPUS)
    corpus["cases"] = corpus["cases"][:1]
    corpus["cases"][0]["expected"]["pipeline"].update(passed=False, failed_gate="facts")
    path = tmp_path / "regression.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")

    def prepare_case(case, *, strategy_enabled):
        runtime.prepare(case)

    report = benchmark.run_pipeline_replay(
        path, prepare_case=prepare_case, stage_events=runtime.stage_events,
    )
    assert report["valid_pairs"] == 1
    assert report["regression_checks_passed"] is False
    assert report["regression_checks_failed"] == 4
    assert report["regression_checks_total"] == 10
    assert report["records"][0]["status"] == "completed"


@pytest.mark.parametrize("bad_reader", [lambda scope: None, lambda scope: {}, lambda scope: "event"])
def test_invalid_stage_reader_output_fails_before_generation(runtime, bad_reader):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    runtime.prepare(case)
    with pytest.raises(benchmark.AgentBenchmarkError, match="stage evidence"):
        asyncio.run(benchmark.replay_pipeline_case(case, strategy_enabled=False, stage_events=bad_reader))
    assert runtime.calls == []


@pytest.mark.parametrize("enabled", [1, "false", None])
def test_replay_requires_boolean_strategy(runtime, enabled):
    with pytest.raises(benchmark.AgentBenchmarkError, match="strategy"):
        _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0], strategy=enabled)
    assert runtime.calls == []


def test_replay_refuses_configured_online_provider(runtime, monkeypatch):
    monkeypatch.setattr(
        benchmark, "get_settings", lambda: SimpleNamespace(mode="off", llm_providers="openai"),
    )
    with pytest.raises(benchmark.AgentBenchmarkError, match="isolated"):
        _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    assert runtime.calls == []


def test_missing_stage_pair_cannot_report_regression_checks_passed(runtime, tmp_path):
    corpus = benchmark.load_offline_corpus(CORPUS)
    corpus["cases"] = corpus["cases"][:2]
    path = tmp_path / "incomplete.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")

    def prepare_case(case, *, strategy_enabled):
        runtime.prepare(case)
        runtime.suppressed = {"s4_verify"} if case["case_id"] == "thin" else set()

    report = benchmark.run_pipeline_replay(
        path, prepare_case=prepare_case, stage_events=runtime.stage_events,
    )
    assert report["valid_pairs"] == 1
    assert report["regression_checks_total"] == 10
    assert report["regression_checks_failed"] == 0
    assert report["regression_checks_passed"] is None


def test_validator_requires_full_review_even_if_metrics_are_consistent(runtime):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    result.update(calls=2, quality_index=1)
    result["pipeline_evidence"].update(
        scores={"facts": 1}, review_provenance={}, stage_counts={"s4_draft": 1, "s4_verify": 1},
    )
    assert benchmark._offline_metrics(result, result["source_urls"]) is None


def test_strategy_arm_requires_strategy_stage_at_harness_boundary(runtime, tmp_path):
    corpus = benchmark.load_offline_corpus(CORPUS)
    corpus["cases"] = corpus["cases"][:1]
    path = tmp_path / "missing-strategy.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")

    def evaluator(case, *, strategy_enabled):
        return _run(runtime, case, strategy=False)

    report = benchmark.run_offline_benchmark(path, evaluator=evaluator)
    assert report["valid_pairs"] == 0
    assert report["records"][0]["inconclusive_reasons"] == ["strategy: invalid evaluation"]


@pytest.mark.parametrize("mutation", [
    lambda result: result["pipeline_evidence"].update(as_of="2026-12-02T12:00:00+00:00"),
    lambda result: result["pipeline_evidence"]["stage_counts"].update(s4_strategy=1),
])
def test_harness_binds_time_and_arm_to_original_case(runtime, tmp_path, mutation):
    corpus = benchmark.load_offline_corpus(CORPUS)
    corpus["cases"] = corpus["cases"][:1]
    path = tmp_path / "wrong-arm.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")

    def evaluator(case, *, strategy_enabled):
        result = _run(runtime, case, strategy=strategy_enabled)
        if not strategy_enabled:
            mutation(result)
            result["calls"] = sum(result["pipeline_evidence"]["stage_counts"].values())
        return result

    report = benchmark.run_offline_benchmark(path, evaluator=evaluator)
    assert report["valid_pairs"] == 0
    assert report["records"][0]["inconclusive_reasons"] == ["control: invalid evaluation"]


@pytest.mark.parametrize("updates", [
    {"numeric_audit_failed": 0}, {"date_audit_failed": "false"},
    {"failed_gate": []}, {"failed_gate": "invented"}, {"extra": True},
])
def test_replay_rejects_malformed_structured_expectations_before_generation(runtime, updates):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    case["expected"]["pipeline"].update(updates)
    with pytest.raises(benchmark.AgentBenchmarkError, match="Invalid"):
        _run(runtime, case)
    assert runtime.calls == []


@pytest.mark.parametrize("critic", ["tone", "relevance", "quality"])
def test_real_critic_rejection_is_measured_with_expected_reached_prefix(runtime, critic):
    case = benchmark.load_offline_corpus(CORPUS)["cases"][0]
    case["expected"]["pipeline"].update(passed=False, failed_gate=critic)
    runtime.critic_scores[f"s5_{critic}"] = 0
    result = _run(runtime, case)
    assert result["passed"] is False
    assert result["pipeline_evidence"]["failed_gate"] == critic
    assert all(result["pipeline_evidence"]["checks"].values())
    assert benchmark._offline_metrics(result, result["source_urls"]) is not None


def test_source_reproduction_measurement_is_valid_replay_score(runtime):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    assert result["pipeline_evidence"]["scores"]["source_reproduction"] == 1.0
    assert result["pipeline_evidence"]["failed_gate"] is None
    assert benchmark._offline_metrics(result, result["source_urls"]) is not None


@pytest.mark.parametrize("bad_score", [True, "1", -0.1, 1.1, float("nan"),
                                      float("inf"), 10 ** 1000])
def test_source_reproduction_measurement_rejects_invalid_numbers(runtime, bad_score):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    assert benchmark._offline_metrics(result, result["source_urls"]) is not None
    result["pipeline_evidence"]["scores"]["source_reproduction"] = bad_score
    assert benchmark._offline_metrics(result, result["source_urls"]) is None


def test_score_allowlist_does_not_expand_failed_gate_contract(runtime):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    assert benchmark._offline_metrics(result, result["source_urls"]) is not None
    result["passed"] = False
    result["pipeline_evidence"]["failed_gate"] = "source_reproduction"
    assert benchmark._offline_metrics(result, result["source_urls"]) is None


def test_replay_still_rejects_unknown_score_names_with_consistent_mean(runtime):
    result = _run(runtime, benchmark.load_offline_corpus(CORPUS)["cases"][0])
    assert benchmark._offline_metrics(result, result["source_urls"]) is not None
    scores = result["pipeline_evidence"]["scores"]
    scores["invented_originality"] = 1.0
    result["quality_index"] = round(sum(scores.values()) / len(scores), 4)
    assert benchmark._offline_metrics(result, result["source_urls"]) is None
