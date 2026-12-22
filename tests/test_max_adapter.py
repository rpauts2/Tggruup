from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://max.ru/news/channel/max-message-77", "https://max.ru/news/channel/max-message-77"),
        ("http://max.ru/news/channel/max-message-77", None),
        ("https://platform-api2.max.ru/messages/max-message-77", None),
        ("https://max.ru/", None),
        ("https://max.ru/news/../editor", None),
        ("https://max.ru/news/channel/max-message-77?token=secret", None),
    ],
)
def test_max_material_url_requires_a_public_https_post_path(url, expected):
    from tgfarm.s7_publish import _verified_material_url

    assert _verified_material_url("max", url) == expected


class FakeMAXResponse:
    status_code = 200

    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeMAXClient:
    calls = []
    init_kwargs = {}
    response_payload = {
        "message": {
            "body": {"mid": "max-message-77"},
            "recipient": {"chat_id": 10001, "chat_type": "channel"},
            "url": "https://max.ru/news/channel/max-message-77",
        }
    }

    def __init__(self, *args, **kwargs):
        self.__class__.init_kwargs = kwargs

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.__class__.calls.append((url, kwargs))
        return FakeMAXResponse(self.__class__.response_payload)


def _payload():
    from tgfarm.core.schemas import CrosspostPayload

    return CrosspostPayload(
        platform="max",
        title="MAX publication",
        text="A source-backed message.",
        link=None,
        image_path=None,
        hashtags=[],
        meta={"post_public_id": "max-test-post"},
    )


@pytest.mark.asyncio
async def test_max_adapter_uses_current_messages_endpoint_and_never_puts_token_in_url(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))
    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "posted"
    assert result.remote_id == "max-message-77"
    assert result.url == "https://max.ru/news/channel/max-message-77"
    assert FakeMAXClient.calls[0][0] == "https://platform-api2.max.ru/messages"
    params = FakeMAXClient.calls[0][1]["params"]
    assert params["chat_id"] == "10001"
    assert FakeMAXClient.calls[0][1]["json"]["text"] == "MAX publication\n\nA source-backed message."
    assert FakeMAXClient.init_kwargs["headers"]["Authorization"] == "max-private-token"
    assert "max-private-token" not in FakeMAXClient.calls[0][0]
    assert "max-private-token" not in str(params)


@pytest.mark.parametrize(
    ("recipient", "include_recipient", "expected_status"),
    [
        (None, False, "unknown"),
        (None, True, "unknown"),
        ("10001", True, "unknown"),
        ({}, True, "unknown"),
        ({"chat_id": [], "chat_type": "channel"}, True, "unknown"),
        ({"chat_id": "10002", "chat_type": "channel"}, True, "unknown"),
        ({"chat_id": "10001"}, True, "unknown"),
        ({"chat_id": "10001", "chat_type": None}, True, "unknown"),
        ({"chat_id": "10001", "chat_type": "user"}, True, "unknown"),
        ({"chat_id": "10001", "chat_type": "dialog"}, True, "unknown"),
        ({"chat_id": "10001", "chat_type": "group"}, True, "unknown"),
        ({"chat_id": 10001, "chat_type": "channel"}, True, "posted"),
    ],
    ids=(
        "missing",
        "null",
        "non-object",
        "missing-chat-id",
        "malformed-chat-id",
        "different-channel",
        "missing-chat-type",
        "null-chat-type",
        "user-recipient",
        "dialog-recipient",
        "group-recipient",
        "valid-selected-channel",
    ),
)
@pytest.mark.asyncio
async def test_max_adapter_requires_response_recipient_to_match_selected_channel(
    monkeypatch, recipient, include_recipient, expected_status
):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    message = {
        "body": {"mid": "max-message-77"},
        "url": "https://max.ru/news/channel/max-message-77",
    }
    if include_recipient:
        message["recipient"] = recipient
    FakeMAXClient.response_payload = {"message": message}
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.remote_id == "max-message-77"
    if expected_status == "posted":
        assert result.status == "posted"
        assert result.url == "https://max.ru/news/channel/max-message-77"
    else:
        assert result.status == "unknown"
        assert result.url is None


@pytest.mark.asyncio
async def test_max_adapter_refuses_to_publish_after_target_permission_revocation(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=True,
    ))
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "skipped"
    assert FakeMAXClient.calls == []


@pytest.mark.asyncio
async def test_max_adapter_does_not_claim_posted_without_message_id(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    FakeMAXClient.response_payload = {"message": {"body": {"text": "sent"}}}
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))
    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "unknown"
    assert not result.remote_id


@pytest.mark.asyncio
async def test_max_adapter_keeps_message_id_but_requires_a_public_post_url(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    FakeMAXClient.response_payload = {
        "message": {
            "body": {"mid": "max-message-77"},
            "recipient": {"chat_id": 10001, "chat_type": "channel"},
        }
    }
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "unknown"
    assert result.remote_id == "max-message-77"
    assert result.url is None


@pytest.mark.asyncio
async def test_max_adapter_rejects_a_non_public_url_and_preserves_the_message_id(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    FakeMAXClient.response_payload = {
        "message": {
            "body": {"mid": "max-message-77"},
            "recipient": {"chat_id": 10001, "chat_type": "channel"},
            "url": "https://platform-api2.max.ru/messages/77",
        }
    }
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "unknown"
    assert result.remote_id == "max-message-77"
    assert result.url is None


@pytest.mark.asyncio
async def test_max_adapter_treats_explicit_provider_rejection_as_permanent(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    FakeMAXClient.response_payload = {"success": False, "message": "permission denied"}
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))
    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "permanent"
    assert "rejected" in (result.error or "").lower()


@pytest.mark.asyncio
async def test_max_adapter_refuses_to_send_when_write_permission_is_revoked(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def no_permission(_token, _chat_id):
        raise RuntimeError("MAX permission denied")

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", no_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "permanent"
    assert "write permission" in (result.error or "").lower()
    assert FakeMAXClient.calls == []


@pytest.mark.asyncio
async def test_max_adapter_caps_total_text_not_just_body(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeMAXClient.calls = []
    FakeMAXClient.response_payload = {
        "message": {
            "body": {"mid": "max-message-77"},
            "recipient": {"chat_id": 10001, "chat_type": "channel"},
            "url": "https://max.ru/news/channel/max-message-77",
        }
    }
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def verify_permission(_token, _chat_id):
        return {"id": "10001", "name": "News channel", "role": "admin"}

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", verify_permission)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)
    payload = _payload()
    payload.title = "Title " * 100
    payload.text = "Body " * 1000

    result = await adapters.MaxAdapter().publish(payload)

    assert result.status == "posted"
    assert len(FakeMAXClient.calls[0][1]["json"]["text"]) <= 4000


@pytest.mark.asyncio
async def test_max_adapter_retries_temporary_preflight_outage_without_sending(monkeypatch):
    from tgfarm.s9_growth import adapters
    from tgfarm.max_api import MaxTemporaryError

    FakeMAXClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))

    async def temporary_outage(_token, _chat_id):
        raise MaxTemporaryError("MAX rate limited the permission check")

    monkeypatch.setattr("tgfarm.max_api.select_max_chat", temporary_outage)
    monkeypatch.setattr("httpx.AsyncClient", FakeMAXClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "failed"
    assert result.retry_after_seconds == 60
    assert "temporarily unavailable" in (result.error or "").lower()
    assert FakeMAXClient.calls == []


@pytest.mark.parametrize(
    ("status_code", "retry_after", "expected_delay"),
    [
        (429, "23", 23),
        (429, "0", 0),
        (503, "23", 23),
        (503, "Sat, 12 Dec 2026 20:30:23 GMT", 23),
        (429, "not-a-delay", 60),
        (503, "999999", 86400),
        (503, "Fri, 31 Dec 9999 23:59:59 -2359", 60),
    ],
)
@pytest.mark.asyncio
async def test_max_adapter_uses_preflight_retry_after_header_without_sending(
    monkeypatch, status_code, retry_after, expected_delay
):
    from tgfarm.core import retry_after as retry_after_module
    from tgfarm.s9_growth import adapters

    fixed_now = datetime(2026, 12, 12, 20, 30, tzinfo=UTC)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now if tz is not None else fixed_now.replace(tzinfo=None)

    monkeypatch.setattr(retry_after_module, "datetime", FrozenDateTime)

    class RateLimitedResponse:
        headers = {"Retry-After": retry_after}

        def json(self):
            return {"message": "slow down"}

    RateLimitedResponse.status_code = status_code

    class RateLimitedClient:
        calls = []

        def __init__(self, *args, **kwargs):
            self.kwargs = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def request(self, method, url, **kwargs):
            self.calls.append((method, url, kwargs))
            return RateLimitedResponse()

        async def post(self, *args, **kwargs):
            raise AssertionError("MAX message must not be sent before preflight succeeds")

    RateLimitedClient.calls = []
    monkeypatch.setattr(adapters, "get_settings", lambda: SimpleNamespace(
        max_access_token="max-private-token",
        max_channel_id="10001",
        max_channel_blocked=False,
    ))
    monkeypatch.setattr("httpx.AsyncClient", RateLimitedClient)

    result = await adapters.MaxAdapter().publish(_payload())

    assert result.status == "failed"
    assert result.retry_after_seconds == expected_delay
    assert len(RateLimitedClient.calls) == 1
    assert RateLimitedClient.calls[0][0] == "GET"


def test_retry_after_shared_parser_handles_http_dates_with_a_fixed_clock():
    from tgfarm.core.retry_after import retry_after_seconds_from_headers

    now = datetime(2026, 12, 12, 20, 30, tzinfo=UTC)
    assert retry_after_seconds_from_headers(
        {"Retry-After": "Sat, 12 Dec 2026 20:30:23 GMT"}, now=now
    ) == 23
    assert retry_after_seconds_from_headers(
        {"Retry-After": "Sat, 12 Dec 2026 20:29:59 GMT"}, now=now
    ) == 0
    assert retry_after_seconds_from_headers(
        {"Retry-After": "Mon, 14 Dec 2026 20:30:00 GMT"}, now=now
    ) == 86400


def test_retry_after_shared_parser_rejects_date_conversion_overflow():
    from tgfarm.core.retry_after import retry_after_seconds_from_headers

    assert retry_after_seconds_from_headers(
        {"Retry-After": "Fri, 31 Dec 9999 23:59:59 -2359"},
        now=datetime(2026, 12, 12, 20, 30, tzinfo=UTC),
    ) is None
