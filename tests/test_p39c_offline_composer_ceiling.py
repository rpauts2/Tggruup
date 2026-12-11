"""An offline draft must satisfy the same maximum the length gate enforces.

`compose_offline_post` sizes the body against `format_plan.max_chars - len(hook)`,
but `DraftPost.editorial_len` — the number `gate_length` reads — joins hook and
body with a separating space. When the body is filled to its budget the separator
pushes the draft one character past the ceiling: "901 chars > max 900". The live
replay over 4,347 VK drafts hit this 10 times, always with a hook of 66-86
characters and a body filled by `truncate`, so the composer can see the gate's
number and should produce a draft the gate accepts.
"""

from __future__ import annotations

from types import SimpleNamespace

from tgfarm.core.schemas import DraftPost
from tgfarm.llm.client import compose_offline_post

PERSONA = {
    "id": "vk_misc_ru",
    "title": "VK",
    "niche": "misc",
    "platform": "vk",
    "language": "ru",
    "tone": ["factual"],
    "min_chars": 350,
    "max_chars": 900,
    "cta_policy": "never",
    "cta": "",
}

# One long run without a single space: `_split_sentences` returns it whole and
# `truncate` cannot cut on a word boundary, so the body lands exactly on budget.
# Comma lists of tags are a real shape in feed descriptions.
LONG = ",".join(f"слово{i:03d}" for i in range(200)) + "."


def _item(title: str, text: str, url: str = "https://example.com/a"):
    return SimpleNamespace(title=title, text=text, url=url, source_id="feed")


def _plan(*, min_chars: int = 200, max_chars: int = 900):
    return SimpleNamespace(min_chars=min_chars, max_chars=max_chars, fmt="news", outline=[])


def test_a_draft_never_exceeds_the_plan_ceiling():
    """Measured live: hook 66 + " " + body 834 = 901 > max 900."""
    post = compose_offline_post(
        [_item("Зияющие алгоритмы и Обезьяна с гранатой, или зачем нужен манометр", LONG)],
        PERSONA, "news", _plan(),
    )

    assert post["body"], "an over-long source still yields a truncated draft"
    draft = DraftPost(
        hook=post["hook"],
        body=post["body"],
        sources=post["sources"],
        language="ru",
        generation_provider="offline",
    )
    assert draft.editorial_len <= _plan().max_chars, draft.editorial_len


def test_the_character_budget_counts_the_space_between_hook_and_body():
    """`editorial_len` is the number the gate reads; the budget must match it."""
    post = compose_offline_post(
        [_item("Заголовок", LONG)], PERSONA, "news", _plan(min_chars=60, max_chars=340)
    )

    assert post["body"]
    total = len(post["hook"]) + 1 + len(post["body"])
    assert total <= 340, total
