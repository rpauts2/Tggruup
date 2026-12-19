from __future__ import annotations

from types import SimpleNamespace

import pytest

from tgfarm import tg_sync
from tgfarm.core.errors import ProviderRateLimited, ProviderUnavailable


class _Response:
    status_code = 200
    headers: dict[str, str] = {}

    def __init__(self, payload):
        self._payload = payload
        self.text = str(payload)

    def json(self):
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def get(self, *args, **kwargs):
        return _Response(self.responses.pop(0))


def _httpx(monkeypatch, responses):
    import sys

    monkeypatch.setitem(sys.modules, "httpx", SimpleNamespace(AsyncClient=lambda **kwargs: _Client(responses)))


def _settings(monkeypatch):
    monkeypatch.setattr(
        "tgfarm.core.settings.get_settings",
        lambda: SimpleNamespace(telegram_bot_token="secret-token", channel_ids=[-100123]),
    )


def test_getme_http_200_error_envelope_is_typed_and_never_caches_zero(monkeypatch):
    tg_sync._bot_id_cache = None
    _settings(monkeypatch)
    _httpx(
        monkeypatch,
        [{
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests: retry later",
            "parameters": {"retry_after": 7},
        }],
    )

    with pytest.raises(ProviderRateLimited) as caught:
        import asyncio
        asyncio.run(tg_sync._bot_id("secret-token"))

    assert caught.value.retry_after == 7
    assert tg_sync._bot_id_cache is None


def test_getme_malformed_200_response_fails_closed(monkeypatch):
    tg_sync._bot_id_cache = None
    _settings(monkeypatch)
    _httpx(monkeypatch, [{"ok": True}])

    with pytest.raises(ProviderUnavailable, match="getMe"):
        import asyncio
        asyncio.run(tg_sync._bot_id("secret-token"))

    assert tg_sync._bot_id_cache is None


def test_getchatmember_http_200_error_does_not_mark_channel_not_admin(monkeypatch):
    tg_sync._bot_id_cache = 42
    _settings(monkeypatch)
    _httpx(
        monkeypatch,
        [{
            "ok": False,
            "error_code": 429,
            "description": "Too Many Requests",
            "parameters": {"retry_after": 9},
        }],
    )

    with pytest.raises(ProviderRateLimited) as caught:
        import asyncio
        asyncio.run(tg_sync._bot_admin_map())

    assert caught.value.retry_after == 9


def test_getme_and_getchatmember_normal_ok_responses_remain_unchanged(monkeypatch):
    tg_sync._bot_id_cache = 42
    _settings(monkeypatch)
    _httpx(monkeypatch, [{"ok": True, "result": {"status": "administrator"}}])

    import asyncio
    assert asyncio.run(tg_sync._bot_admin_map()) == {123: True}


def test_bot_api_error_description_is_redacted_and_typed(monkeypatch):
    tg_sync._bot_id_cache = None
    _settings(monkeypatch)
    _httpx(
        monkeypatch,
        [{
            "ok": False,
            "error_code": 401,
            "description": "Bearer TOPSECRET invalid token",
        }],
    )

    with pytest.raises(ProviderUnavailable) as caught:
        import asyncio
        asyncio.run(tg_sync._bot_id("secret-token"))

    assert "TOPSECRET" not in str(caught.value)
    assert "Bearer TOPSECRET" not in str(caught.value)


def test_non_rate_limited_getchatmember_error_is_unavailable(monkeypatch):
    tg_sync._bot_id_cache = 42
    _settings(monkeypatch)
    _httpx(monkeypatch, [{"ok": False, "error_code": 403, "description": "Forbidden"}])

    with pytest.raises(ProviderUnavailable, match="getChatMember"):
        import asyncio
        asyncio.run(tg_sync._bot_admin_map())
