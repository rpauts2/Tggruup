from __future__ import annotations

from types import SimpleNamespace

import pytest

from tgfarm.core.schemas import CrosspostPayload


class FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        return None


class FakeClient:
    calls = []
    response_payload = {
        "id": "123456",
        "url": "https://mastodon.example/@demo/123456",
    }

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.response_payload)


async def _publish_mastodon_response(monkeypatch, response_payload, *, instance="https://mastodon.example"):
    import httpx
    from tgfarm.s9_growth import adapters

    FakeClient.calls = []
    FakeClient.response_payload = response_payload
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        mastodon_instance=instance,
        mastodon_access_token="private-token",
    ))
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)
    return await adapters.MastodonAdapter().publish(CrosspostPayload(
        platform="mastodon", title="Hello Mastodon", text="A useful short post"
    ))


@pytest.mark.asyncio
async def test_mastodon_adapter_posts_native_status_with_idempotency_key(monkeypatch):
    import httpx
    from tgfarm.s9_growth import adapters

    FakeClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        mastodon_instance="https://mastodon.example",
        mastodon_access_token="private-token",
    ))
    monkeypatch.setattr(httpx, "AsyncClient", FakeClient)

    result = await adapters.MastodonAdapter().publish(CrosspostPayload(
        platform="mastodon", title="Hello Mastodon", text="A useful short post"
    ))

    assert result.status == "posted"
    assert result.remote_id == "123456"
    assert result.url == "https://mastodon.example/@demo/123456"
    assert len(FakeClient.calls) == 1
    url, kwargs = FakeClient.calls[0]
    assert url == "https://mastodon.example/api/v1/statuses"
    assert kwargs["headers"]["Authorization"] == "Bearer private-token"
    assert kwargs["headers"]["Idempotency-Key"]
    assert kwargs["data"]["status"] == "Hello Mastodon\n\nA useful short post"
    assert "private-token" not in repr(result)


@pytest.mark.asyncio
async def test_mastodon_accepts_integer_status_id_with_matching_url(monkeypatch):
    result = await _publish_mastodon_response(
        monkeypatch, {"id": 123456, "url": "https://mastodon.example/@demo/123456"}
    )

    assert result.status == "posted"
    assert result.remote_id == "123456"
    assert result.url == "https://mastodon.example/@demo/123456"


@pytest.mark.asyncio
async def test_mastodon_adapter_skips_without_oauth_credentials(monkeypatch):
    from tgfarm.s9_growth import adapters

    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        mastodon_instance="", mastodon_access_token=""
    ))
    result = await adapters.MastodonAdapter().publish(CrosspostPayload(
        platform="mastodon", title="Hello", text="Body"
    ))
    assert result.status == "skipped"


@pytest.mark.asyncio
async def test_mastodon_requires_dictionary_response_envelope(monkeypatch):
    result = await _publish_mastodon_response(monkeypatch, [
        {"id": "123456", "url": "https://mastodon.example/@demo/123456"}
    ])

    assert result.status == "unknown"
    assert result.remote_id is None
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_id,url",
    [
        (None, "https://mastodon.example/@demo/123456"),
        ("123456", None),
        ("arbitrary-id", "https://mastodon.example/@demo/arbitrary-id"),
        (True, "https://mastodon.example/@demo/123456"),
        ([], "https://mastodon.example/@demo/123456"),
        ("12/34", "https://mastodon.example/@demo/12/34"),
        ("12?x", "https://mastodon.example/@demo/12?x"),
        ("12#x", "https://mastodon.example/@demo/12#x"),
        ("12 34", "https://mastodon.example/@demo/12%2034"),
        ("12\n34", "https://mastodon.example/@demo/1234"),
        ("x" * 129, "https://mastodon.example/@demo/" + "x" * 129),
    ],
)
async def test_mastodon_rejects_missing_or_unsafe_status_id(monkeypatch, status_id, url):
    result = await _publish_mastodon_response(
        monkeypatch, {"id": status_id, "url": url}
    )

    assert result.status == "unknown"
    assert result.url is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        None,
        "http://mastodon.example/@demo/123456",
        "https://evil.example/@demo/123456",
        "https://mastodon.example.evil.example/@demo/123456",
        "https://mastodon.example:8443/@demo/123456",
        "https://user@mastodon.example/@demo/123456",
        "https://user:secret@mastodon.example/@demo/123456",
        "https://mastodon.example/@demo/123456?",
        "https://mastodon.example/@demo/123456#",
        "https://mastodon.example/@demo/123456?view=1",
        "https://mastodon.example/@demo/123456#comments",
        "https://mastodon.example/@demo/123456/",
        "https://mastodon.example/@demo/654321",
        "https://mastodon.example/@demo/123456\n",
        "https://mastodon.example/@demo/123456 ",
        "https://mastodon.example/",
    ],
)
async def test_mastodon_rejects_url_without_canonical_instance_and_status_evidence(monkeypatch, url):
    result = await _publish_mastodon_response(
        monkeypatch, {"id": "123456", "url": url}
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456"
    assert result.url is None


@pytest.mark.asyncio
async def test_mastodon_accepts_matching_normalized_https_instance_and_status_id(monkeypatch):
    result = await _publish_mastodon_response(
        monkeypatch,
        {"id": "123456", "url": "https://MASTODON.EXAMPLE:443/@demo/123456"},
    )

    assert result.status == "posted"
    assert result.remote_id == "123456"
    assert result.url == "https://MASTODON.EXAMPLE:443/@demo/123456"


@pytest.mark.asyncio
async def test_mastodon_retains_safe_id_for_reconciliation_when_url_is_invalid(monkeypatch):
    result = await _publish_mastodon_response(
        monkeypatch, {"id": "123456", "url": "https://elsewhere.example/@demo/123456"}
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456"
    assert result.url is None


@pytest.mark.asyncio
async def test_mastodon_requires_url_status_path_to_match_response_id(monkeypatch):
    result = await _publish_mastodon_response(
        monkeypatch, {"id": "123456", "url": "https://mastodon.example/@demo/654321"}
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456"
    assert result.url is None
