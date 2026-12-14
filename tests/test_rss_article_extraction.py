"""Standard feed collectors must preserve markup until article extraction."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from tgfarm.config import SourceSpec
from tgfarm.s1_sources import collectors, extract

ARTICLE = (
    "The research team published its findings after completing the field trial."
    " The complete report describes the equipment, methods and measured results."
)
SUMMARY = "A plain summary with enough detail to retain its original wording."
MARKUP = (
    "<div><nav>Navigation links</nav>"
    "<aside>Related stories</aside><article><p>" + ARTICLE + "</p></article>"
    "<footer>Publisher legal information</footer></div>"
)


def _collect(monkeypatch, collector_type, entry):
    async def fetch_text(_client, _url):
        return "offline feed fixture"

    monkeypatch.setattr(collectors, "get_text", fetch_text)
    monkeypatch.setattr(
        collectors.feedparser, "parse",
        lambda _payload: SimpleNamespace(bozo=False, entries=[entry]),
    )
    # Optional Trafilatura must not make the same regression fixture vary
    # between developer machines; exercise the installed BS4/lxml path.
    monkeypatch.setattr(extract, "_via_trafilatura", lambda _html: "")
    spec = SourceSpec(
        id="feed-contract", name="Article feed", kind=collector_type.kind,
        url="https://publisher.example/feed", niches=["tech"],
    )
    return asyncio.run(collector_type().fetch(spec, object()))


@pytest.mark.parametrize("collector_type", [collectors.RssCollector, collectors.GoogleNewsCollector])
@pytest.mark.parametrize("field", ["content", "summary"])
def test_feed_html_reaches_article_extractor_before_flattening(monkeypatch, collector_type, field):
    entry = {
        "title": "Research team publishes findings",
        "link": "https://publisher.example/article",
        "id": "article-1",
    }
    entry[field] = [{"value": MARKUP}] if field == "content" else MARKUP
    seen = []
    original = extract.extract_article_text

    def record(raw, **kwargs):
        seen.append(raw)
        return original(raw, **kwargs)

    monkeypatch.setattr(extract, "extract_article_text", record)
    items = _collect(monkeypatch, collector_type, entry)

    assert seen == [MARKUP]
    assert len(items) == 1
    assert items[0].text == ARTICLE
    assert items[0].url == entry["link"]
    assert items[0].source_id == "feed-contract"


@pytest.mark.parametrize("collector_type", [collectors.RssCollector, collectors.GoogleNewsCollector])
def test_feed_plain_summary_remains_unchanged(monkeypatch, collector_type):
    items = _collect(monkeypatch, collector_type, {
        "title": "Research team publishes findings",
        "link": "https://publisher.example/article",
        "summary": SUMMARY,
    })

    assert len(items) == 1
    assert items[0].text == SUMMARY


def test_feed_prefers_full_content_over_teaser(monkeypatch):
    items = _collect(monkeypatch, collectors.RssCollector, {
        "title": "Research team publishes findings",
        "link": "https://publisher.example/article",
        "content": [{"value": MARKUP}],
        "summary": SUMMARY,
    })

    assert len(items) == 1
    assert items[0].text == ARTICLE
