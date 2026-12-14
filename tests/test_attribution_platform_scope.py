"""Attribution keys must follow the primary channel's actual platform."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete

from tgfarm.db.models import Channel, CrosspostLog, Post, PostStat
from tgfarm.s8_analytics.attribution import (
    collect_refs_and_measurements,
    summarize_attribution,
)

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=1)


@pytest.fixture
def mixed_fleet(db):
    suffix = uuid4().hex[:10]
    posts = {}
    for name, platform, status, published_at in (
        ("tg", "telegram", "published", NOW),
        ("other_tg", "telegram", "published", NOW),
        ("draft", "telegram", "draft", None),
        ("old", "telegram", "published", CUTOFF - timedelta(days=1)),
        ("vk", "vk", "published", NOW),
        ("dzen", "dzen", "published", NOW),
    ):
        channel_id = f"attr-{suffix}-{name}"
        db.add(Channel(id=channel_id, platform=platform, title=name))
        post = Post(
            public_id=channel_id, channel_id=channel_id, status=status,
            published_at=published_at, tg_message_id=4242 if platform == "telegram" else None,
        )
        db.add(post)
        db.flush()
        db.add(PostStat(post_id=post.id, views=15, collected_at=NOW))
        posts[name] = post
    dzen_log = CrosspostLog(
        post_public_id=posts["dzen"].public_id, platform="dzen", status="posted",
        remote_id="attributedArticle123", url="https://dzen.ru/a/attributedArticle123",
        created_at=NOW,
    )
    tg_receipt = CrosspostLog(
        post_public_id=posts["tg"].public_id, platform="telegram", status="posted",
        remote_id="4242", url="https://t.me/NewsChannel/4242", created_at=NOW,
    )
    db.add_all([dzen_log, tg_receipt])
    db.commit()
    yield posts, dzen_log, tg_receipt
    public_ids = [post.public_id for post in posts.values()]
    post_ids = [post.id for post in posts.values()]
    db.execute(delete(CrosspostLog).where(CrosspostLog.post_public_id.in_(public_ids)))
    db.execute(delete(PostStat).where(PostStat.post_id.in_(post_ids)))
    db.execute(delete(Post).where(Post.id.in_(post_ids)))
    db.execute(delete(Channel).where(Channel.id.in_(public_ids)))
    db.commit()


def _owned(rows, posts, dzen_log, tg_receipt):
    keys = {f"tg:{post.id}" for post in posts.values()}
    keys.update({f"cp:{dzen_log.id}", f"cp:{tg_receipt.id}"})
    return [row for row in rows if row.key in keys]


def test_primary_telegram_refs_exclude_vk_and_dzen_channels(mixed_fleet):
    posts, dzen_log, tg_receipt = mixed_fleet
    refs, _ = collect_refs_and_measurements(cutoff=CUTOFF)
    owned = _owned(refs, posts, dzen_log, tg_receipt)

    assert {(ref.platform, ref.key) for ref in owned} == {
        ("telegram", f"tg:{posts['tg'].id}"),
        ("telegram", f"tg:{posts['other_tg'].id}"),
        ("dzen", f"cp:{dzen_log.id}"),
    }


def test_telegram_stat_keys_exclude_non_telegram_but_keep_historical_orphans(mixed_fleet):
    posts, dzen_log, tg_receipt = mixed_fleet
    refs, measurements = collect_refs_and_measurements(cutoff=CUTOFF)
    owned_refs = _owned(refs, posts, dzen_log, tg_receipt)
    owned_measurements = _owned(measurements, posts, dzen_log, tg_receipt)

    assert {row.key for row in owned_measurements} == {
        *(f"tg:{posts[name].id}" for name in ("tg", "other_tg", "draft", "old")),
        f"cp:{dzen_log.id}",
    }
    report = summarize_attribution(owned_refs, owned_measurements)
    assert report["orphan_measurements"] == 2
    assert report["platforms"]["telegram"]["publications"] == 2
    assert report["platforms"]["telegram"]["with_stats"] == 2
    assert report["platforms"]["dzen"]["publications"] == 1
    assert report["platforms"]["dzen"]["with_stats"] == 1
    assert report["platforms"]["dzen"]["coverage"] == 1.0


def test_channel_scope_stays_on_telegram_refs_and_preserves_dzen_mapping(mixed_fleet):
    posts, dzen_log, tg_receipt = mixed_fleet
    refs, measurements = collect_refs_and_measurements(
        cutoff=CUTOFF, channel_ids=[posts["tg"].channel_id, posts["vk"].channel_id],
    )
    owned_refs = _owned(refs, posts, dzen_log, tg_receipt)
    owned_measurements = _owned(measurements, posts, dzen_log, tg_receipt)

    assert {(ref.platform, ref.key) for ref in owned_refs} == {
        ("telegram", f"tg:{posts['tg'].id}"),
        ("dzen", f"cp:{dzen_log.id}"),
    }
    report = summarize_attribution(owned_refs, owned_measurements)
    assert report["orphan_measurements"] == 3
    assert report["platforms"]["telegram"]["publications"] == 1
    assert report["platforms"]["dzen"]["with_stats"] == 1


def test_non_telegram_only_scope_does_not_invent_telegram_coverage(mixed_fleet):
    posts, dzen_log, tg_receipt = mixed_fleet
    refs, measurements = collect_refs_and_measurements(
        cutoff=CUTOFF, channel_ids=[posts["vk"].channel_id, posts["dzen"].channel_id],
    )
    report = summarize_attribution(
        _owned(refs, posts, dzen_log, tg_receipt),
        _owned(measurements, posts, dzen_log, tg_receipt),
        platforms=("telegram",),
    )

    assert report["platforms"]["telegram"]["publications"] == 0
    assert report["platforms"]["telegram"]["with_stats"] == 0
    assert report["platforms"]["telegram"]["coverage"] is None
    assert report["platforms"]["telegram"]["share_unknowable"] is None
