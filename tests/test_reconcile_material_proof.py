"""Operator confirmation needs a bound material URL before any state is released."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from tgfarm import api
from tgfarm.db.models import Channel, CrosspostClaim, CrosspostLog, Post
from tgfarm.db.session import session_scope

_OWNED_IDENTITIES: list[str] = []


@pytest.fixture(autouse=True)
def _owned_rows():
    """The session database must not lend confirmed fixtures to later collectors."""
    identities = _OWNED_IDENTITIES
    try:
        yield identities
    finally:
        if identities:
            with session_scope() as session:
                session.query(CrosspostClaim).filter(
                    CrosspostClaim.post_public_id.in_(identities),
                ).delete(synchronize_session=False)
                session.query(CrosspostLog).filter(
                    CrosspostLog.post_public_id.in_(identities),
                ).delete(synchronize_session=False)
                session.query(Post).filter(Post.public_id.in_(identities)).delete(synchronize_session=False)
                session.query(Channel).filter(Channel.id.in_(identities)).delete(synchronize_session=False)
            identities.clear()


def _seed(platform="vk", *, remote_id=None, url=None, message_id=None,
          username=None, chat_id=None, primary=False):
    public_id = "material-proof-" + uuid4().hex[:12]
    _OWNED_IDENTITIES.append(public_id)
    with session_scope() as session:
        session.add(Channel(
            id=public_id, title="Proof fixture", platform=platform if primary else "telegram",
            username=username, tg_chat_id=chat_id,
        ))
        session.add(Post(
            public_id=public_id, channel_id=public_id, status="publish_unknown",
            tg_message_id=message_id, publish_error="retained uncertainty",
        ))
        session.add(CrosspostLog(
            post_public_id=public_id, platform=platform, status="unknown",
            remote_id=remote_id, url=url,
            created_at=datetime.now(UTC) - timedelta(hours=1),
        ))
        session.add(CrosspostClaim(post_public_id=public_id, platform=platform))
    return public_id


def _state(public_id):
    with session_scope() as session:
        post = session.execute(select(Post).where(Post.public_id == public_id)).scalar_one()
        logs = session.execute(select(CrosspostLog).where(
            CrosspostLog.post_public_id == public_id,
        ).order_by(CrosspostLog.id)).scalars().all()
        return {
            "post": (post.status, post.published_at, post.publish_error, post.tg_message_id),
            "logs": [(row.id, row.status, row.remote_id, row.url, row.error) for row in logs],
            "claims": session.query(CrosspostClaim).filter_by(post_public_id=public_id).count(),
        }


def _confirm_material(public_id, platform, url):
    if platform == "dzen":
        return api._reconcile_publish_outcome(public_id, "confirm_published", publication_url=url)
    return api._reconcile_crosspost_outcome(public_id, platform, "confirm_posted", publication_url=url)


@pytest.mark.parametrize("remote_id", [None, "17"])
def test_crosspost_missing_material_proof_retains_every_state(remote_id):
    public_id = _seed(remote_id=remote_id)
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(public_id, "vk", "confirm_posted") == {
        "ok": False, "error": "material_evidence_required",
    }
    assert _state(public_id) == before


@pytest.mark.parametrize("platform,url", [
    ("vk", "https://vk.com/profile"),
    ("vk", "https://vk.com.evil.invalid/wall-1_17"),
    ("vk", "https://secret:credential@vk.com/wall-1_17"),
    ("dzen", "https://dzen.ru/profile/editor/create"),
])
def test_invalid_supplied_proof_never_releases_claim(platform, url):
    public_id = _seed(platform, primary=platform == "dzen")
    before = _state(public_id)
    assert _confirm_material(public_id, platform, url) == {
        "ok": False, "error": "material_evidence_required",
    }
    assert _state(public_id) == before


@pytest.mark.parametrize("platform,remote_id,url", [
    ("vk", "18", "https://vk.com/wall-1_17"),
    ("dzen", "auOther123", "https://dzen.ru/a/auProof123"),
])
def test_observed_identity_mismatch_is_not_overwritten(platform, remote_id, url):
    public_id = _seed(platform, remote_id=remote_id, primary=platform == "dzen")
    before = _state(public_id)
    assert _confirm_material(public_id, platform, url) == {
        "ok": False, "error": "material_identity_conflict",
    }
    assert _state(public_id) == before


def test_supplied_url_cannot_replace_a_different_observed_material():
    public_id = _seed(remote_id="17", url="https://vk.com/wall-1_17")
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(
        public_id, "vk", "confirm_posted", publication_url="https://vk.com/wall-2_17",
    ) == {"ok": False, "error": "material_identity_conflict"}
    assert _state(public_id) == before


def test_different_journal_ids_cannot_be_coalesced_into_one_material():
    public_id = _seed(remote_id="18")
    with session_scope() as session:
        session.add(CrosspostLog(
            post_public_id=public_id, platform="vk", status="unknown",
            remote_id="17", url="https://vk.com/wall-1_17",
        ))
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(public_id, "vk", "confirm_posted") == {
        "ok": False, "error": "material_identity_conflict",
    }
    assert _state(public_id) == before


@pytest.mark.parametrize("platform,remote_id,url,normalized", [
    ("vk", "17", "https://www.vk.com/wall-1_17?from=fixture", "https://vk.com/wall-1_17"),
    ("dzen", "auProof123", "https://DZEN.RU/b/auProof123?from=fixture", "https://dzen.ru/a/auProof123"),
])
def test_bound_material_confirmation_is_append_only(platform, remote_id, url, normalized):
    public_id = _seed(platform, remote_id=remote_id, primary=platform == "dzen")
    before = _state(public_id)
    result = _confirm_material(public_id, platform, url)
    assert result["ok"] is True
    assert result["status"] == ("published" if platform == "dzen" else "posted")
    after = _state(public_id)
    assert after["claims"] == 0
    if platform == "dzen":
        assert after["post"][0] == "published"
    else:
        assert after["post"] == before["post"]
    assert after["logs"][:-1] == before["logs"]
    assert after["logs"][-1][1:4] == ("posted", remote_id, normalized)


def test_existing_unambiguous_journal_url_is_a_backward_compatible_fallback():
    public_id = _seed(remote_id="17", url="https://vk.com/wall-1_17")
    assert api._reconcile_crosspost_outcome(public_id, "vk", "confirm_posted")["ok"] is True
    assert _state(public_id)["logs"][-1][1:4] == ("posted", "17", "https://vk.com/wall-1_17")


@pytest.mark.parametrize("platform", ["max", "bluesky"])
def test_unsupported_material_binding_does_not_resolve_unknown(platform):
    public_id = _seed(platform, remote_id="opaque")
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(
        public_id, platform, "confirm_posted", publication_url="https://max.ru/some-message",
    ) == {"ok": False, "error": "unsupported_material_proof"}
    assert _state(public_id) == before


@pytest.mark.parametrize("message_id,remote_id,url", [
    (None, None, "https://t.me/proofchannel/17"),
    (17, "18", "https://t.me/proofchannel/17"),
    (17, "17", "https://t.me/proofchannel/18"),
    (17, "17", "https://t.me/otherchannel/17"),
])
def test_telegram_primary_needs_observed_id_and_matching_destination(message_id, remote_id, url):
    public_id = _seed("telegram", primary=True, message_id=message_id,
                      remote_id=remote_id, username="proofchannel")
    before = _state(public_id)
    result = api._reconcile_publish_outcome(public_id, "confirm_published", publication_url=url)
    assert result["ok"] is False
    assert result["error"] in {"material_evidence_required", "material_identity_conflict"}
    assert _state(public_id) == before


@pytest.mark.parametrize("chat_path", ["proofchannel", "c/1234567"])
def test_telegram_primary_persists_observed_id_and_url_for_s8(chat_path):
    public_id = _seed("telegram", primary=True, remote_id="17", username="proofchannel",
                      chat_id=-1000001234567)
    before = _state(public_id)
    url = f"https://t.me/{chat_path}/17"
    assert api._reconcile_publish_outcome(
        public_id, "confirm_published", publication_url=url,
    )["ok"] is True
    after = _state(public_id)
    assert after["post"][0] == "published"
    assert after["post"][1] is not None
    assert after["post"][2:] == (None, 17)
    assert after["claims"] == 0
    assert after["logs"][:-1] == before["logs"]
    assert after["logs"][-1][1:4] == ("posted", "17", url)
    from tgfarm.s7_publish import has_publication_evidence
    with session_scope() as session:
        row = session.execute(select(Post).where(Post.public_id == public_id)).scalar_one()
        assert has_publication_evidence(session, public_id=public_id, platform="telegram",
                                        post_id=row.id, message_id=row.tg_message_id) is True


@pytest.mark.parametrize("platform,remote_id,url", [
    ("vk", "17", "https://vk.com/wall-1_17"),
    ("dzen", "auProof123", "https://dzen.ru/a/auProof123"),
])
def test_primary_platform_confirmation_persists_journal_proof(platform, remote_id, url):
    public_id = _seed(platform, primary=True, remote_id=remote_id)
    assert api._reconcile_publish_outcome(public_id, "confirm_published", publication_url=url)["ok"] is True
    after = _state(public_id)
    assert after["post"][0] == "published"
    assert after["claims"] == 0
    assert after["logs"][-1][1:4] == ("posted", remote_id, url)


def test_primary_without_url_remains_unknown():
    public_id = _seed("telegram", primary=True, message_id=17)
    before = _state(public_id)
    assert api._reconcile_publish_outcome(public_id, "confirm_published") == {
        "ok": False, "error": "material_evidence_required",
    }
    assert _state(public_id) == before


@pytest.mark.parametrize("username,chat_id,url", [
    (None, -1000001234567, "https://t.me/randomchannel/17"),
    ("proofchannel", None, "https://t.me/c/1234567/17"),
    (None, None, "https://t.me/randomchannel/17"),
    ("proofchannel", -1000001234567, "https://t.me/c/7654321/17"),
])
def test_telegram_url_form_requires_a_bindable_destination(username, chat_id, url):
    public_id = _seed("telegram", primary=True, message_id=17, username=username, chat_id=chat_id)
    before = _state(public_id)
    result = api._reconcile_publish_outcome(public_id, "confirm_published", publication_url=url)
    assert result["ok"] is False
    assert result["error"] in {"material_evidence_required", "material_identity_conflict"}
    assert _state(public_id) == before


def test_telegram_journal_mismatched_url_cannot_be_silently_replaced():
    public_id = _seed("telegram", primary=True, message_id=17, remote_id="17",
                      username="proofchannel", url="https://t.me/proofchannel/18")
    before = _state(public_id)
    assert api._reconcile_publish_outcome(
        public_id, "confirm_published", publication_url="https://t.me/proofchannel/17",
    ) == {"ok": False, "error": "material_identity_conflict"}
    assert _state(public_id) == before


def test_malformed_observed_vk_id_cannot_be_replaced_by_a_url():
    public_id = _seed(remote_id="fresh-2")
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(
        public_id, "vk", "confirm_posted", publication_url="https://vk.com/wall-1_17",
    ) == {"ok": False, "error": "material_identity_conflict"}
    assert _state(public_id) == before


def test_invalid_explicit_url_does_not_silently_use_valid_journal_fallback():
    public_id = _seed(remote_id="17", url="https://vk.com/wall-1_17")
    before = _state(public_id)
    assert api._reconcile_crosspost_outcome(
        public_id, "vk", "confirm_posted", publication_url="https://vk.com/editor",
    ) == {"ok": False, "error": "material_evidence_required"}
    assert _state(public_id) == before


def test_telegram_private_journal_url_can_confirm_without_retyping():
    public_id = _seed("telegram", primary=True, remote_id="17", chat_id=-1000001234567,
                      url="https://t.me/c/1234567/17")
    assert api._reconcile_publish_outcome(public_id, "confirm_published")["ok"] is True
    assert _state(public_id)["post"][3] == 17


def test_telegram_message_id_is_not_read_from_a_different_primary_platform():
    public_id = _seed("vk", primary=True, message_id=17)
    with session_scope() as session:
        post = session.execute(select(Post).where(Post.public_id == public_id)).scalar_one()
        material, error = api._reconciliation_material(
            session, post, "telegram", "https://t.me/proofchannel/17",
        )
    assert material is None
    assert error == "material_evidence_required"


def test_unsupported_primary_proof_keeps_unknown_and_claim():
    public_id = _seed("max", primary=True, remote_id="opaque")
    before = _state(public_id)
    assert api._reconcile_publish_outcome(
        public_id, "confirm_published", publication_url="https://max.ru/channel/message",
    ) == {"ok": False, "error": "unsupported_material_proof"}
    assert _state(public_id) == before


def test_reconcile_routes_forward_proof_and_refuse_missing_url():
    first = _seed(remote_id="17")
    second = _seed("telegram", primary=True, message_id=17, username="proofchannel")
    before = _state(first)
    with TestClient(api.create_app(with_scheduler=False), base_url="http://127.0.0.1") as client:
        client.headers["X-TGFARM-Token"] = api.ensure_token()
        response = client.post(f"/api/crossposts/{first}/vk/reconcile", json={"action": "confirm_posted"})
        assert response.status_code == 400
        assert response.json() == {"detail": "material_evidence_required"}
        assert _state(first) == before
        response = client.post(f"/api/crossposts/{first}/vk/reconcile", json={
            "action": "confirm_posted", "publication_url": "https://vk.com/wall-1_17",
        })
        assert response.status_code == 200
        reviewed = client.get(f"/api/posts/{second}/publish-recovery").json()
        response = client.post(f"/api/posts/{second}/reconcile", json={
            "action": "confirm_published", "publication_url": "https://t.me/proofchannel/17",
            "expected_updated_at": reviewed["expected_updated_at"],
            "expected_context_version": reviewed["expected_context_version"],
        })
        assert response.status_code == 200
    assert _state(second)["logs"][-1][3] == "https://t.me/proofchannel/17"


@pytest.mark.parametrize("action", ["confirm_published", "confirm_takeover_published"])
@pytest.mark.parametrize("race", ["new_receipt", "destination_changed"])
def test_primary_confirmation_refuses_proof_changed_in_another_transaction(
    action, race, monkeypatch,
):
    public_id = _seed(
        "telegram", primary=True, message_id=17, remote_id="17",
        username="proofchannel",
    )
    token = uuid4().hex if action == "confirm_takeover_published" else None
    with session_scope() as session:
        post = session.query(Post).filter_by(public_id=public_id).one()
        post.publish_claim_token = token
    reviewed = api._publish_recovery_context(public_id)
    validate = api._reconciliation_material
    concurrent_state = {}

    def change_proof_after_validation(session, post, platform, url):
        material, error = validate(session, post, platform, url)
        assert error is None
        # Journal appends and destination synchronization do not update Post.
        # Use another committed transaction, leaving the review version intact.
        with session_scope() as writer:
            if race == "new_receipt":
                writer.add(CrosspostLog(
                    post_public_id=public_id, platform="telegram", status="unknown",
                    remote_id="18", url="https://t.me/proofchannel/18",
                ))
            else:
                channel = writer.get(Channel, public_id)
                channel.username = "replacementchannel"
        concurrent_state.update(_state(public_id))
        return material, error

    monkeypatch.setattr(api, "_reconciliation_material", change_proof_after_validation)
    result = api._reconcile_publish_outcome(
        public_id, action, publication_url="https://t.me/proofchannel/17",
        confirm_no_active_worker=True, expected_claim_token=token,
        expected_updated_at=datetime.fromisoformat(reviewed["expected_updated_at"]),
    )
    assert result == {
        "ok": False, "error": "reconcile_state_changed", "status": "publish_unknown",
    }
    assert _state(public_id) == concurrent_state
    with session_scope() as session:
        post = session.query(Post).filter_by(public_id=public_id).one()
        assert post.publish_claim_token == token
        assert post.updated_at == datetime.fromisoformat(reviewed["expected_updated_at"])
        assert session.get(Channel, public_id).username == (
            "replacementchannel" if race == "destination_changed" else "proofchannel"
        )


def test_all_confirmation_ui_consumers_send_publication_url():
    script = (Path(__file__).parents[1] / "tgfarm/ui/app.js").read_text(encoding="utf-8")
    for start, end in [
        ("window.tgfarmReconcileCrosspost =", "window.tgfarmReconcile ="),
        ("window.tgfarmReconcile =", "window.tgfarmRecommendCommunityTarget ="),
        ("async function runReviewAction(", 'else if (action === "retry_after_check")'),
    ]:
        body = script[script.index(start):]
        body = body[:body.index(end)]
        assert "publication_url" in body
        assert "prompt(" in body


def test_ui_explains_proof_refusals():
    script = (Path(__file__).parents[1] / "tgfarm/ui/app.js").read_text(encoding="utf-8")
    assert 'material_evidence_required: "Нужна ссылка' in script
    assert 'material_identity_conflict: "Ссылка' in script
    assert 'unsupported_material_proof: "Для этой площадки' in script
