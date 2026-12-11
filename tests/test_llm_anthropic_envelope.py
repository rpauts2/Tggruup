"""The Anthropic branch must not turn a 200 error envelope into empty text.

Same class of defect as `test_llm_busy_envelope.py`, different provider: a
proxied Anthropic endpoint answering 200 with `{"error": ...}` used to yield
`""`, and S4 stores an empty draft as if a model had written it.
"""

from __future__ import annotations

import asyncio

import httpx

from tgfarm.llm import client as mod


class _FakeHTTP:
    def __init__(self, status: int, payload: dict) -> None:
        self.status = status
        self.payload = payload
        self.calls = 0

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        self.calls += 1
        return httpx.Response(
            self.status, json=self.payload, request=httpx.Request("POST", url)
        )


def _provider() -> mod._Anthropic:
    return mod._Anthropic(api_key="k", model="claude-x", timeout=5.0)


def test_busy_envelope_raises_retryable_not_empty_text(monkeypatch):
    fake = _FakeHTTP(
        200, {"error": {"code": "upstream_busy", "message": "service is busy"}}
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    try:
        asyncio.run(_provider().complete("sys", "p", json_mode=False, max_tokens=8))
    except mod.ProviderRateLimited as exc:
        assert 0.0 < exc.retry_after <= 5.0
    else:  # pragma: no cover
        raise AssertionError("a busy envelope must not look like an empty success")


def test_200_without_content_is_unavailable_not_empty(monkeypatch):
    fake = _FakeHTTP(200, {"type": "message", "content": []})
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    try:
        asyncio.run(_provider().complete("sys", "p", json_mode=False, max_tokens=8))
    except mod.ProviderUnavailable as exc:
        assert "without content" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("an empty content list is a failure, not a draft")


def test_normal_message_still_works(monkeypatch):
    fake = _FakeHTTP(
        200,
        {
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"output_tokens": 3},
        },
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    assert asyncio.run(_provider().complete("sys", "p", json_mode=False, max_tokens=8)) == "ok"
