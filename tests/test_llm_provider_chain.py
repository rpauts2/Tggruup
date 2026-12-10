"""An unconfigured provider must not occupy a slot in the chain.

The live `.env` names `compatible,compatible2,longcat,offline` while
`compatible` has neither a base URL nor a key and `compatible2` has no base URL
at all. Both used to be built as real providers: `compatible` fell back to the
OpenAI default base URL, reported itself available because an empty host counts
as loopback, and then a call went to the wrong place — or, when that failed,
spent the attempt before the next provider was tried. The measured result was
167,011 offline fallbacks against 24 real calls.

A provider is built only when the settings it needs are present. A skipped
entry leaves one log line of explanation and no object in the chain, so
`provider_chain` stays honest about what will actually be tried.
"""

from __future__ import annotations

import logging

import pytest

from tgfarm.core.settings import Settings
from tgfarm.llm import client as mod


def _client(monkeypatch, **overrides) -> mod.LLMClient:
    """A client whose settings are this test's, not the developer's `.env`."""
    base = {
        "LLM_PROVIDERS": "offline",
        "LLM_BASE_URL": "",
        "LLM_API_KEY": "",
        "LLM_MODEL": "",
        "LLM2_BASE_URL": "",
        "LLM2_API_KEY": "",
        "LLM2_MODEL": "",
        "LONGCAT_API_KEY": "",
        "OPENAI_API_KEY": "",
        "ANTHROPIC_API_KEY": "",
        "OPENCODE_ZEN_TOKEN": "",
        "OLLAMA_URL": "http://localhost:11434",
    }
    base.update(overrides)
    settings = Settings(**base)
    monkeypatch.setattr(mod, "get_settings", lambda: settings)
    return mod.LLMClient()


def _names(client: mod.LLMClient) -> list[str]:
    return [provider.name for provider in client._providers]


def _skip_log(caplog) -> list[str]:
    return [record.getMessage() for record in caplog.records if "skipped" in record.getMessage()]


def test_compatible_without_a_base_url_is_not_built(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tgfarm.llm.client")
    client = _client(
        monkeypatch,
        LLM_PROVIDERS="compatible,offline",
    )

    assert _names(client) == []
    messages = _skip_log(caplog)
    assert len(messages) == 1, messages
    assert "compatible" in messages[0]
    assert "BASE_URL" in messages[0].upper()


def test_compatible2_without_a_base_url_is_not_built(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tgfarm.llm.client")
    client = _client(monkeypatch, LLM_PROVIDERS="compatible2,offline")

    assert _names(client) == []
    assert any("compatible2" in message for message in _skip_log(caplog))


def test_a_configured_compatible_endpoint_is_still_built(monkeypatch):
    client = _client(
        monkeypatch,
        LLM_PROVIDERS="compatible,offline",
        LLM_BASE_URL="https://gateway.example/v1",
        LLM_API_KEY="k",
        LLM_MODEL="m",
    )

    assert _names(client) == ["compatible"]
    assert client._providers[0]._base == "https://gateway.example/v1"


def test_a_family_compatible_endpoint_needs_no_key(monkeypatch):
    """A local vLLM has no key; loopback still counts as configured."""
    client = _client(
        monkeypatch,
        LLM_PROVIDERS="compatible,offline",
        LLM_BASE_URL="http://127.0.0.1:8000/v1",
        LLM_MODEL="local-model",
    )

    assert _names(client) == ["compatible"]


def test_longcat_without_a_key_is_not_built(monkeypatch, caplog):
    caplog.set_level(logging.INFO, logger="tgfarm.llm.client")
    client = _client(monkeypatch, LLM_PROVIDERS="longcat,offline")

    assert _names(client) == []
    assert any("longcat" in message for message in _skip_log(caplog))


def test_longcat_with_a_key_is_built(monkeypatch):
    client = _client(monkeypatch, LLM_PROVIDERS="longcat,offline", LONGCAT_API_KEY="k")

    assert _names(client) == ["longcat"]


def test_an_empty_chain_still_reports_offline_not_an_error(monkeypatch):
    client = _client(monkeypatch, LLM_PROVIDERS="compatible,compatible2")

    assert _names(client) == []
    assert client.offline is True


def test_a_skipped_entry_does_not_stop_a_later_one(monkeypatch):
    client = _client(
        monkeypatch,
        LLM_PROVIDERS="compatible,longcat,offline",
        LONGCAT_API_KEY="k",
    )

    assert _names(client) == ["longcat"]


def test_openai_without_a_key_is_not_built(monkeypatch):
    client = _client(monkeypatch, LLM_PROVIDERS="openai,offline")

    assert _names(client) == []


@pytest.mark.parametrize("name", ["anthropic", "openai"])
def test_keyed_hosted_providers_need_a_key(monkeypatch, name):
    provided = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY"}[name]
    without = _client(monkeypatch, LLM_PROVIDERS=f"{name},offline")
    with_key = _client(monkeypatch, LLM_PROVIDERS=f"{name},offline", **{provided: "k"})

    assert _names(without) == []
    assert _names(with_key) == [name]
