from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from tgfarm import community_drafts


def _post(**overrides):
    value = {
        "title": "Новая технология",
        "body": "# Что произошло\n\n**Главный факт** и обычный текст.",
        "cta": "Обсудим результаты.",
        "hashtags": ["технологии", "AI"],
        "sources": [{"title": "Источник", "url": "https://example.com/story"}],
    }
    value.update(overrides)
    return value


def test_editor_text_is_clean_and_keeps_sources_and_call_to_action():
    text = community_drafts.compose_editor_text(_post(), "vc_ru")
    assert "# Что произошло" not in text
    assert "Главный факт" in text
    assert "**" not in text
    assert "Обсудим результаты." in text
    assert "Источник: https://example.com/story" in text
    assert "#технологии" in text


def test_pikabu_keeps_tags_out_of_the_body_for_native_tag_picker():
    text = community_drafts.compose_editor_text(_post(), "pikabu")
    assert "#технологии" not in text
    assert "Главный факт" in text


def test_pikabu_title_limit_is_enforced_without_silent_truncation():
    with pytest.raises(community_drafts.CommunityDraftError, match="140"):
        community_drafts.compose_editor_text(_post(title="А" * 141), "pikabu")


def test_editor_url_must_stay_on_the_exact_platform_domain():
    assert community_drafts._safe_editor_url("vc_ru", "https://vc.ru/editor/123")
    assert community_drafts._safe_editor_url("pikabu", "https://pikabu.ru/create")
    assert not community_drafts._safe_editor_url("vc_ru", "http://vc.ru/editor")
    assert not community_drafts._safe_editor_url("vc_ru", "https://vc.ru.evil.invalid/editor")
    assert not community_drafts._safe_editor_url("pikabu", "https://vc.ru/editor")


def test_only_article_photos_and_ai_art_are_selected(tmp_path: Path):
    article = tmp_path / "article.jpg"
    art = tmp_path / "ai-art.png"
    template = tmp_path / "template.png"
    for path in (article, art, template):
        Image.new("RGB", (640, 360), "white").save(path)

    media = [
        {"kind": "template", "path": str(template), "is_primary": True},
        {"kind": "ai_art", "path": str(art), "is_primary": True},
        {"kind": "article_image", "path": str(article), "is_primary": False},
        {"kind": "video", "path": str(template), "is_primary": True},
    ]
    selected = community_drafts._image_candidates(media, "pikabu")
    assert selected == [article, art]


def test_image_count_is_limited_per_platform(tmp_path: Path):
    paths = []
    media = []
    for index in range(4):
        path = tmp_path / f"photo-{index}.jpg"
        Image.new("RGB", (640, 360), "white").save(path)
        paths.append(path)
        media.append({"kind": "article_image", "path": str(path), "is_primary": index == 0})
    assert len(community_drafts._image_candidates(media, "vc_ru")) == 1
    assert len(community_drafts._image_candidates(media, "pikabu")) == 3


def test_state_registry_is_written_atomically_and_keeps_only_supplied_metadata(tmp_path, monkeypatch):
    monkeypatch.setattr(community_drafts.get_settings(), "data_dir", str(tmp_path))
    community_drafts._write_state({
        "pikabu:post-123": {
            "status": "prepared",
            "draft_url": "https://pikabu.ru/create/123",
            "media_count": 1,
        }
    })
    restored = community_drafts._read_state()
    assert restored["pikabu:post-123"]["status"] == "prepared"
    assert restored["pikabu:post-123"]["media_count"] == 1
    assert not list(tmp_path.glob("*.tmp"))


def test_fingerprint_changes_when_image_bytes_change(tmp_path: Path):
    image = tmp_path / "photo.jpg"
    Image.new("RGB", (640, 360), "white").save(image)
    first = community_drafts._fingerprint("pikabu", "Title", "Body", [image])
    Image.new("RGB", (640, 360), "black").save(image)
    second = community_drafts._fingerprint("pikabu", "Title", "Body", [image])
    assert first != second


def test_state_entry_updates_merge_across_platforms(tmp_path, monkeypatch):
    monkeypatch.setattr(community_drafts.get_settings(), "data_dir", str(tmp_path))
    community_drafts._write_state_entry(
        "vc_ru:post-123",
        {"status": "preparing", "draft_url": "https://vc.ru/editor/123"},
    )
    community_drafts._write_state_entry(
        "pikabu:post-456",
        {"status": "prepared", "draft_url": "https://pikabu.ru/create/456"},
    )
    restored = community_drafts._read_state()
    assert restored["vc_ru:post-123"]["status"] == "preparing"
    assert restored["pikabu:post-456"]["status"] == "prepared"


def test_pikabu_scheduler_respects_hour_gap_creation_day_and_pending_limit():
    from datetime import UTC, datetime, timedelta

    now = datetime(2026, 11, 3, 8, 0, tzinfo=UTC)
    first = community_drafts.plan_pikabu_schedule(now=now, entries={}, timezone_name="UTC")
    assert first == datetime(2026, 11, 3, 9, 0, tzinfo=UTC)

    entries = {"pikabu:one": {
        "status": "scheduled",
        "created_at": datetime(2026, 11, 3, 7, 0, tzinfo=UTC).isoformat(),
        "scheduled_at": datetime(2026, 11, 3, 10, 30, tzinfo=UTC).isoformat(),
    }}
    second = community_drafts.plan_pikabu_schedule(now=now, entries=entries, timezone_name="UTC")
    assert second == datetime(2026, 11, 4, 9, 0, tzinfo=UTC)

    crowded = {
        f"pikabu:{index}": {
            "status": "scheduled",
            "created_at": now.isoformat(),
            "scheduled_at": (now + timedelta(days=index + 1)).isoformat(),
        }
        for index in range(12)
    }
    with pytest.raises(community_drafts.CommunityDraftError, match="12"):
        community_drafts.plan_pikabu_schedule(now=now, entries=crowded, timezone_name="UTC")


def test_pikabu_tag_validation_requires_two_real_tags_and_limits_tag_length():
    assert community_drafts.normalize_pikabu_tags(["Python", "Programming", "Python"]) == ["Python", "Programming"]
    with pytest.raises(community_drafts.CommunityDraftError, match="от 2 до 20"):
        community_drafts.normalize_pikabu_tags(["Python"])
    with pytest.raises(community_drafts.CommunityDraftError, match="50"):
        community_drafts.normalize_pikabu_tags(["x" * 51, "Python"])



def test_pikabu_changed_material_cannot_duplicate_an_existing_scheduled_item(monkeypatch):
    import asyncio
    from types import SimpleNamespace

    from tgfarm import browser_auth
    from tgfarm import community_targets

    # Load browser_auth before this test temporarily overrides the settings
    # accessor for the publisher. Otherwise the lazy import can cache the fake
    # SimpleNamespace accessor for later tests in this process.
    browser_auth.get_settings()

    public_id = "pikabu_revision_123"
    async def selected_target(*_args, **_kwargs):
        return {
            "ok": True,
            "selected": {
                "url": "https://pikabu.ru/community/technology",
                "name": "Технологии",
            },
            "tags": ["Python", "Programming"],
        }

    monkeypatch.setattr(
        community_targets,
        "recommend_automatic_pikabu_target",
        selected_target,
    )
    monkeypatch.setattr(
        "tgfarm.core.settings.get_settings",
        lambda: SimpleNamespace(tz="UTC"),
    )
    monkeypatch.setattr(
        community_drafts,
        "_read_state",
        lambda: {
            f"pikabu:{public_id}": {
                "status": "scheduled",
                "fingerprint": "old-version-fingerprint",
                "scheduled_at": "2026-11-04T12:00:00+00:00",
                "target_url": "https://pikabu.ru/community/technology",
            }
        },
    )
    monkeypatch.setattr(
        community_drafts,
        "_write_state_entry",
        lambda *_args, **_kwargs: pytest.fail("must not replace the existing scheduled entry"),
    )

    with pytest.raises(community_drafts.CommunityDraftError, match="уже есть отложенная публикация"):
        asyncio.run(
            community_drafts.publish_pikabu_scheduled(
                public_id,
                title="A revised Python guide",
                body="A changed article body about Python programming.",
            )
        )


def _vc_plan():
    return {
        "platform": "vc_ru",
        "candidates": [{
            "recommended": True, "rules_available": True, "blockers": [],
            "url": "https://vc.ru/technology", "name": "Технологии",
            "slug": "technology", "path": "/technology",
        }],
        "rules_source": "https://vc.ru/rules",
        "auto_publish_supported": True,
        "policy_verdict": {"allow_publish": True, "status": "ok", "reason": "", "blockers": []},
    }


def test_vc_ru_publish_skips_when_rules_proof_missing(monkeypatch):
    import asyncio

    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _vc_plan()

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

    result = asyncio.run(community_drafts.publish_vc_ru(
        "vc_post_1", title="Заголовок статьи", body="Текст статьи о технологиях и бизнесе.",
    ))
    assert result["ok"] is False
    assert result["status"] == "skipped"
    assert not any(v.get("status") == "submitting" for _, v in writes)


def test_vc_ru_publish_requires_verified_session(monkeypatch):
    import asyncio

    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _vc_plan()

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
        asyncio.run(community_drafts.publish_vc_ru(
            "vc_post_1", title="Заголовок статьи", body="Текст статьи о технологиях и бизнесе.",
        ))


def test_vc_ru_changed_material_cannot_duplicate_published(monkeypatch):
    import asyncio

    from tgfarm import community_targets

    async def plan(*_args, **_kwargs):
        return _vc_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_drafts, "_read_state",
        lambda: {"vc_ru:vc_post_1": {
            "status": "published", "fingerprint": "old-version-fingerprint",
            "url": "https://vc.ru/technology/123-old",
        }},
    )
    monkeypatch.setattr(
        community_drafts, "_write_state_entry",
        lambda *_a, **_k: pytest.fail("must not replace the existing published entry"),
    )

    with pytest.raises(community_drafts.CommunityDraftError, match="уже есть опубликованная"):
        asyncio.run(community_drafts.publish_vc_ru(
            "vc_post_1", title="Совершенно другой заголовок", body="Другой текст статьи.",
        ))


def test_vc_ru_same_material_already_published_is_idempotent(monkeypatch):
    import asyncio

    from tgfarm import community_targets

    title = "Заголовок статьи"
    body = "Текст статьи о технологиях и бизнесе."
    fingerprint = community_drafts._fingerprint("vc_ru", title, body, [])

    async def plan(*_args, **_kwargs):
        return _vc_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_drafts, "_read_state",
        lambda: {"vc_ru:vc_post_1": {
            "status": "published", "fingerprint": fingerprint,
            "url": "https://vc.ru/technology/123-story",
        }},
    )
    monkeypatch.setattr(
        community_drafts, "_write_state_entry",
        lambda *_a, **_k: pytest.fail("idempotent return must not rewrite state"),
    )

    result = asyncio.run(community_drafts.publish_vc_ru("vc_post_1", title=title, body=body))
    assert result["ok"] is True
    assert result["status"] == "published"
    assert result["url"] == "https://vc.ru/technology/123-story"


def test_vc_ru_adapter_skips_when_not_configured(monkeypatch):
    import asyncio

    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth.adapters import VcRuAdapter

    monkeypatch.setattr(VcRuAdapter, "configured", lambda _self: False)
    payload = CrosspostPayload(
        platform="vc_ru", title="Заголовок", text="Текст", meta={"post_public_id": "vc_post_1"},
    )
    result = asyncio.run(VcRuAdapter().publish(payload))
    assert result.status == "skipped"


def test_vc_ru_adapter_maps_confirmed_publication_to_posted(monkeypatch):
    import asyncio

    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth import adapters

    monkeypatch.setattr(adapters.VcRuAdapter, "configured", lambda _self: True)

    async def fake_publish(*_a, **_k):
        return {"ok": True, "status": "published", "url": "https://vc.ru/technology/123-story",
                "target_name": "Технологии", "detail": "Статья опубликована."}

    monkeypatch.setattr("tgfarm.community_drafts.publish_vc_ru", fake_publish)
    payload = CrosspostPayload(
        platform="vc_ru", title="Заголовок", text="Текст", meta={"post_public_id": "vc_post_1"},
    )
    result = asyncio.run(adapters.VcRuAdapter().publish(payload))
    assert result.status == "posted"
    assert result.url == "https://vc.ru/technology/123-story"


def test_vc_ru_adapter_maps_unknown_outcome_without_retry(monkeypatch):
    import asyncio

    from tgfarm.core.schemas import CrosspostPayload
    from tgfarm.s9_growth import adapters

    monkeypatch.setattr(adapters.VcRuAdapter, "configured", lambda _self: True)

    async def fake_publish(*_a, **_k):
        return {"ok": False, "status": "unknown", "detail": "Подтверждение не получено."}

    monkeypatch.setattr("tgfarm.community_drafts.publish_vc_ru", fake_publish)
    payload = CrosspostPayload(
        platform="vc_ru", title="Заголовок", text="Текст", meta={"post_public_id": "vc_post_1"},
    )
    result = asyncio.run(adapters.VcRuAdapter().publish(payload))
    assert result.status == "unknown"


def test_vc_article_url_rejects_editor_route_and_accepts_public_article():
    assert community_drafts._vc_article_url("https://vc.ru/editor/123-draft") is None
    assert community_drafts._vc_article_url("https://vc.ru/technology/123-story") == (
        "https://vc.ru/technology/123-story"
    )


def test_vc_ru_does_not_reuse_editor_url_as_published_state_or_replay(monkeypatch):
    import asyncio

    from tgfarm import browser_auth
    from tgfarm import community_targets

    title = "Заголовок статьи"
    body = "Текст статьи о технологиях и бизнесе."

    async def plan(*_args, **_kwargs):
        return _vc_plan()

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    state = {"vc_ru:vc_post_1": {
            "status": "published",
            "fingerprint": community_drafts._fingerprint("vc_ru", title, body, []),
            "url": "https://vc.ru/editor/123-draft",
        }}
    monkeypatch.setattr(community_drafts, "_read_state", lambda: state.copy())
    writes = []

    def write_state(key, value):
        state[key] = value.copy()
        writes.append(value.copy())

    monkeypatch.setattr(
        community_drafts, "_write_state_entry", write_state,
    )

    launches = []

    async def fail_if_browser_launches(*_args, **_kwargs):
        launches.append(True)
        raise AssertionError("ambiguous VC.ru publication must not be replayed")

    monkeypatch.setattr(browser_auth, "_launch_context", fail_if_browser_launches)

    result = asyncio.run(community_drafts.publish_vc_ru("vc_post_1", title=title, body=body))
    replay = asyncio.run(community_drafts.publish_vc_ru("vc_post_1", title=title, body=body))

    assert result["ok"] is False
    assert result["status"] == "unknown"
    assert result["url"] is None
    assert writes[-1]["status"] == "unknown"
    assert writes[-1]["url"] is None
    assert replay["ok"] is False
    assert replay["status"] == "unknown"
    assert replay["url"] is None
    assert state["vc_ru:vc_post_1"]["status"] == "unknown"
    assert len(writes) == 1
    assert launches == []


def test_vc_ru_editor_url_after_submit_is_unknown_without_public_url(monkeypatch):
    import asyncio
    import re
    import sys
    import types

    from tgfarm import community_targets

    class FakeLocator:
        def __init__(self, page, selector=""):
            self.page = page
            self.selector = selector
            self.last = self

        async def count(self):
            if self.selector == "publish":
                return 1
            return 0

        async def is_visible(self):
            return True

        async def click(self, **_kwargs):
            self.page.url = "https://vc.ru/editor/123-draft"

        async def inner_text(self):
            return ""

        async def all_inner_texts(self):
            return []

    class FakePage:
        def __init__(self):
            self.url = ""

        def is_closed(self):
            return False

        async def goto(self, url, **_kwargs):
            self.url = url

        def locator(self, selector):
            return FakeLocator(self, selector)

        def get_by_role(self, role, *, name):
            assert role == "button"
            if isinstance(name, re.Pattern) and name.pattern == "^опубликовать$":
                return FakeLocator(self, "publish")
            return FakeLocator(self, "confirm")

        async def wait_for_timeout(self, _milliseconds):
            return None

    class FakeContext:
        def __init__(self, page):
            self.pages = [page]

        async def close(self):
            return None

    class FakePlaywright:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *_args):
            return None

    page = FakePage()
    context = FakeContext(page)
    package = types.ModuleType("playwright")
    package.__path__ = []
    api = types.ModuleType("playwright.async_api")
    api.async_playwright = FakePlaywright
    package.async_api = api
    monkeypatch.setitem(sys.modules, "playwright", package)
    monkeypatch.setitem(sys.modules, "playwright.async_api", api)

    async def plan(*_args, **_kwargs):
        return _vc_plan()

    async def launch_context(*_args, **_kwargs):
        return context

    async def click_editor_entry(current_page, _platform):
        current_page.url = "https://vc.ru/editor/123-draft"

    async def fill_editor_fields(*_args, **_kwargs):
        return None

    monkeypatch.setattr(community_targets, "recommend_community_target", plan)
    monkeypatch.setattr(
        community_targets,
        "check_destination_rules_proof",
        lambda *_args, **_kwargs: {"publishable": True, "proof": {"verified": True}},
    )
    monkeypatch.setattr("tgfarm.browser_auth._launch_context", launch_context)
    monkeypatch.setattr(
        "tgfarm.browser_auth.browser_session_status",
        lambda _platform: {"verified": True, "profile_saved": True},
    )
    monkeypatch.setattr(community_drafts, "_click_editor_entry", click_editor_entry)
    monkeypatch.setattr(community_drafts, "_fill_editor_fields", fill_editor_fields)
    monkeypatch.setattr(community_drafts, "_read_state", lambda: {})
    monkeypatch.setattr(community_drafts, "_load_post", lambda _post_id: {"media": []})
    monkeypatch.setattr(community_drafts, "_image_candidates", lambda *_args: [])
    writes = []
    monkeypatch.setattr(
        community_drafts,
        "_write_state_entry",
        lambda _key, value: writes.append(value.copy()),
    )

    result = asyncio.run(community_drafts.publish_vc_ru(
        "vc_post_1", title="Заголовок статьи", body="Текст статьи о технологиях и бизнесе.",
    ))

    assert result["ok"] is False
    assert result["status"] == "unknown"
    assert result["url"] is None
    assert writes[-1]["status"] == "unknown"
    assert "url" not in writes[-1]
