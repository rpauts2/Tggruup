"""Primary publishers recheck destination switches after media preparation.

The post is already durably claimed by the time Dzen renders a cover or VK
looks for an image. If the operator disables the destination during that wait,
the worker must record a definite no-send outcome and release its claim.
"""

from __future__ import annotations

import asyncio
import threading
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from tgfarm.db.models import Channel, Post, PostStat
from tgfarm.db.session import session_scope


def _seed_post(platform: str) -> tuple[int, str, str]:
    suffix = uuid4().hex[:10]
    channel_id = f"primary_switch_{platform}_{suffix}"
    public_id = f"primary_switch_{suffix}"
    with session_scope() as session:
        session.add(
            Channel(
                id=channel_id,
                title="Primary switch race test",
                niche="test",
                platform=platform,
                tg_chat_id=-100123,
            )
        )
        post = Post(
            public_id=public_id,
            channel_id=channel_id,
            hook="Switch race",
            body="Offline test body.",
            status="scheduled",
            scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        session.add(post)
        session.flush()
        return int(post.id), public_id, channel_id


@pytest.fixture(autouse=True)
def _remove_seeded_posts_after_test():
    yield
    with session_scope() as session:
        post_ids = session.execute(
            select(Post.id).where(Post.channel_id.like("primary_switch_%"))
        ).scalars().all()
        if post_ids:
            session.execute(delete(PostStat).where(PostStat.post_id.in_(post_ids)))
            session.execute(delete(Post).where(Post.id.in_(post_ids)))
        session.execute(delete(Channel).where(Channel.id.like("primary_switch_%")))


def _snapshot(post_id: int) -> dict[str, object]:
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        return {
            "status": post.status,
            "attempts": int(post.attempts or 0),
            "heartbeat": post.publish_heartbeat_at,
            "claim_token": post.publish_claim_token,
            "error": post.publish_error,
            "scheduled_at": post.scheduled_at,
        }


async def _noop_heartbeat(_post_id: int, interval_s: float = 30.0) -> None:
    await asyncio.Event().wait()


@pytest.mark.asyncio
@pytest.mark.parametrize("platform", ["dzen", "vk"])
@pytest.mark.parametrize("attempts_before", [0, 3])
async def test_primary_publish_switch_disabled_during_media_preparation_releases_claim(
    platform: str, attempts_before: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, public_id, _channel_id = _seed_post(platform)
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.attempts = attempts_before
    enabled = {platform: True}
    publisher_calls: list[object] = []

    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda name: enabled.get(name, True),
    )
    monkeypatch.setattr(
        s7_publish,
        "get_settings",
        lambda: SimpleNamespace(
            live=True,
            primary_publish_max_attempts=5,
            publish_cancel_grace_s=0.1,
            dzen_publish_timeout_s=5,
            vk_publish_timeout_s=5,
            dzen_min_gap_s=0,
            dzen_requires_llm=False,
        ),
    )
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    if platform == "dzen":
        def finish_cover(_post_id: int) -> str:
            enabled["dzen"] = False
            return "offline-cover.png"

        async def publish_dzen(*_args, **_kwargs):
            publisher_calls.append("dzen")
            return {
                "remote_id": "auTestArticle",
                "url": "https://dzen.ru/a/auTestArticle",
            }

        monkeypatch.setattr(s7_publish, "_ensure_cover_for_post", finish_cover)
        monkeypatch.setattr(s7_publish, "_publish_dzen", publish_dzen)
    else:
        def finish_image_lookup(_post_id: int) -> None:
            enabled["vk"] = False
            return None

        from tgfarm.s9_growth import adapters
        from tgfarm.core.schemas import CrosspostResult

        monkeypatch.setattr(s7_publish, "_primary_vk_image", finish_image_lookup)
        monkeypatch.setattr(adapters.VkAdapter, "configured", lambda _self: True)
        monkeypatch.setattr(adapters, "log_result", lambda *_args, **_kwargs: None)

        async def publish_vk(_self, payload):
            publisher_calls.append(payload)
            return CrosspostResult(
                platform="vk",
                status="posted",
                remote_id="wall-1",
                url="https://vk.com/wall-1",
            )

        monkeypatch.setattr(adapters.VkAdapter, "publish", publish_vk)

    monkeypatch.setattr(
        s7_publish,
        "due_posts",
        lambda _limit, _public_ids, _gates: [
            (post_id, "Offline test body.", platform, platform)
        ],
    )
    monkeypatch.setattr(s7_publish, "_media_for", lambda _post_ids: {})
    monkeypatch.setattr(s7_publish, "_inline_media_for", lambda _post_ids: {})
    monkeypatch.setattr(s7_publish, "_last_dzen_publish_time", lambda: None)
    monkeypatch.setattr(s7_publish.publish_due, "_last_dzen", None, raising=False)

    report = await s7_publish._publish_due_once(
        limit=10, post_public_ids=[public_id]
    )

    assert publisher_calls == []
    assert report["published"] == 0
    assert report["failed"] == 0
    assert report["due"] == 1
    assert report["skipped"] == 1
    assert report["gates"] == {
        **s7_publish.empty_gate_report(),
        s7_publish.GATE_PLATFORM_DISABLED: 1,
    }
    row = _snapshot(post_id)
    assert row["status"] == "scheduled"
    assert row["attempts"] == attempts_before
    assert row["heartbeat"] is None
    assert row["error"] == (
        f"{platform} destination disabled before delivery; no request was sent"
    )
    assert row["scheduled_at"] is not None

    # A subsequent tick sees the disabled switch before claiming; the watchdog
    # must also leave this resolved no-send state alone rather than invent unknown.
    again = await s7_publish._publish_one(
        post_id, platform, "Offline test body.", None, platform
    )
    assert again == {
        "ok": True,
        "skipped": True,
        "reason": s7_publish.GATE_PLATFORM_DISABLED,
    }
    assert s7_publish._requeue_stuck(minutes=0) == 0
    final = _snapshot(post_id)
    assert final["status"] == "scheduled"
    assert final["attempts"] == attempts_before
    assert final["error"] == row["error"]
    assert publisher_calls == []


@pytest.mark.asyncio
async def test_pre_send_switch_skip_does_not_overwrite_reconciled_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, _public_id, _channel_id = _seed_post("dzen")
    enabled = {"dzen": True}
    publisher_calls: list[str] = []
    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda name: enabled.get(name, True),
    )
    monkeypatch.setattr(
        s7_publish,
        "get_settings",
        lambda: SimpleNamespace(
            live=True,
            primary_publish_max_attempts=5,
            publish_cancel_grace_s=0.1,
            dzen_publish_timeout_s=5,
        ),
    )
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    def reconcile_during_cover(_post_id: int) -> str:
        with session_scope() as session:
            post = session.get(Post, _post_id)
            assert post is not None
            post.status = "publish_unknown"
            post.publish_heartbeat_at = None
            post.publish_error = "operator reconciliation owns this row"
        enabled["dzen"] = False
        return "offline-cover.png"

    async def publish_dzen(*_args, **_kwargs):
        publisher_calls.append("dzen")
        return {
            "remote_id": "auTestArticle",
            "url": "https://dzen.ru/a/auTestArticle",
        }

    monkeypatch.setattr(s7_publish, "_ensure_cover_for_post", reconcile_during_cover)
    monkeypatch.setattr(s7_publish, "_publish_dzen", publish_dzen)

    result = await s7_publish._publish_one(
        post_id, "dzen", "Offline test body.", None, "dzen"
    )

    assert publisher_calls == []
    assert result["ok"] is False
    assert result["outcome_not_recorded"] is True
    row = _snapshot(post_id)
    assert row["status"] == "publish_unknown"
    assert row["error"] == "operator reconciliation owns this row"
    assert row["heartbeat"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("destination_enabled_at_release", [False, True])
async def test_stale_pre_send_skip_does_not_release_a_newer_publish_claim(
    monkeypatch: pytest.MonkeyPatch,
    destination_enabled_at_release: bool,
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, _public_id, _channel_id = _seed_post("dzen")
    enabled = {"dzen": True}
    preparing = threading.Event()
    release = threading.Event()
    publisher_calls: list[str] = []
    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda name: enabled.get(name, True),
    )
    monkeypatch.setattr(
        s7_publish,
        "get_settings",
        lambda: SimpleNamespace(
            live=True,
            primary_publish_max_attempts=5,
            publish_cancel_grace_s=0.1,
            dzen_publish_timeout_s=5,
            dzen_min_gap_s=0,
        ),
    )
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    def slow_cover(_post_id: int) -> str:
        preparing.set()
        if not release.wait(timeout=2):
            raise AssertionError("test did not release the old cover preparation")
        return "offline-cover.png"

    async def publish_dzen(*_args, **_kwargs):
        publisher_calls.append("dzen")
        return {
            "remote_id": "auTestArticle",
            "url": "https://dzen.ru/a/auTestArticle",
        }

    monkeypatch.setattr(s7_publish, "_ensure_cover_for_post", slow_cover)
    monkeypatch.setattr(s7_publish, "_publish_dzen", publish_dzen)

    stale_worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, "dzen", "Offline test body.", None, "dzen"
        )
    )
    try:
        assert await asyncio.wait_for(asyncio.to_thread(preparing.wait), 2)
        first = _snapshot(post_id)
        assert first["status"] == "publishing"
        assert first["attempts"] == 1
        assert isinstance(first["claim_token"], str)

        # Explicitly inject a legacy/external claim release, then a newer claim,
        # to exercise stale-writer fencing even if ownership changes out of band.
        # P57-D separately proves ordinary requeue cannot replace an active token.
        with session_scope() as session:
            post = session.get(Post, post_id)
            assert post is not None
            post.status = "scheduled"
            post.publish_claim_token = None  # Explicit out-of-band release for this fixture.
            post.publish_heartbeat_at = None
            post.publish_error = None
        assert s7_publish._claim_post(post_id) is True
        newer_claim = _snapshot(post_id)
        assert newer_claim["status"] == "publishing"
        assert newer_claim["attempts"] == 2
        assert newer_claim["claim_token"] != first["claim_token"]

        enabled["dzen"] = destination_enabled_at_release
        release.set()
        result = await asyncio.wait_for(stale_worker, 2)
    finally:
        release.set()
        if not stale_worker.done():
            stale_worker.cancel()
        await asyncio.gather(stale_worker, return_exceptions=True)

    assert publisher_calls == []
    assert result["ok"] is False
    assert result["outcome_not_recorded"] is True
    final = _snapshot(post_id)
    assert final["status"] == newer_claim["status"] == "publishing"
    assert final["attempts"] == newer_claim["attempts"] == 2
    assert final["heartbeat"] == newer_claim["heartbeat"]
    assert final["error"] == newer_claim["error"]
    assert final["claim_token"] == newer_claim["claim_token"]


@pytest.mark.asyncio
async def test_vk_image_lookup_cannot_dispatch_after_claim_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish
    from tgfarm.s9_growth import adapters

    post_id, _public_id, _channel_id = _seed_post("vk")
    newer_claim_token = uuid4().hex
    publisher_calls: list[object] = []
    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda _name: True,
    )
    monkeypatch.setattr(
        s7_publish,
        "get_settings",
        lambda: SimpleNamespace(
            live=True,
            primary_publish_max_attempts=5,
            publish_cancel_grace_s=0.1,
            vk_publish_timeout_s=5,
        ),
    )
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    def replace_claim_during_image_lookup(_post_id: int) -> None:
        with session_scope() as session:
            post = session.get(Post, _post_id)
            assert post is not None
            post.status = "scheduled"
            post.publish_claim_token = None  # Explicit out-of-band release for this fixture.
            post.publish_heartbeat_at = None
        assert s7_publish._claim_post(_post_id, newer_claim_token) is True
        return None

    async def publish_vk(_self, payload):
        publisher_calls.append(payload)
        raise AssertionError("a stale VK claim reached the adapter")

    monkeypatch.setattr(s7_publish, "_primary_vk_image", replace_claim_during_image_lookup)
    monkeypatch.setattr(adapters.VkAdapter, "configured", lambda _self: True)
    monkeypatch.setattr(adapters.VkAdapter, "publish", publish_vk)
    monkeypatch.setattr(adapters, "log_result", lambda *_args, **_kwargs: None)

    result = await s7_publish._publish_one(
        post_id, "vk", "Offline test body.", None, "vk"
    )

    assert publisher_calls == []
    assert result["ok"] is False
    assert result["outcome_not_recorded"] is True
    final = _snapshot(post_id)
    assert final["status"] == "publishing"
    assert final["attempts"] == 2
    assert final["claim_token"] == newer_claim_token


def test_stale_publish_heartbeat_cannot_refresh_a_newer_claim() -> None:
    from tgfarm import s7_publish

    post_id, _public_id, _channel_id = _seed_post("dzen")
    stale_claim = uuid4().hex
    newer_claim = uuid4().hex
    assert s7_publish._claim_post(post_id, stale_claim) is True
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = "scheduled"
        post.publish_claim_token = None  # Explicit out-of-band release for this fixture.
        post.publish_heartbeat_at = None
    assert s7_publish._claim_post(post_id, newer_claim) is True
    marker = datetime.now(UTC) - timedelta(minutes=3)
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.publish_heartbeat_at = marker

    before = _snapshot(post_id)
    touched = s7_publish._touch_publish_heartbeat(post_id, stale_claim)

    assert touched is False
    after = _snapshot(post_id)
    assert after["heartbeat"] == before["heartbeat"]
    assert after["claim_token"] == newer_claim


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome_kind", ["success", "failure", "cancel"])
async def test_stale_publisher_outcome_cannot_overwrite_a_newer_claim(
    outcome_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, _public_id, _channel_id = _seed_post("dzen")
    started = asyncio.Event()
    release = threading.Event()
    publisher_calls: list[str] = []
    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda _name: True,
    )
    monkeypatch.setattr(
        s7_publish,
        "get_settings",
        lambda: SimpleNamespace(
            live=True,
            primary_publish_max_attempts=5,
            publish_cancel_grace_s=0.1,
            dzen_publish_timeout_s=5,
            dzen_min_gap_s=0,
        ),
    )
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    async def delayed_publish(*_args, **_kwargs):
        publisher_calls.append("dzen")
        started.set()
        await asyncio.to_thread(release.wait, 2)
        if outcome_kind == "failure":
            raise RuntimeError("definite offline test rejection")
        return {
            "remote_id": "auTestArticle",
            "url": "https://dzen.ru/a/auTestArticle",
        }

    monkeypatch.setattr(s7_publish, "_publish_dzen", delayed_publish)
    stale_worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, "dzen", "Offline test body.", "offline-cover.png", "dzen"
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        with session_scope() as session:
            post = session.get(Post, post_id)
            assert post is not None
            post.status = "scheduled"
            post.publish_claim_token = None  # Explicit out-of-band release for this fixture.
            post.publish_heartbeat_at = None
        newer_claim_token = uuid4().hex
        assert s7_publish._claim_post(post_id, newer_claim_token) is True
        marker = datetime.now(UTC) - timedelta(minutes=3)
        with session_scope() as session:
            post = session.get(Post, post_id)
            assert post is not None
            post.publish_heartbeat_at = marker
            post.publish_error = "new worker owns this attempt"
        newer_claim = _snapshot(post_id)

        if outcome_kind == "cancel":
            stale_worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(stale_worker, 2)
        else:
            release.set()
            await asyncio.wait_for(stale_worker, 2)
    finally:
        release.set()
        if not stale_worker.done():
            stale_worker.cancel()
        await asyncio.gather(stale_worker, return_exceptions=True)

    assert publisher_calls == ["dzen"]
    final = _snapshot(post_id)
    assert final["status"] == newer_claim["status"] == "publishing"
    assert final["attempts"] == newer_claim["attempts"] == 2
    assert final["heartbeat"] == newer_claim["heartbeat"]
    assert final["error"] == newer_claim["error"] == "new worker owns this attempt"
    assert final["claim_token"] == newer_claim_token
