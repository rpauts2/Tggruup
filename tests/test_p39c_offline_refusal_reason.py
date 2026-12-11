"""A refused offline draft must say why it was refused.

`compose_offline_post` returns an empty draft for two different reasons: the
cluster has no item in the channel's language, or it has no usable body beyond
the headline. `generate` reported both as "offline composer has no ru source",
so a Russian cluster refused for a missing body read in the journal as if its
language were wrong — and the operator would go looking for a language
misconfiguration that does not exist.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tgfarm import s4_generation
from tgfarm.core.errors import ProviderUnavailable


def _item(title: str, text: str):
    return SimpleNamespace(
        source_id="feed",
        title=title,
        text=text,
        url="https://example.com/a",
    )


def _persona():
    return SimpleNamespace(
        id="vk_misc_ru",
        title="VK",
        niche="misc",
        platform="vk",
        language="ru",
        min_chars=350,
        max_chars=900,
        tone=["factual"],
        banned_words=[],
        emoji_policy="none",
        disclaimer="",
        always_cite_sources=True,
        max_sources=3,
        as_dict=lambda: {"platform": "vk", "language": "ru", "min_chars": 350},
    )


def _plan():
    return SimpleNamespace(
        persona=_persona(),
        angle="news",
        channel_id="vk_misc_ru",
        cluster_public_id="cluster-offline-refusal",
    )


class _NoOnlineLLM:
    """No provider is configured, so `generate` takes its offline branch."""

    async def complete_json(self, *_args, **_kwargs):  # pragma: no cover - not reached
        raise AssertionError("the offline branch must not call a model")


def _run_generate(monkeypatch, items):
    monkeypatch.setattr(s4_generation, "get_llm", lambda: _NoOnlineLLM())
    monkeypatch.setattr(
        s4_generation, "get_settings", lambda: SimpleNamespace(holdout_share=0.0)
    )
    monkeypatch.setattr(s4_generation, "_to_scored", lambda rows: list(rows))
    monkeypatch.setattr(s4_generation, "_persona_block", lambda *_a: "PERSONA")
    monkeypatch.setattr(s4_generation, "_source_block", lambda _i: "SOURCES")
    monkeypatch.setattr(s4_generation, "_examples_block", lambda _e: "")
    monkeypatch.setattr(s4_generation, "_is_somber_topic", lambda _i: False)
    monkeypatch.setattr(s4_generation, "_pick_hook_style", lambda *_a, **_k: "news")
    monkeypatch.setattr(
        s4_generation.policy,
        "should_use_ai",
        lambda *_a, **_k: (False, "no provider configured"),
    )
    monkeypatch.setattr(s4_generation.policy, "record_skip", lambda *_a, **_k: None)
    return s4_generation.generate(_plan(), items, None)


def test_a_russian_cluster_refused_for_a_missing_body_does_not_blame_the_language(monkeypatch):
    title = (
        "Сильный ветер и дождь: в столице сохраняется неблагоприятная погода "
        "/ Новости города / Сайт Москвы - mos.ru"
    )
    items = [_item(title, title.replace(" - ", " "))]

    with pytest.raises(ProviderUnavailable) as raised:
        asyncio.run(_run_generate(monkeypatch, items))

    message = str(raised.value)
    assert "no ru source" not in message, message
    assert "cluster-offline-refusal" in message
    # The operator learns what actually happened: a body was not found.
    assert "body" in message.lower() or "headline" in message.lower(), message


def test_a_cluster_in_another_language_still_says_the_language_is_the_reason(monkeypatch):
    items = [
        _item(
            "Just 5 years in, a chatbot platform files for bankruptcy.",
            "The startup will sell some of its assets to a larger company.",
        )
    ]

    with pytest.raises(ProviderUnavailable) as raised:
        asyncio.run(_run_generate(monkeypatch, items))

    message = str(raised.value)
    assert "ru" in message
    assert "cluster-offline-refusal" in message
