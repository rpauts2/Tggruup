from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from tgfarm.core.schemas import CrosspostPayload


class FakeResponse:
    status_code = 201
    headers = {}

    def __init__(self, payload):
        self.payload = payload

    def json(self):
        return self.payload

    def raise_for_status(self):
        if self.status_code >= 400:
            request = httpx.Request("POST", "https://api.tumblr.com/v2/blog/demo/posts")
            response = httpx.Response(self.status_code, request=request)
            raise httpx.HTTPStatusError("Tumblr HTTP error", request=request, response=response)


class FakeTumblrPublishClient:
    calls = []

    def __init__(self, *args, **kwargs):
        self.kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs, self.kwargs))
        return FakeResponse({"meta": {"status": 201}, "response": {"id": "123456789"}})


@pytest.mark.asyncio
async def test_tumblr_adapter_publishes_native_npf_with_tags_and_source(monkeypatch):
    from tgfarm import tumblr_oauth
    from tgfarm.s9_growth import adapters, tumblr

    FakeTumblrPublishClient.calls = []
    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="refresh-secret",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))
    async def token():
        return "access-secret"
    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(httpx, "AsyncClient", FakeTumblrPublishClient)

    result = await adapters.ADAPTERS["tumblr"].publish(CrosspostPayload(
        platform="tumblr",
        title="A good heading",
        text="First paragraph.\n\nSecond paragraph.\n\nПодробнее: https://example.com/story\n\n#AI #Science",
        link="https://example.com/story",
        hashtags=["AI", "Science"],
    ))

    assert result.status == "posted"
    assert result.remote_id == "123456789"
    assert result.url == "https://demo-blog.tumblr.com/post/123456789"
    url, request, client_kwargs = FakeTumblrPublishClient.calls[0]
    assert url == "https://api.tumblr.com/v2/blog/demo-blog/posts"
    assert client_kwargs["headers"]["Authorization"] == "Bearer access-secret"
    assert client_kwargs["headers"]["User-Agent"] == tumblr_oauth.USER_AGENT
    body = request["json"]
    assert body["state"] == "published"
    assert body["tags"] == "AI, Science"
    assert body["source_url"] == "https://example.com/story"
    assert body["content"] == [
        {"type": "text", "text": "A good heading"},
        {"type": "text", "text": "First paragraph."},
        {"type": "text", "text": "Second paragraph."},
    ]


@pytest.mark.asyncio
async def test_tumblr_adapter_skips_without_credentials(monkeypatch):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="", tumblr_client_secret="", tumblr_blog_identifier="",
        tumblr_access_token="", tumblr_refresh_token="",
    ))
    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="Test", text="Text")
    )
    assert result.status == "skipped"


def test_tumblr_npf_builder_splits_long_paragraphs_into_safe_blocks():
    from tgfarm.s9_growth.tumblr import MAX_BLOCK_CHARS, build_npf_content

    content = build_npf_content("Heading", "A" * (MAX_BLOCK_CHARS + 50))
    assert content[0] == {"type": "text", "text": "Heading"}
    assert all(len(block["text"]) <= MAX_BLOCK_CHARS for block in content)


def test_malformed_source_url_is_dropped_not_raised():
    from tgfarm.s9_growth.tumblr import _valid_http_url

    for bad in ("http://[bad", "https://[::1", "http://", "://nope", "ftp://x.invalid/a"):
        assert _valid_http_url(bad) == "", bad
    assert _valid_http_url("https://site.invalid/a") == "https://site.invalid/a"
    assert _valid_http_url("  https://site.invalid/a  ") == "https://site.invalid/a"
    assert _valid_http_url("https://user:pass@site.invalid/a") == ""


@pytest.mark.asyncio
async def test_publish_survives_a_malformed_link(monkeypatch):
    from tgfarm.s9_growth import adapters, tumblr

    FakeTumblrPublishClient.calls = []
    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))

    async def token():
        return "access-secret"

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", FakeTumblrPublishClient)
    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body", link="http://[bad")
    )
    assert result.status == "posted", result
    assert FakeTumblrPublishClient.calls, "the malformed link must not stop the publication"
    sent = FakeTumblrPublishClient.calls[0][1]["json"]
    assert "source_url" not in sent


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_id",
    [
        [],
        {"nested": "id"},
        "123/456",
        "123?next=456",
        "123#fragment",
        "9" * 21,
        "0",
        -1,
    ],
)
async def test_tumblr_rejects_unsafe_post_ids_without_fabricated_permalink(monkeypatch, response_id):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))

    async def token():
        return "access-secret"

    class UnsafeIdClient(FakeTumblrPublishClient):
        async def post(self, url, **kwargs):
            return FakeResponse({"meta": {"status": 201}, "response": {"id_string": response_id}})

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", UnsafeIdClient)

    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.url is None
    assert result.remote_id is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "blog_url",
    [
        "",
        "http://demo-blog.tumblr.com/",
        "https://other-blog.tumblr.com/",
        "https://demo-blog.tumblr.com/posts/",
        "https://demo-blog.tumblr.com/?x=1",
        "https://demo-blog.tumblr.com/#fragment",
        "https://user:pass@demo-blog.tumblr.com/",
        "https://demo-blog.tumblr.com:8443/",
    ],
)
async def test_tumblr_requires_https_permalink_bound_to_selected_blog(monkeypatch, blog_url):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url=blog_url,
    ))

    async def token():
        return "access-secret"

    class ValidIdClient(FakeTumblrPublishClient):
        async def post(self, url, **kwargs):
            return FakeResponse({"meta": {"status": 201}, "response": {"id_string": "123456789"}})

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", ValidIdClient)

    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456789"
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        [],
        {"meta": {"status": 201}},
        {"meta": {"status": 201}, "response": []},
        {"meta": {"status": 201}, "response": {"id_string": {"id": 123}}},
    ],
)
async def test_tumblr_malformed_success_envelope_is_unknown(monkeypatch, payload):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))

    async def token():
        return "access-secret"

    class MalformedEnvelopeClient(FakeTumblrPublishClient):
        async def post(self, url, **kwargs):
            return FakeResponse(payload)

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", MalformedEnvelopeClient)

    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "meta",
    [
        {},
        {"status": None},
        {"status": False},
        {"status": True},
        {"status": 0},
        {"status": 0.0},
        {"status": -1},
        {"status": 199},
        {"status": 300},
        {"status": "201"},
        {"status": 201.0},
    ],
)
async def test_tumblr_rejects_malformed_meta_status_without_fabricated_success(monkeypatch, meta):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))

    async def token():
        return "access-secret"

    class MalformedStatusClient(FakeTumblrPublishClient):
        async def post(self, url, **kwargs):
            return FakeResponse({"meta": meta, "response": {"id_string": "123456789"}})

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", MalformedStatusClient)

    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456789"
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize("meta_status", [200, 201, 299])
async def test_tumblr_accepts_genuine_integer_2xx_meta_status(monkeypatch, meta_status):
    from tgfarm.s9_growth import adapters, tumblr

    monkeypatch.setattr(tumblr, "get_settings", lambda: SimpleNamespace(
        tumblr_client_id="client-id",
        tumblr_client_secret="client-secret",
        tumblr_blog_identifier="demo-blog",
        tumblr_access_token="access-secret",
        tumblr_refresh_token="",
        tumblr_blog_url="https://demo-blog.tumblr.com/",
    ))

    async def token():
        return "access-secret"

    class ValidStatusClient(FakeTumblrPublishClient):
        async def post(self, url, **kwargs):
            return FakeResponse({
                "meta": {"status": meta_status},
                "response": {"id_string": "123456789"},
            })

    monkeypatch.setattr(tumblr, "get_valid_tumblr_access_token", token)
    monkeypatch.setattr(tumblr.httpx, "AsyncClient", ValidStatusClient)

    result = await adapters.ADAPTERS["tumblr"].publish(
        CrosspostPayload(platform="tumblr", title="T", text="Body")
    )

    assert result.status == "posted"
    assert result.remote_id == "123456789"
    assert result.url == "https://demo-blog.tumblr.com/post/123456789"
