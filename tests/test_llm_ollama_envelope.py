"""Ollama must classify HTTP-200 gateway envelopes before reading message content."""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tgfarm.llm import client as mod
from tgfarm.llm import resilience as res


class _FakeHTTP:
    def __init__(self, responses: list[tuple[int, object, dict[str, str] | None]]) -> None:
        self.responses = responses
        self.index = 0
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        return httpx.Response(200, json={"models": []}, request=httpx.Request("GET", url))

    async def post(self, url, headers=None, json=None):
        status, payload, response_headers = self.responses[min(self.index, len(self.responses) - 1)]
        self.index += 1
        self.calls += 1
        request = httpx.Request("POST", url)
        if isinstance(payload, (dict, list)):
            return httpx.Response(status, json=payload, headers=response_headers, request=request)
        return httpx.Response(status, text=str(payload), headers=response_headers, request=request)


def _provider() -> mod._Ollama:
    return mod._Ollama("http://localhost:11434", "llama3.1", 5.0)


def _client(provider: mod._Ollama) -> mod.LLMClient:
    client = mod.LLMClient.__new__(mod.LLMClient)
    client._settings = mod.get_settings()
    client._providers = [provider]
    client._resolved = None
    return client


def _run_complete(monkeypatch, response: tuple[int, object, dict[str, str] | None]):
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHTTP([response]))
    return asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8))


def test_structured_busy_200_raises_provider_busy_with_body_delay(monkeypatch):
    fake = _FakeHTTP(
        [(200, {"error": {"code": "upstream_busy", "message": "busy", "retry_after_s": 7}}, None)]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(mod.ProviderBusy) as caught:
        asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8))

    assert caught.value.retry_after == 7.0
    assert fake.calls == 1


def test_plain_busy_200_uses_http_retry_after_before_body_or_default(monkeypatch):
    fake = _FakeHTTP(
        [
            (
                200,
                {"message": "The service is busy right now. Please try again in a moment."},
                {"Retry-After": "11"},
            )
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(mod.ProviderBusy) as caught:
        asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8))

    assert caught.value.retry_after == 11.0


def test_outer_obtain_retries_ollama_busy_without_opening_breaker(monkeypatch):
    fake = _FakeHTTP(
        [
            (200, {"error": {"code": "upstream_busy", "message": "busy", "retry_after_s": 3}}, None),
            (200, {"message": {"content": "ok"}}, None),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    slept: list[float] = []

    async def no_sleep(seconds: float):
        slept.append(seconds)

    monkeypatch.setattr(res, "sleep", no_sleep)
    res.reset_resilience_state()

    out = asyncio.run(
        _client(_provider())._obtain("sys", "prompt", json_mode=False, max_tokens=8, model=None)
    )

    assert out["ok"] is True
    assert out["text"] == "ok"
    assert fake.calls == 2
    assert slept == [3.0]
    assert res.BREAKER.retry_in("ollama") == 0.0


def test_normal_ollama_message_is_returned_unchanged(monkeypatch):
    assert _run_complete(monkeypatch, (200, {"message": {"content": "hello"}}, None)) == "hello"


def test_nonbusy_200_error_envelope_is_unavailable(monkeypatch):
    with pytest.raises(mod.ProviderUnavailable) as caught:
        _run_complete(
            monkeypatch,
            (200, {"error": {"code": "invalid_model", "message": "unknown model"}}, None),
        )

    assert "invalid_model" in str(caught.value)
    assert "unknown model" in str(caught.value)


def test_malformed_200_body_is_unavailable_not_key_error(monkeypatch):
    with pytest.raises(mod.ProviderUnavailable) as caught:
        _run_complete(monkeypatch, (200, {"message": {}}, None))

    assert "without content" in str(caught.value)


def test_invalid_200_json_is_unavailable(monkeypatch):
    with pytest.raises(mod.ProviderUnavailable) as caught:
        _run_complete(monkeypatch, (200, "not-json", None))

    assert "malformed 200 JSON" in str(caught.value)


@pytest.mark.parametrize(
    ("status", "expected", "retry_after"),
    [(429, mod.ProviderRateLimited, 60.0), (503, mod.ProviderUnavailable, None)],
)
def test_existing_ollama_status_errors_keep_their_contract(monkeypatch, status, expected, retry_after):
    with pytest.raises(expected) as caught:
        _run_complete(monkeypatch, (status, {"error": "failure"}, None))

    if retry_after is not None:
        assert caught.value.retry_after == retry_after
