"""Regression contracts from the independent P57 claim-fencing review.

These tests exercise the caller seam around Dzen's final pre-send result and
Telegram's partial-send receipt when a watchdog parks an attempt.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import delete, select
from fastapi.testclient import TestClient

from tgfarm.db.models import Channel, CrosspostLog, Post
from tgfarm.db.session import session_scope


def _seed(platform: str) -> tuple[int, str]:
    suffix = uuid4().hex[:12]
    channel_id = f"claim_review_{suffix}"
    public_id = f"claimreview{suffix}"
    with session_scope() as session:
        session.add(
            Channel(
                id=channel_id,
                title="Claim review regression",
                niche="test",
                platform=platform,
                tg_chat_id=-1001234567890,
            )
        )
        post = Post(
            public_id=public_id,
            channel_id=channel_id,
            hook="Review race",
            body="Offline regression body.",
            status="scheduled",
            scheduled_at=datetime.now(UTC) - timedelta(minutes=1),
        )
        session.add(post)
        session.flush()
        return int(post.id), public_id


@pytest.fixture(autouse=True)
def _cleanup_claim_review_rows():
    yield
    with session_scope() as session:
        post_ids = session.execute(
            select(Post.id).where(Post.channel_id.like("claim_review_%"))
        ).scalars().all()
        if post_ids:
            public_ids = session.execute(
                select(Post.public_id).where(Post.id.in_(post_ids))
            ).scalars().all()
            session.execute(
                delete(CrosspostLog).where(CrosspostLog.post_public_id.in_(public_ids))
            )
            session.execute(delete(Post).where(Post.id.in_(post_ids)))
        session.execute(delete(Channel).where(Channel.id.like("claim_review_%")))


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
            "tg_message_id": post.tg_message_id,
            "tg_chat_id": post.tg_chat_id,
        }


def test_claim_cannot_replace_token_on_a_scheduled_row() -> None:
    from tgfarm import s7_publish

    post_id, _public_id = _seed("telegram")
    old_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.publish_claim_token = old_token

    assert s7_publish._claim_post(post_id, uuid4().hex) is False
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_SCHEDULED
    assert row["claim_token"] == old_token
    assert row["attempts"] == 0


def test_restart_recovery_requires_two_operator_attestations_and_keeps_unknown() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    old_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = old_token
        post.publish_heartbeat_at = datetime.now(UTC)

    missing = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=False,
    )
    assert missing == {
        "ok": False,
        "error": "operator_confirmation_required",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    assert _snapshot(post_id)["claim_token"] == old_token

    reviewed = api._publish_recovery_context(public_id)
    recovered = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
        expected_claim_token=old_token,
        expected_updated_at=datetime.fromisoformat(reviewed["expected_updated_at"]),
    )
    assert recovered == {
        "ok": True,
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        "detail": "operator recovered the fenced claim; publication remains unknown",
    }
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert row["claim_token"] is None
    assert row["heartbeat"] is None
    assert "operator recovered" in str(row["error"])

    retry = api._reconcile_publish_outcome(public_id, "retry_after_check")
    assert retry["ok"] is True
    assert retry["status"] == s7_publish.STATUS_SCHEDULED


def test_restart_recovery_does_not_invent_a_claim() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN

    result = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
    )
    assert result == {
        "ok": False,
        "error": "no_active_claim",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    assert _snapshot(post_id)["claim_token"] is None


def test_restart_recovery_is_bound_to_the_operator_reviewed_attempt() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    active_token = uuid4().hex
    stale_review_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = active_token

    stale_recovery = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
        expected_claim_token=stale_review_token,
        expected_updated_at=datetime.now(UTC),
    )
    assert stale_recovery == {
        "ok": False,
        "error": "claim_changed",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    assert _snapshot(post_id)["claim_token"] == active_token

    current_context = api._publish_recovery_context(public_id)
    current_recovery = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
        expected_claim_token=active_token,
        expected_updated_at=datetime.fromisoformat(
            current_context["expected_updated_at"]
        ),
    )
    assert current_recovery["ok"] is True
    assert _snapshot(post_id)["claim_token"] is None


@pytest.mark.parametrize("takeover_status", ["draft", "gated", "scheduled"])
def test_operator_recovery_parks_takeover_unknown_until_separate_retry(takeover_status) -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    reviewed_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = takeover_status
        post.publish_claim_token = reviewed_token
        post.publish_error = "ambiguous prior provider result"

    context = api._publish_recovery_context(public_id)
    expected_updated_at = datetime.fromisoformat(context["expected_updated_at"])
    assert context == {
        "ok": True,
        "status": takeover_status,
        "expected_claim_token": reviewed_token,
        "expected_updated_at": expected_updated_at.isoformat(),
        "expected_context_version": context["expected_context_version"],
    }
    recovered = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
        expected_claim_token=reviewed_token,
        expected_updated_at=expected_updated_at,
    )
    assert recovered == {
        "ok": True,
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        "detail": "operator recovered the fenced claim; publication remains unknown",
    }
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert row["claim_token"] is None
    assert row["error"] == "operator recovered a fenced publish claim after verifying " \
        "the destination and confirming no worker is active"
    assert s7_publish._claim_post(post_id, uuid4().hex) is False
    assert api._reconcile_publish_outcome(public_id, "retry_after_check")["ok"] is True
    assert s7_publish._claim_post(post_id, uuid4().hex) is True


def test_operator_recovery_refuses_stale_status_with_same_claim_token() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    reviewed_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_SCHEDULED
        post.publish_claim_token = reviewed_token

    context = api._publish_recovery_context(public_id)
    assert context["status"] == s7_publish.STATUS_SCHEDULED
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_DRAFT

    stale_recovery = api._reconcile_publish_outcome(
        public_id,
        "recover_after_restart",
        confirm_not_published=True,
        confirm_no_active_worker=True,
        expected_claim_token=reviewed_token,
        expected_updated_at=datetime.fromisoformat(context["expected_updated_at"]),
    )
    assert stale_recovery == {
        "ok": False,
        "error": "claim_changed",
        "status": s7_publish.STATUS_DRAFT,
    }
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_DRAFT
    assert row["claim_token"] == reviewed_token


def test_retry_update_refuses_if_unknown_row_changed_after_eligibility_read() -> None:
    from tgfarm import api, s7_publish

    post_id, _public_id = _seed("telegram")
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        reviewed_version = post.updated_at

    # A concurrent operator changes the same unresolved row after the retry
    # eligibility read. Status+NULL alone would still match; row version must not.
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.publish_error = "later unknown attempt superseded review"
        post.updated_at = reviewed_version + timedelta(seconds=1)

    with session_scope() as session:
        result = api._schedule_reconcile_retry(
            session, post_id, expected_updated_at=reviewed_version
        )
    assert result == {
        "ok": False,
        "error": "reconcile_state_changed",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert row["error"] == "later unknown attempt superseded review"


def test_restart_recovery_route_validates_and_forwards_both_attestations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import api
    from tgfarm.core.apiauth import HEADER, ensure_token

    forwarded: list[tuple[tuple[object, ...], dict[str, object]]] = []

    def fake_reconcile(*args, **kwargs):
        forwarded.append((args, kwargs))
        return {
            "ok": True,
            "status": "publish_unknown",
            "detail": "operator recovered the fenced claim; publication remains unknown",
        }

    async def inline_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(api, "_reconcile_publish_outcome", fake_reconcile)
    monkeypatch.setattr(api, "io", inline_io)
    monkeypatch.setattr(api, "_operator", lambda *_args, **_kwargs: None)

    reviewed_context_version = "a" * 64
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        missing_worker_attestation = client.post(
            "/api/posts/recovery-route-test/reconcile",
            json={
                "action": "recover_after_restart",
                "confirm_not_published": True,
                "expected_context_version": reviewed_context_version,
            },
        )
        assert missing_worker_attestation.status_code == 400
        assert forwarded == []

        reviewed_token = uuid4().hex
        reviewed_version = datetime.now(UTC)
        accepted = client.post(
            "/api/posts/recovery-route-test/reconcile",
            json={
                "action": "recover_after_restart",
                "confirm_not_published": True,
                "confirm_no_active_worker": True,
                "expected_claim_token": reviewed_token,
                "expected_updated_at": reviewed_version.isoformat(),
                "expected_context_version": reviewed_context_version,
            },
        )

    assert accepted.status_code == 200
    assert accepted.json()["ok"] is True
    assert forwarded == [
        (
            ("recovery-route-test", "recover_after_restart"),
            {
                "publication_url": None,
                "confirm_not_published": True,
                "confirm_no_active_worker": True,
                "expected_claim_token": reviewed_token,
                "expected_updated_at": reviewed_version,
                "expected_context_version": reviewed_context_version,
            },
        )
    ]


def test_publish_recovery_context_returns_token_for_send_authorizing_row() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_SCHEDULED
        post.publish_claim_token = claim_token

    context = api._publish_recovery_context(public_id)
    assert context == {
        "ok": True,
        "status": s7_publish.STATUS_SCHEDULED,
        "expected_claim_token": claim_token,
        "expected_updated_at": context["expected_updated_at"],
        "expected_context_version": context["expected_context_version"],
    }
    assert isinstance(context["expected_updated_at"], str)


def test_publish_recovery_context_only_returns_token_for_unknown_claim() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = claim_token

    available = api._publish_recovery_context(public_id)
    assert available == {
        "ok": True,
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        "expected_claim_token": claim_token,
        "expected_updated_at": available["expected_updated_at"],
        "expected_context_version": available["expected_context_version"],
    }
    assert isinstance(available["expected_updated_at"], str)

    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISHED

    unavailable = api._publish_recovery_context(public_id)
    assert unavailable == {
        "ok": False,
        "error": "recovery_unavailable",
        "status": s7_publish.STATUS_PUBLISHED,
    }


@pytest.mark.parametrize("takeover_status", ["draft", "gated", "scheduled"])
def test_confirm_takeover_published_requires_exact_review_and_worker_quiescence(
    takeover_status: str,
) -> None:
    from tgfarm import api

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = takeover_status
        post.publish_claim_token = claim_token
        post.tg_message_id = 17

    reviewed = api._publish_recovery_context(public_id)
    reviewed_version = datetime.fromisoformat(reviewed["expected_updated_at"])
    before = _snapshot(post_id)

    no_worker_attestation = api._reconcile_publish_outcome(
        public_id,
        "confirm_takeover_published",
        publication_url="https://t.me/testchannel/17",
        expected_claim_token=claim_token,
        expected_updated_at=reviewed_version,
    )
    assert no_worker_attestation == {
        "ok": False,
        "error": "operator_confirmation_required",
        "status": takeover_status,
    }
    assert _snapshot(post_id) == before

    stale_version = api._reconcile_publish_outcome(
        public_id,
        "confirm_takeover_published",
        publication_url="https://t.me/testchannel/17",
        confirm_no_active_worker=True,
        expected_claim_token=claim_token,
        expected_updated_at=reviewed_version + timedelta(seconds=1),
    )
    assert stale_version == {
        "ok": False,
        "error": "reconcile_state_changed",
        "status": takeover_status,
    }
    assert _snapshot(post_id) == before

    replacement_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.publish_claim_token = replacement_token
    replaced = api._reconcile_publish_outcome(
        public_id,
        "confirm_takeover_published",
        publication_url="https://t.me/testchannel/17",
        confirm_no_active_worker=True,
        expected_claim_token=claim_token,
        expected_updated_at=reviewed_version,
    )
    assert replaced == {
        "ok": False,
        "error": "claim_changed",
        "status": takeover_status,
    }
    after = _snapshot(post_id)
    assert after["status"] == takeover_status
    assert after["claim_token"] == replacement_token
    assert after["tg_message_id"] == before["tg_message_id"]
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.parametrize("takeover_status", ["draft", "gated", "scheduled"])
def test_confirm_takeover_published_records_bound_receipt_and_publishes(
    takeover_status: str,
) -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        channel = session.get(Channel, post.channel_id)
        assert channel is not None
        channel.username = "testchannel"
        post.status = takeover_status
        post.publish_claim_token = claim_token
        post.tg_message_id = 17

    reviewed = api._publish_recovery_context(public_id)
    result = api._reconcile_publish_outcome(
        public_id,
        "confirm_takeover_published",
        publication_url="https://t.me/testchannel/17",
        confirm_no_active_worker=True,
        expected_claim_token=claim_token,
        expected_updated_at=datetime.fromisoformat(reviewed["expected_updated_at"]),
    )

    assert result == {
        "ok": True,
        "status": s7_publish.STATUS_PUBLISHED,
        "detail": "operator confirmed post exists on destination after worker quiescence",
    }
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_PUBLISHED
    assert row["claim_token"] is None
    assert row["tg_message_id"] == 17
    with session_scope() as session:
        receipts = session.query(CrosspostLog).filter_by(post_public_id=public_id).all()
    assert len(receipts) == 1
    assert receipts[0].status == "posted"
    assert receipts[0].remote_id == "17"
    assert receipts[0].url == "https://t.me/testchannel/17"


def test_confirm_takeover_published_rejects_mismatched_material_without_writes() -> None:
    from tgfarm import api

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        channel = session.get(Channel, post.channel_id)
        assert channel is not None
        channel.username = "testchannel"
        post.status = "scheduled"
        post.publish_claim_token = claim_token
        post.tg_message_id = 17

    reviewed = api._publish_recovery_context(public_id)
    before = _snapshot(post_id)
    result = api._reconcile_publish_outcome(
        public_id,
        "confirm_takeover_published",
        publication_url="https://t.me/testchannel/18",
        confirm_no_active_worker=True,
        expected_claim_token=claim_token,
        expected_updated_at=datetime.fromisoformat(reviewed["expected_updated_at"]),
    )
    assert result == {"ok": False, "error": "material_identity_conflict"}
    assert _snapshot(post_id) == before
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.parametrize("missing", [
    "confirm_no_active_worker", "expected_claim_token", "expected_updated_at", "expected_context_version", None,
])
def test_found_post_route_requires_review_contract(missing, monkeypatch):
    from tgfarm import api
    from tgfarm.core.apiauth import HEADER, ensure_token

    post_id, public_id = _seed("telegram")
    token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        channel = session.get(Channel, post.channel_id)
        assert channel is not None
        channel.username = "testchannel"
        post.status = "draft"
        post.publish_claim_token = token
        post.tg_message_id = 17
    monkeypatch.setattr(api, "_operator", lambda *_args: None)
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        context = client.get(f"/api/posts/{public_id}/publish-recovery").json()
        body = {
            "action": "confirm_takeover_published",
            "confirm_no_active_worker": True,
            "expected_claim_token": token,
            "expected_updated_at": context["expected_updated_at"],
            "expected_context_version": context["expected_context_version"],
            "publication_url": "https://t.me/testchannel/17",
        }
        if missing:
            del body[missing]
        before = _snapshot(post_id)
        response = client.post(f"/api/posts/{public_id}/reconcile", json=body)
    assert response.status_code == (400 if missing else 200)
    if missing:
        assert _snapshot(post_id) == before
        with session_scope() as session:
            assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0
    else:
        assert response.json() == {
            "ok": True, "status": "published",
            "detail": "operator confirmed post exists on destination after worker quiescence",
        }
        assert _snapshot(post_id)["claim_token"] is None


@pytest.mark.parametrize("race", ["replacement_token", "new_receipt"])
def test_found_post_conditional_update_refuses_a_change_during_url_validation(race, monkeypatch):
    from tgfarm import api

    post_id, public_id = _seed("telegram")
    token = uuid4().hex
    replacement = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        channel = session.get(Channel, post.channel_id)
        channel.username = "testchannel"
        post.status = "scheduled"
        post.publish_claim_token = token
        post.tg_message_id = 17
    context = api._publish_recovery_context(public_id)
    validate = api._reconciliation_material

    def race_after_validation(session, row, platform, url):
        material, error = validate(session, row, platform, url)
        assert error is None
        if race == "replacement_token":
            row.publish_claim_token = replacement
        else:
            row.tg_message_id = 18
        row.updated_at = row.updated_at + timedelta(seconds=1)
        session.flush()
        return material, error

    monkeypatch.setattr(api, "_reconciliation_material", race_after_validation)
    result = api._reconcile_publish_outcome(
        public_id, "confirm_takeover_published",
        publication_url="https://t.me/testchannel/17",
        confirm_no_active_worker=True, expected_claim_token=token,
        expected_updated_at=datetime.fromisoformat(context["expected_updated_at"]),
    )
    assert result == {
        "ok": False, "status": "scheduled",
        "error": "claim_changed" if race == "replacement_token" else "reconcile_state_changed",
    }
    row = _snapshot(post_id)
    assert row["status"] == "scheduled"
    assert row["claim_token"] == (replacement if race == "replacement_token" else token)
    assert row["tg_message_id"] == (17 if race == "replacement_token" else 18)
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.parametrize("action", ["confirm_published", "retry_after_check"])
def test_ordinary_reconcile_route_refuses_missing_or_stale_review_version(action, monkeypatch):
    from tgfarm import api
    from tgfarm.core.apiauth import HEADER, ensure_token

    post_id, public_id = _seed("telegram")
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = "publish_unknown"
    monkeypatch.setattr(api, "_operator", lambda *_args: None)
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        context = client.get(f"/api/posts/{public_id}/publish-recovery").json()
        before = _snapshot(post_id)
        body = {
            "action": action, "confirm_not_published": True,
            "expected_context_version": context["expected_context_version"],
        }
        missing = client.post(f"/api/posts/{public_id}/reconcile", json=body)
        assert missing.status_code == 400
        assert _snapshot(post_id) == before
        with session_scope() as session:
            post = session.get(Post, post_id)
            post.publish_error = "newer receipt superseded review"
            post.updated_at = datetime.fromisoformat(context["expected_updated_at"]) + timedelta(seconds=1)
        before_stale = _snapshot(post_id)
        body["expected_updated_at"] = context["expected_updated_at"]
        stale = client.post(f"/api/posts/{public_id}/reconcile", json=body)
        assert stale.status_code == 409
        assert stale.json() == {"detail": "reconcile_state_changed"}
        assert _snapshot(post_id) == before_stale
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.parametrize("action", [
    "confirm_published", "confirm_takeover_published", "retry_after_check", "recover_after_restart",
])
def test_public_reconcile_requires_scoped_proof_context(action, monkeypatch):
    from tgfarm import api
    from tgfarm.core.apiauth import HEADER, ensure_token

    post_id, public_id = _seed("vk")
    with session_scope() as session:
        post = session.get(Post, post_id)
        post.status = "publish_unknown"
        if action in {"confirm_takeover_published", "recover_after_restart"}:
            post.publish_claim_token = uuid4().hex
    monkeypatch.setattr(api, "_operator", lambda *_args: None)
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        reviewed = client.get(f"/api/posts/{public_id}/publish-recovery").json()
        body = {key: value for key, value in reviewed.items() if key.startswith("expected_")}
        body.pop("expected_context_version", None)
        before = _snapshot(post_id)
        response = client.post(f"/api/posts/{public_id}/reconcile", json={
            **body, "action": action, "confirm_not_published": True,
            "confirm_no_active_worker": True, "publication_url": "https://vk.com/wall-1_17",
        })
    assert response.status_code == 400
    assert response.json() == {"detail": "context_version_required"}
    assert _snapshot(post_id) == before
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.parametrize("action", [
    "confirm_published", "confirm_takeover_published", "retry_after_check", "recover_after_restart",
])
@pytest.mark.parametrize("race", ["new_receipt", "destination_changed"])
def test_public_reconcile_refuses_proof_changed_since_scoped_get(action, race, monkeypatch):
    from tgfarm import api
    from tgfarm.core.apiauth import HEADER, ensure_token

    post_id, public_id = _seed("vk")
    token = uuid4().hex if action in {"confirm_takeover_published", "recover_after_restart"} else None
    with session_scope() as session:
        post = session.get(Post, post_id)
        post.status = "publish_unknown"
        post.publish_claim_token = token
    operator_writes = []
    monkeypatch.setattr(api, "_operator", lambda *args: operator_writes.append(args))
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        reviewed = client.get(f"/api/posts/{public_id}/publish-recovery").json()
        with session_scope() as writer:
            if race == "new_receipt":
                writer.add(CrosspostLog(
                    post_public_id=public_id, platform="vk", status="posted",
                    remote_id="18", url="https://vk.com/wall-1_18",
                ))
            else:
                post = writer.get(Post, post_id)
                writer.get(Channel, post.channel_id).username = "replacement_destination"
        current = client.get(f"/api/posts/{public_id}/publish-recovery").json()
        assert current["expected_updated_at"] == reviewed["expected_updated_at"]
        assert current["expected_context_version"] != reviewed["expected_context_version"]
        before = _snapshot(post_id)
        with session_scope() as session:
            assert session.get(Post, post_id).updated_at == datetime.fromisoformat(reviewed["expected_updated_at"])
            journal_ids = session.execute(select(CrosspostLog.id).where(
                CrosspostLog.post_public_id == public_id,
            )).scalars().all()
        body = {key: value for key, value in reviewed.items() if key.startswith("expected_")}
        response = client.post(f"/api/posts/{public_id}/reconcile", json={
            **body, "action": action, "confirm_not_published": True,
            "confirm_no_active_worker": True, "publication_url": "https://vk.com/wall-1_17",
        })
    assert response.status_code == 409
    assert response.json() == {"detail": "reconcile_state_changed"}
    assert _snapshot(post_id) == before
    assert operator_writes == []
    with session_scope() as session:
        assert session.execute(select(CrosspostLog.id).where(
            CrosspostLog.post_public_id == public_id,
        )).scalars().all() == journal_ids


@pytest.mark.parametrize("action", ["retry_after_check", "recover_after_restart"])
@pytest.mark.parametrize("race", ["new_receipt", "destination_changed"])
def test_retry_and_recovery_fence_proof_changed_after_post_read(action, race, monkeypatch):
    from sqlalchemy.orm import Session
    from tgfarm import api

    post_id, public_id = _seed("vk")
    token = uuid4().hex if action == "recover_after_restart" else None
    with session_scope() as session:
        post = session.get(Post, post_id)
        post.status = "publish_unknown"
        post.publish_claim_token = token
    reviewed = api._publish_recovery_context(public_id)
    before = _snapshot(post_id)
    execute = Session.execute
    raced = False

    def change_proof_before_update(session, statement, *args, **kwargs):
        nonlocal raced
        if not raced and getattr(statement, "is_update", False) and statement.table.name == "posts":
            raced = True
            with session_scope() as writer:
                if race == "new_receipt":
                    writer.add(CrosspostLog(
                        post_public_id=public_id, platform="vk", status="posted",
                        remote_id="18", url="https://vk.com/wall-1_18",
                    ))
                else:
                    post = writer.get(Post, post_id)
                    writer.get(Channel, post.channel_id).username = "replacement_destination"
        return execute(session, statement, *args, **kwargs)

    monkeypatch.setattr(Session, "execute", change_proof_before_update)
    result = api._reconcile_publish_outcome(
        public_id, action, confirm_not_published=True, confirm_no_active_worker=True,
        expected_claim_token=token,
        expected_updated_at=datetime.fromisoformat(reviewed["expected_updated_at"]),
    )
    assert raced is True
    assert result == {"ok": False, "error": "reconcile_state_changed", "status": "publish_unknown"}
    assert _snapshot(post_id) == before
    with session_scope() as session:
        logs = session.execute(select(CrosspostLog).where(
            CrosspostLog.post_public_id == public_id,
        )).scalars().all()
        assert [(row.status, row.remote_id) for row in logs] == (
            [("posted", "18")] if race == "new_receipt" else []
        )


def test_publish_recovery_context_route_is_scoped_to_one_claim() -> None:
    from fastapi.testclient import TestClient

    from tgfarm import api, s7_publish
    from tgfarm.core.apiauth import HEADER, ensure_token

    post_id, public_id = _seed("telegram")
    claim_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = claim_token

    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers[HEADER] = ensure_token()
        response = client.get(f"/api/posts/{public_id}/publish-recovery")
        assert response.status_code == 200
        recovery_context = response.json()
        assert recovery_context == {
            "ok": True,
            "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
            "expected_claim_token": claim_token,
            "expected_updated_at": recovery_context["expected_updated_at"],
            "expected_context_version": recovery_context["expected_context_version"],
        }
        assert isinstance(recovery_context["expected_updated_at"], str)
        detail_response = client.get(f"/api/posts/{public_id}")
        assert detail_response.status_code == 200
        assert "publish_claim_token" not in detail_response.json()
        assert detail_response.json()["publish_recovery_available"] is True
        active_confirmation = client.post(
            f"/api/posts/{public_id}/reconcile",
            json={
                "action": "confirm_published",
                "publication_url": "https://t.me/testchannel/17",
                "expected_updated_at": recovery_context["expected_updated_at"],
                "expected_context_version": recovery_context["expected_context_version"],
            },
        )
        assert active_confirmation.status_code == 409
        assert active_confirmation.json()["detail"] == (
            "Предыдущая попытка публикации ещё может выполняться. Дождитесь завершения worker, затем повторите сверку."
        )

        with session_scope() as session:
            post = session.get(Post, post_id)
            assert post is not None
            post.publish_claim_token = None
        unavailable = client.get(f"/api/posts/{public_id}/publish-recovery")
        unavailable_detail = client.get(f"/api/posts/{public_id}")

    assert unavailable.status_code == 200
    assert unavailable.json() == {
        "ok": True, "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        "expected_claim_token": None,
        "expected_updated_at": unavailable.json()["expected_updated_at"],
        "expected_context_version": unavailable.json()["expected_context_version"],
    }
    assert isinstance(unavailable.json()["expected_updated_at"], str)
    assert unavailable_detail.json()["publish_recovery_available"] is False


async def _noop_heartbeat(*_args, **_kwargs) -> None:
    await asyncio.Event().wait()


def _live_settings() -> SimpleNamespace:
    return SimpleNamespace(
        live=True,
        telegram_bot_token="offline-test-token",
        primary_publish_max_attempts=5,
        publish_cancel_grace_s=0.1,
        dzen_publish_timeout_s=5,
        dzen_min_gap_s=0,
        dzen_requires_llm=False,
    )


def test_confirm_published_refuses_active_claim_until_attempt_is_quiescent() -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    active_token = uuid4().hex
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        channel = session.get(Channel, post.channel_id)
        assert channel is not None
        channel.username = "testchannel"
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = active_token
        post.tg_message_id = 17

    refused = api._reconcile_publish_outcome(
        public_id,
        "confirm_published",
        publication_url="https://t.me/testchannel/17",
    )
    assert refused == {
        "ok": False,
        "error": "attempt_active",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    assert _snapshot(post_id)["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert _snapshot(post_id)["claim_token"] == active_token
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0

    # This models the exact provider task's done callback releasing its own
    # claim. Only after the row is quiescent may URL-bound confirmation close it.
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        post.publish_claim_token = None
        post.publish_heartbeat_at = None

    confirmed = api._reconcile_publish_outcome(
        public_id,
        "confirm_published",
        publication_url="https://t.me/testchannel/17",
    )
    assert confirmed == {
        "ok": True,
        "status": s7_publish.STATUS_PUBLISHED,
        "detail": "operator confirmed post exists on destination",
    }
    final = _snapshot(post_id)
    assert final["status"] == s7_publish.STATUS_PUBLISHED
    assert final["claim_token"] is None
    with session_scope() as session:
        receipt = session.query(CrosspostLog).filter_by(post_public_id=public_id).one()
        assert receipt.status == "posted"
        assert receipt.remote_id == "17"
        assert receipt.url == "https://t.me/testchannel/17"


def test_confirm_published_refuses_row_changed_during_material_validation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import api, s7_publish

    post_id, public_id = _seed("telegram")
    with session_scope() as session:
        post = session.get(Post, post_id)
        assert post is not None
        channel = session.get(Channel, post.channel_id)
        assert channel is not None
        channel.username = "testchannel"
        post.status = s7_publish.STATUS_PUBLISH_UNKNOWN
        post.publish_claim_token = None
        post.tg_message_id = 17

    validate_material = api._reconciliation_material

    def replace_identity_during_validation(session, post, platform, publication_url):
        material, error = validate_material(session, post, platform, publication_url)
        assert error is None
        reviewed_version = post.updated_at
        # Simulate a newer reconciliation/receipt changing the identity after
        # the URL was validated but before confirm_published performs its UPDATE.
        post.tg_message_id = 18
        post.publish_error = "newer unresolved receipt superseded review"
        post.updated_at = reviewed_version + timedelta(seconds=1)
        session.flush()
        return material, error

    monkeypatch.setattr(api, "_reconciliation_material", replace_identity_during_validation)

    refused = api._reconcile_publish_outcome(
        public_id,
        "confirm_published",
        publication_url="https://t.me/testchannel/17",
    )

    assert refused == {
        "ok": False,
        "error": "reconcile_state_changed",
        "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
    }
    current = _snapshot(post_id)
    assert current["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert current["tg_message_id"] == 18
    assert current["error"] == "newer unresolved receipt superseded review"
    with session_scope() as session:
        assert session.query(CrosspostLog).filter_by(post_public_id=public_id).count() == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("helper_result_kind", ["skipped", "claim_lost"])
async def test_dzen_final_pre_send_result_is_not_misclassified_as_missing_evidence(
    helper_result_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, _public_id = _seed("dzen")
    enabled = {"dzen": True}
    publisher_calls: list[str] = []
    enabled_checks = 0
    claim_checks = 0
    monkeypatch.setattr(
        platform_registry,
        "is_platform_enabled",
        lambda name: (
            enabled.get(name, True)
            if name != "dzen"
            else _dzen_enabled_after_outer_check()
        ),
    )
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(s7_publish, "_ensure_cover_for_post", lambda _post_id: "cover.png")

    def _dzen_enabled_after_outer_check() -> bool:
        nonlocal enabled_checks
        enabled_checks += 1
        # _publish_one checks once before claiming and once after cover creation.
        # The real helper's third check is the last boundary before browser entry.
        return enabled_checks < 3

    def current_claim(_post_id: int, _token: str) -> bool:
        nonlocal claim_checks
        claim_checks += 1
        # The outer post-claim check succeeds; the real helper then observes a
        # lost claim before it is allowed to enter the browser publisher.
        if claim_checks < 2:
            return True
        with session_scope() as session:
            row = session.get(Post, post_id)
            assert row is not None
            row.status = s7_publish.STATUS_PUBLISH_UNKNOWN
            row.publish_error = "operator reconciliation owns this attempt"
            row.publish_heartbeat_at = None
            row.publish_claim_token = uuid4().hex
        return False

    class OfflineDzenPublisher:
        async def publish(self, *_args, **_kwargs):
            publisher_calls.append("browser publisher called")
            return SimpleNamespace(
                remote_id="auShouldNotPublish",
                url="https://dzen.ru/a/auShouldNotPublish",
            )

    monkeypatch.setattr(s7_publish, "_publish_claim_is_current", current_claim)
    # Dzen imports this class inside the helper; replace the module attribute at
    # the source module to keep the test offline and count actual browser entry.
    import tgfarm.dzen_web as dzen_web

    monkeypatch.setattr(dzen_web, "DzenWebPublisher", OfflineDzenPublisher)

    if helper_result_kind == "skipped":
        # The disabled switch is observed by _publish_dzen after _publish_one's
        # own checks and before the real publisher is entered.
        monkeypatch.setattr(s7_publish, "_publish_claim_is_current", lambda *_: True)
    else:
        # Keep the destination enabled and let the real helper detect the stale
        # claim.
        monkeypatch.setattr(
            platform_registry,
            "is_platform_enabled",
            lambda _name: True,
        )

    result = await s7_publish._publish_one(
        post_id, "dzen", "Offline regression body.", None, "dzen"
    )

    assert publisher_calls == []
    if helper_result_kind == "skipped":
        assert enabled_checks == 3
        assert result == {
            "ok": True,
            "skipped": True,
            "reason": s7_publish.GATE_PLATFORM_DISABLED,
        }
        row = _snapshot(post_id)
        assert row["status"] == s7_publish.STATUS_SCHEDULED
        assert row["claim_token"] is None
        assert row["error"] == (
            "dzen destination disabled before delivery; no request was sent"
        )
    else:
        assert result["ok"] is False
        assert result["outcome_not_recorded"] is True
        row = _snapshot(post_id)
        assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert row["error"] == "operator reconciliation owns this attempt"


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_claim_before_receipt", [False, True])
async def test_partial_telegram_receipt_after_watchdog_unknown_is_token_fenced(
    replace_claim_before_receipt: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import platforms as platform_registry
    from tgfarm import s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87321,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87321",
    )
    replaced: dict[str, str] = {}

    async def partial_send(_chat_id, _text, _media=None):
        before = _snapshot(post_id)
        assert before["status"] == s7_publish.STATUS_PUBLISHING
        assert isinstance(before["claim_token"], str)
        with session_scope() as session:
            row = session.get(Post, post_id)
            assert row is not None
            row.publish_heartbeat_at = datetime.now(UTC) - timedelta(minutes=2)
        assert s7_publish._requeue_stuck(minutes=1) == 1
        if replace_claim_before_receipt:
            new_token = uuid4().hex
            replaced["token"] = new_token
            with session_scope() as session:
                row = session.get(Post, post_id)
                assert row is not None
                row.publish_claim_token = new_token
                row.publish_error = "newer attempt owns this unknown row"
                row.tg_message_id = 45678
        raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(s7_publish, "PUBLISHER", SimpleNamespace(send=partial_send))

    result = await s7_publish._publish_one(
        post_id, target, "Offline regression body.", None, "telegram"
    )

    assert result["ok"] is False
    assert result["outcome_unknown"] is True
    row = _snapshot(post_id)
    assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
    assert row["heartbeat"] is None
    if replace_claim_before_receipt:
        assert row["claim_token"] == replaced["token"]
        assert row["error"] == "newer attempt owns this unknown row"
        assert row["tg_message_id"] == 45678
        assert row["tg_chat_id"] is None
    else:
        assert row["tg_message_id"] == 87321
        assert row["tg_chat_id"] == target
        with session_scope() as session:
            receipt_rows = session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.post_public_id == public_id,
                    CrosspostLog.platform == "telegram",
                )
            ).scalars().all()
        assert len(receipt_rows) == 1
        assert receipt_rows[0].remote_id == "87321"


@pytest.mark.asyncio
@pytest.mark.parametrize("late_outcome", ["partial_error", "cancelled"])
async def test_manual_retry_waits_for_watchdog_attempt_to_finish(
    late_outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import api, platforms as platform_registry, s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    started = asyncio.Event()
    finish = asyncio.Event()
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87322,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87322",
    )
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(
        s7_publish, "publish_timeout_seconds", lambda _platform, _settings=None: 5
    )

    async def send(_chat_id, _text, _media=None):
        started.set()
        await finish.wait()
        if late_outcome == "cancelled":
            cancelled = asyncio.CancelledError()
            cancelled.telegram_receipt = receipt
            raise cancelled
        raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(s7_publish, "PUBLISHER", SimpleNamespace(send=send))
    worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, target, "Offline retry race body.", None, "telegram"
        )
    )
    try:
        await started.wait()
        first = _snapshot(post_id)
        assert first["status"] == s7_publish.STATUS_PUBLISHING
        token_a = first["claim_token"]
        assert isinstance(token_a, str)

        with session_scope() as session:
            row = session.get(Post, post_id)
            assert row is not None
            row.publish_heartbeat_at = datetime.now(UTC) - timedelta(minutes=2)
        assert s7_publish._requeue_stuck(minutes=1) == 1
        parked = _snapshot(post_id)
        assert parked["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert parked["claim_token"] == token_a

        retry = api._reconcile_publish_outcome(public_id, "retry_after_check")
        assert retry == {
            "ok": False,
            "error": "attempt_active",
            "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        }
        assert s7_publish._claim_post(post_id, uuid4().hex) is False
        still_parked = _snapshot(post_id)
        assert still_parked["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert still_parked["claim_token"] == token_a

        finish.set()
        if late_outcome == "cancelled":
            with pytest.raises(asyncio.CancelledError):
                await worker
        else:
            result = await worker
            assert result["outcome_unknown"] is True
        completed = _snapshot(post_id)
        assert completed["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert completed["claim_token"] is None
        if late_outcome == "partial_error":
            assert completed["tg_message_id"] == 87322
            with session_scope() as session:
                receipts = session.execute(
                    select(CrosspostLog).where(
                        CrosspostLog.post_public_id == public_id,
                        CrosspostLog.platform == "telegram",
                    )
                ).scalars().all()
            assert len(receipts) == 1
            assert receipts[0].remote_id == "87322"

        retry_after_completion = api._reconcile_publish_outcome(
            public_id, "retry_after_check"
        )
        assert retry_after_completion["ok"] is True
        assert retry_after_completion["status"] == s7_publish.STATUS_SCHEDULED
        token_b = uuid4().hex
        assert s7_publish._claim_post(post_id, token_b) is True
        assert _snapshot(post_id)["claim_token"] == token_b
    finally:
        finish.set()
        if not worker.done():
            try:
                await asyncio.wait_for(worker, timeout=1)
            except (asyncio.CancelledError, asyncio.TimeoutError):
                pass


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover_status", ["draft", "gated", "scheduled"])
@pytest.mark.parametrize("late_outcome", ["partial_error", "cancelled"])
async def test_late_uncertain_send_preserves_takeover_verdict_and_retry_fence(
    takeover_status: str, late_outcome: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tgfarm import platforms as platform_registry, s7_publish

    post_id, _public_id = _seed("telegram")
    target = -1001234567890
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87325,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87325",
    )
    owned: dict[str, object] = {}
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)

    async def send(_chat_id, _text, _media=None):
        owned["token"] = _snapshot(post_id)["claim_token"]
        with session_scope() as session:
            row = session.get(Post, post_id)
            assert row is not None
            row.status = takeover_status
            row.publish_error = "concurrent verdict must survive"
        if late_outcome == "cancelled":
            cancelled = asyncio.CancelledError()
            cancelled.telegram_receipt = receipt
            raise cancelled
        raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(s7_publish, "PUBLISHER", SimpleNamespace(send=send))
    if late_outcome == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await s7_publish._publish_one(
                post_id, target, "Offline takeover body.", None, "telegram"
            )
    else:
        result = await s7_publish._publish_one(
            post_id, target, "Offline takeover body.", None, "telegram"
        )
        assert result["outcome_not_recorded"] is True
        assert result["outcome_unknown"] is True

    row = _snapshot(post_id)
    assert row["status"] == takeover_status
    assert row["error"] == "concurrent verdict must survive"
    assert isinstance(owned["token"], str)
    assert row["claim_token"] == owned["token"]
    assert s7_publish._claim_post(post_id, uuid4().hex) is False
    assert _snapshot(post_id) == row
    assert row["tg_message_id"] == 87325
    assert row["tg_chat_id"] == target
    with session_scope() as session:
        receipts = session.execute(
            select(CrosspostLog).where(
                CrosspostLog.post_public_id == _public_id,
                CrosspostLog.platform == "telegram",
            )
        ).scalars().all()
    assert len(receipts) == 1
    assert receipts[0].remote_id == "87325"



@pytest.mark.asyncio
async def test_detached_publish_worker_keeps_retry_fence_until_provider_task_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import api, platforms as platform_registry, s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    finish = asyncio.Event()
    provider_finished = asyncio.Event()
    claim_cleanup_finished = asyncio.Event()
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87323,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87323",
    )
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(
        s7_publish, "publish_timeout_seconds", lambda _platform, _settings=None: 0.01
    )
    monkeypatch.setattr(s7_publish, "DEFAULT_PUBLISH_CANCEL_GRACE_S", 0.01)
    release_claim = s7_publish._release_publish_claim_after_provider_done

    async def tracked_release_claim(
        task, released_post_id, released_token, **release_kwargs
    ):
        try:
            await release_claim(
                task, released_post_id, released_token, **release_kwargs
            )
        finally:
            claim_cleanup_finished.set()

    monkeypatch.setattr(
        s7_publish,
        "_release_publish_claim_after_provider_done",
        tracked_release_claim,
    )

    async def stubborn_send(_chat_id, _text, _media=None):
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await finish.wait()
        finally:
            provider_finished.set()
        raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(
        s7_publish, "PUBLISHER", SimpleNamespace(send=stubborn_send)
    )
    worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, target, "Offline detached worker body.", None, "telegram"
        )
    )
    await started.wait()
    try:
        result = await asyncio.wait_for(worker, timeout=1)
        assert result["outcome_unknown"] is True
        assert cancellation_seen.is_set()
        active = _snapshot(post_id)
        assert active["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        token_a = active["claim_token"]
        assert isinstance(token_a, str)
        assert api._reconcile_publish_outcome(public_id, "retry_after_check") == {
            "ok": False,
            "error": "attempt_active",
            "status": s7_publish.STATUS_PUBLISH_UNKNOWN,
        }
        assert s7_publish._claim_post(post_id, uuid4().hex) is False

        finish.set()
        await asyncio.wait_for(provider_finished.wait(), timeout=1)
        await asyncio.wait_for(claim_cleanup_finished.wait(), timeout=1)
        quiescent = _snapshot(post_id)
        assert quiescent["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert quiescent["claim_token"] is None
        assert quiescent["tg_message_id"] == 87323
        assert quiescent["tg_chat_id"] == target
        with session_scope() as session:
            receipts = session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.post_public_id == public_id,
                    CrosspostLog.platform == "telegram",
                )
            ).scalars().all()
        assert len(receipts) == 1
        assert receipts[0].remote_id == "87323"
        retry = api._reconcile_publish_outcome(public_id, "retry_after_check")
        assert retry["ok"] is True
    finally:
        finish.set()
        if not worker.done():
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover_status", ["draft", "gated", "scheduled"])
@pytest.mark.parametrize("replace_claim_before_receipt", [False, True])
async def test_detached_late_receipt_is_recorded_only_for_same_takeover_claim(
    takeover_status: str,
    replace_claim_before_receipt: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import platforms as platform_registry, s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    finish = asyncio.Event()
    provider_finished = asyncio.Event()
    callback_finished = asyncio.Event()
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87326,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87326",
    )
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(
        s7_publish, "publish_timeout_seconds", lambda _platform, _settings=None: 0.01
    )
    monkeypatch.setattr(s7_publish, "DEFAULT_PUBLISH_CANCEL_GRACE_S", 0.01)
    release_claim = s7_publish._release_publish_claim_after_provider_done

    async def tracked_release_claim(task, released_post_id, released_token, **kwargs):
        try:
            await release_claim(task, released_post_id, released_token, **kwargs)
        finally:
            callback_finished.set()

    monkeypatch.setattr(
        s7_publish, "_release_publish_claim_after_provider_done", tracked_release_claim
    )

    async def stubborn_send(_chat_id, _text, _media=None):
        started.set()
        try:
            await finish.wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await finish.wait()
        finally:
            provider_finished.set()
        raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(s7_publish, "PUBLISHER", SimpleNamespace(send=stubborn_send))
    worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, target, "Offline takeover callback body.", None, "telegram"
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        outcome = await asyncio.wait_for(worker, timeout=1)
        assert outcome["outcome_unknown"] is True
        assert cancellation_seen.is_set()
        fenced = _snapshot(post_id)
        token_a = fenced["claim_token"]
        assert fenced["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert isinstance(token_a, str)

        replacement_token = uuid4().hex if replace_claim_before_receipt else token_a
        with session_scope() as session:
            row = session.get(Post, post_id)
            assert row is not None
            row.status = takeover_status
            row.publish_error = "concurrent takeover verdict"
            if replace_claim_before_receipt:
                row.publish_claim_token = replacement_token

        finish.set()
        await asyncio.wait_for(provider_finished.wait(), timeout=1)
        await asyncio.wait_for(callback_finished.wait(), timeout=1)

        row = _snapshot(post_id)
        assert row["status"] == takeover_status
        assert row["error"] == "concurrent takeover verdict"
        assert row["claim_token"] == replacement_token
        with session_scope() as session:
            receipts = session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.post_public_id == public_id,
                    CrosspostLog.platform == "telegram",
                )
            ).scalars().all()
        if replace_claim_before_receipt:
            assert row["tg_message_id"] is None
            assert receipts == []
        else:
            assert row["tg_message_id"] == 87326
            assert row["tg_chat_id"] == target
            assert row["claim_token"] == token_a
            assert len(receipts) == 1
            assert receipts[0].remote_id == "87326"
    finally:
        finish.set()
        if not worker.done():
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


@pytest.mark.asyncio
async def test_late_successful_telegram_response_during_timeout_grace_keeps_receipt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import platforms as platform_registry, s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    finish = asyncio.Event()
    message = SimpleNamespace(
        message_id=87327,
        chat=SimpleNamespace(id=target, type="channel", username=None),
    )
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(s7_publish, "publish_timeout_seconds", lambda *_args: 0.01)
    monkeypatch.setattr(s7_publish, "DEFAULT_PUBLISH_CANCEL_GRACE_S", 0.2)

    async def cancellation_resistant_send(_chat_id, _text, _media=None):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            cancellation_seen.set()
            await finish.wait()
            return message

    monkeypatch.setattr(
        s7_publish, "PUBLISHER", SimpleNamespace(send=cancellation_resistant_send)
    )
    worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, target, "Offline late-success body.", None, "telegram"
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        await asyncio.wait_for(cancellation_seen.wait(), timeout=1)
        finish.set()
        result = await asyncio.wait_for(worker, timeout=1)

        assert result["ok"] is False
        assert result["outcome_unknown"] is True
        row = _snapshot(post_id)
        assert row["status"] == s7_publish.STATUS_PUBLISH_UNKNOWN
        assert row["tg_message_id"] == 87327
        assert row["tg_chat_id"] == target
        with session_scope() as session:
            receipts = session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.post_public_id == public_id,
                    CrosspostLog.platform == "telegram",
                )
            ).scalars().all()
        assert len(receipts) == 1
        assert receipts[0].remote_id == "87327"
    finally:
        finish.set()
        if not worker.done():
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker


@pytest.mark.asyncio
@pytest.mark.parametrize("takeover_status", ["publish_unknown", "draft", "gated", "scheduled"])
async def test_parent_cancellation_preserves_receipt_returned_during_grace(
    takeover_status: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tgfarm import platforms as platform_registry, s7_publish

    post_id, public_id = _seed("telegram")
    target = -1001234567890
    started = asyncio.Event()
    cancellation_seen = asyncio.Event()
    finish = asyncio.Event()
    receipt = s7_publish.TelegramPublishReceipt(
        message_id=87324,
        chat_id=target,
        chat_type="channel",
        chat_username=None,
        url="https://t.me/c/1234567890/87324",
    )
    monkeypatch.setattr(platform_registry, "is_platform_enabled", lambda _name: True)
    monkeypatch.setattr(s7_publish, "get_settings", _live_settings)
    monkeypatch.setattr(s7_publish, "_publish_heartbeat_loop", _noop_heartbeat)
    monkeypatch.setattr(s7_publish, "publish_timeout_seconds", lambda *_args: 5)
    monkeypatch.setattr(s7_publish, "DEFAULT_PUBLISH_CANCEL_GRACE_S", 0.2)

    async def cancellation_resistant_send(_chat_id, _text, _media=None):
        started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            if takeover_status != "publish_unknown":
                with session_scope() as session:
                    post = session.get(Post, post_id)
                    assert post is not None
                    post.status = takeover_status
                    post.publish_error = "concurrent cancellation verdict"
            cancellation_seen.set()
            await finish.wait()
            raise s7_publish.TelegramPartialSendError(receipt)

    monkeypatch.setattr(
        s7_publish, "PUBLISHER", SimpleNamespace(send=cancellation_resistant_send)
    )
    worker = asyncio.create_task(
        s7_publish._publish_one(
            post_id, target, "Offline parent-cancel receipt body.", None, "telegram"
        )
    )
    try:
        await asyncio.wait_for(started.wait(), timeout=1)
        claimed_token = _snapshot(post_id)["claim_token"]
        assert isinstance(claimed_token, str)
        worker.cancel()
        await asyncio.wait_for(cancellation_seen.wait(), timeout=1)
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(worker, timeout=1)

        row = _snapshot(post_id)
        assert row["status"] == takeover_status
        if takeover_status == "publish_unknown":
            assert row["claim_token"] is None
        else:
            assert row["claim_token"] == claimed_token
            assert row["error"] == "concurrent cancellation verdict"
            assert s7_publish._claim_post(post_id, uuid4().hex) is False
        assert row["tg_message_id"] == 87324
        assert row["tg_chat_id"] == target
        with session_scope() as session:
            receipts = session.execute(
                select(CrosspostLog).where(
                    CrosspostLog.post_public_id == public_id,
                    CrosspostLog.platform == "telegram",
                )
            ).scalars().all()
        assert len(receipts) == 1
        assert receipts[0].remote_id == "87324"
    finally:
        finish.set()
        if not worker.done():
            worker.cancel()
            with pytest.raises(asyncio.CancelledError):
                await worker
