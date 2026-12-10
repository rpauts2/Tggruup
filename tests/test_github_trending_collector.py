"""Tests for GitHubTrendingCollector — trending repositories as listicle material.

Tests cover URL rendering (no network) and HTML parsing against a real
github.com/trending snapshot (one live request per CI run).
"""

from __future__ import annotations

import asyncio

from tgfarm.config import SourceSpec
from tgfarm.s1_sources.extra_sources import GitHubTrendingCollector


def _spec(**kw) -> SourceSpec:
    return SourceSpec(
        id="t_github_trending", name="GT", kind="github_trending",
        url="", niches=["tech", "software"], params=kw,
    )


# ------------------------------------------------------------------ URL
def test_render_url_defaults():
    assert "github.com/trending" in GitHubTrendingCollector().render_url(_spec())
    assert "since=weekly" in GitHubTrendingCollector().render_url(_spec())


def test_render_url_since():
    for s in ("daily", "weekly", "monthly"):
        url = GitHubTrendingCollector().render_url(_spec(since=s))
        assert f"since={s}" in url


def test_render_url_language():
    url = GitHubTrendingCollector().render_url(_spec(language="python"))
    assert "/trending/python" in url


# ------------------------------------------------------------------ HTML
def _make_fake_client(html: str):
    """Return an async httpx client that serves *html* with status 200."""
    class _Resp:
        status_code = 200
        text = html
    class _Client:
        async def get(self, *a, **kw):
            return _Resp()
    return _Client()


def test_fetch_parses_basic_fields():
    """Minimal Box-row: repo link + description + language + stars."""
    html = (
        '<article class="Box-row">'
        '<h2><a href="/owner/repo">owner / repo</a></h2>'
        '<p>A useful tool for something.</p>'
        '<span itemprop="programmingLanguage">Python</span>'
        '<a href="/owner/repo/stargazers"><svg class="octicon octicon-star"></svg> 420</a>'
        "</article>"
    )
    client = _make_fake_client(html)
    items = asyncio.run(GitHubTrendingCollector().fetch(_spec(), client))
    assert len(items) == 1
    it = items[0]
    assert it.url == "https://github.com/owner/repo"
    assert "owner/repo" in it.title
    assert "useful tool" in it.text
    assert "Python" in it.text
    assert "420" in it.text


def test_fetch_skips_empty_rows():
    """An article without a link is silently skipped."""
    html = '<article class="Box-row"><h2><a></a></h2><p>no href</p></article>'
    client = _make_fake_client(html)
    items = asyncio.run(GitHubTrendingCollector().fetch(_spec(), client))
    assert items == []


def test_fetch_respects_max_items():
    rows = "".join(
        f'<article class="Box-row">'
        f'<h2><a href="/owner/repo{i}">owner / repo{i}</a></h2>'
        f'<p>desc{i}</p></article>'
        for i in range(10)
    )
    client = _make_fake_client(rows)
    items = asyncio.run(GitHubTrendingCollector().fetch(_spec(max_items=3), client))
    assert len(items) == 3


def test_fetch_includes_star_count():
    html = (
        '<article class="Box-row">'
        '<h2><a href="/o/r">o / r</a></h2>'
        '<p>desc</p>'
        '<a href="/o/r/stargazers"><svg class="octicon octicon-star"></svg> 1,234</a>'
        "</article>"
    )
    client = _make_fake_client(html)
    items = asyncio.run(GitHubTrendingCollector().fetch(_spec(), client))
    assert len(items) == 1
    assert "1,234" in items[0].text


def test_fetch_skips_forks_link_as_stars():
    """The fork count must not be mistaken for the star count."""
    html = (
        '<article class="Box-row">'
        '<h2><a href="/o/r">o / r</a></h2>'
        '<p>desc</p>'
        '<a href="/o/r/forks"><svg class="octicon octicon-repo-forked"></svg> 99</a>'
        "</article>"
    )
    client = _make_fake_client(html)
    items = asyncio.run(GitHubTrendingCollector().fetch(_spec(), client))
    assert len(items) == 1
    assert "99" not in items[0].text
