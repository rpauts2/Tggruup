"""Exercise S1's default HTTP path without opening a socket."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from urllib.parse import urlparse

import pytest

from tgfarm.core.net import UnsafeURLError
from tgfarm.core.schemas import RawItem
from tgfarm.s1_sources import enrich


BODY = "The publisher reports that the new computing service is available today. " * 5
PAGE = f"<html><body><article><p>{BODY}</p></article></body></html>"


def _item(url="https://publisher.example/story"):
    return RawItem(source_id="rss", external_id=url, url=url, title="Publisher news", text="Teaser.")


@pytest.fixture
def transport(monkeypatch):
    events = []
    replies = {}
    validated = []
    paced = []
    clients = []

    class Client:
        def __init__(self, **options):
            self.options = options
            self.closed = False
            clients.append(self)
            events.append("created")

        async def __aenter__(self):
            events.append("entered")
            return self

        async def __aexit__(self, *_args):
            self.closed = True
            events.append("closed")

        async def get(self, url, **options):
            if self.closed:
                raise RuntimeError("Cannot send a request, as the client has been closed.")
            events.append(url)
            result = replies[url]
            if isinstance(result, Exception):
                raise result
            return result

    def validate(url):
        validated.append(url)
        host = urlparse(url).hostname
        if urlparse(url).scheme not in {"http", "https"} or host != "publisher.example":
            raise UnsafeURLError("unsafe test destination")
        return url

    async def pace(url):
        paced.append(url)

    monkeypatch.setattr(enrich.httpx, "AsyncClient", Client)
    monkeypatch.setattr(enrich, "assert_public_http_url", validate)
    monkeypatch.setattr(enrich.PACE, "wait", pace)
    monkeypatch.setattr(enrich, "get_settings", lambda: SimpleNamespace(http_timeout_s=15, user_agent="test"))
    return SimpleNamespace(events=events, replies=replies, validated=validated, paced=paced, clients=clients)


def _response(status=200, *, location=None):
    return SimpleNamespace(status_code=status, text=PAGE, headers={} if location is None else {"location": location})


def test_default_transport_fetches_while_client_is_open(transport):
    item = _item()
    transport.replies[item.url] = _response()

    assert asyncio.run(enrich.enrich_thin_items([item])) == 1
    assert item.text == BODY.strip()
    assert transport.events == ["created", "entered", item.url, "closed"]
    assert transport.validated == [item.url]
    assert transport.paced == [item.url]


@pytest.mark.parametrize("location", ["http://127.0.0.1/private", "http://169.254.169.254/metadata", "//localhost/private", "file:///private"])
def test_default_transport_refuses_unsafe_redirect_before_request(transport, location):
    item = _item()
    transport.replies[item.url] = _response(302, location=location)

    assert asyncio.run(enrich.enrich_thin_items([item])) == 0
    assert item.text == "Teaser."
    assert transport.events == ["created", "entered", item.url, "closed"]
    assert len(transport.validated) == 2
    assert transport.paced == [item.url]
    assert transport.clients[0].options["follow_redirects"] is False


def test_default_transport_follows_safe_relative_redirect(transport):
    item = _item()
    target = "https://publisher.example/articles/full"
    transport.replies[item.url] = _response(301, location="/articles/full")
    transport.replies[target] = _response()

    assert asyncio.run(enrich.enrich_thin_items([item])) == 1
    assert item.text == BODY.strip()
    assert transport.events == ["created", "entered", item.url, target, "closed"]
    assert transport.validated == [item.url, target]
    assert transport.paced == [item.url, target]


def test_default_transport_redirect_loop_is_bounded(transport):
    item = _item()
    transport.replies[item.url] = _response(302, location="/story")

    assert asyncio.run(enrich.enrich_thin_items([item])) == 0
    assert item.text == "Teaser."
    requests = [event for event in transport.events if event.startswith("https://")]
    assert requests == [item.url] * 6
    assert transport.paced == requests
    assert transport.events[-1] == "closed"


def test_default_transport_budget_and_duplicate_page_contract(transport):
    first = _item()
    duplicate = _item()
    untouched = _item("https://publisher.example/second")
    transport.replies[first.url] = _response()

    assert asyncio.run(enrich.enrich_thin_items([first, duplicate, untouched], max_requests=1)) == 2
    assert first.text == duplicate.text == BODY.strip()
    assert untouched.text == "Teaser."
    assert transport.events == ["created", "entered", first.url, "closed"]


def test_default_transport_failure_keeps_teaser_and_closes_client(transport):
    item = _item()
    transport.replies[item.url] = RuntimeError("publisher unavailable")

    assert asyncio.run(enrich.enrich_thin_items([item])) == 0
    assert item.text == "Teaser."
    assert transport.events == ["created", "entered", item.url, "closed"]


def test_default_transport_redirect_cannot_exceed_one_request_budget(transport):
    item = _item()
    target = "https://publisher.example/full"
    transport.replies[item.url] = _response(302, location="/full")
    transport.replies[target] = _response()

    assert asyncio.run(enrich.enrich_thin_items([item], max_requests=1)) == 0
    assert item.text == "Teaser."
    assert transport.events == ["created", "entered", item.url, "closed"]
    assert transport.paced == [item.url]


def test_default_transport_redirect_spends_shared_budget_before_next_page(transport):
    item = _item()
    second = _item("https://publisher.example/second")
    target = "https://publisher.example/full"
    transport.replies[item.url] = _response(302, location="/full")
    transport.replies[target] = _response()
    transport.replies[second.url] = _response()

    assert asyncio.run(enrich.enrich_thin_items([item, second], max_requests=2)) == 1
    assert item.text == BODY.strip()
    assert second.text == "Teaser."
    assert transport.events == ["created", "entered", item.url, target, "closed"]
    assert transport.paced == [item.url, target]
