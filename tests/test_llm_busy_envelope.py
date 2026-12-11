"""A 200 whose body is an error envelope is a "busy" signal, not a crash.

Live incident (2026-12-10): the gateway answered

    HTTP/1.1 200 OK
    {"error": {"code": "upstream_busy", "message": "The service is busy right
     now. Please try again in a moment."}}

`_OpenAI.complete` only inspects `status_code`, so a 200 fell through to
`data["choices"]` and raised `KeyError`. Two consequences, both wrong:

* with several candidate models the walk aborted instead of asking the next
  one, so the whole call went offline on the first busy model;
* the failure surfaced as a generic provider error, so the call loop backed
  off instead of retrying in a moment exactly as the gateway asked.

The rule: an error envelope with a busy code becomes `ProviderRateLimited`
with a short `retry_after` (retried inside the call, honouring `Retry-After`),
and the walk moves to the next candidate instead of dying.
"""

from __future__ import annotations

import asyncio

import httpx

from tgfarm.llm import client as mod


class _FakeHTTP:
    """httpx.AsyncClient stand-in that answers per requested model."""

    def __init__(self, responses: dict[str, tuple[int, dict]]) -> None:
        self.responses = responses
        self.calls: list[str] = []

    def __call__(self, *args, **kwargs):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def post(self, url, headers=None, json=None):
        model = str((json or {}).get("model"))
        self.calls.append(model)
        status, payload = self.responses.get(model, (500, {"error": "no fake"}))
        return httpx.Response(status, json=payload, request=httpx.Request("POST", url))


_OK = (200, {"choices": [{"message": {"content": "тест"}}], "usage": {"completion_tokens": 1}})
_BUSY = (
    200,
    {
        "error": {
            "code": "upstream_busy",
            "message": "The service is busy right now. Please try again in a moment.",
        }
    },
)


def _provider(model: str) -> mod._OpenAI:
    return mod._OpenAI(api_key="k", model=model, timeout=5.0, base_url="https://example.org/v1")


def test_busy_envelope_rotates_to_the_next_model(monkeypatch):
    fake = _FakeHTTP({"first:free": _BUSY, "second:free": _OK})
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    out = asyncio.run(
        _provider("first:free,second:free").complete("sys", "p", json_mode=False, max_tokens=8)
    )

    assert out == "тест"
    assert fake.calls == ["first:free", "second:free"]


def test_busy_envelope_does_not_park_the_provider(monkeypatch):
    fake = _FakeHTTP({"first:free": _BUSY, "second:free": _OK})
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    provider = _provider("first:free,second:free")

    asyncio.run(provider.complete("sys", "p", json_mode=False, max_tokens=8))

    # A busy upstream is momentary: the gateway keeps its other models usable.
    assert provider._down == 0.0
    assert "first:free" not in provider._model_cooldown


def test_single_busy_model_asks_for_a_short_retry(monkeypatch):
    fake = _FakeHTTP({"only:free": _BUSY})
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    try:
        asyncio.run(_provider("only:free").complete("sys", "p", json_mode=False, max_tokens=8))
    except mod.ProviderRateLimited as exc:
        # "In a moment", not "in an hour": the outer call loop sleeps this and
        # retries the same model instead of reporting the stage as failed.
        assert 0.0 < exc.retry_after <= 5.0
    else:  # pragma: no cover - the call must not silently succeed
        raise AssertionError("a busy envelope must raise ProviderRateLimited")


def test_non_busy_envelope_rotates_model_without_parking(monkeypatch):
    fake = _FakeHTTP(
        {
            "first:free": (200, {"error": {"code": "model_not_found", "message": "no such model"}}),
            "second:free": _OK,
        }
    )
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    provider = _provider("first:free,second:free")

    out = asyncio.run(provider.complete("sys", "p", json_mode=False, max_tokens=8))

    assert out == "тест"
    assert provider._down == 0.0


def test_200_without_choices_moves_on_instead_of_crashing(monkeypatch):
    fake = _FakeHTTP({"first:free": (200, {"unexpected": "shape"}), "second:free": _OK})
    monkeypatch.setattr(httpx, "AsyncClient", fake)

    out = asyncio.run(
        _provider("first:free,second:free").complete("sys", "p", json_mode=False, max_tokens=8)
    )

    assert out == "тест"
    assert fake.calls == ["first:free", "second:free"]


def test_busy_envelope_is_counted_separately(monkeypatch):
    fake = _FakeHTTP({"first:free": _BUSY, "second:free": _OK})
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    # Counters are process-global and other tests in the run touch them, so
    # measure the delta this call is responsible for rather than the total.
    before_busy = mod.get_stats().get("openai", {}).get("envelope_busy", 0.0)
    before_errors = mod.get_stats().get("openai", {}).get("errors", 0.0)

    asyncio.run(_provider("first:free,second:free").complete("sys", "p", json_mode=False, max_tokens=8))

    stats = mod.get_stats()["openai"]
    assert stats["envelope_busy"] - before_busy == 1.0
    # No `errors` counter is written at all: the busy body never reached the
    # generic exception branch, which is the point of handling it explicitly.
    assert stats.get("errors", 0.0) - before_errors == 0.0
