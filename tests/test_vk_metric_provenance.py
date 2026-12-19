"""VK metric snapshots bind the complete wall owner/post receipt."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tgfarm.db import session as session_mod
from tgfarm.db.models import Base
from tgfarm.db.models import Channel, CrosspostLog, Post, PostStat
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics import vk_stats
from tgfarm.s8_analytics.measurement_provenance import classify_snapshot


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'vk-metrics.db').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(session_mod, "_engine", engine)
    monkeypatch.setattr(session_mod, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False))
    yield
    engine.dispose()


def _seed(public_id: str, url: str, remote_id: str) -> None:
    with session_scope() as session:
        session.add(Channel(id=f"ch-{public_id}", title="VK", platform="vk"))
        session.add(Post(
            public_id=public_id, channel_id=f"ch-{public_id}", status="published",
            published_at=datetime.now(UTC),
        ))
        session.add(CrosspostLog(
            post_public_id=public_id, platform="vk", status="posted",
            remote_id=remote_id, url=url, created_at=datetime.now(UTC),
        ))


def _rows(public_id: str) -> list[PostStat]:
    with session_scope() as session:
        return list(session.scalars(
            select(PostStat).join(Post, Post.id == PostStat.post_id)
            .where(Post.public_id == public_id).order_by(PostStat.id)
        ).all())


def _settings(monkeypatch, group_id: str = "123") -> None:
    monkeypatch.setattr(vk_stats, "get_settings", lambda: SimpleNamespace(
        live=True, vk_user_token="user-token", vk_group_id=group_id,
    ))


def test_vk_response_owner_must_match_persisted_receipt(monkeypatch):
    _settings(monkeypatch, group_id="123")
    public_id = "vk-owner-mismatch"
    _seed(public_id, "https://vk.com/wall-999_42", "42")

    async def fake_fetch(ids, *, token, timeout=20.0):
        assert ids == ["-999_42"]
        return [{"id": 42, "owner_id": -123, "views": {"count": 50}}]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    result = asyncio.run(vk_stats.collect_and_record())

    assert result["saved"] == 0
    assert result["unattributed"] == 1
    assert _rows(public_id) == []


def test_vk_known_receipt_upserts_same_day_and_next_day(monkeypatch):
    _settings(monkeypatch, group_id="123")
    public_id = "vk-known-provenance"
    _seed(public_id, "https://vk.com/wall-999_42", "42")

    class Clock(datetime):
        value = datetime(2026, 12, 14, 10, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.value if tz else cls.value.replace(tzinfo=None)

    monkeypatch.setattr(vk_stats, "datetime", Clock)

    async def fake_fetch(ids, *, token, timeout=20.0):
        assert ids == ["-999_42"]
        return [{
            "id": 42, "owner_id": -999, "views": {"count": fake_fetch.views},
            "likes": {"count": 3}, "comments": {"count": 2}, "reposts": {"count": 1},
        }]

    fake_fetch.views = 10
    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    assert asyncio.run(vk_stats.collect_and_record())["saved"] == 1
    fake_fetch.views = 20
    assert asyncio.run(vk_stats.collect_and_record())["saved"] == 1
    rows = _rows(public_id)
    assert len(rows) == 1
    assert (rows[0].views, rows[0].platform, rows[0].collector, rows[0].material_key, rows[0].observed_day) == (20, "vk", "vk_wall_v1", "https://vk.com/wall-999_42", "2026-12-14")
    assert classify_snapshot(rows[0]).kind == "known"

    Clock.value += timedelta(days=1)
    fake_fetch.views = 30
    assert asyncio.run(vk_stats.collect_and_record())["saved"] == 1
    rows = _rows(public_id)
    assert len(rows) == 2
    assert [row.observed_day for row in rows] == ["2026-12-14", "2026-12-15"]
    assert [row.views for row in rows] == [20, 30]


def test_vk_unchanged_snapshot_is_still_reported_as_collected(monkeypatch):
    _settings(monkeypatch, group_id="123")
    public_id = "vk-unchanged-provenance"
    _seed(public_id, "https://vk.com/wall-999_43", "43")

    async def fake_fetch(ids, *, token, timeout=20.0):
        assert ids == ["-999_43"]
        return [{
            "id": 43, "owner_id": -999, "views": {"count": 10},
            "likes": {"count": 1}, "comments": {"count": 0}, "reposts": {"count": 0},
        }]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    assert asyncio.run(vk_stats.collect_and_record())["status"] == "collected"
    result = asyncio.run(vk_stats.collect_and_record())

    assert result["status"] == "collected"
    assert result["checked"] == 1
    assert result["saved"] == 0
    assert _rows(public_id)[0].views == 10


def test_vk_old_conflicting_receipt_blocks_recent_material(monkeypatch):
    _settings(monkeypatch, group_id="123")
    recent = "vk-recent-owner"
    old = "vk-old-owner"
    url = "https://vk.com/wall-999_44"
    _seed(recent, url, "44")
    with session_scope() as session:
        row = session.execute(
            select(CrosspostLog).where(CrosspostLog.post_public_id == old)
        ).scalar_one_or_none()
        if row is None:
            session.add(Channel(id=f"ch-{old}", title="VK", platform="vk"))
            session.add(Post(
                public_id=old, channel_id=f"ch-{old}", status="published",
                published_at=datetime.now(UTC) - timedelta(days=30),
            ))
            session.add(CrosspostLog(
                post_public_id=old, platform="vk", status="posted", remote_id="44",
                url=url, created_at=datetime.now(UTC) - timedelta(days=30),
            ))

    async def fake_fetch(ids, *, token, timeout=20.0):
        return [{"id": 44, "owner_id": -999, "views": {"count": 50}}]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    result = asyncio.run(vk_stats.collect_and_record())

    assert result["saved"] == 0
    assert result["unattributed"] == 1
    assert _rows(recent) == []


def test_vk_duplicate_receipt_owner_refuses_snapshot(monkeypatch):
    _settings(monkeypatch, group_id="123")
    url = "https://vk.com/wall-999_42"
    _seed("vk-owner-a", url, "42")
    _seed("vk-owner-b", url, "42")

    async def fake_fetch(ids, *, token, timeout=20.0):
        return [{"id": 42, "owner_id": -999, "views": {"count": 50}}]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    result = asyncio.run(vk_stats.collect_and_record())

    assert result["saved"] == 0
    assert result["unattributed"] == 1
    assert _rows("vk-owner-a") == []
    assert _rows("vk-owner-b") == []


def test_vk_unpublished_post_is_not_known_metric_owner(monkeypatch):
    _settings(monkeypatch, group_id="123")
    public_id = "vk-unpublished"
    _seed(public_id, "https://vk.com/wall-999_42", "42")
    with session_scope() as session:
        post = session.execute(select(Post).where(Post.public_id == public_id)).scalar_one()
        post.status = "scheduled"

    async def fake_fetch(ids, *, token, timeout=20.0):
        return [{"id": 42, "owner_id": -999, "views": {"count": 50}}]

    monkeypatch.setattr(vk_stats, "_fetch", fake_fetch)
    result = asyncio.run(vk_stats.collect_and_record())

    assert result["saved"] == 0
    assert _rows(public_id) == []
