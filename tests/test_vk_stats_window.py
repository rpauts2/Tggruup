"""VK wall metrics must separate "nothing to measure" from "measured 0 of many".

Live numbers (2026-12-11, read-only): ``crosspost_logs`` holds 676 posted VK
rows, every one with a wall post id, but the newest is 2026-11-17 - the wall has
been idle longer than the 14-day sampling window. ``attributable_vk_posts`` was
documented as counting the whole population ("375 posted VK rows") yet its query
carried the same ``created_at >= cutoff`` filter as ``recent_vk_posts``, so an
idle wall reported ``attributable: 0`` and the empty reason said "сопоставимых
публикаций в базе: 0". That is "nothing to measure" where the truth is "676 to
measure, none inside the window". These tests pin the honest answer: the payload
carries ``scanned`` (the window), ``attributable`` (the backlog) and
``window_days`` so an operator can read "measured 0 of N".
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tgfarm.db import session as session_mod
from tgfarm.db.models import Base, Channel, CrosspostLog, Post
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics import vk_stats

_CHANNEL = "vk-window"


@pytest.fixture(autouse=True)
def _temporary_database(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'vk_window.db').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(session_mod, "_engine", engine)
    monkeypatch.setattr(
        session_mod, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False)
    )
    monkeypatch.setattr(
        vk_stats,
        "get_settings",
        lambda: SimpleNamespace(live=True, vk_user_token="user-token", vk_group_id="-234474988"),
    )
    with session_scope() as session:
        session.add(Channel(id=_CHANNEL, title="VK window", niche="tech", platform="vk"))
    yield
    engine.dispose()


def _seed_posted(remote_id: str, *, age_days: float) -> None:
    created = datetime.now(UTC) - timedelta(days=age_days)
    public_id = f"vkwin-{remote_id}"
    with session_scope() as session:
        session.add(
            Post(
                public_id=public_id,
                channel_id=_CHANNEL,
                status="published",
                published_at=created,
            )
        )
        session.add(
            CrosspostLog(
                post_public_id=public_id,
                platform="vk",
                status="posted",
                remote_id=remote_id,
                url=f"https://vk.com/wall-234474988_{remote_id}",
                created_at=created,
            )
        )


def _forbid_fetch(monkeypatch):
    async def must_not_fetch(*args, **kwargs):  # noqa: ANN002, ANN003
        raise AssertionError("no wall request must be made when the window is empty")

    monkeypatch.setattr(vk_stats, "_fetch", must_not_fetch)


def test_no_publications_at_all_reports_nothing_to_measure(monkeypatch):
    _forbid_fetch(monkeypatch)
    result = asyncio.run(vk_stats.collect_and_record(days=14))
    assert result["status"] == "empty"
    assert result["saved"] == 0
    assert result["scanned"] == 0
    assert result["attributable"] == 0
    assert result["window_days"] == 14
    assert "нечего" in result["reason"]


def test_an_idle_wall_reports_measured_nothing_of_many(monkeypatch):
    """The failing-first case: backlog exists, window is empty (the live 676/0).

    Before the fix ``attributable`` reused the window cutoff and answered 0, so
    the reason read "сопоставимых публикаций в базе: 0" - indistinguishable from a
    farm that never published to VK.
    """
    for index in range(1, 13):
        _seed_posted(str(700 + index), age_days=30 + index)
    _forbid_fetch(monkeypatch)
    result = asyncio.run(vk_stats.collect_and_record(days=14))

    assert result["status"] == "empty"
    assert result["saved"] == 0
    assert result["scanned"] == 0
    assert result["attributable"] == 12
    assert result["window_days"] == 14
    assert "12" in result["reason"]
    assert "нечего" not in result["reason"]


def test_scanned_counts_the_window_while_attributable_counts_the_backlog(monkeypatch):
    _seed_posted("901", age_days=1)
    for index in range(2, 8):
        _seed_posted(str(900 + index), age_days=60)
    captured: list[list[str]] = []

    async def fake_fetch(ids, *, token, timeout=20.0):  # noqa: ANN001, ANN202
        captured.append(list(ids))
        return [
            {
                "id": 901, "owner_id": -234474988,
                "views": {"count": 5},
                "likes": {"count": 1},
                "comments": {"count": 0},
                "reposts": {"count": 0},
            }
        ]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    result = asyncio.run(vk_stats.collect_and_record(days=14))

    assert result["scanned"] == 1
    assert result["attributable"] == 7
    assert result["window_days"] == 14
    assert result["saved"] == 1
    assert captured == [["-234474988_901"]]


def test_limit_truncates_the_scan_without_hiding_the_backlog(monkeypatch):
    """A bigger limit is not the fix: the window scan stays bounded, but N stays visible."""
    for index in range(1, 31):
        _seed_posted(str(1000 + index), age_days=1)
    for index in range(1, 31):
        _seed_posted(str(2000 + index), age_days=90)

    async def empty_fetch(ids, *, token, timeout=20.0):  # noqa: ANN001, ANN202
        return []

    monkeypatch.setattr(vk_stats, "_fetch", empty_fetch)
    result = asyncio.run(vk_stats.collect_and_record(days=14, limit=10))

    assert result["scanned"] == 10
    assert result["attributable"] == 60
    assert result["window_days"] == 14


def test_attributable_counts_distinct_posts_not_log_rows():
    """A failed retry row for the same post must not inflate the backlog."""
    _seed_posted("3001", age_days=3)
    with session_scope() as session:
        session.add(
            CrosspostLog(
                post_public_id="vkwin-3001",
                platform="vk",
                status="failed",
                remote_id=None,
                created_at=datetime.now(UTC),
            )
        )
    assert vk_stats.attributable_vk_posts() == 1
