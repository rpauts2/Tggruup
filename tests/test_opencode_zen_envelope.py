"""OpenCode Zen must classify HTTP-200 error bodies before extraction."""

from __future__ import annotations

import asyncio
import time

import httpx
import pytest

from tgfarm.core.errors import ProviderBusy, ProviderUnavailable
from tgfarm.llm import client as llm_client
from tgfarm.llm import resilience as res
from tgfarm.llm.opencode import OpenCodeZen


class _FakeHTTP:
    def __init__(self, responses: list[tuple[int, dict]]) -> None:
        self.responses = list(responses)
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.calls += 1
        status, payload = self.responses[min(self.calls - 1, len(self.responses) - 1)]
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))


def _provider(model: str = "deepseek-v4-pro") -> OpenCodeZen:
    return OpenCodeZen("sk-test", model, 5.0)


def test_structured_busy_envelope_uses_body_retry_after(monkeypatch):
    fake = _FakeHTTP(
        [
            (
                200,
                {
                    "error": {
                        "code": "upstream_busy",
                        "message": "busy",
                        "retry_after_s": 7,
                    }
                },
            )
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderBusy) as caught:
        asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8))

    assert caught.value.retry_after == 7
    assert fake.calls == 1


def test_plain_busy_wording_is_retryable(monkeypatch):
    fake = _FakeHTTP(
        [(200, {"message": "The service is busy right now. Please try again in a moment."})]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderBusy) as caught:
        asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8))

    assert 0 < caught.value.retry_after <= 5


@pytest.mark.parametrize(
    ("model", "payload"),
    [
        ("deepseek-v4-pro", {"choices": []}),
        ("claude-sonnet-4-6", {"content": []}),
    ],
)
def test_empty_200_body_is_unavailable(monkeypatch, model, payload):
    fake = _FakeHTTP([(200, payload)])
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    with pytest.raises(ProviderUnavailable):
        asyncio.run(
            _provider(model).complete("sys", "prompt", json_mode=False, max_tokens=8)
        )


def test_normal_payload_is_unchanged(monkeypatch):
    fake = _FakeHTTP(
        [(200, {"choices": [{"message": {"content": "ok"}}]})]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    assert asyncio.run(_provider().complete("sys", "prompt", json_mode=False, max_tokens=8)) == "ok"


def test_server_error_keeps_existing_unavailable_contract(monkeypatch):
    fake = _FakeHTTP([(503, {"error": "temporarily unavailable"})])
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    provider = _provider()

    with pytest.raises(ProviderUnavailable):
        asyncio.run(provider.complete("sys", "prompt", json_mode=False, max_tokens=8))

    assert provider._down > time.monotonic()



def test_busy_retries_through_llm_client_without_opening_opencode_breaker(monkeypatch):
    fake = _FakeHTTP(
        [
            (200, {"error": {"code": "upstream_busy", "message": "busy"}}),
            (200, {"choices": [{"message": {"content": "ok"}}]}),
        ]
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    slept: list[float] = []

    async def no_sleep(seconds: float):
        slept.append(seconds)

    monkeypatch.setattr(res, "sleep", no_sleep)
    res.reset_resilience_state()
    provider = _provider()
    provider._resolved_model = provider._model
    client = llm_client.LLMClient.__new__(llm_client.LLMClient)
    client._settings = llm_client.get_settings()
    client._providers = [provider]
    client._resolved = None

    outcome = asyncio.run(
        client._obtain("sys", "prompt", json_mode=False, max_tokens=8, model=None)
    )

    assert outcome["ok"] is True
    assert outcome["text"] == "ok"
    assert fake.calls == 2
    assert slept == [2.0]
    assert res.BREAKER.retry_in(provider.name) == 0.0

