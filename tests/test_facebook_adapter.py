from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from tgfarm.core.schemas import CrosspostPayload


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code
        self.headers = {}

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://graph.facebook.com/v26.0/test")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("Graph API rejected request", request=request, response=response)


class FakeFacebookClient:
    calls = []
    post_payloads = {
        "feed": {"id": "123456789012345_123"},
        "photos": {"id": "987654321012345", "post_id": "123456789012345_456"},
        "videos": {"id": "987654321012345"},
    }
    get_payload = {"id": "987654321012345", "status": {"video_status": "ready"}}

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append(("POST", url, kwargs))
        for key in ("feed", "photos", "videos"):
            if url.endswith(f"/{key}"):
                return FakeResponse(self.post_payloads[key])
        raise AssertionError("unexpected Facebook POST " + url)

    async def get(self, url, **kwargs):
        self.calls.append(("GET", url, kwargs))
        if url.endswith("/987654321012345"):
            return FakeResponse(self.get_payload)
        raise AssertionError("unexpected Facebook GET " + url)


def _settings():
    return SimpleNamespace(
        facebook_page_id="123456789012345",
        facebook_page_access_token="saved-page-token",
    )


def _configure_adapter(monkeypatch, *, post_payloads=None, get_payload=None):
    from tgfarm import facebook_oauth
    from tgfarm.s9_growth import facebook

    FakeFacebookClient.calls = []
    monkeypatch.setattr(facebook, "get_settings", _settings)
    if post_payloads is not None:
        monkeypatch.setattr(FakeFacebookClient, "post_payloads", post_payloads)
    if get_payload is not None:
        monkeypatch.setattr(FakeFacebookClient, "get_payload", get_payload)

    async def get_token():
        return "page-access-token"

    async def signed_url(path, post_public_id, kind="article_image"):
        return "https://farm.example/signed-media.bin"

    monkeypatch.setattr(facebook_oauth, "get_valid_facebook_page_token", get_token)
    monkeypatch.setattr(
        facebook.FacebookPageAdapter,
        "_prepare_image_url",
        lambda self, *args: signed_url(*args),
    )
    monkeypatch.setattr(
        facebook.FacebookPageAdapter,
        "_prepare_video_url",
        lambda self, *args: signed_url(*args),
    )
    monkeypatch.setattr(httpx, "AsyncClient", FakeFacebookClient)
    return facebook.FacebookPageAdapter()


@pytest.mark.asyncio
async def test_facebook_adapter_publishes_page_feed_post(monkeypatch):
    from tgfarm import facebook_oauth
    from tgfarm.s9_growth import facebook

    FakeFacebookClient.calls = []
    monkeypatch.setattr(facebook, "get_settings", _settings)

    async def get_token():
        return "page-access-token"

    monkeypatch.setattr(facebook_oauth, "get_valid_facebook_page_token", get_token)
    monkeypatch.setattr(httpx, "AsyncClient", FakeFacebookClient)

    result = await facebook.FacebookPageAdapter().publish(CrosspostPayload(
        platform="facebook",
        title="Page update",
        text="A useful factual summary.",
        link="https://example.test/source",
    ))

    assert result.status == "posted"
    assert result.remote_id == "123456789012345_123"
    assert result.url == "https://www.facebook.com/123456789012345_123"
    method, url, kwargs = FakeFacebookClient.calls[0]
    assert method == "POST"
    assert url == "https://graph.facebook.com/v26.0/123456789012345/feed"
    assert kwargs["headers"]["Authorization"] == "Bearer page-access-token"
    assert kwargs["data"] == {
        "message": "Page update\n\nA useful factual summary.",
        "link": "https://example.test/source",
    }


@pytest.mark.asyncio
async def test_facebook_adapter_publishes_photo_from_signed_media_url(monkeypatch):
    from tgfarm import facebook_oauth
    from tgfarm.s9_growth import facebook

    FakeFacebookClient.calls = []
    monkeypatch.setattr(facebook, "get_settings", _settings)

    async def get_token():
        return "page-access-token"

    async def signed_url(path, post_public_id, kind="article_image"):
        return "https://farm.example/signed-photo.jpg"

    monkeypatch.setattr(facebook_oauth, "get_valid_facebook_page_token", get_token)
    monkeypatch.setattr(facebook.FacebookPageAdapter, "_prepare_image_url", lambda self, *args: signed_url(*args))
    monkeypatch.setattr(httpx, "AsyncClient", FakeFacebookClient)

    result = await facebook.FacebookPageAdapter().publish(CrosspostPayload(
        platform="facebook",
        title="Photo update",
        text="A useful caption",
        image_path="/media/cover.png",
        meta={"post_public_id": "post-1"},
    ))

    assert result.status == "posted"
    assert result.remote_id == "123456789012345_456"
    assert result.url == "https://www.facebook.com/123456789012345_456"
    method, url, kwargs = FakeFacebookClient.calls[0]
    assert method == "POST"
    assert url.endswith("/123456789012345/photos")
    assert kwargs["data"]["url"] == "https://farm.example/signed-photo.jpg"
    assert kwargs["data"]["caption"] == "Photo update\n\nA useful caption"
    assert kwargs["data"]["published"] == "true"


@pytest.mark.asyncio
async def test_facebook_adapter_publishes_video_only_after_graph_reports_ready(monkeypatch):
    from tgfarm import facebook_oauth
    from tgfarm.s9_growth import facebook

    FakeFacebookClient.calls = []
    monkeypatch.setattr(facebook, "get_settings", _settings)

    async def get_token():
        return "page-access-token"

    async def signed_url(path, post_public_id, kind="article_image"):
        return "https://farm.example/signed-video.mp4"

    monkeypatch.setattr(facebook_oauth, "get_valid_facebook_page_token", get_token)
    monkeypatch.setattr(facebook.FacebookPageAdapter, "_prepare_video_url", lambda self, *args: signed_url(*args))
    monkeypatch.setattr(facebook, "POLL_ATTEMPTS", 1)
    monkeypatch.setattr(httpx, "AsyncClient", FakeFacebookClient)

    result = await facebook.FacebookPageAdapter().publish(CrosspostPayload(
        platform="facebook",
        title="Video update",
        text="A short explainer",
        video_path="/media/short.mp4",
        meta={"post_public_id": "post-2"},
    ))

    assert result.status == "posted"
    assert result.remote_id == "987654321012345"
    assert result.url == "https://www.facebook.com/123456789012345/videos/987654321012345/"
    post = next(call for call in FakeFacebookClient.calls if call[0] == "POST")
    check = next(call for call in FakeFacebookClient.calls if call[0] == "GET")
    assert post[1].endswith("/123456789012345/videos")
    assert post[2]["data"]["file_url"] == "https://farm.example/signed-video.mp4"
    assert post[2]["data"]["published"] == "true"
    assert check[1].endswith("/987654321012345")
    assert check[2]["params"] == {"fields": "status"}


def test_facebook_adapter_requires_a_page_token_and_numeric_page_id(monkeypatch):
    from tgfarm.s9_growth.facebook import FacebookPageAdapter

    monkeypatch.setattr(
        "tgfarm.s9_growth.facebook.get_settings",
        lambda: SimpleNamespace(facebook_page_id="not-a-page", facebook_page_access_token=""),
    )
    assert FacebookPageAdapter().configured() is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "raw_id",
    [
        "otherpage_123",
        "123456789012345_",
        "123456789012345_abc",
        "123456789012345_1/evil",
    ],
)
async def test_facebook_feed_rejects_unsafe_or_non_page_owned_post_ids(monkeypatch, raw_id):
    adapter = _configure_adapter(
        monkeypatch,
        post_payloads={"feed": {"id": raw_id}, "photos": {}, "videos": {}},
    )

    result = await adapter.publish(CrosspostPayload(
        platform="facebook", title="Page update", text="Body"
    ))

    assert result.status == "unknown"
    assert result.remote_id == raw_id
    assert result.url is None


@pytest.mark.asyncio
async def test_facebook_feed_missing_id_is_unknown_without_public_url(monkeypatch):
    adapter = _configure_adapter(
        monkeypatch,
        post_payloads={"feed": {}, "photos": {}, "videos": {}},
    )

    result = await adapter.publish(CrosspostPayload(
        platform="facebook", title="Page update", text="Body"
    ))

    assert result.status == "unknown"
    assert result.remote_id is None
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "photo_payload",
    [
        {"id": "987654321012345"},
        {"id": "987654321012345", "post_id": "999999999999999_456"},
        {"id": "987654321012345", "post_id": "123456789012345_abc"},
    ],
)
async def test_facebook_photo_requires_page_owned_post_id(monkeypatch, photo_payload):
    adapter = _configure_adapter(
        monkeypatch,
        post_payloads={"feed": {}, "photos": photo_payload, "videos": {}},
    )

    result = await adapter.publish(CrosspostPayload(
        platform="facebook",
        title="Photo update",
        text="Caption",
        image_path="/media/cover.png",
        meta={"post_public_id": "post-1"},
    ))

    assert result.status == "unknown"
    expected_remote_id = photo_payload.get("post_id") or photo_payload["id"]
    assert result.remote_id == expected_remote_id
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("raw_video_id", [None, "video-123", "123/evil", "123_456"])
async def test_facebook_video_rejects_unsafe_id_before_status_lookup(monkeypatch, raw_video_id):
    adapter = _configure_adapter(
        monkeypatch,
        post_payloads={"feed": {}, "photos": {}, "videos": {"id": raw_video_id}},
        get_payload={"id": raw_video_id, "status": {"video_status": "ready"}},
    )
    monkeypatch.setattr("tgfarm.s9_growth.facebook.POLL_ATTEMPTS", 1)

    result = await adapter.publish(CrosspostPayload(
        platform="facebook",
        title="Video update",
        text="Caption",
        video_path="/media/video.mp4",
        meta={"post_public_id": "post-2"},
    ))

    assert result.status == "unknown"
    assert result.remote_id == (raw_video_id or None)
    assert result.url is None
    assert not any(call[0] == "GET" for call in FakeFacebookClient.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("lookup_id", [None, "987654321012346"])
async def test_facebook_video_requires_matching_status_identity(monkeypatch, lookup_id):
    get_payload = {"status": {"video_status": "ready"}}
    if lookup_id is not None:
        get_payload["id"] = lookup_id
    adapter = _configure_adapter(monkeypatch, get_payload=get_payload)
    monkeypatch.setattr("tgfarm.s9_growth.facebook.POLL_ATTEMPTS", 1)

    result = await adapter.publish(CrosspostPayload(
        platform="facebook",
        title="Video update",
        text="Caption",
        video_path="/media/video.mp4",
        meta={"post_public_id": "post-2"},
    ))

    assert result.status == "unknown"
    assert result.remote_id == "987654321012345"
    assert result.url is None
