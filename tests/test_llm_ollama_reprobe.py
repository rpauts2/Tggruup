"""A failed Ollama probe is remembered for a while, not for the life of the process.

``_Ollama.available()`` used to latch ``False`` on the first refused connection,
so a local server started after the farm was never reached again without a
restart — the one place in the chain where a single failure really was permanent.
"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from tgfarm.llm import client as mod
from tgfarm.llm import resilience as res


class _FakeHTTP:
    """``httpx.AsyncClient`` stand-in for the one ``GET /api/tags`` probe."""

    def __init__(self) -> None:
        self.up = False
        self.probes = 0

    def __call__(self, *args, **kwargs):  # replaces the class itself
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url):
        self.probes += 1
        if not self.up:
            raise OSError("connection refused")
        return httpx.Response(200, request=httpx.Request("GET", url))


@pytest.fixture
def clock(monkeypatch):
    now = {"t": 1000.0}
    monkeypatch.setattr(res, "_clock", lambda: now["t"])
    return now


def _available(provider: mod._Ollama) -> bool:
    return asyncio.run(provider.available())


def test_provider_started_later_is_reached_without_a_restart(monkeypatch, clock):
    fake = _FakeHTTP()
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    provider = mod._Ollama("http://localhost:11434", "llama3.1", 5.0)

    assert _available(provider) is False  # Ollama is not running yet
    assert _available(provider) is False  # inside the remembered window
    assert fake.probes == 1  # ...so the dead server is not asked again

    clock["t"] += mod.OLLAMA_REPROBE_S + 1
    fake.up = True  # the operator started Ollama while the farm kept running
    assert _available(provider) is True
    assert fake.probes == 2


def test_ready_provider_still_answers_a_live_check(monkeypatch, clock):
    fake = _FakeHTTP()
    fake.up = True
    monkeypatch.setattr(httpx, "AsyncClient", fake)
    provider = mod._Ollama("http://localhost:11434", "llama3.1", 5.0)

    assert _available(provider) is True
    fake.up = False
    assert _available(provider) is False
