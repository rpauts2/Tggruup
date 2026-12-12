"""S3 routing must reach the run journal with its own numbers.

`READINESS_MATRIX.md` calls S3 the one stage whose live state is INFERRED: it
has no journal row of its own, so "routing happened" was guessed from
`s4_generate` being ok. Guessing is what the matrix exists to stop.

The cycle already knows the two numbers routing produces — how many clusters it
handed to S4 (`cluster_ids`) and how many drafts came back — and it already
counts them. The fix is to publish them under the stage name the matrix asks
for, next to the skipped destinations the router records, so A3's query prints
an attributable S3 line. Nothing is called twice and no cluster is re-routed:
the router's skip registry is read, not rebuilt.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from tgfarm import pipeline


class _FakeStage:
    def __init__(self, name: str):
        self.name = name


def _patch_cycle(monkeypatch, *, cluster_ids, drafts_per_cluster, fail_cluster=None):
    """Make every stage but S4 a no-op, then run one real cycle."""
    seen: dict = {}
    stage_errors = {}
    real_stage = pipeline._stage

    async def recording_stage(result, name, coro, *, meta=None, **kwargs):
        seen[name] = meta
        value = await real_stage(result, name, coro, meta=meta, **kwargs)
        stage_result = result.stages.get(name, {})
        if not stage_result.get("ok", True):
            stage_errors[name] = stage_result.get("error")
        return value

    seen["_stage_errors"] = stage_errors
    monkeypatch.setattr(pipeline, "_stage", recording_stage)
    monkeypatch.setattr(pipeline, "to_thread", _passthrough)
    monkeypatch.setattr(pipeline, "_pending_cluster_ids", lambda _max: list(cluster_ids))
    monkeypatch.setattr(pipeline, "_passed_post_ids", lambda: [])
    monkeypatch.setattr(pipeline, "_maintenance_stage", _async_noop)
    monkeypatch.setattr(pipeline, "_record", _sync_noop)
    monkeypatch.setattr(pipeline, "get_settings", lambda: SimpleNamespace(
        cycle_timeout_min=10,
        max_clusters_per_cycle=1000,
    ))

    async def run_cluster(cluster_id):
        if cluster_id == fail_cluster:
            raise RuntimeError("simulated cluster failure")
        return [f"{cluster_id}-{i}" for i in range(drafts_per_cluster)]

    monkeypatch.setattr(pipeline.s4_generation, "run", run_cluster)
    for name in ("s1_sources", "s2_trends", "s5_quality", "s6_visual",
                 "s7_publish", "s9_growth", "s8_analytics", "s12_learning"):
        module = getattr(pipeline, name, None)
        if module is not None and hasattr(module, "run"):
            monkeypatch.setattr(module, "run", _async_noop)
        if module is not None and hasattr(module, "run_crossposts"):
            monkeypatch.setattr(module, "run_crossposts", _async_noop)
    return seen


async def _async_noop(*_args, **_kwargs):
    return {}


def _sync_noop(*_args, **_kwargs):
    return None


async def _passthrough(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def test_a_cycle_publishes_an_s3_route_row_with_routed_and_drafted_counts(monkeypatch):
    seen = _patch_cycle(monkeypatch, cluster_ids=["c1", "c2", "c3"], drafts_per_cluster=1)

    asyncio.run(pipeline.run_cycle(collect=False))

    assert "s3_route" in seen, sorted(seen)
    meta = seen["s3_route"] or {}
    assert meta.get("clusters_routed") == 3, meta
    assert meta.get("drafts_generated") == 3, meta
    assert "skipped" in meta, "the panel needs to know which destinations were dropped"


def test_a_cycle_with_no_pending_clusters_still_names_routing(monkeypatch):
    """Absent must be distinguishable from zero — the matrix's own rule."""
    seen = _patch_cycle(monkeypatch, cluster_ids=[], drafts_per_cluster=1)

    asyncio.run(pipeline.run_cycle(collect=False))

    assert "s3_route" in seen, sorted(seen)
    meta = seen["s3_route"] or {}
    assert meta.get("clusters_routed") == 0, meta


def test_partial_s4_failure_keeps_the_drafts_already_created_in_the_s3_journal(monkeypatch):
    seen = _patch_cycle(
        monkeypatch,
        cluster_ids=["c1", "c2"],
        drafts_per_cluster=2,
        fail_cluster="c2",
    )

    asyncio.run(pipeline.run_cycle(collect=False))

    assert seen["_stage_errors"].get("s4_generate", "").startswith("RuntimeError:"), seen
    meta = seen["s3_route"] or {}
    assert meta.get("drafts_generated") == 2, meta


def test_the_skip_count_comes_from_the_router_registry_not_a_second_pass(monkeypatch):
    """Routing decided once; the journal reads that decision."""
    from tgfarm import s3_router

    seen = _patch_cycle(monkeypatch, cluster_ids=["c1"], drafts_per_cluster=2)

    def registry(cluster_public_id):
        assert cluster_public_id == "c1"
        return [
            s3_router.SkippedDestination(
                cluster_public_id="c1",
                channel_id="zen_misc_ru",
                platform="dzen",
                capability="draft_only",
                capability_label="draft only",
                reason="capability draft_only",
            )
        ]

    monkeypatch.setattr(s3_router, "route_skips", registry)

    asyncio.run(pipeline.run_cycle(collect=False))

    meta = seen["s3_route"] or {}
    assert meta.get("skipped"), meta
    assert any("zen_misc_ru" in str(entry) for entry in meta["skipped"]), meta["skipped"]
