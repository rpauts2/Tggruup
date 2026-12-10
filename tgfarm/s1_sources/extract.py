"""Read the article, not the furniture around it.

Why this exists: `to_raw` kept `strip_html(text)[:6000]`. On a real page that is
the menu, the cookie banner and the "read also" rail, in document order, cut at
6000 characters — and the offline composer harvests its sentences from exactly
that. One measured consequence: drafts that reproduce 100% of a source headline
and add 0% new vocabulary (3,421 rejects), and 20,197 rejects that never reached
the length floor because the body was mostly furniture.

Two implementations, one contract:

* `trafilatura`, when the package happens to be installed, is the best reader —
  it is built for this and handles the long tail of publisher layouts.
* Otherwise BeautifulSoup with the lxml parser, already a hard dependency, does
  a conservative job: drop the elements that are never article body, prefer
  `article`/`main`, rank the remaining blocks by text density.

Neither is allowed to make the result worse than the old behaviour. A page the
extractor cannot read falls back to the stripped text it used to get.
"""

from __future__ import annotations

import re

from tgfarm.core.logging import get_logger
from tgfarm.core.text import strip_html

log = get_logger(__name__)

#: Never article body, at any publisher.
_BOILERPLATE_TAGS = (
    "nav", "header", "footer", "aside", "form", "script", "style", "noscript",
    "iframe", "svg", "button", "select", "textarea",
)

_BOILERPLATE_PATTERNS = re.compile(
    r"cookie|consent|subscribe|newsletter|banner|advert|promo|related|recommend"
    r"|поделиться|подпиш|читайте также|реклам|баннер|куки",
    re.IGNORECASE,
)

#: Elements that carry the body on most publisher sites.
_BODY_SELECTORS = ("article", "main", '[role="main"]', '[itemprop="articleBody"]')

#: A tag is "markup" when it closes, which plain text never does.
_HTML_HINT = re.compile(r"</(?:p|div|article|body|html|span|li|h[1-6])\s*>", re.IGNORECASE)


def looks_like_html(text: str) -> bool:
    """True when the string carries markup rather than prose.

    Deliberately strict: a feed summary with a stray `<b>` is text, and running
    a full parse over it costs more than it can return.
    """
    return bool(_HTML_HINT.search(text or ""))


def _clean(text: str) -> str:
    return re.sub(r"[ \t\r\f\v]+", " ", text or "").replace("\n\n\n", "\n\n").strip()


def _via_trafilatura(html: str) -> str:
    try:
        import trafilatura  # noqa: PLC0415 - optional by design
    except ModuleNotFoundError:
        return ""
    try:
        return trafilatura.extract(
            html,
            include_comments=False,
            include_tables=False,
            favor_recall=True,
        ) or ""
    except Exception as exc:  # noqa: BLE001 - a reader may not break collection
        log.debug("trafilatura failed: %s", exc)
        return ""


def _block_text(element) -> str:
    paragraphs = element.find_all("p")
    if paragraphs:
        return "\n\n".join(_clean(p.get_text(" ", strip=True)) for p in paragraphs)
    return _clean(element.get_text("\n", strip=True))


def _via_bs4(html: str) -> str:
    try:
        from bs4 import BeautifulSoup
    except ModuleNotFoundError:  # pragma: no cover - bs4 is a hard dependency
        return ""
    try:
        soup = BeautifulSoup(html, "lxml")
    except Exception as exc:  # noqa: BLE001 - a malformed page must not raise
        log.debug("bs4 could not parse the page: %s", exc)
        return ""

    for tag in soup.find_all(_BOILERPLATE_TAGS):
        tag.decompose()
    for tag in soup.find_all(attrs={"class": _BOILERPLATE_PATTERNS}):
        tag.decompose()
    for tag in soup.find_all(attrs={"id": _BOILERPLATE_PATTERNS}):
        tag.decompose()

    best = None
    best_score = 0
    candidates = [soup.select_one(selector) for selector in _BODY_SELECTORS]
    for candidate in candidates:
        if candidate is None:
            continue
        score = len(candidate.get_text(" ", strip=True))
        if score > best_score:
            best, best_score = candidate, score

    if best is None:
        # No semantic container: rank every block by its own text mass, so the
        # body wins over a two-line sidebar without needing a selector.
        for tag in soup.find_all(("div", "section", "td")):
            paragraphs = tag.find_all("p", recursive=False)
            score = sum(len(p.get_text(" ", strip=True)) for p in paragraphs)
            if score > best_score:
                best, best_score = tag, score

    container = best if best is not None else (soup.body or soup)
    return _block_text(container)


def extract_article_text(html_or_text: str, *, max_chars: int = 6000) -> str:
    """The article body from a fetched page, bounded by `max_chars`.

    Contract: never raises, never returns more than `max_chars`, and never
    returns less than the old `strip_html` behaviour would have — an extractor
    that comes back empty hands the caller the stripped page instead.
    """
    raw = html_or_text or ""
    stripped = strip_html(raw)
    if not looks_like_html(raw):
        return stripped[:max_chars]

    for reader in (_via_trafilatura, _via_bs4):
        extracted = _clean(reader(raw))
        if len(extracted) >= 120:
            return extracted[:max_chars]

    return stripped[:max_chars]
