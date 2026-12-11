"""S8 knows why it collected nothing; the journal has to keep that answer.

`s8_analytics.run()` already computes a status and a reason for every platform
it touches — `dzen_status`/`dzen_reason`, `vk_status`/`vk_reason` — precisely so
that `saved: 0` can be told apart from "the platform has nothing to measure".
But `_stage` writes only the counters plus whatever `meta` the caller passed,
and the cycle passed none, so the live journal holds rows like

    {"counters": "partial", "unmeasured": ["items_in"]}

for every `s8_analytics` run. The measured consequence (2026-12-11, read-only):
`post_stats` covers 16 of 766 published posts (2.1%), all 17 Dzen rows carry
views=0, and the matrix could only say "голодно" — the journal that was supposed
to hold the reason held nothing.

This test pins the seam: the outcome a collector stage returns reaches its own
journal row.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select

from tgfarm import pipeline
from tgfarm.db.models import PipelineRun
from tgfarm.db.session import session_scope

BLOCKED = {
    "channel_days": 0,
    "angles": 0,
    "dzen_saved": 0,
    "vk_saved": 0,
    "dzen_status": "blocked",
    "dzen_reason": "сбор Дзена не выполнился: нет сессии",
    "vk_status": "blocked",
    "vk_reason": "нужен VK_USER_TOKEN: групповой токен ВК читает wall.getById с ошибкой 27",
}


def _journal(run_id: str, stage: str) -> PipelineRun:
    with session_scope() as session:
        return session.execute(
            select(PipelineRun).where(PipelineRun.run_id == run_id, PipelineRun.stage == stage)
        ).scalar_one()


@pytest.mark.asyncio
async def test_a_blocked_collector_outcome_reaches_its_journal_row():
    result = pipeline.CycleResult(run_id="s8-" + uuid.uuid4().hex[:8])

    async def stage_body() -> dict:
        return dict(BLOCKED)

    await pipeline._stage(
        result,
        "s8_analytics",
        stage_body,
        meta_of=pipeline._collector_outcome_meta,
    )

    meta = _journal(result.run_id, "s8_analytics").meta or {}
    assert meta.get("dzen_status") == "blocked", meta
    assert meta.get("vk_status") == "blocked", meta
    assert "VK_USER_TOKEN" in str(meta.get("vk_reason", "")), meta
    assert "нет сессии" in str(meta.get("dzen_reason", "")), meta


@pytest.mark.asyncio
async def test_a_successful_collection_journals_its_saved_counts():
    result = pipeline.CycleResult(run_id="s8-" + uuid.uuid4().hex[:8])

    async def stage_body() -> dict:
        return {
            "channel_days": 3,
            "angles": 2,
            "dzen_saved": 4,
            "vk_saved": 9,
            "dzen_status": "collected",
            "dzen_reason": None,
            "vk_status": "collected",
            "vk_reason": None,
        }

    await pipeline._stage(
        result,
        "s8_analytics",
        stage_body,
        meta_of=pipeline._collector_outcome_meta,
    )

    meta = _journal(result.run_id, "s8_analytics").meta or {}
    assert meta.get("dzen_saved") == 4, meta
    assert meta.get("vk_saved") == 9, meta
    assert "dzen_reason" not in meta or meta["dzen_reason"] is None


@pytest.mark.asyncio
async def test_the_metrics_tick_journals_the_same_outcome(monkeypatch):
    """The tick is the job that collects metrics; its row needs the reason too."""
    from tgfarm import s8_analytics, s12_learning

    async def fake_s8():
        return dict(BLOCKED)

    async def fake_s12():
        return {"lessons": 0}

    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings())
    monkeypatch.setattr(s8_analytics, "run", fake_s8)
    monkeypatch.setattr(s12_learning, "run", fake_s12)

    out = await pipeline._metrics_learning_tick()

    assert out["s8_analytics"]["dzen_status"] == "blocked"
    run_id = _latest_tick_run_id()
    meta = _journal(run_id, "s8_analytics").meta or {}
    assert meta.get("dzen_status") == "blocked", meta
    assert "VK_USER_TOKEN" in str(meta.get("vk_reason", "")), meta


def _latest_tick_run_id() -> str:
    with session_scope() as session:
        return session.execute(
            select(PipelineRun.run_id)
            .where(PipelineRun.stage == "s8_analytics")
            .order_by(PipelineRun.id.desc())
            .limit(1)
        ).scalar_one()


def test_the_meta_helper_only_takes_the_keys_it_names():
    """A stage's whole payload does not belong in the journal — only the diagnosis."""
    meta = pipeline._collector_outcome_meta(dict(BLOCKED))

    assert set(meta) == {
        "dzen_status", "dzen_reason", "vk_status", "vk_reason",
        "dzen_saved", "vk_saved",
    }
    assert pipeline._collector_outcome_meta(None) == {}
    assert pipeline._collector_outcome_meta({"unexpected": 1}) == {}


def test_the_cycle_wires_the_helper_into_the_s8_stage(monkeypatch):
    """Seam check: the call site passes it, not just the definition existing."""
    seen: dict = {}

    async def fake_stage(result, name, coro, *, meta=None, meta_of=None):
        seen[name] = meta_of
        return await coro()

    async def fake_s8():
        return dict(BLOCKED)

    monkeypatch.setattr(pipeline, "_stage", fake_stage)
    monkeypatch.setattr(pipeline, "to_thread", _passthrough)
    monkeypatch.setattr(pipeline, "_pending_cluster_ids", lambda _max: [])
    monkeypatch.setattr(pipeline, "_maintenance_stage", _async_noop)
    monkeypatch.setattr(pipeline, "_record", _sync_noop)
    monkeypatch.setattr(pipeline, "get_settings", lambda: _settings())
    # `run_cycle` imports its stage modules locally, so they are patched at their
    # source modules rather than on `pipeline`.
    from tgfarm import s1_sources, s2_trends, s4_generation, s5_quality
    from tgfarm import s7_publish, s8_analytics, s9_growth, s12_learning

    monkeypatch.setattr(s4_generation, "run", _async_noop)
    monkeypatch.setattr(s5_quality, "run", _async_noop)
    monkeypatch.setattr(s8_analytics, "run", fake_s8)
    monkeypatch.setattr(s1_sources, "run", _async_noop)
    monkeypatch.setattr(s2_trends, "run", _async_noop)
    monkeypatch.setattr(s7_publish, "run", _async_noop)
    monkeypatch.setattr(s9_growth, "run_crossposts", _async_noop)
    monkeypatch.setattr(s12_learning, "run", _async_noop)

    asyncio.run(pipeline.run_cycle(collect=False))

    assert seen.get("s8_analytics") is pipeline._collector_outcome_meta


async def _async_noop(*_args, **_kwargs):
    return {}


def _sync_noop(*_args, **_kwargs):
    return None


async def _passthrough(fn, *args, **kwargs):
    return fn(*args, **kwargs)


def _settings():
    from types import SimpleNamespace

    return SimpleNamespace(
        cycle_timeout_min=10,
        max_clusters_per_cycle=1000,
        online=True,
    )
