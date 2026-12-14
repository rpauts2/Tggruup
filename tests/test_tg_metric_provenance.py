"""Telegram metric writer binds snapshots to immutable publication receipts."""

from __future__ import annotations

import asyncio
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
import uuid

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from tgfarm import tg_sync, tguser
from tgfarm.db.models import Base, Channel, Post, PostStat

NOW = datetime(2026, 12, 14, 8, tzinfo=UTC)


@pytest.fixture
def metrics_store(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'tg-metrics.db').as_posix()}")
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except Exception:
                session.rollback()
                raise

    class Clock(datetime):
        value = NOW

        @classmethod
        def now(cls, tz=None):
            return cls.value if tz else cls.value.replace(tzinfo=None)

    monkeypatch.setattr(tg_sync, "session_scope", scope)
    monkeypatch.setattr(tg_sync, "datetime", Clock)

    def seed(*, channel_chat=-100700, post_chat=-100701, message=81, suffix=None):
        token = suffix or uuid.uuid4().hex
        channel_id = f"tg-metric-{token}"
        with scope() as session:
            channel = Channel(
                id=channel_id, platform="telegram", title=channel_id,
                tg_chat_id=channel_chat,
            )
            post = Post(
                public_id=f"post-{token}", channel_id=channel_id,
                status="published", published_at=NOW - timedelta(hours=1),
                tg_chat_id=post_chat, tg_message_id=message,
            )
            session.add_all([channel, post])
            session.flush()
            return channel_id, post.id, post.public_id

    def rows(post_id=None):
        with scope() as session:
            query = select(PostStat).order_by(PostStat.id)
            if post_id is not None:
                query = query.where(PostStat.post_id == post_id)
            return list(session.execute(query).scalars().all())

    yield scope, seed, rows, Clock
    engine.dispose()


def _stats(pairs, *, views=120, reactions=6, forwards=2):
    return {
        pair: {"views": views, "reactions": reactions, "forwards": forwards}
        for pair in pairs
    }


def test_known_snapshot_uses_the_persisted_post_receipt_not_mutable_channel(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    channel_id, post_id, _public_id = seed(channel_chat=-100700, post_chat=-100701, message=81)
    requested = []

    async def fetch(pairs):
        requested.extend(pairs)
        with scope() as session:
            session.get(Channel, channel_id).tg_chat_id = -100799
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)

    report = asyncio.run(tg_sync.collect_post_stats())

    assert requested == [(-100701, 81)]
    assert report["posts"] == 1
    snapshot, = rows(post_id)
    assert (snapshot.platform, snapshot.material_key, snapshot.collector) == (
        "telegram", "tg:-100701:81", "tg_mtproto_v1",
    )
    assert snapshot.observed_day == "2026-12-14"
    from tgfarm.s8_analytics.measurement_provenance import classify_snapshot

    provenance = classify_snapshot(snapshot)
    assert provenance.kind == "known"
    assert provenance.identity is not None
    assert provenance.identity.material_key == "tg:-100701:81"


def test_identity_change_while_awaiting_telegram_refuses_snapshot(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    _channel_id, post_id, _public_id = seed(channel_chat=-100700, post_chat=-100701, message=82)

    async def fetch(pairs):
        assert pairs == [(-100701, 82)]
        with scope() as session:
            post = session.get(Post, post_id)
            post.tg_chat_id = -100702
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)

    report = asyncio.run(tg_sync.collect_post_stats())

    assert rows(post_id) == []
    assert report["posts"] == 0
    assert report["identity_conflicts"] == 1


def test_channel_only_fallback_change_while_awaiting_refuses_snapshot(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    channel_id, post_id, _public_id = seed(
        channel_chat=-100709, post_chat=None, message=89,
    )

    async def fetch(pairs):
        assert pairs == [(-100709, 89)]
        with scope() as session:
            session.get(Channel, channel_id).tg_chat_id = -100710
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)

    report = asyncio.run(tg_sync.collect_post_stats())

    assert rows(post_id) == []
    assert report["identity_conflicts"] == 1


def test_channel_platform_change_while_awaiting_refuses_snapshot(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    channel_id, post_id, _public_id = seed(
        channel_chat=-100711, post_chat=-100711, message=90,
    )

    async def fetch(pairs):
        with scope() as session:
            session.get(Channel, channel_id).platform = "vk"
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)

    report = asyncio.run(tg_sync.collect_post_stats())

    assert rows(post_id) == []
    assert report["identity_conflicts"] == 1


def test_same_day_refreshes_whole_snapshot_and_next_utc_day_appends(metrics_store, monkeypatch):
    _scope, seed, rows, clock = metrics_store
    _channel_id, post_id, _public_id = seed(channel_chat=-100703, post_chat=-100703, message=83)

    async def fetch(pairs):
        return _stats(pairs, views=100, reactions=4, forwards=1)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    asyncio.run(tg_sync.collect_post_stats())

    async def updated(pairs):
        return _stats(pairs, views=150, reactions=8, forwards=3)

    monkeypatch.setattr(tguser, "fetch_post_stats", updated)
    asyncio.run(tg_sync.collect_post_stats())
    same_day, = rows(post_id)
    assert (same_day.views, same_day.reactions, same_day.forwards) == (150, 8, 3)

    clock.value = NOW + timedelta(days=1)
    asyncio.run(tg_sync.collect_post_stats())
    snapshots = rows(post_id)
    assert len(snapshots) == 2
    assert [row.observed_day for row in snapshots] == ["2026-12-14", "2026-12-15"]
    assert [(row.views, row.reactions, row.forwards) for row in snapshots] == [
        (150, 8, 3), (150, 8, 3),
    ]


def test_channel_only_compatibility_snapshot_stays_unknown_and_does_not_stamp_post(
    metrics_store, monkeypatch,
):
    scope, seed, rows, _clock = metrics_store
    _channel_id, post_id, _public_id = seed(channel_chat=-100704, post_chat=None, message=84)

    async def fetch(pairs):
        assert pairs == [(-100704, 84)]
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    asyncio.run(tg_sync.collect_post_stats())

    snapshot, = rows(post_id)
    assert (
        snapshot.platform, snapshot.material_key, snapshot.collector, snapshot.observed_day,
    ) == (None, None, None, None)
    with scope() as session:
        assert session.get(Post, post_id).tg_chat_id is None


def test_known_writer_never_updates_an_existing_legacy_snapshot(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    _channel_id, post_id, _public_id = seed(channel_chat=-100708, post_chat=-100708, message=88)
    with scope() as session:
        legacy = PostStat(post_id=post_id, collected_at=NOW, views=777, reactions=9)
        session.add(legacy)
        session.flush()
        legacy_id = legacy.id

    async def fetch(pairs):
        return _stats(pairs, views=123, reactions=3)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    asyncio.run(tg_sync.collect_post_stats())

    snapshots = rows(post_id)
    assert len(snapshots) == 2
    old, = [row for row in snapshots if row.id == legacy_id]
    assert (old.platform, old.material_key, old.collector, old.observed_day) == (
        None, None, None, None,
    )
    assert (old.views, old.reactions) == (777, 9)
    known, = [row for row in snapshots if row.id != legacy_id]
    assert (known.platform, known.material_key, known.collector, known.observed_day) == (
        "telegram", "tg:-100708:88", "tg_mtproto_v1", "2026-12-14",
    )


def test_conflicting_known_material_owner_is_not_reassigned(metrics_store, monkeypatch):
    scope, seed, rows, _clock = metrics_store
    _channel_id, post_id, _public_id = seed(channel_chat=-100705, post_chat=-100705, message=85)
    _other_channel, other_post_id, _other_public = seed(
        channel_chat=-100706, post_chat=-100705, message=85,
    )
    with scope() as session:
        session.add(PostStat(
            post_id=other_post_id, platform="telegram", material_key="tg:-100705:85",
            collector="tg_mtproto_v1", observed_day="2026-12-14",
            collected_at=NOW, views=999,
        ))

    async def fetch(pairs):
        return _stats(pairs)

    monkeypatch.setattr(tguser, "fetch_post_stats", fetch)
    report = asyncio.run(tg_sync.collect_post_stats())

    assert rows(post_id) == []
    owned, = [
        row for row in rows(other_post_id) if row.material_key == "tg:-100705:85"
    ]
    assert owned.views == 999
    assert report["identity_conflicts"] == 2


def test_telethon_stats_rejects_wrong_peer_and_wrong_message_id(monkeypatch):
    from telethon.tl.types import PeerChannel

    class Client:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def get_entity(self, chat_id):
            return chat_id

        async def get_messages(self, _entity, *, ids):
            requested = ids[0]
            return [
                SimpleNamespace(
                    id=requested, peer_id=PeerChannel(channel_id=999), views=1,
                    forwards=0, reactions=None, media=None,
                ),
                SimpleNamespace(
                    id=requested + 1, peer_id=PeerChannel(channel_id=456), views=999,
                    forwards=0, reactions=None, media=None,
                ),
            ]

    async def connect():
        return Client()

    monkeypatch.setattr(tguser, "connect", connect)

    result = asyncio.run(tguser.fetch_post_stats([(-100123, 91)]))

    assert result == {}
