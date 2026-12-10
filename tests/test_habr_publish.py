"""Gated habr browser auto-publisher contracts (Wave C, offline).

habr stays manual_upload until the editor selectors are live-verified
(operator gate). These tests assert the safety contract that mirrors the
vc.ru/pikabu publishers: honest success confirmation by article URL, the
24h rate-limit, hub/tag validation, rules-proof gating, duplicate protection
and an ambiguous submit that is never retried. The browser flow itself needs
a live editor and is not exercised offline.
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tgfarm import community_drafts


def _habr_plan():
    return {
        "platform": "habr",
        "candidates": [{
            "recommended": True, "rules_available": True, "blockers": [],
            "url": "https://habr.com/ru/hubs/python/", "name": "Python",
            "slug": "python", "path": "/ru/hubs/python/",
        }],
        "rules_source": "https://habr.com/ru/docs/help/publications/",
        "auto_publish_supported": False,
        "policy_verdict": {"allow_publish": True, "status": "ok", "reason": "", "blockers": []},
    }


# --------------------------------------------------------------- article URL
def test_habr_article_url_accepts_published_article():
    url = "https://habr.com/ru/articles/123456/"
    assert community_drafts._habr_article_url(url) == url


def test_habr_article_url_accepts_company_blog_article():
    url = "https://habr.com/ru/companies/otus/articles/123456/"
    assert community_drafts._habr_article_url(url) == url


def test_habr_article_url_rejects_editor_and_hub_pages():
    assert community_drafts._habr_article_url("https://habr.com/ru/editor") is None
    assert community_drafts._habr_article_url("https://habr.com/ru/hubs/python/") is None
    assert community_drafts._habr_article_url("https://habr.com/ru/articles/") is None
    assert community_drafts._habr_article_url("https://evil.com/ru/articles/123456/") is None
    assert community_drafts._habr_article_url("http://habr.com/ru/articles/123456/") is None


# --------------------------------------------------------------- rate limit
def _published_state(count, *, age_hours):
    # Anchor on the real clock: publish_habr reads the wall clock, so a pinned
    # date would silently age out of the 24h window and the test would stop
    # exercising the rate limit it is named after.
    now = datetime.now(UTC)
    state = {}
    for index in range(count):
        stamp = (now - timedelta(hours=age_hours)).isoformat()
        state[f"habr:post_{index}"] = {
            "platform": "habr", "status": "published", "created_at": stamp,
            "url": f"https://habr.com/ru/articles/{100000 + index}/",
        }
    return state, now


def test_habr_rate_limit_blocks_fourth_within_24h():
    state, now = _published_state(3, age_hours=2)
    assert community_drafts._habr_rate_limited(state, now=now) is True


def test_habr_rate_limit_allows_when_fewer_than_three_recent():
    state, now = _published_state(2, age_hours=2)
    assert community_drafts._habr_rate_limited(state, now=now) is False


def test_habr_rate_limit_allows_when_recent_publications_are_old():
    state, now = _published_state(3, age_hours=30)
    assert community_drafts._habr_rate_limited(state, now=now) is False


# --------------------------------------------------------------- hubs / tags
def test_habr_hubs_accepts_one_to_five_unique_aliases():
    assert community_drafts._valid_habr_hubs(["python", "ml", "python"]) == ["python", "ml"]
    assert community_drafts._valid_habr_hubs(["a", "b", "c", "d", "e", "f"]) == ["a", "b", "c", "d", "e"]


def test_habr_hubs_rejects_empty_and_invalid():
    assert community_drafts._valid_habr_hubs([]) == []
    assert community_drafts._valid_habr_hubs(["", "  ", "bad alias!"]) == []


def test_habr_tags_normalizes_and_deduplicates():
    assert community_drafts._valid_habr_tags(["#Python", "python", " ML ", ""]) == ["Python", "ML"]


# --------------------------------------------------------------- publish gate
def test_habr_publish_skips_when_rules_proof_missing(monkeypatch):
    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_targets, "check_destination_rules_proof",
        lambda *_a, **_k: {
            "publishable": False, "proof": {}, "verdict": {},
            "rejection": {"reason_code": "no_rules_snapshot", "reason": "нет снимка"},
        },
    )
    monkeypatch.setattr(community_drafts, "_read_state", lambda: {})
    writes = []
    monkeypatch.setattr(community_drafts, "_write_state_entry", lambda k, v: writes.append((k, v)))

    result = asyncio.run(community_drafts.publish_habr(
        "habr_post_1", title="Заголовок статьи", body="Текст статьи о технологиях.",
        hubs=["python"], tags=["python"],
    ))
    assert result["ok"] is False
    assert result["status"] == "skipped"
    assert not any(v.get("status") == "submitting" for _, v in writes)


def test_habr_publish_requires_verified_session(monkeypatch):
    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_targets, "check_destination_rules_proof",
        lambda *_a, **_k: {"publishable": True, "proof": {}, "verdict": {}, "rejection": None},
    )
    monkeypatch.setattr(community_drafts, "_read_state", lambda: {})
    monkeypatch.setattr(community_drafts, "_write_state_entry", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "tgfarm.browser_auth.browser_session_status",
        lambda _p: {"verified": False, "profile_saved": False},
    )

    with pytest.raises(community_drafts.CommunityDraftError, match="профиль"):
        asyncio.run(community_drafts.publish_habr(
            "habr_post_1", title="Заголовок статьи", body="Текст статьи о технологиях.",
            hubs=["python"], tags=["python"],
        ))


def test_habr_publish_skips_when_rate_limited(monkeypatch):
    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_targets, "check_destination_rules_proof",
        lambda *_a, **_k: {"publishable": True, "proof": {}, "verdict": {}, "rejection": None},
    )
    state, _now = _published_state(3, age_hours=1)
    monkeypatch.setattr(community_drafts, "_read_state", lambda: state)
    writes = []
    monkeypatch.setattr(community_drafts, "_write_state_entry", lambda k, v: writes.append((k, v)))

    result = asyncio.run(community_drafts.publish_habr(
        "habr_post_new", title="Заголовок статьи", body="Текст статьи о технологиях.",
        hubs=["python"], tags=["python"],
    ))
    assert result["ok"] is False
    assert result["status"] == "skipped"
    assert "24" in result["detail"]
    assert not any(v.get("status") == "submitting" for _, v in writes)


def test_habr_changed_material_cannot_duplicate_published(monkeypatch):
    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_drafts, "_read_state",
        lambda: {"habr:habr_post_1": {
            "status": "published", "fingerprint": "old-version-fingerprint",
            "url": "https://habr.com/ru/articles/123456/",
        }},
    )
    monkeypatch.setattr(
        community_drafts, "_write_state_entry",
        lambda *_a, **_k: pytest.fail("must not replace the existing published entry"),
    )

    with pytest.raises(community_drafts.CommunityDraftError, match="уже есть опубликованная"):
        asyncio.run(community_drafts.publish_habr(
            "habr_post_1", title="Совершенно другой заголовок", body="Другой текст статьи.",
            hubs=["python"], tags=["python"],
        ))


def test_habr_same_material_already_published_is_idempotent(monkeypatch):
    from tgfarm import community_targets

    title = "Заголовок статьи"
    body = "Текст статьи о технологиях."
    fingerprint = community_drafts._fingerprint("habr", title, body, [])

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_drafts, "_read_state",
        lambda: {"habr:habr_post_1": {
            "status": "published", "fingerprint": fingerprint,
            "url": "https://habr.com/ru/articles/123456/",
        }},
    )
    monkeypatch.setattr(
        community_drafts, "_write_state_entry",
        lambda *_a, **_k: pytest.fail("idempotent return must not rewrite state"),
    )

    result = asyncio.run(community_drafts.publish_habr(
        "habr_post_1", title=title, body=body, hubs=["python"], tags=["python"],
    ))
    assert result["ok"] is True
    assert result["status"] == "published"
    assert result["url"] == "https://habr.com/ru/articles/123456/"


def test_habr_publish_requires_hubs_and_tags(monkeypatch):
    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _habr_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(community_drafts, "_read_state", lambda: {})
    monkeypatch.setattr(community_drafts, "_write_state_entry", lambda *_a, **_k: None)

    with pytest.raises(community_drafts.CommunityDraftError, match="хаб"):
        asyncio.run(community_drafts.publish_habr(
            "habr_post_1", title="Заголовок статьи", body="Текст статьи.", hubs=[], tags=["python"],
        ))


# --------------------------------------------------------------- adapter
def test_habr_adapter_skips_when_not_configured(monkeypatch):
    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth.adapters import HabrAdapter

    monkeypatch.setattr(HabrAdapter, "configured", lambda _self: False)
    payload = CrosspostPayload(
        platform="habr", title="Заголовок", text="Текст", meta={"post_public_id": "habr_post_1"},
    )
    result = asyncio.run(HabrAdapter().publish(payload))
    assert result.status == "skipped"


def test_habr_adapter_maps_confirmed_publication_to_posted(monkeypatch):
    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth import adapters

    monkeypatch.setattr(adapters.HabrAdapter, "configured", lambda _self: True)

    async def fake_publish(*_a, **_k):
        return {"ok": True, "status": "published", "url": "https://habr.com/ru/articles/123456/",
                "target_name": "Python", "detail": "Статья опубликована."}

    monkeypatch.setattr("tgfarm.community_drafts.publish_habr", fake_publish)
    payload = CrosspostPayload(
        platform="habr", title="Заголовок", text="Текст",
        meta={"post_public_id": "habr_post_1", "hubs": ["python"], "tags": ["python"]},
    )
    result = asyncio.run(adapters.HabrAdapter().publish(payload))
    assert result.status == "posted"
    assert result.url == "https://habr.com/ru/articles/123456/"


def test_habr_adapter_maps_unknown_outcome_without_retry(monkeypatch):
    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth import adapters

    monkeypatch.setattr(adapters.HabrAdapter, "configured", lambda _self: True)

    async def fake_publish(*_a, **_k):
        return {"ok": False, "status": "unknown", "detail": "Подтверждение не получено."}

    monkeypatch.setattr("tgfarm.community_drafts.publish_habr", fake_publish)
    payload = CrosspostPayload(
        platform="habr", title="Заголовок", text="Текст",
        meta={"post_public_id": "habr_post_1", "hubs": ["python"], "tags": ["python"]},
    )
    result = asyncio.run(adapters.HabrAdapter().publish(payload))
    assert result.status == "unknown"


def test_habr_adapter_not_registered_until_live_verify():
    from tgfarm.s9_growth.adapters import ADAPTERS

    assert "habr" not in ADAPTERS


def test_habr_capability_stays_manual_upload():
    from tgfarm.platform_capability import capability_of

    assert capability_of("habr") == "manual_upload"