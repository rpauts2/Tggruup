from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from tgfarm.agents.benchmark import _winner, summarize_records


@pytest.fixture()
def client():
    from tgfarm.api import create_app

    with TestClient(create_app(with_scheduler=False), base_url="http://127.0.0.1") as test_client:
        yield test_client


def _pair(control_score=0.8, strategy_score=0.9, control_facts=0.95, strategy_facts=0.95):
    control = {"passed": True, "quality_index": control_score, "verified_ratio": control_facts}
    strategy = {"passed": True, "quality_index": strategy_score, "verified_ratio": strategy_facts}
    return {
        "status": "completed",
        "winner": _winner(control, strategy),
        "quality_delta": strategy_score - control_score,
        "control": control,
        "strategy": strategy,
    }


def test_benchmark_prioritizes_hard_quality_gate_over_average_score():
    assert _winner(
        {"passed": False, "quality_index": 0.98},
        {"passed": True, "quality_index": 0.70},
    ) == "strategy"


def test_benchmark_refuses_to_draw_signal_from_a_small_sample():
    result = summarize_records([_pair() for _ in range(9)])
    assert result["valid_pairs"] == 9
    assert result["conclusion"] == "insufficient_sample"
    assert result["statistical_significance_claimed"] is False


def test_benchmark_reports_positive_signal_only_after_ten_consistent_pairs():
    result = summarize_records([_pair() for _ in range(10)])
    assert result["valid_pairs"] == 10
    assert result["strategy_wins"] == 10
    assert result["mean_quality_delta"] == 0.1
    assert result["conclusion"] == "positive_signal"


def test_benchmark_ignores_inconclusive_and_failed_runs():
    records = [_pair() for _ in range(4)]
    records.extend([
        {"status": "inconclusive", "winner": "strategy"},
        {"status": "failed", "winner": "control"},
    ])
    result = summarize_records(records)
    assert result["pairs_total"] == 6
    assert result["valid_pairs"] == 4
    assert result["conclusion"] == "insufficient_sample"


def test_agent_benchmark_cli_supports_run_and_report_modes():
    from tgfarm.cli import build_parser

    run_args = build_parser().parse_args(["agent-benchmark", "--cluster", "cluster-123"])
    report_args = build_parser().parse_args(["agent-benchmark", "--report"])
    assert run_args.func.__name__ == "cmd_agent_benchmark"
    assert run_args.cluster == "cluster-123"
    assert run_args.report is False
    assert report_args.report is True

def test_benchmark_requires_all_critic_stages_reached_before_counting_a_review():
    from types import SimpleNamespace

    from tgfarm.agents.benchmark import _critic_measurement_complete

    tone_only = {"by_stage": {"s5_tone": {"used": 1}}}
    assert _critic_measurement_complete(SimpleNamespace(passed=False, gate="tone"), tone_only)
    assert not _critic_measurement_complete(SimpleNamespace(passed=False, gate="relevance"), tone_only)
    assert not _critic_measurement_complete(SimpleNamespace(passed=False, gate="facts"), tone_only)


def test_aggregate_report_projects_recent_runs_without_text_or_local_paths(tmp_path):
    import json

    from tgfarm.agents.benchmark import aggregate_benchmarks

    (tmp_path / "run-001.json").write_text(json.dumps({
        "schema_version": 1,
        "run_id": "run-001",
        "status": "inconclusive",
        "started_at": "2026-11-03T08:00:00+00:00",
        "cluster_public_id": "cluster-001",
        "channel_id": "tech-channel",
        "control": {"passed": True, "quality_index": 0.82},
        "strategy": {"passed": False, "quality_index": 0.71},
        "control_usage": {"used": 5},
        "strategy_usage": {"used": 6},
        "post_text": "MUST NOT BE EXPOSED",
        "artifact": "/private/local/path/run-001.json",
    }), encoding="utf-8")

    report = aggregate_benchmarks(tmp_path)
    assert report["pairs_total"] == 1
    assert report["valid_pairs"] == 0
    assert report["recent_runs"][0]["run_id"] == "run-001"
    assert report["recent_runs"][0]["calls"] == {"control": 5, "strategy": 6}
    assert "post_text" not in repr(report)
    assert "/private/local/path" not in repr(report)


def test_agent_benchmark_dashboard_api_is_authenticated_and_returns_safe_summary(client, monkeypatch):
    from tgfarm.agents import benchmark
    from tgfarm.core.apiauth import HEADER, ensure_token

    sample = {
        "valid_pairs": 0,
        "pairs_total": 1,
        "conclusion": "insufficient_sample",
        "recent_runs": [],
    }
    monkeypatch.setattr(benchmark, "aggregate_benchmarks", lambda: sample)
    assert client.get("/api/agents/benchmark").status_code == 401
    response = client.get("/api/agents/benchmark", headers={HEADER: ensure_token()})
    assert response.status_code == 200
    assert response.json() == sample


def test_agent_benchmark_dashboard_run_calls_paired_runner_only(client, monkeypatch):
    from tgfarm.agents import benchmark
    from tgfarm.core.apiauth import HEADER, ensure_token

    calls = []

    async def fake_run(cluster_public_id, *, channel_id=None):
        calls.append((cluster_public_id, channel_id))
        return {
            "run_id": "benchmark-001",
            "status": "completed",
            "publishing_attempted": False,
            "drafts_persisted": False,
        }

    monkeypatch.setattr(benchmark, "run_paired_benchmark", fake_run)
    assert client.post(
        "/api/agents/benchmark", json={"cluster_public_id": "cluster-001"}
    ).status_code == 401
    response = client.post(
        "/api/agents/benchmark",
        json={"cluster_public_id": "cluster-001"},
        headers={HEADER: ensure_token()},
    )
    assert response.status_code == 200
    assert response.json()["publishing_attempted"] is False
    assert calls == [("cluster-001", None)]


# Offline corpus is a synthetic contract check, never online model evidence.
def _offline_path():
    from pathlib import Path

    return Path(__file__).parent / "fixtures" / "editorial_benchmark.json"


def _offline_evaluator(case, *, strategy_enabled):
    return {
        "passed": True,
        "quality_index": 0.9 if strategy_enabled else 0.8,
        "verified_ratio": 1.0,
        "source_urls": [source["url"] for source in case["sources"]],
        "calls": 0,
        "latency_ms": None,
        "currency_cost": None,
    }


def test_fixed_offline_corpus_has_diverse_synthetic_cases_and_exact_provenance():
    from tgfarm.agents.benchmark import load_offline_corpus

    corpus = load_offline_corpus(_offline_path())
    assert corpus["schema_version"] == 1
    assert corpus["provenance"] == "synthetic"
    assert len(corpus["cases"]) == 12
    assert {tag for case in corpus["cases"] for tag in case["tags"]} >= {
        "thin", "multiple_sources", "conflicting_sources", "date", "numeric", "copyright",
    }
    assert len({case["case_id"] for case in corpus["cases"]}) == 12
    assert corpus["cases"][0]["sources"][0]["url"] == (
        "https://sources.example.invalid/launch?revision=1#announcement"
    )
    for case in corpus["cases"]:
        assert case["as_of"] == "2026-12-01T12:00:00+00:00"
        assert case["expected"]["checks"]
        for source in case["sources"]:
            assert source["provenance"] == "synthetic"
            assert source["text"]


def test_offline_runner_pairs_identical_inputs_without_settings_db_or_network(monkeypatch):
    from copy import deepcopy

    from tgfarm.agents import benchmark

    def forbidden(*args, **kwargs):
        raise AssertionError("offline benchmark accessed production dependency")

    monkeypatch.setattr(benchmark, "session_scope", forbidden)
    monkeypatch.setattr(benchmark, "get_settings", forbidden)
    seen = []

    def evaluator(case, *, strategy_enabled):
        seen.append((deepcopy(case), strategy_enabled))
        return _offline_evaluator(case, strategy_enabled=strategy_enabled)

    first = benchmark.run_offline_benchmark(_offline_path(), evaluator=evaluator)
    second = benchmark.run_offline_benchmark(_offline_path(), evaluator=evaluator)
    assert first == second
    assert len(seen) == 48
    for index in range(0, len(seen), 2):
        assert seen[index][0] == seen[index + 1][0]
        assert [seen[index][1], seen[index + 1][1]] == [False, True]
    assert first["valid_pairs"] == 12
    assert first["conclusion"] == "fixture_only"
    assert first["evidence_kind"] == "offline_fixture"
    assert first["live_lift"] == "UNKNOWN"
    assert first["statistical_significance_claimed"] is False
    assert first["publishing_attempted"] is False
    assert first["drafts_persisted"] is False
    assert first["mean_quality_delta"] == 0.1
    assert first["mean_verified_claim_ratio_delta"] == 0.0
    assert first["control_usage"] == {"calls": 0, "latency_ms": None, "currency_cost": None}
    assert first["strategy_usage"] == first["control_usage"]
    assert first["records"][0]["source_urls"] == [
        "https://sources.example.invalid/launch?revision=1#announcement"
    ]
    assert len(first["corpus_sha256"]) == 64
    assert all(len(row["input_sha256"]) == 64 for row in first["records"])


def test_offline_metrics_preserve_measured_zero_and_unknown_separately():
    from tgfarm.agents.benchmark import run_offline_benchmark

    def measured(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        row.update(calls=2 if strategy_enabled else 1, latency_ms=20 if strategy_enabled else 10,
                   currency_cost=0.0)
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=measured)
    assert report["control_usage"] == {"calls": 12, "latency_ms": 120.0, "currency_cost": 0.0}
    assert report["strategy_usage"] == {"calls": 24, "latency_ms": 240.0, "currency_cost": 0.0}


def test_offline_small_sample_stays_insufficient(tmp_path):
    import json

    from tgfarm.agents.benchmark import load_offline_corpus, run_offline_benchmark

    corpus = load_offline_corpus(_offline_path())
    corpus["cases"] = corpus["cases"][:3]
    path = tmp_path / "small.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    report = run_offline_benchmark(path, evaluator=_offline_evaluator)
    assert report["valid_pairs"] == 3
    assert report["conclusion"] == "insufficient_sample"
    assert report["live_lift"] == "UNKNOWN"


@pytest.mark.parametrize("problem", ["duplicate_case", "duplicate_source", "not_synthetic", "missing_text"])
def test_offline_corpus_rejects_invalid_identity_or_provenance(tmp_path, problem):
    import json

    from tgfarm.agents.benchmark import AgentBenchmarkError, load_offline_corpus

    corpus = json.loads(_offline_path().read_text(encoding="utf-8"))
    if problem == "duplicate_case":
        corpus["cases"][1]["case_id"] = corpus["cases"][0]["case_id"]
    elif problem == "duplicate_source":
        corpus["cases"][0]["sources"].append(corpus["cases"][0]["sources"][0])
    elif problem == "not_synthetic":
        corpus["cases"][0]["sources"][0]["provenance"] = "observed"
    else:
        del corpus["cases"][0]["sources"][0]["text"]
    path = tmp_path / "bad.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    with pytest.raises(AgentBenchmarkError):
        load_offline_corpus(path)


@pytest.mark.parametrize("field,value", [
    ("quality_index", float("nan")), ("quality_index", float("inf")),
    ("quality_index", 10 ** 1000),
    ("verified_ratio", -0.1), ("quality_index", True),
    ("latency_ms", -1), ("currency_cost", float("inf")), ("calls", -1),
    ("passed", "yes"), ("calls", 1.5),
])
def test_offline_invalid_evaluator_metrics_cannot_create_a_valid_pair(field, value):
    from tgfarm.agents.benchmark import run_offline_benchmark

    def invalid(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        if strategy_enabled:
            row[field] = value
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=invalid)
    assert report["valid_pairs"] == 0
    assert report["conclusion"] == "insufficient_sample"
    assert [row["status"] for row in report["records"]] == ["inconclusive"] * 12
    assert all(row["inconclusive_reasons"] == ["strategy: invalid evaluation"] for row in report["records"])


def test_offline_missing_or_wrong_source_evaluation_is_inconclusive():
    from tgfarm.agents.benchmark import run_offline_benchmark

    def missing(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        if strategy_enabled:
            row["source_urls"] = ["https://sources.example.invalid/unrelated"]
        else:
            del row["quality_index"]
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=missing)
    assert report["valid_pairs"] == 0
    assert report["records"][0]["inconclusive_reasons"] == [
        "control: invalid evaluation", "strategy: invalid evaluation",
    ]


def test_offline_evaluator_mutation_is_detected_and_cannot_change_other_arm():
    from copy import deepcopy

    from tgfarm.agents.benchmark import load_offline_corpus, run_offline_benchmark

    original = load_offline_corpus(_offline_path())
    seen = []

    def mutates(case, *, strategy_enabled):
        seen.append(deepcopy(case))
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        if not strategy_enabled:
            case["sources"][0]["text"] = "mutated"
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=mutates)
    assert seen[0] == seen[1] == original["cases"][0]
    assert load_offline_corpus(_offline_path()) == original
    assert report["valid_pairs"] == 0
    assert report["records"][0]["inconclusive_reasons"] == ["control: input mutated"]


def test_offline_evaluator_failure_is_safe_and_remaining_pairs_continue():
    from tgfarm.agents.benchmark import run_offline_benchmark

    def fails(case, *, strategy_enabled):
        raise RuntimeError("DO NOT EXPOSE PRIVATE EVALUATOR DETAILS")

    report = run_offline_benchmark(_offline_path(), evaluator=fails)
    assert report["pairs_total"] == 12
    assert report["valid_pairs"] == 0
    assert report["records"][0]["inconclusive_reasons"] == [
        "control: evaluator raised RuntimeError", "strategy: evaluator raised RuntimeError",
    ]
    assert "DO NOT EXPOSE" not in repr(report)


def test_online_summary_and_dashboard_exclude_offline_fixture_rows(tmp_path):
    import json

    from tgfarm.agents.benchmark import aggregate_benchmarks

    offline = {**_pair(), "schema_version": 1, "evidence_kind": "offline_fixture", "run_id": "fixture"}
    records = [offline] * 12 + [_pair()]
    result = summarize_records(records)
    assert result["pairs_total"] == 1
    assert result["valid_pairs"] == 1
    assert result["conclusion"] == "insufficient_sample"
    (tmp_path / "fixture.json").write_text(json.dumps(offline), encoding="utf-8")
    (tmp_path / "online.json").write_text(json.dumps({
        **_pair(), "schema_version": 1, "run_id": "online",
    }), encoding="utf-8")
    report = aggregate_benchmarks(tmp_path)
    assert report["pairs_total"] == 1
    assert [row["run_id"] for row in report["recent_runs"]] == ["online"]


def test_offline_huge_integer_metrics_are_inconclusive():
    from tgfarm.agents.benchmark import run_offline_benchmark

    def invalid(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        row["latency_ms"] = 10 ** 1000
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=invalid)
    assert report["valid_pairs"] == 0
    assert report["conclusion"] == "insufficient_sample"


def test_offline_usage_with_one_unknown_completed_value_stays_unknown():
    from tgfarm.agents.benchmark import run_offline_benchmark

    def partial(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        row["currency_cost"] = None if case["case_id"] == "thin" else 0.0
        row["latency_ms"] = None if case["case_id"] == "thin" else 1
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=partial)
    assert report["valid_pairs"] == 12
    assert report["control_usage"] == {"calls": 0, "latency_ms": None, "currency_cost": None}
    assert report["strategy_usage"] == report["control_usage"]


@pytest.mark.parametrize("problem", [
    "case_list", "source_list", "expected_list", "missing_url", "missing_title", "corpus_list",
])
def test_offline_malformed_container_or_required_field_fails_safely(tmp_path, problem):
    import json

    from tgfarm.agents.benchmark import AgentBenchmarkError, load_offline_corpus

    corpus = json.loads(_offline_path().read_text(encoding="utf-8"))
    if problem == "corpus_list":
        corpus = []
    elif problem == "case_list":
        corpus["cases"][0] = []
    elif problem == "source_list":
        corpus["cases"][0]["sources"][0] = []
    elif problem == "expected_list":
        corpus["cases"][0]["expected"] = []
    elif problem == "missing_url":
        del corpus["cases"][0]["sources"][0]["url"]
    else:
        del corpus["cases"][0]["sources"][0]["title"]
    path = tmp_path / "malformed.json"
    path.write_text(json.dumps(corpus), encoding="utf-8")
    with pytest.raises(AgentBenchmarkError, match="^Invalid synthetic offline benchmark corpus[.]$"):
        load_offline_corpus(path)



def test_offline_usage_total_overflow_stays_unknown_and_json_is_finite():
    import json

    from tgfarm.agents.benchmark import run_offline_benchmark

    def extreme(case, *, strategy_enabled):
        row = _offline_evaluator(case, strategy_enabled=strategy_enabled)
        row.update(latency_ms=1e308, currency_cost=1e308)
        return row

    report = run_offline_benchmark(_offline_path(), evaluator=extreme)
    assert report["valid_pairs"] == 12
    assert report["control_usage"] == {"calls": 0, "latency_ms": None, "currency_cost": None}
    assert report["strategy_usage"] == report["control_usage"]
    assert isinstance(json.dumps(report, allow_nan=False), str)
