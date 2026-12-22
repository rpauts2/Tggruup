"""The S3 router treats LLM route payloads as untrusted input.

These tests pin the boundary between `classify_niche` and `plan_cluster`: only
available string channel IDs with finite numeric scores in [0, 1] may proceed,
and duplicate routes for one channel produce one plan.
"""

from __future__ import annotations

import random
from dataclasses import dataclass

import pytest

import tgfarm.s3_router as router
from tgfarm.config import Persona
from tgfarm.db.models import Cluster, RawItem
from tgfarm.db.session import session_scope


class _Response:
    provider = "test"


class _StubLLM:
    def __init__(self, payload):
        self.payload = payload

    async def complete_json(self, *_args, **_kwargs):
        return self.payload, _Response()


@dataclass
class _StubConfig:
    personas: list[Persona]

    def by_platform(self, platform: str) -> list[Persona]:
        return [p for p in self.personas if p.platform == platform and p.enabled]

    @property
    def catch_all_personas(self) -> list[Persona]:
        return [p for p in self.personas if p.enabled and p.catch_all]


def _persona(channel_id: str = "tg_tech") -> Persona:
    return Persona(
        id=channel_id,
        title=channel_id,
        niche="tech",
        platform="telegram",
        catch_all=False,
        angle_weights={"news": 1.0, "analysis": 1.0, "comparison": 1.0},
    )


def _seed_cluster(public_id: str) -> None:
    with session_scope() as session:
        cluster = Cluster(
            public_id=public_id,
            label="Обычная история без совпадения ключевых слов",
            niche="tech",
            heat=0.8,
            status="ready",
        )
        session.add(cluster)
        session.flush()
        session.add(
            RawItem(
                source_id="test_source",
                external_id=public_id,
                url=f"https://example.invalid/{public_id}",
                title=cluster.label,
                text="Короткая нейтральная выдержка без тематических терминов.",
                niche_hint=[],
                source_weight=0.4,
                cluster_id=cluster.id,
            )
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "score",
    [None, "0.8", True, float("nan"), float("inf"), -0.01, 1.01, 10**400],
)
async def test_classify_niche_discards_malformed_or_out_of_range_scores(monkeypatch, score):
    monkeypatch.setattr(
        router,
        "get_llm",
        lambda: _StubLLM({"routes": [{"channel_id": "tg_tech", "score": score}]}),
    )

    routes = await router.classify_niche("обычная история", [], [_persona()])

    assert routes == []


@pytest.mark.asyncio
async def test_classify_niche_discards_unknown_and_non_string_channel_ids(monkeypatch):
    monkeypatch.setattr(
        router,
        "get_llm",
        lambda: _StubLLM(
            {
                "routes": [
                    {"channel_id": "not_available", "score": 0.9},
                    {"channel_id": 17, "score": 0.8},
                ]
            }
        ),
    )

    routes = await router.classify_niche("обычная история", [], [_persona()])

    assert routes == []


@pytest.mark.asyncio
async def test_classify_niche_accepts_inclusive_score_boundaries(monkeypatch):
    expected = [
        {"channel_id": "tg_tech", "score": 0},
        {"channel_id": "tg_other", "score": 1},
    ]
    monkeypatch.setattr(
        router,
        "get_llm",
        lambda: _StubLLM({"routes": expected}),
    )

    routes = await router.classify_niche("обычная история", [], [_persona(), _persona("tg_other")])

    assert routes == expected


@pytest.mark.asyncio
async def test_plan_cluster_ignores_bad_scores_in_llm_routes(monkeypatch):
    public_id = "cl-route-bad-score"
    _seed_cluster(public_id)
    monkeypatch.setattr(router, "get_config", lambda: _StubConfig([_persona()]))
    monkeypatch.setattr(
        router,
        "get_llm",
        lambda: _StubLLM(
            {
                "routes": [
                    {"channel_id": "tg_tech", "score": "not-a-number"},
                    {"channel_id": "tg_tech", "score": float("nan")},
                ]
            }
        ),
    )

    plans = await router.plan_cluster(public_id, rng=random.Random(7))

    assert plans == []


@pytest.mark.asyncio
async def test_plan_cluster_keeps_highest_duplicate_route_and_first_tie_angle(monkeypatch):
    public_id = "cl-route-duplicates"
    _seed_cluster(public_id)
    monkeypatch.setattr(router, "get_config", lambda: _StubConfig([_persona()]))
    monkeypatch.setattr(
        router,
        "get_llm",
        lambda: _StubLLM(
            {
                "routes": [
                    {"channel_id": "tg_tech", "score": 0.6, "angle": "news"},
                    {"channel_id": "tg_tech", "score": 0.9, "angle": "analysis"},
                    {"channel_id": "tg_tech", "score": 0.9, "angle": "comparison"},
                ]
            }
        ),
    )

    plans = await router.plan_cluster(public_id, rng=random.Random(7))

    assert len(plans) == 1
    assert plans[0].channel_id == "tg_tech"
    assert plans[0].score == 0.9
    assert plans[0].angle == "analysis"
