"""Paired, non-publishing evaluation of the editorial strategist.

Offline corpus usage (no settings, database, provider or persistence):

    report = run_offline_benchmark(
        Path("tests/fixtures/editorial_benchmark.json"), evaluator=my_evaluator,
    )

``my_evaluator(case, *, strategy_enabled)`` is a synchronous, offline callable.
It receives the same fixed inputs in each arm and must return ``passed`` (bool),
``quality_index`` and ``verified_ratio`` (finite 0..1), the exact ordered
``source_urls``, ``calls`` (nonnegative int), and optional ``latency_ms`` and
``currency_cost`` (nonnegative finite values or None). These are supplied
measurements, not scores invented by this harness. The evaluator owns generation
and evaluation; it must not perform network, publishing or production DB actions.
Input mutation and incomplete evaluations invalidate the pair. Wall time is not
measured: latency is evaluator-supplied, so fixed offline runs are reproducible.
Corpus/input hashes cover canonical JSON, including complete source texts.
Fixture summaries never establish online model quality or live lift and are
excluded from the existing online CLI/API benchmark history.
"""
from __future__ import annotations

import hashlib
import json
import math
import random
import re
import uuid
from collections.abc import Callable
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean
from typing import Any
from urllib.parse import urlsplit

from sqlalchemy import select

from tgfarm.core.settings import get_settings
from tgfarm.db.models import AIUsage
from tgfarm.db.models import Cluster as ClusterRow
from tgfarm.db.models import RawItem as RawItemRow
from tgfarm.db.session import session_scope

SCHEMA_VERSION = 1
MIN_PAIRS_FOR_SIGNAL = 10
ESTIMATED_CALLS_PER_PAIR = 13
S5_STAGES = {"s5_tone", "s5_relevance", "s5_quality"}
FAILED_CRITIC_STAGE = {"tone": "s5_tone", "relevance": "s5_relevance", "quality": "s5_quality"}


class AgentBenchmarkError(RuntimeError):
    """The requested paired comparison cannot be run safely."""


def _quality_index(report: Any) -> float:
    values = [
        max(0.0, min(1.0, float(value)))
        for value in (getattr(report, "scores", {}) or {}).values()
        if isinstance(value, (int, float))
    ]
    return round(mean(values), 4) if values else 0.0


def _winner(control: dict[str, Any], strategy: dict[str, Any]) -> str:
    if bool(control.get("passed")) != bool(strategy.get("passed")):
        return "strategy" if strategy.get("passed") else "control"
    delta = float(strategy.get("quality_index", 0.0)) - float(control.get("quality_index", 0.0))
    if delta >= 0.015:
        return "strategy"
    if delta <= -0.015:
        return "control"
    return "tie"


def _draft_metrics(draft: Any, report: Any) -> dict[str, Any]:
    claims = list(getattr(draft, "claims", []) or [])
    verified = sum(1 for claim in claims if bool(getattr(claim, "verified", False)))
    return {
        "passed": bool(getattr(report, "passed", False)),
        "failed_gate": getattr(report, "gate", None),
        "quality_index": _quality_index(report),
        "scores": {
            str(key): round(float(value), 4)
            for key, value in (getattr(report, "scores", {}) or {}).items()
            if isinstance(value, (int, float))
        },
        "claim_count": len(claims),
        "verified_claims": verified,
        "verified_ratio": round(verified / len(claims), 4) if claims else None,
        "source_count": len(getattr(draft, "sources", []) or []),
        "editorial_chars": int(getattr(draft, "editorial_len", 0) or 0),
        "writer_provider": str(getattr(draft, "generation_provider", "") or ""),
        "writer_model": str(getattr(draft, "generation_model", "") or ""),
    }


def _usage_snapshot(scope: str) -> dict[str, Any]:
    with session_scope() as session:
        rows = session.execute(
            select(AIUsage).where(AIUsage.cluster_public_id == scope).order_by(AIUsage.id.asc())
        ).scalars().all()
    by_stage: dict[str, dict[str, int]] = {}
    used_rows = [row for row in rows if row.used]
    for row in rows:
        item = by_stage.setdefault(str(row.stage), {
            "calls": 0, "used": 0, "charged": 0, "latency_ms": 0,
        })
        item["calls"] += 1
        item["used"] += int(bool(row.used))
        item["charged"] += int(bool(row.charged))
        item["latency_ms"] += max(0, int(row.latency_ms or 0))
    return {
        "calls": len(rows),
        "used": len(used_rows),
        "charged": sum(1 for row in rows if row.charged),
        "latency_ms": sum(max(0, int(row.latency_ms or 0)) for row in used_rows),
        "by_stage": by_stage,
        "currency_cost": None,
        "token_cost": None,
    }


def _stage_used(usage: dict[str, Any], stage: str) -> bool:
    return int(((usage.get("by_stage") or {}).get(stage) or {}).get("used", 0)) > 0


def _critic_measurement_complete(report: Any, usage: dict[str, Any]) -> bool:
    stages = usage.get("by_stage") or {}
    if bool(getattr(report, "passed", False)):
        required = ("s5_tone", "s5_relevance", "s5_quality")
    else:
        failed_stage = FAILED_CRITIC_STAGE.get(str(getattr(report, "gate", "") or ""))
        order = ("s5_tone", "s5_relevance", "s5_quality")
        if failed_stage not in order:
            return False
        required = order[: order.index(failed_stage) + 1]
    return all(int((stages.get(stage) or {}).get("used", 0)) > 0 for stage in required)


def _write_record(path: Path, record: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".json.tmp")
    temporary.write_text(
        json.dumps(record, ensure_ascii=False, indent=2, default=str),
        encoding="utf-8",
    )
    temporary.replace(path)


def _read_records(directory: Path) -> list[dict[str, Any]]:
    if not directory.exists():
        return []
    records: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if (
            isinstance(payload, dict)
            and payload.get("schema_version") == SCHEMA_VERSION
            and payload.get("evidence_kind") != "offline_fixture"
        ):
            records.append(payload)
    return records


def summarize_records(records: list[dict[str, Any]]) -> dict[str, Any]:
    records = [row for row in records if row.get("evidence_kind") != "offline_fixture"]
    valid = [row for row in records if row.get("status") == "completed"]
    winners = [str(row.get("winner") or "tie") for row in valid]
    deltas = [
        float(row["quality_delta"])
        for row in valid
        if isinstance(row.get("quality_delta"), (int, float))
    ]
    controls = [row.get("control") or {} for row in valid]
    strategies = [row.get("strategy") or {} for row in valid]
    control_pass = sum(bool(item.get("passed")) for item in controls)
    strategy_pass = sum(bool(item.get("passed")) for item in strategies)
    factual_pairs = [
        (float(a["verified_ratio"]), float(b["verified_ratio"]))
        for a, b in zip(controls, strategies)
        if isinstance(a.get("verified_ratio"), (int, float))
        and isinstance(b.get("verified_ratio"), (int, float))
    ]
    factual_delta = (
        round(mean(b - a for a, b in factual_pairs), 4) if factual_pairs else None
    )
    count = len(valid)
    strategy_wins = winners.count("strategy")
    control_wins = winners.count("control")
    ties = winners.count("tie")
    quality_delta = round(mean(deltas), 4) if deltas else None
    strategy_pass_rate = round(strategy_pass / count, 4) if count else None
    control_pass_rate = round(control_pass / count, 4) if count else None

    conclusion = "insufficient_sample"
    if count >= MIN_PAIRS_FOR_SIGNAL:
        if (
            strategy_wins / count >= 0.65
            and (quality_delta or 0.0) >= 0.02
            and (strategy_pass_rate or 0.0) >= (control_pass_rate or 0.0)
            and factual_delta is not None
            and factual_delta >= -0.01
        ):
            conclusion = "positive_signal"
        elif (
            control_wins / count >= 0.65
            and (quality_delta or 0.0) <= -0.02
        ):
            conclusion = "negative_signal"
        else:
            conclusion = "inconclusive"

    return {
        "schema_version": SCHEMA_VERSION,
        "pairs_total": len(records),
        "valid_pairs": count,
        "minimum_pairs_for_signal": MIN_PAIRS_FOR_SIGNAL,
        "strategy_wins": strategy_wins,
        "control_wins": control_wins,
        "ties": ties,
        "strategy_pass_rate": strategy_pass_rate,
        "control_pass_rate": control_pass_rate,
        "mean_quality_delta": quality_delta,
        "mean_verified_claim_ratio_delta": factual_delta,
        "conclusion": conclusion,
        "statistical_significance_claimed": False,
    }


def aggregate_benchmarks(directory: Path | None = None) -> dict[str, Any]:
    """Read experiment summaries without exposing post text or local paths."""
    folder = directory or (get_settings().data_root() / "agent_benchmarks")
    records = _read_records(folder)
    summary = summarize_records(records)
    recent: list[dict[str, Any]] = []
    for row in sorted(records, key=lambda item: str(item.get("started_at") or ""), reverse=True)[:8]:
        control = row.get("control") or {}
        strategy = row.get("strategy") or {}
        control_usage = row.get("control_usage") or {}
        strategy_usage = row.get("strategy_usage") or {}
        recent.append({
            "run_id": str(row.get("run_id") or ""),
            "status": str(row.get("status") or "unknown"),
            "started_at": row.get("started_at"),
            "finished_at": row.get("finished_at"),
            "cluster_public_id": str(row.get("cluster_public_id") or ""),
            "channel_id": str(row.get("channel_id") or ""),
            "angle": str(row.get("angle") or ""),
            "format": str(row.get("format") or ""),
            "winner": str(row.get("winner") or ""),
            "quality_delta": row.get("quality_delta"),
            "control": {
                "passed": control.get("passed"),
                "quality_index": control.get("quality_index"),
                "verified_ratio": control.get("verified_ratio"),
            },
            "strategy": {
                "passed": strategy.get("passed"),
                "quality_index": strategy.get("quality_index"),
                "verified_ratio": strategy.get("verified_ratio"),
            },
            "calls": {
                "control": int(control_usage.get("used") or 0),
                "strategy": int(strategy_usage.get("used") or 0),
            },
            "inconclusive_reasons": list(row.get("inconclusive_reasons") or [])[:3],
        })
    return {**summary, "recent_runs": recent}


def _json_digest(value: Any) -> str:
    encoded = json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def load_offline_corpus(path: Path) -> dict[str, Any]:
    """Read and validate synthetic cases without consulting farm configuration."""
    try:
        corpus = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(corpus, dict) or corpus.get("schema_version") != 1:
            raise ValueError("schema")
        if corpus.get("provenance") != "synthetic":
            raise ValueError("provenance")
        cases = corpus.get("cases")
        if not isinstance(cases, list) or not cases:
            raise ValueError("cases")
        identities: set[str] = set()
        for case in cases:
            if not isinstance(case, dict) or not isinstance(case.get("expected"), dict):
                raise ValueError("case container")
            case_id = case["case_id"]
            if not isinstance(case_id, str) or not case_id.strip() or case_id in identities:
                raise ValueError("case identity")
            identities.add(case_id)
            if datetime.fromisoformat(case["as_of"]).tzinfo is None:
                raise ValueError("fixed reference time")
            if not isinstance(case.get("tags"), list) or not case["tags"]:
                raise ValueError("tags")
            checks = case["expected"]["checks"]
            if not isinstance(checks, list) or not checks or not all(
                isinstance(check, str) and check.strip() for check in checks
            ):
                raise ValueError("checks")
            sources = case["sources"]
            if not isinstance(sources, list) or not sources:
                raise ValueError("sources")
            source_ids: set[str] = set()
            source_urls: set[str] = set()
            for source in sources:
                if not isinstance(source, dict):
                    raise ValueError("source container")
                source_id, url = source["source_id"], source["url"]
                if not isinstance(source_id, str) or not source_id or source_id in source_ids:
                    raise ValueError("source identity")
                if not isinstance(url, str) or url in source_urls:
                    raise ValueError("source URL")
                parsed = urlsplit(url)
                if (parsed.scheme != "https" or parsed.username or parsed.password
                        or not (parsed.hostname or "").endswith(".example.invalid")):
                    raise ValueError("synthetic URL")
                source_ids.add(source_id)
                source_urls.add(url)
                if source["provenance"] != "synthetic":
                    raise ValueError("source provenance")
                if not all(isinstance(source[key], str) and source[key].strip()
                           for key in ("title", "text")):
                    raise ValueError("source text")
        _json_digest(corpus)  # Reject nonfinite JSON anywhere in the input.
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise AgentBenchmarkError("Invalid synthetic offline benchmark corpus.") from exc
    return corpus


def _finite_number(value: Any) -> bool:
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


_REPLAY_GATES = {
    "structure", "language", "length", "vocabulary", "links", "source_freshness",
    "copyright", "facts", "disclaimer", "redundancy", "cliches",
    "tone", "relevance", "quality", "uniqueness",
}
# Reproduction is a measured subcheck; its rejecting gate remains copyright.
_REPLAY_SCORE_KEYS = _REPLAY_GATES | {"source_reproduction"}
_REPLAY_CHECKS = {"exact_source_urls", "passed", "failed_gate", "numeric_audit_failed", "date_audit_failed"}
_REPLAY_STAGES = {"s4_draft", "s4_verify", "s4_strategy"} | S5_STAGES


def _valid_pipeline_evidence(value: dict[str, Any], urls: list[str]) -> bool:
    evidence = value["pipeline_evidence"]
    keys = {"measurement_kind", "as_of", "failed_gate", "scores", "stage_counts",
            "review_provenance", "claims", "checks", "semantic_quality"}
    if not isinstance(evidence, dict) or evidence.keys() != keys:
        return False
    if evidence["measurement_kind"] != "scripted_replay" or evidence["semantic_quality"] != "UNKNOWN":
        return False
    try:
        if datetime.fromisoformat(evidence["as_of"]).utcoffset() is None:
            return False
        _json_digest(evidence)
    except (ValueError, TypeError):
        return False
    gate = evidence["failed_gate"]
    if gate is not None and (not isinstance(gate, str) or gate not in _REPLAY_GATES):
        return False
    if value["passed"] != (gate is None):
        return False
    checks, counts, scores = evidence["checks"], evidence["stage_counts"], evidence["scores"]
    if (
        not isinstance(checks, dict) or checks.keys() != _REPLAY_CHECKS
        or any(type(check) is not bool for check in checks.values())
        or not isinstance(counts, dict) or not counts.keys() <= _REPLAY_STAGES
        or any(type(count) is not int or count != 1 for count in counts.values())
        or not {"s4_draft", "s4_verify"} <= counts.keys()
        or not isinstance(scores, dict) or not scores or not scores.keys() <= _REPLAY_SCORE_KEYS
        or any(not _finite_number(score) or not 0 <= score <= 1 for score in scores.values())
    ):
        return False
    provenance = evidence["review_provenance"]
    if (
        not isinstance(provenance, dict) or not provenance.keys() <= {"ai", "tone", "relevance", "quality"}
        or any(item != "online" for item in provenance.values())
    ):
        return False
    critic_order = ("tone", "relevance", "quality")
    required_critics = (
        critic_order if value["passed"] or gate == "uniqueness"
        else critic_order[:critic_order.index(gate) + 1] if gate in critic_order
        else ()
    )
    if any(f"s5_{critic}" not in counts for critic in required_critics):
        return False
    if required_critics and gate != "tone" and not provenance:
        return False
    if "ai" not in provenance and any(
        critic not in provenance for critic in required_critics
        if critic != gate  # a rejecting critic is represented by report.gate
    ):
        return False
    claims = evidence["claims"]
    if not isinstance(claims, list) or not claims:
        return False
    for claim in claims:
        if (
            not isinstance(claim, dict) or claim.keys() != {"claim", "source_url", "verified", "note"}
            or not isinstance(claim["claim"], str) or not claim["claim"].strip()
            or claim["source_url"] not in urls or type(claim["verified"]) is not bool
            or claim["note"] not in (None, "numeric_audit", "date_audit")
        ):
            return False
    return (
        value["quality_index"] == round(mean(scores.values()), 4)
        and value["verified_ratio"] == round(sum(c["verified"] for c in claims) / len(claims), 4)
        and value["calls"] == sum(counts.values())
    )


def _offline_metrics(value: Any, source_urls: list[str]) -> dict[str, Any] | None:
    if not isinstance(value, dict) or type(value.get("passed")) is not bool:
        return None
    for key in ("quality_index", "verified_ratio"):
        number = value.get(key)
        if not _finite_number(number) or not 0 <= number <= 1:
            return None
    if value.get("source_urls") != source_urls:
        return None
    calls = value.get("calls")
    if type(calls) is not int or calls < 0:
        return None
    for key in ("latency_ms", "currency_cost"):
        number = value.get(key)
        if number is not None and (
            not _finite_number(number) or number < 0
        ):
            return None
    metrics = {
        "passed": value["passed"],
        "quality_index": value["quality_index"],
        "verified_ratio": value["verified_ratio"],
        "source_urls": list(source_urls),
        "calls": calls,
        "latency_ms": value.get("latency_ms"),
        "currency_cost": value.get("currency_cost"),
    }
    if "pipeline_evidence" in value:
        if not _valid_pipeline_evidence(value, source_urls):
            return None
        metrics["pipeline_evidence"] = deepcopy(value["pipeline_evidence"])
    return metrics


async def replay_pipeline_case(
    case: dict[str, Any],
    *,
    strategy_enabled: bool,
    stage_events: Callable[[str], list[dict[str, Any]]],
) -> dict[str, Any]:
    """Evaluate actual S4/S5 under a caller-owned isolated scripted runtime.

    This is not a standalone offline command. The test runtime must provide
    a temporary source archive, scripted provider/policy, and a clock frozen
    to ``as_of`` before calling. This adapter never patches service globals.
    Its stage reader supplies completed policy events for this arm only.
    Scripted critics test plumbing; their scores do not measure model quality.
    """
    settings = get_settings()
    if (
        not callable(stage_events) or settings.mode != "off"
        or str(settings.llm_providers).strip().lower() != "offline"
    ):
        raise AgentBenchmarkError("An isolated off-mode replay runtime is required.")
    if type(strategy_enabled) is not bool:
        raise AgentBenchmarkError("Pipeline replay strategy must be a boolean.")
    from tgfarm.config import Persona
    from tgfarm.core.schemas import ItemScored
    from tgfarm.s3_router import ChannelPlan
    from tgfarm.s4_generation import generate
    from tgfarm.s5_quality import evaluate
    from tgfarm.s10_format import FormatPlan

    try:
        as_of = datetime.fromisoformat(case["as_of"])
        if as_of.utcoffset() is None or case["replay"]["measurement_kind"] != "scripted_replay":
            raise ValueError("replay metadata")
        persona = Persona.from_dict(deepcopy(case["persona"]))
        format_plan = FormatPlan(**deepcopy(case["format"]))
        items = [ItemScored(
            source_id=source["source_id"], external_id=source["source_id"],
            url=source["url"], title=source["title"], text=source["text"],
            lang=persona.language,
            published_at=(datetime.fromisoformat(source["published_at"])
                          if source["published_at"] is not None else None),
        ) for source in case["sources"]]
        expected = case["expected"]["pipeline"]
        if (
            not isinstance(expected, dict)
            or expected.keys() != {"passed", "failed_gate", "numeric_audit_failed", "date_audit_failed"}
            or any(type(expected[key]) is not bool for key in (
                "passed", "numeric_audit_failed", "date_audit_failed",
            ))
            or (expected["failed_gate"] is not None and (
                not isinstance(expected["failed_gate"], str)
                or expected["failed_gate"] not in _REPLAY_GATES
            ))
        ):
            raise ValueError("expected verdict")
    except (KeyError, TypeError, ValueError) as exc:
        raise AgentBenchmarkError("Invalid isolated pipeline replay case.") from exc
    arm = "strategy" if strategy_enabled else "control"
    scope = f"replay:{case['case_id']}:{arm}"
    # Ignore prior invocations of the same fixed case, without using wall time.
    previous = stage_events(scope)
    if not isinstance(previous, list) or any(not isinstance(event, dict) for event in previous):
        raise AgentBenchmarkError("Pipeline replay incomplete: invalid stage evidence.")
    before = len(previous)
    plan = ChannelPlan(case["case_id"], persona.id, persona, case["angle"], 1.0)
    draft = await generate(
        plan, items, format_plan, strategy_enabled=strategy_enabled,
        holdout_override=False, examples_override=[], hook_style_override="fact",
        usage_scope=scope,
    )
    report = await evaluate(
        draft, persona, generation_provider=draft.generation_provider, usage_scope=scope,
    )
    current = stage_events(scope)
    if not isinstance(current, list) or any(not isinstance(event, dict) for event in current):
        raise AgentBenchmarkError("Pipeline replay incomplete: invalid stage evidence.")
    events = current[before:]
    counts: dict[str, int] = {}
    for event in events:
        if event.get("scope") == scope and event.get("used") is True:
            stage = str(event.get("stage") or "")
            counts[stage] = counts.get(stage, 0) + 1
    required = {"s4_draft", "s4_verify"}
    if strategy_enabled:
        required.add("s4_strategy")
    critic_order = ("tone", "relevance", "quality")
    if report.passed:
        required.update(S5_STAGES)
    elif report.gate in critic_order:
        required.update(f"s5_{gate}" for gate in critic_order[:critic_order.index(report.gate) + 1])
    if (
        any(counts.get(stage, 0) != 1 for stage in required)
        or draft.generation_provider == "offline"
        or not draft.claims
        or (strategy_enabled and draft.editorial_strategy.get("status") != "planned")
        or any(value in {"fallback", "skipped"} for value in report.review_provenance.values())
        or not report.scores
    ):
        raise AgentBenchmarkError("Pipeline replay incomplete: missing or fallback stage.")
    source_urls = [item.url for item in items]
    draft_urls = [source["url"] for source in draft.sources]
    if draft_urls != source_urls:
        raise AgentBenchmarkError("Pipeline replay incomplete: attached source URLs changed.")
    numeric_failed = any(c.note == "numeric_audit" and not c.verified for c in draft.claims)
    date_failed = any(c.note == "date_audit" and not c.verified for c in draft.claims)
    evidence = {
        "measurement_kind": "scripted_replay",
        "as_of": case["as_of"],
        "failed_gate": report.gate,
        "scores": dict(report.scores),
        "stage_counts": counts,
        "review_provenance": dict(report.review_provenance),
        "claims": [claim.model_dump() for claim in draft.claims],
        "checks": {
            "exact_source_urls": draft_urls == source_urls,
            "passed": report.passed == expected["passed"],
            "failed_gate": report.gate == expected["failed_gate"],
            "numeric_audit_failed": numeric_failed == expected["numeric_audit_failed"],
            "date_audit_failed": date_failed == expected["date_audit_failed"],
        },
        "semantic_quality": "UNKNOWN",
    }
    metrics = _draft_metrics(draft, report)
    return {
        "passed": report.passed, "quality_index": metrics["quality_index"],
        "verified_ratio": metrics["verified_ratio"], "source_urls": draft_urls,
        "calls": len(events), "currency_cost": None, "latency_ms": None,
        "pipeline_evidence": evidence,
    }


def run_pipeline_replay(
    path: Path,
    *,
    prepare_case: Callable[..., None],
    stage_events: Callable[[str], list[dict[str, Any]]],
) -> dict[str, Any]:
    """Pair real consumers in an explicitly prepared, isolated test runtime.

    The caller owns all isolation; neither ``off`` nor this function replaces
    provider injection, a temporary DB and a frozen clock. Never call from a
    running service. Regression checks and scripted quality are separate facts.
    """
    import asyncio

    if not callable(prepare_case) or not callable(stage_events):
        raise AgentBenchmarkError("An isolated replay preparation callable is required.")

    def evaluator(case, *, strategy_enabled):
        prepare_case(case, strategy_enabled=strategy_enabled)
        return asyncio.run(replay_pipeline_case(
            case, strategy_enabled=strategy_enabled, stage_events=stage_events,
        ))

    report = run_offline_benchmark(path, evaluator=evaluator)
    checks = [
        check
        for record in report["records"] if record["status"] == "completed"
        for arm in ("control", "strategy")
        for check in record[arm]["pipeline_evidence"]["checks"].values()
    ]
    report.update(
        regression_checks_total=len(checks),
        regression_checks_failed=sum(not check for check in checks),
        regression_checks_passed=(
            False if any(not check for check in checks)
            else True if checks and report["valid_pairs"] == len(report["records"])
            else None
        ),
    )
    return report


def run_offline_benchmark(
    path: Path,
    *,
    evaluator: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Run paired synthetic checks; return a report, without writing artifacts.

    Only completed pairs contribute to means and usage totals. A missing cost
    or latency in any completed arm leaves that arm's total unknown (None).
    A total exceeding finite numeric representation is also unknown.
    Errors expose their class, never evaluator exception text.
    """
    if not callable(evaluator):
        raise AgentBenchmarkError("An offline evaluator callable is required.")
    corpus = load_offline_corpus(path)
    records: list[dict[str, Any]] = []
    for case in corpus["cases"]:
        urls = [source["url"] for source in case["sources"]]
        row: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "evidence_kind": "offline_fixture",
            "case_id": case["case_id"],
            "input_sha256": _json_digest(case),
            "source_urls": urls,
            "inconclusive_reasons": [],
        }
        for arm, enabled in (("control", False), ("strategy", True)):
            arm_input = deepcopy(case)
            try:
                evaluation = evaluator(arm_input, strategy_enabled=enabled)
            except Exception as exc:  # noqa: BLE001 - safe per-arm failure report
                row["inconclusive_reasons"].append(f"{arm}: evaluator raised {type(exc).__name__}")
                continue
            if arm_input != case:
                row["inconclusive_reasons"].append(f"{arm}: input mutated")
                continue
            metrics = _offline_metrics(evaluation, urls)
            if metrics is not None and "pipeline_evidence" in metrics:
                evidence = metrics["pipeline_evidence"]
                if (
                    evidence["as_of"] != case["as_of"]
                    or ("s4_strategy" in evidence["stage_counts"]) != enabled
                ):
                    metrics = None
            if metrics is None:
                row["inconclusive_reasons"].append(f"{arm}: invalid evaluation")
                continue
            row[arm] = metrics
        row["status"] = "inconclusive" if row["inconclusive_reasons"] else "completed"
        if row["status"] == "completed":
            row["quality_delta"] = round(
                row["strategy"]["quality_index"] - row["control"]["quality_index"], 4,
            )
            row["winner"] = _winner(row["control"], row["strategy"])
        records.append(row)

    # Reuse numerical aggregation on local projections only. Original fixture
    # records retain their label and cannot enter online aggregate_benchmarks.
    summary = summarize_records([
        {key: value for key, value in row.items() if key != "evidence_kind"}
        for row in records
    ])
    for arm in ("control", "strategy"):
        valid = [row[arm] for row in records if row["status"] == "completed"]
        totals: dict[str, Any] = {}
        for key in ("calls", "latency_ms", "currency_cost"):
            total = None
            if valid and all(item[key] is not None for item in valid):
                try:
                    candidate = sum(item[key] for item in valid)
                except OverflowError:
                    candidate = None
                if _finite_number(candidate):
                    total = candidate
            totals[key] = total
        summary[f"{arm}_usage"] = totals
    summary.update({
        "evidence_kind": "offline_fixture",
        "corpus_sha256": _json_digest(corpus),
        "conclusion": "fixture_only" if summary["valid_pairs"] >= MIN_PAIRS_FOR_SIGNAL
        else "insufficient_sample",
        "live_lift": "UNKNOWN",
        "publishing_attempted": False,
        "drafts_persisted": False,
        "records": records,
    })
    return summary


async def run_paired_benchmark(
    cluster_public_id: str,
    *,
    channel_id: str | None = None,
) -> dict[str, Any]:
    """Compare a baseline writer with the same writer plus editorial strategist."""
    cluster_public_id = str(cluster_public_id or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{3,40}", cluster_public_id):
        raise AgentBenchmarkError("Некорректный public ID кластера.")
    settings = get_settings()
    from tgfarm.llm import policy

    if not policy.has_online_provider() or settings.ai_policy == "off":
        raise AgentBenchmarkError("Для парного эксперимента нужен включённый online LLM provider.")
    available = max(0, int(settings.ai_daily_budget) - policy.charged_today())
    if available < ESTIMATED_CALLS_PER_PAIR:
        raise AgentBenchmarkError(
            f"Недостаточно AI-бюджета: доступно {available} вызовов, "
            f"для парного эксперимента нужен резерв {ESTIMATED_CALLS_PER_PAIR}."
        )

    run_id = uuid.uuid4().hex
    usage_root = f"ab{run_id[:24]}"
    control_scope = f"{usage_root}c"
    strategy_scope = f"{usage_root}t"
    record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "run_id": run_id,
        "status": "running",
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "cluster_public_id": cluster_public_id,
        "channel_id": channel_id or "",
        "publishing_attempted": False,
        "drafts_persisted": False,
        "usage_scopes": {"control": control_scope, "strategy": strategy_scope},
    }
    artifact = get_settings().data_root() / "agent_benchmarks" / f"{run_id}.json"
    _write_record(artifact, record)

    try:
        from tgfarm.core.run import to_thread
        from tgfarm.core.schemas import Cluster as ClusterSchema
        from tgfarm.s10_format import plan_for_cluster
        from tgfarm.s3_router import plan_cluster
        from tgfarm.s4_generation import (
            _best_examples,
            _pick_hook_style,
            _to_scored,
            compose_offline_post,
            generate,
        )
        from tgfarm.s5_quality import evaluate

        with session_scope() as session:
            cluster = session.execute(
                select(ClusterRow).where(ClusterRow.public_id == cluster_public_id)
            ).scalar_one_or_none()
            if cluster is None:
                raise AgentBenchmarkError("Кластер не найден.")
            raw_items = list(
                session.execute(
                    select(RawItemRow)
                    .where(RawItemRow.cluster_id == cluster.id)
                    .order_by(RawItemRow.source_weight.desc(), RawItemRow.id.asc())
                ).scalars().all()
            )
            cluster_label = str(cluster.label or "")
            cluster_niche = cluster.niche
            cluster_heat = float(cluster.heat or 0.0)

        if not raw_items:
            raise AgentBenchmarkError("В кластере нет исходных материалов.")
        plans = await plan_cluster(cluster_public_id, rng=random.Random(run_id))
        if channel_id:
            plans = [plan for plan in plans if plan.channel_id == channel_id]
        if not plans:
            raise AgentBenchmarkError("Маршрутизатор не нашёл подходящий включённый канал.")
        plan = plans[0]
        scored_items = _to_scored(raw_items)
        cluster_view = ClusterSchema(
            id=cluster_public_id,
            label=cluster_label,
            items=scored_items,
            niche=cluster_niche,
            heat=cluster_heat,
        )
        format_plan = plan_for_cluster(cluster_view, plan.persona, has_video=False)
        offline = compose_offline_post(
            scored_items, plan.persona.as_dict(), plan.angle, format_plan
        )
        use_ai, reason = policy.should_use_ai(
            "s4_draft",
            angle=plan.angle,
            source_count=len({item.source_id for item in scored_items}),
            offline_chars=len(f"{offline.get('hook', '')} {offline.get('body', '')}"),
            persona=plan.persona,
        )
        if not use_ai:
            raise AgentBenchmarkError(
                f"Текущая AI-политика не выбрала бы online writer для этой темы: {reason}."
            )

        examples = await to_thread(_best_examples, plan.channel_id)
        hook_style = _pick_hook_style(plan.channel_id, random.Random(run_id))
        common = {
            "video": None,
            "holdout_override": False,
            "examples_override": examples,
            "hook_style_override": hook_style,
        }
        control_draft = await generate(
            plan, raw_items, format_plan,
            strategy_enabled=False, usage_scope=control_scope, **common,
        )
        strategy_draft = await generate(
            plan, raw_items, format_plan,
            strategy_enabled=True, usage_scope=strategy_scope, **common,
        )
        control_report = await evaluate(
            control_draft,
            plan.persona,
            generation_provider=control_draft.generation_provider,
            usage_scope=control_scope,
        )
        strategy_report = await evaluate(
            strategy_draft,
            plan.persona,
            generation_provider=strategy_draft.generation_provider,
            usage_scope=strategy_scope,
        )
        control_usage = _usage_snapshot(control_scope)
        strategy_usage = _usage_snapshot(strategy_scope)
        control = _draft_metrics(control_draft, control_report)
        treatment = _draft_metrics(strategy_draft, strategy_report)
        reasons: list[str] = []

        if control_draft.generation_provider == "offline" or strategy_draft.generation_provider == "offline":
            reasons.append("writer used offline fallback")
        if (
            control_draft.generation_provider != strategy_draft.generation_provider
            or control_draft.generation_model != strategy_draft.generation_model
        ):
            reasons.append("writer provider/model differed between arms")
        if (strategy_draft.editorial_strategy or {}).get("status") != "planned":
            reasons.append("editorial strategist did not return a valid plan")
        if not _stage_used(control_usage, "s4_draft") or not _stage_used(control_usage, "s4_verify"):
            reasons.append("control writer or fact-checker was not completed online")
        if not _stage_used(strategy_usage, "s4_draft") or not _stage_used(strategy_usage, "s4_verify"):
            reasons.append("strategy writer or fact-checker was not completed online")
        if not _stage_used(strategy_usage, "s4_strategy"):
            reasons.append("strategy call was not charged as an online use")
        if not _critic_measurement_complete(control_report, control_usage):
            reasons.append("control quality review used an offline fallback")
        if not _critic_measurement_complete(strategy_report, strategy_usage):
            reasons.append("strategy quality review used an offline fallback")

        record.update({
            "status": "completed" if not reasons else "inconclusive",
            "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "channel_id": plan.channel_id,
            "angle": plan.angle,
            "format": getattr(format_plan, "fmt", ""),
            "shared_hook_style": hook_style,
            "shared_examples_count": len(examples),
            "holdout": False,
            "control": control,
            "strategy": treatment,
            "control_usage": control_usage,
            "strategy_usage": strategy_usage,
            "quality_delta": round(treatment["quality_index"] - control["quality_index"], 4),
            "winner": _winner(control, treatment),
            "inconclusive_reasons": reasons,
            "cost_attribution": (
                "S4 writer/strategist/fact-check and S5 critic calls only; "
                "S3 routing/format-planning calls are outside the usage scopes."
            ),
            "monetary_cost_available": False,
        })
    except Exception as exc:  # noqa: BLE001 - persist a safe failure receipt
        record.update({
            "status": "failed",
            "finished_at": datetime.now(UTC).isoformat(timespec="seconds"),
            "failure_type": type(exc).__name__,
        })
    _write_record(artifact, record)
    record["artifact_id"] = run_id
    return record
