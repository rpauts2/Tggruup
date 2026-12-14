"""Telegram metric queries must follow the channel platform before LIMIT."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from tgfarm import tg_sync, tguser
from tgfarm.db.models import Base, Channel, Post, PostStat

NOW = datetime(2026, 12, 13, 10, tzinfo=UTC)


@pytest.fixture
def fleet(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'metrics.db').as_posix()}")
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(tg_sync, "session_scope", scope)
    monkeypatch.setattr(tg_sync, "datetime", Clock)

    def seed(platform, name, *, minute, message_id, chat_id, post_chat_id=None):
        with scope() as session:
            session.add(Channel(id=name, platform=platform, title=name, tg_chat_id=chat_id))
            session.flush()
            post = Post(
                public_id=name, channel_id=name, status="published",
                published_at=NOW + timedelta(minutes=minute), tg_message_id=message_id,
                tg_chat_id=post_chat_id,
            )
            session.add(post)
            session.flush()
            return post.id

    yield seed, scope
    engine.dispose()


def test_non_telegram_rows_do_not_consume_the_telegram_limit(fleet, monkeypatch):
    seed, scope = fleet
    vk = seed("vk", "vk", minute=3, message_id=701, chat_id=-100701)
    dzen = seed("dzen", "dzen", minute=2, message_id=702, chat_id=-100702)
    telegram = seed("telegram", "telegram", minute=1, message_id=703, chat_id=-100703)
    calls = []

    async def fetch(pairs):
        calls.append(list(pairs))
        return {pair: {"views": 611, "reactions": 12, "forwards": 3} for pair in pairs}

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    report = asyncio.run(tg_sync.collect_post_stats(limit=1))

    assert calls == [[(-100703, 703)]]
    assert report == {
        "ok": True, "coverage": "complete", "visible": 1, "requested": 1,
        "missing_count": 0, "posts": 1, "day": "2026-12-13",
    }
    with scope() as session:
        stats = session.execute(select(PostStat)).scalars().all()
    assert [(row.post_id, row.views, row.reactions, row.forwards) for row in stats] == [
        (telegram, 611, 12, 3),
    ]
    assert {row.post_id for row in stats}.isdisjoint({vk, dzen})


def test_leftover_telegram_ids_on_other_platforms_never_get_snapshots(fleet, monkeypatch):
    seed, scope = fleet
    vk = seed("vk", "vk", minute=3, message_id=711, chat_id=None, post_chat_id=-100711)
    dzen = seed("dzen", "dzen", minute=2, message_id=712, chat_id=-100712)
    telegram = seed("telegram", "telegram", minute=1, message_id=713, chat_id=None, post_chat_id=-100713)
    calls = []

    async def fetch(pairs):
        calls.append(list(pairs))
        return {pair: {"views": 45, "reactions": 2, "forwards": 1} for pair in pairs}

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    report = asyncio.run(tg_sync.collect_post_stats())

    assert calls == [[(-100713, 713)]]
    assert report["requested"] == report["visible"] == report["posts"] == 1
    with scope() as session:
        stats = session.execute(select(PostStat)).scalars().all()
    assert [(row.post_id, row.views) for row in stats] == [(telegram, 45)]
    assert {row.post_id for row in stats}.isdisjoint({vk, dzen})


def test_only_telegram_unknown_chats_contribute_to_partial_coverage(fleet, monkeypatch):
    seed, scope = fleet
    seed("vk", "vk", minute=4, message_id=721, chat_id=None)
    seed("dzen", "dzen", minute=3, message_id=722, chat_id=0)
    seed("telegram", "unknown", minute=2, message_id=723, chat_id=-1)
    seed("telegram", "missing", minute=1, message_id=724, chat_id=-100724)
    calls = []

    async def fetch(pairs):
        calls.append(list(pairs))
        return {}

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    report = asyncio.run(tg_sync.collect_post_stats())

    assert calls == [[(-100724, 724)]]
    assert report == {
        "ok": False, "coverage": "partial", "visible": 0, "requested": 1,
        "missing_count": 2, "without_real_chat_id": 1,
        "reason": "2 of 2 published posts were not measurable", "posts": 0,
    }
    with scope() as session:
        assert session.execute(select(PostStat)).scalars().all() == []


def test_non_telegram_only_fleet_is_an_empty_telegram_selection(fleet, monkeypatch):
    seed, scope = fleet
    seed("vk", "vk", minute=2, message_id=731, chat_id=-100731)
    seed("dzen", "dzen", minute=1, message_id=732, chat_id=-100732)
    calls = []

    async def fetch(pairs):
        calls.append(list(pairs))
        return {}

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    report = asyncio.run(tg_sync.collect_post_stats())

    assert calls == []
    assert report == {
        "ok": True, "coverage": "complete", "visible": 0, "requested": 0,
        "missing_count": 0, "posts": 0, "askable": 0, "published_with_message_id": 0,
        "reason": "no posts with a telegram message id",
    }
    with scope() as session:
        assert session.execute(select(PostStat)).scalars().all() == []
