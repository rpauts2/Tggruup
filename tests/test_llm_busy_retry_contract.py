"""Busy HTTP-200 envelopes retry with the gateway's body delay and wording."""

from __future__ import annotations

import asyncio

import httpx

from tgfarm.llm import client as mod
from tgfarm.llm import resilience as res


class _FakeHTTP:
    def __init__(self, responses: list[dict]) -> None:
        self.responses = responses
        self.index = 0
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        payload = self.responses[min(self.index, len(self.responses) - 1)]
        self.index += 1
        self.calls += 1
        return httpx.Response(200, json=payload, request=httpx.Request("POST", url))


def _provider() -> mod._OpenAI:
    return mod._OpenAI(
        api_key="k", model="only:free", timeout=5.0, base_url="https://example.org/v1"
    )


def _client(provider: mod._OpenAI) -> mod.LLMClient:
    client = mod.LLMClient.__new__(mod.LLMClient)
    client._settings = mod.get_settings()
    client._providers = [provider]
    client._resolved = None
    return client


def test_body_retry_after_s_is_exposed_by_busy_envelope():
    exc = mod._envelope_failure(
        "upstream_busy", "busy", mod._envelope_retry_after(
            {"error": {"retry_after_s": 7}}
        )
    )

    assert isinstance(exc, mod.ProviderBusy)
    assert exc.retry_after == 7.0


def test_plain_busy_message_is_classified_as_retryable():
    assert mod._is_busy_signal(
        "error", "The service is busy right now. Please try again in a moment."
    ) is True
    assert mod._envelope_error(
        {"message": "The service is busy right now. Please try again in a moment."}
    ) == ("busy", "The service is busy right now. Please try again in a moment.")


def test_outer_loop_honours_body_delay_and_retries_plain_busy_message(monkeypatch):
    fake = _FakeHTTP([
        {
            "error": {
                "message": "The service is busy right now. Please try again in a moment.",
                "retry_after_s": 7,
            }
        },
        {"choices": [{"message": {"content": "ok"}}]},
    ])
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    slept: list[float] = []

    async def no_sleep(seconds: float):
        slept.append(seconds)

    monkeypatch.setattr(res, "sleep", no_sleep)
    res.reset_resilience_state()

    out = asyncio.run(
        _client(_provider())._obtain(
            "sys", "p", json_mode=False, max_tokens=8, model=None
        )
    )

    assert out["ok"] is True
    assert out["text"] == "ok"
    assert fake.calls == 2
    assert slept == [7.0]
