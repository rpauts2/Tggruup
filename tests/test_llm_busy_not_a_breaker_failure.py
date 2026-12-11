"""Busy is backpressure, not failure: it must not open the circuit breaker.

The breaker opens after `BREAKER_FAILURE_THRESHOLD` consecutive failures and
parks the provider for a cool-off. A gateway that says "service is busy, try
again in a moment" four times in a row is not broken — counting those answers
as failures is how a busy afternoon became a dead stage.
"""

from __future__ import annotations

import asyncio

import httpx

from tgfarm.llm import client as mod
from tgfarm.llm import resilience as res

_BUSY = (200, {"error": {"code": "upstream_busy", "message": "busy"}})
_OK = (200, {"choices": [{"message": {"content": "ok"}}], "usage": {"completion_tokens": 1}})


class _FakeHTTP:
    def __init__(self, responses: list[tuple[int, dict]]) -> None:
        self.responses = responses
        self.i = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        status, payload = self.responses[min(self.i, len(self.responses) - 1)]
        self.i += 1
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))


def _provider() -> mod._OpenAI:
    return mod._OpenAI(
        api_key="k", model="only:free", timeout=5.0, base_url="https://example.org/v1"
    )


def test_repeated_busy_does_not_open_the_breaker(monkeypatch):
    async def no_sleep(_seconds):  # keep the test instant; the wait is not the subject
        return None

    monkeypatch.setattr(res, "sleep", no_sleep)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHTTP([_BUSY]))
    res.reset_resilience_state()

    client = mod.LLMClient.__new__(mod.LLMClient)
    # Drive the real retry loop with the minimum state it needs.
    client._settings = mod.get_settings()
    client._providers = [_provider()]
    client._resolved = None

    for _ in range(res.BREAKER_FAILURE_THRESHOLD + 2):
        asyncio.run(client._obtain("sys", "p", json_mode=False, max_tokens=8, model=None))

    assert res.BREAKER.retry_in("openai") == 0.0, "busy answers must not trip the breaker"
    # The provider itself is not parked either.
    assert client._providers[0]._down == 0.0


def test_one_busy_then_success_is_a_generation(monkeypatch):
    async def no_sleep(_seconds):
        return None

    monkeypatch.setattr(res, "sleep", no_sleep)
    monkeypatch.setattr(httpx, "AsyncClient", _FakeHTTP([_BUSY, _OK]))
    res.reset_resilience_state()

    client = mod.LLMClient.__new__(mod.LLMClient)
    client._settings = mod.get_settings()
    client._providers = [_provider()]
    client._resolved = None

    out = asyncio.run(client._obtain("sys", "p", json_mode=False, max_tokens=8, model=None))

    assert out["ok"] is True
    assert out["text"] == "ok"
