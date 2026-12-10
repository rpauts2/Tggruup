"""A feed that carries a headline is not a source. Follow the link once.

Measured on the live base (2026-12-10, read-only):

* 89,411 `raw_items`; median stored text 93 characters, p90 314;
* only 7.5% of items carry 300+ characters of text;
* 20,197 of 20,197 `length:` rejects were written by the offline composer, whose
  whole input is that text — median rejected VK body 72 characters against a
  200-character floor.

So the length gate is not rejecting bad writing; it is rejecting drafts that had
nothing to write from. `GdeltCollector`'s own docstring already promised that
"the quality gate then pulls the article body from the linked publisher" — that
code did not exist anywhere in the package, which is why the promise never came
true.

This module is that missing step, and it is deliberately narrow:

* only items whose feed text is below the floor can be enriched — a feed that
  shipped the whole article is left exactly as it is;
* the cycle has a fixed request budget, so enrichment can never turn one slow
  publisher into a stalled cycle;
* every failure (non-200, timeout, unsafe URL, unreadable page) leaves the
  original text untouched: enrichment is additive, never destructive.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from tgfarm.core.schemas import RawItem
from tgfarm.s1_sources.enrich import enrich_thin_items

ARTICLE = """<!doctype html><html><body>
<nav><a href="/">Главная</a></nav>
<article>
<p>Компания объявила о запуске нового сервиса, который позволяет компаниям арендовать вычислительные мощности по часам без долгосрочного контракта.</p>
<p>Первые клиенты получат доступ уже в этом месяце, а общий запуск назначен на начало следующего квартала, сообщили представители компании.</p>
<p>Аналитики оценивают рынок аренды мощностей в несколько миллиардов рублей и ожидают роста конкуренции в следующем году.</p>
</article>
<footer>© 2026 Издание</footer>
</body></html>"""


def _item(source_id: str, external_id: str, url: str, text: str) -> RawItem:
    return RawItem(
        source_id=source_id,
        external_id=external_id,
        url=url,
        title="Компания запустила аренду вычислительных мощностей",
        text=text,
        lang="ru",
        published_at=datetime.now(UTC),
        niche_hint=["tech"],
        source_weight=0.5,
    )


def _run(items, pages: dict[str, str | None], **kwargs):
    """Drive the real enrichment over an injected fetcher — no network."""
    calls: list[str] = []

    async def fetch(url: str) -> str | None:
        calls.append(url)
        return pages.get(url)

    enriched = asyncio.run(enrich_thin_items(items, fetch=fetch, **kwargs))
    return enriched, calls


def test_a_thin_item_gets_the_article_body():
    item = _item("gs", "e1", "https://a.invalid/1", "Короткий тизер.")
    enriched, calls = _run([item], {"https://a.invalid/1": ARTICLE})

    assert calls == ["https://a.invalid/1"]
    assert enriched == 1
    assert "арендовать вычислительные мощности" in item.text
    assert "Главная" not in item.text
    assert "© 2026" not in item.text


def test_a_rich_item_is_never_fetched():
    """A feed that carries the whole article must not cost a request."""
    long_text = ("Полный текст статьи. " * 40).strip()
    item = _item("rss", "e2", "https://a.invalid/2", long_text)
    enriched, calls = _run([item], {"https://a.invalid/2": ARTICLE})

    assert calls == []
    assert enriched == 0
    assert item.text == long_text


def test_a_fetch_that_fails_leaves_the_text_untouched():
    item = _item("gs", "e3", "https://a.invalid/3", "Короткий тизер.")
    enriched, calls = _run([item], {"https://a.invalid/3": None})

    assert calls == ["https://a.invalid/3"]
    assert enriched == 0
    assert item.text == "Короткий тизер."


def test_an_unreadable_page_leaves_the_text_untouched():
    """A page whose extraction yields nothing must not erase the teaser."""
    item = _item("gs", "e4", "https://a.invalid/4", "Короткий тизер.")
    enriched, _calls = _run([item], {"https://a.invalid/4": "<html><body></body></html>"})

    assert enriched == 0
    assert item.text == "Короткий тизер."


def test_the_cycle_budget_bounds_the_requests():
    items = [
        _item("gs", f"e{i}", f"https://a.invalid/{i}", "Короткий тизер.")
        for i in range(10)
    ]
    pages = {f"https://a.invalid/{i}": ARTICLE for i in range(10)}
    enriched, calls = _run(items, pages, max_requests=3)

    assert len(calls) == 3
    assert enriched == 3
    # the ones that were not fetched keep their teaser exactly
    untouched = [item for item in items if item.text == "Короткий тизер."]
    assert len(untouched) == 7


def test_a_non_http_url_is_never_fetched():
    item = _item("gs", "e6", "ftp://a.invalid/6", "Короткий тизер.")
    enriched, calls = _run([item], {})

    assert calls == []
    assert enriched == 0


def test_items_already_at_the_floor_are_skipped():
    """`min_chars` is the caller's floor, and it is the only reason to fetch."""
    just_enough = "х" * 220
    item = _item("gs", "e7", "https://a.invalid/7", just_enough)
    enriched, calls = _run([item], {"https://a.invalid/7": ARTICLE}, min_chars=200)

    assert calls == []
    assert enriched == 0


def test_one_page_is_fetched_once_for_every_aggregator_that_carries_it():
    """The same story from three feeds is one request, and all three get the body."""
    same_url = "https://a.invalid/story"
    items = [
        _item("gs", "a1", same_url, "Тизер из Google News."),
        _item("gnews2", "a2", same_url, "Другой тизер."),
        _item("gdelt", "a3", same_url, ""),
    ]
    enriched, calls = _run(items, {same_url: ARTICLE})

    assert calls == [same_url]
    assert enriched == 3
    for item in items:
        assert "арендовать вычислительные мощности" in item.text


def test_enrichment_stops_at_the_configured_length_cap():
    item = _item("gs", "e8", "https://a.invalid/8", "Короткий тизер.")
    page = "<html><body><article><p>" + ("Слово " * 4000) + "</p></article></body></html>"
    _run([item], {"https://a.invalid/8": page})

    assert len(item.text) <= 6000
    assert len(item.text) > 200
