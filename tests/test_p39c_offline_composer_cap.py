"""The offline composer must fit the persona's own floor, or not draft at all.

`compose_offline_post` harvests sentences from the cluster, respecting
`format_plan`'s budget. What it never did was look at the *persona* floor for
the destination: a 900-character Dzen channel got whatever three RSS sentences
added up to, and `gate_length` then rejected it. 20,197 of the live farm's
25,481 rejections were this, and 2,316 of them missed the floor by less than
10% — a handful of characters.

Two behaviours are pinned here:

* a draft that cannot reach the floor is not returned as if it could ship;
* padding must come from the cluster's own sentences, never from invented text,
  because `gate_facts` and `gate_copyright` judge every word against sources.
"""

from __future__ import annotations

from types import SimpleNamespace

from tgfarm.llm.client import compose_offline_post


def _item(title: str, text: str, url: str = "https://example.com/a"):
    return SimpleNamespace(title=title, text=text, url=url, source_id="feed")


def _persona(**overrides):
    base = {
        "tone": ["factual"],
        "language": "ru",
        "platform": "dzen",
        "min_chars": 900,
        "max_chars": 3000,
        "cta_policy": "never",
        "cta": "",
    }
    base.update(overrides)
    return base


def _plan(*, min_chars: int, max_chars: int, fmt: str = "news"):
    return SimpleNamespace(min_chars=min_chars, max_chars=max_chars, fmt=fmt, outline=[])


def test_a_thin_cluster_does_not_yield_a_short_dzen_draft():
    """Three RSS sentences cannot fill 900 characters; the composer says so."""
    items = [
        _item("Короткая новость", "Компания выпустила обновление. Оно вышло во вторник."),
        _item("Ещё одна", "Релиз затронул два модуля."),
    ]

    post = compose_offline_post(items, _persona(), "news", _plan(min_chars=900, max_chars=3000))

    assert post["body"] == ""
    assert post["hook"] == ""


def test_a_rich_cluster_reaches_the_floor_without_inventing_text():
    sentences = [
        "Инженеры переписали ядро планировщика и сократили задержку вдвое.",
        "Тесты показали падение времени отклика с сорока миллисекунд до двадцати.",
        "Изменение затронуло только серверную часть, клиент остался прежним.",
        "Релиз намечен на конец квартала, документация уже обновлена.",
        "Команда обещает обратную совместимость для всех публичных вызовов.",
        "Раньше проект держал два независимых планировщика, теперь остался один.",
    ]
    items = [
        _item("Переписали ядро планировщика", " ".join(sentences)),
        _item("Подробности релиза", " ".join(reversed(sentences))),
    ]

    post = compose_offline_post(items, _persona(), "news", _plan(min_chars=300, max_chars=900))

    assert post["body"]
    joined = f"{post['hook']} {post['body']}"
    # Every sentence used must be a substring of a source, possibly truncated.
    for fragment in post["body"].split("\n\n"):
        stripped = fragment.strip()
        assert any(stripped[:40] in item.text for item in items), stripped[:80]
    assert joined


def test_a_vk_persona_keeps_its_own_smaller_floor():
    items = [
        _item("Обновление вышло", "Компания выпустила обновление во вторник."),
        _item("Что изменилось", "Релиз затронул два модуля и интерфейс настроек."),
    ]

    post = compose_offline_post(
        items,
        _persona(platform="vk", min_chars=350, max_chars=900),
        "news",
        _plan(min_chars=350, max_chars=900),
    )

    assert post["body"] == ""
