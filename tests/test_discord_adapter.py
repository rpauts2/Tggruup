from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from tgfarm.core.schemas import CrosspostPayload


class FakeResponse:
    status_code = 200
    content = b'{"id":"123456789012345678","guild_id":"223456789012345678","channel_id":"323456789012345678"}'

    def json(self):
        return {
            "id": "123456789012345678",
            "guild_id": "223456789012345678",
            "channel_id": "323456789012345678",
        }

    def raise_for_status(self):
        return None


class FakeDiscordClient:
    calls = []
    response_payload = {
        "id": "123456789012345678",
        "guild_id": "223456789012345678",
        "channel_id": "323456789012345678",
    }

    def __init__(self, *args, **kwargs):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse()


class PayloadDiscordResponse(FakeResponse):
    def json(self):
        return FakeDiscordClient.response_payload


@pytest.mark.asyncio
async def test_discord_adapter_sends_confirmed_message_without_mass_mentions(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeDiscordClient.calls = []
    monkeypatch.setattr(
        adapters,
        "get_settings",
        lambda: SimpleNamespace(
            discord_webhook_url="https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopQRSTUV"
        ),
    )
    monkeypatch.setattr(httpx, "AsyncClient", FakeDiscordClient)

    result = await adapters.ADAPTERS["discord"].publish(CrosspostPayload(
        platform="discord",
        title="TgFarm update",
        text="A useful announcement",
    ))

    assert result.status == "posted"
    assert result.remote_id == "123456789012345678"
    assert result.url == "https://discord.com/channels/223456789012345678/323456789012345678/123456789012345678"
    url, kwargs = FakeDiscordClient.calls[0]
    assert url.startswith("https://discord.com/api/webhooks/")
    assert kwargs["params"] == {"wait": "true"}
    assert kwargs["json"]["content"] == "TgFarm update\n\nA useful announcement"
    assert kwargs["json"]["allowed_mentions"] == {"parse": []}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_id, expected_remote_id",
    [
        (None, None),
        (True, None),
        ({"id": "123456789012345678"}, None),
        (["123456789012345678"], None),
        ("123456789012345678/evil", None),
        ("123456789012345678?next=evil", None),
        ("123456789012345678#fragment", None),
        ("123456789012345678\n", None),
        (0, None),
        ("0", None),
        ("123", "123"),
        ("9" * 23, None),
    ],
)
async def test_discord_rejects_unsafe_message_ids_without_public_url(
    monkeypatch, response_id, expected_remote_id
):
    from tgfarm.s9_growth import adapters

    FakeDiscordClient.calls = []
    FakeDiscordClient.response_payload = {
        "id": response_id,
        "guild_id": "223456789012345678",
        "channel_id": "323456789012345678",
    }
    monkeypatch.setattr(
        adapters,
        "get_settings",
        lambda: SimpleNamespace(
            discord_webhook_url="https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopQRSTUV"
        ),
    )
    monkeypatch.setattr(httpx, "AsyncClient", FakeDiscordClient)
    monkeypatch.setattr(adapters, "DiscordAdapter", adapters.DiscordAdapter)

    class Client(FakeDiscordClient):
        async def post(self, url, **kwargs):
            self.calls.append((url, kwargs))
            return PayloadDiscordResponse()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await adapters.ADAPTERS["discord"].publish(
        CrosspostPayload(platform="discord", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.url is None
    assert result.remote_id == expected_remote_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field, value",
    [
        ("guild_id", None),
        ("guild_id", {"id": "223456789012345678"}),
        ("guild_id", "223456789012345678/evil"),
        ("guild_id", "guild"),
        ("channel_id", None),
        ("channel_id", ["323456789012345678"]),
        ("channel_id", "323456789012345678?next=evil"),
        ("channel_id", "channel"),
    ],
)
async def test_discord_requires_canonical_guild_and_channel_ids_for_posted(
    monkeypatch, field, value
):
    from tgfarm.s9_growth import adapters

    payload = {
        "id": "123456789012345678",
        "guild_id": "223456789012345678",
        "channel_id": "323456789012345678",
    }
    payload[field] = value
    FakeDiscordClient.response_payload = payload
    monkeypatch.setattr(
        adapters,
        "get_settings",
        lambda: SimpleNamespace(
            discord_webhook_url="https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopQRSTUV"
        ),
    )

    class Client(FakeDiscordClient):
        async def post(self, url, **kwargs):
            return PayloadDiscordResponse()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await adapters.ADAPTERS["discord"].publish(
        CrosspostPayload(platform="discord", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.remote_id == "123456789012345678"
    assert result.url is None


@pytest.mark.asyncio
async def test_discord_malformed_success_envelope_is_unknown(monkeypatch):
    from tgfarm.s9_growth import adapters

    FakeDiscordClient.response_payload = ["not-an-object"]
    monkeypatch.setattr(
        adapters,
        "get_settings",
        lambda: SimpleNamespace(
            discord_webhook_url="https://discord.com/api/webhooks/123456789012345678/abcdefghijklmnopQRSTUV"
        ),
    )

    class Client(FakeDiscordClient):
        async def post(self, url, **kwargs):
            return PayloadDiscordResponse()

    monkeypatch.setattr(httpx, "AsyncClient", Client)
    result = await adapters.ADAPTERS["discord"].publish(
        CrosspostPayload(platform="discord", title="T", text="Body")
    )

    assert result.status == "unknown"
    assert result.remote_id is None
    assert result.url is None


def test_discord_adapter_rejects_non_discord_webhook_hosts(monkeypatch):
    from tgfarm.s9_growth.adapters import DiscordAdapter

    monkeypatch.setattr(
        "tgfarm.s9_growth.adapters.get_settings",
        lambda: SimpleNamespace(
            discord_webhook_url="https://attacker.example/api/webhooks/123456789012345678/abcdefghijklmnopQRSTUV"
        ),
    )
    assert DiscordAdapter().configured() is False
