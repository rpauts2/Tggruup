from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient


class _FakeResult:
    def scalar_one_or_none(self) -> int:
        return 7


class _FakeSession:
    def execute(self, _statement):
        return _FakeResult()


@pytest.mark.parametrize(
    ("platform", "publisher_module", "publisher_name", "payload"),
    [
        (
            "tiktok",
            "tgfarm.tiktok_publish",
            "publish_tiktok_video",
            {"caption": "A useful short", "privacy_level": "SELF_ONLY", "consent": True},
        ),
        (
            "douyin",
            "tgfarm.douyin_publish",
            "publish_douyin_video",
            {"caption": "A concise title", "consent": True},
        ),
    ],
)
def test_direct_video_publish_rechecks_platform_switch_after_durable_claim(
    platform,
    publisher_module,
    publisher_name,
    payload,
    monkeypatch,
    tmp_path: Path,
):
    import tgfarm.api as api_module
    from tgfarm import platforms
    from tgfarm.core.apiauth import HEADER, ensure_token
    from tgfarm.core.schemas import CrosspostResult
    from tgfarm.s9_growth import adapters

    enabled = {platform: True}
    claims = []
    journal = []
    video_path = tmp_path / "short.mp4"
    video_path.write_bytes(b"offline-test-video")

    app = api_module.create_app(with_scheduler=False)
    monkeypatch.setattr(api_module, "ensure_bootstrapped", lambda: None)
    monkeypatch.setattr(api_module, "_warm_index", lambda: 0)
    monkeypatch.setattr(api_module, "get_settings", lambda: SimpleNamespace(live=True))
    monkeypatch.setattr(platforms, "is_platform_enabled", lambda platform_id: enabled.get(platform_id, True))
    monkeypatch.setattr(api_module, "_post_detail", lambda _post_id: {"status": "published"})

    @contextmanager
    def fake_session_scope():
        yield _FakeSession()

    monkeypatch.setattr(api_module, "session_scope", fake_session_scope)

    async def inline_io(fn, *args, **kwargs):
        return fn(*args, **kwargs)

    monkeypatch.setattr(api_module, "io", inline_io)
    monkeypatch.setattr(adapters, "primary_video_path", lambda _post_pk: str(video_path))

    def begin_after_claim(post_id, claimed_platform):
        claims.append((post_id, claimed_platform))
        enabled[platform] = False
        return 41

    monkeypatch.setattr(adapters, "begin_crosspost", begin_after_claim)
    monkeypatch.setattr(adapters, "log_result", lambda *args: journal.append(args))
    monkeypatch.setattr(api_module, "_operator", lambda *args, **kwargs: None)

    adapter = adapters.ADAPTERS[platform]
    monkeypatch.setattr(adapter, "configured", lambda: True)

    provider_calls = []

    async def record_provider_call(*args, **kwargs):
        provider_calls.append((args, kwargs))
        return CrosspostResult(platform=platform, status="failed", error="offline test provider")

    module = __import__(publisher_module, fromlist=[publisher_name])
    monkeypatch.setattr(module, publisher_name, record_provider_call)

    with TestClient(app, base_url="http://127.0.0.1") as client:
        response = client.post(
            f"/api/posts/published_post/{platform}/publish",
            json=payload,
            headers={HEADER: ensure_token()},
        )

    assert response.status_code == 409
    assert provider_calls == []
    assert claims == [("published_post", platform)]
    assert len(journal) == 1
    assert journal[0][0] == "published_post"
    assert journal[0][1].platform == platform
    assert journal[0][1].status == "skipped"
    assert journal[0][2] == 41
