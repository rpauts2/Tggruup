"""Follow the link when the feed only sent a headline.

The feed is the cheap discovery layer: it tells us a story exists, who published
it and when. Very often that is *all* it tells us — a Google News entry is a title,
a link and 90 characters of teaser. Measured on the live base on 2026-12-10: of
89,411 stored items the median text was 93 characters and only 7.5% carried 300+
characters, while the offline composer's only input is that text. Its drafts then
died on the length gate (20,197 rejects, median VK body 72 characters) — a gate
correctly refusing writing that had nothing to write from.

`GdeltCollector`'s docstring already promised this step ("the quality gate then
pulls the article body from the linked publisher"). It did not exist. This is it.

Four rules keep it honest:

* **Additive.** Only an item below `min_chars` is a candidate, and its text is
  replaced only when a longer body came back. Every failure path — non-200,
  timeout, unsafe host, an unreadable page — leaves the original text exactly as
  it was, so enrichment can never make an item worse.
* **Bounded.** The caller passes a request budget for the whole cycle. A slow
  publisher must not be able to stall ingest, so the budget is a hard cap, not a
  target.
* **One request per page.** The same story arrives from several aggregators under
  several source ids; a budget spent fetching one page three times is a budget
  spent on nothing. Items sharing a URL share the one fetch and the one body.
* **Paced per host.** `HostPacer` already exists for exactly this; two items from
  one outlet fetched in parallel is how a farm gets a 429.
"""

from __future__ import annotations

from typing import Awaitable, Callable

import httpx

from tgfarm.core.logging import get_logger
from tgfarm.core.net import UnsafeURLError, assert_public_http_url
from tgfarm.core.schemas import RawItem
from tgfarm.core.settings import get_settings
from tgfarm.s1_sources.base import PACE
from tgfarm.s1_sources.extract import extract_article_text

log = get_logger(__name__)

#: The cycle's total request allowance. Every fetch here is one request that a
#: source's own feed fetch did not need, so the number stays small: enrichment is
#: a repair for thin feeds, not the normal way articles arrive.
DEFAULT_MAX_REQUESTS = 40

#: A page larger than this is almost never an article and always memory pressure.
HTML_LIMIT = 2_000_000


async def _fetch_page(client: httpx.AsyncClient, url: str) -> str | None:
    """The article HTML, or None. Never raises: a page is optional enrichment."""
    try:
        assert_public_http_url(url)
    except UnsafeURLError as exc:
        log.debug("enrich: url refused %s: %s", url[:90], exc)
        return None

    await PACE.wait(url)
    try:
        response = await client.get(url)
    except Exception as exc:  # noqa: BLE001 - one dead publisher is not an outage
        log.debug("enrich: fetch failed %s: %s", url[:90], exc)
        return None
    if response.status_code != 200:
        log.debug("enrich: HTTP %s for %s", response.status_code, url[:90])
        return None
    return response.text[:HTML_LIMIT]


def _is_candidate(item: RawItem, min_chars: int) -> bool:
    """Thin text *and* a URL a request may be made to."""
    if len((item.text or "").strip()) >= max(1, int(min_chars)):
        return False
    # The scheme is checked here as well as inside the production fetcher: `fetch`
    # is injectable, and a caller-supplied fetcher must not be handed a `file:` or
    # `ftp:` URL that the SSRF guard would refuse anyway.
    return str(item.url or "").lower().startswith(("http://", "https://"))


def _group_by_url(items: list[RawItem], min_chars: int) -> dict[str, list[RawItem]]:
    """One entry per page, in first-seen order, holding every item that needs it."""
    groups: dict[str, list[RawItem]] = {}
    for item in items:
        if _is_candidate(item, min_chars):
            groups.setdefault(item.url, []).append(item)
    return groups


def _apply_body(group: list[RawItem], body: str) -> int:
    """Give the body to each item that is shorter than it. Returns how many."""
    applied = 0
    for item in group:
        if len(body) > len(item.text or ""):
            item.text = body
            applied += 1
    return applied


async def enrich_thin_items(
    items: list[RawItem],
    *,
    fetch: Callable[[str], Awaitable[str | None]] | None = None,
    min_chars: int = 200,
    max_requests: int = DEFAULT_MAX_REQUESTS,
    max_chars: int = 6000,
) -> int:
    """Fetch the article body for items whose feed text is too short.

    Returns how many items were actually enriched. `fetch` is injectable so a
    test drives the real loop without a socket; the production call leaves it None
    and gets a client built from the farm's own settings.
    """
    budget = max(0, int(max_requests))
    if not items or budget <= 0:
        return 0

    groups = _group_by_url(items, min_chars)
    if not groups:
        return 0
    urls = list(groups)[:budget]

    settings = get_settings()
    if fetch is None:
        async with httpx.AsyncClient(
            timeout=min(settings.http_timeout_s, 20.0),
            follow_redirects=True,
            headers={
                "User-Agent": settings.user_agent,
                "Accept-Language": "ru,en;q=0.8",
            },
        ) as client:

            async def fetch(url: str) -> str | None:  # type: ignore[misc]
                return await _fetch_page(client, url)

    enriched = 0
    # Sequential by design: `fetch` already paces per host, and serially the
    # budget is spent on the pages that come first rather than raced against.
    for url in urls:
        page = await fetch(url)
        if not page:
            continue
        body = extract_article_text(page, max_chars=max_chars)
        # A page that extracts to less than the teaser it would replace is a failed
        # read (a paywall notice, a JS shell), not an article. Keep the teaser.
        enriched += _apply_body(groups[url], body)

    if enriched:
        log.info("enrich: %d thin items got the article body (%d pages)", enriched, len(urls))
    return enriched
