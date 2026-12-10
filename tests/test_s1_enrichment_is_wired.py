"""S1's own cycle entry must actually call the enrichment, not just own it.

`tgfarm/s1_sources/enrich.py` passing its unit tests proves the function works;
it does not prove the farm runs it. This is the seam rule from AGENTS.md §4: the
`HabrAdapter` was complete, tested, and never registered, which is why habr stayed
`manual_upload`. Here the assertion is on the real `run()` path with collection
and persistence stubbed out, so the only thing under test is that `run()` hands
thin items to the enricher and stores what comes back.
"""

from __future__ import annotations

import asyncio

import tgfarm.s1_sources as s1
from tgfarm.core.schemas import RawItem


def _item(external_id: str, text: str) -> RawItem:
    return RawItem(
        source_id="gs",
        external_id=external_id,
        url=f"https://a.invalid/{external_id}",
        title="Заголовок новости достаточной длины",
        text=text,
        lang="ru",
        niche_hint=["tech"],
        source_weight=0.5,
    )


def test_the_s1_cycle_runs_the_enricher_before_persisting(monkeypatch):
    item = _item("e1", "Короткий тизер.")
    stored: list[RawItem] = []
    enriched: list[int] = []

    async def fake_collect(_fetchers, _specs):
        from tgfarm.s1_sources.base import SourceCollectionResult

        return [SourceCollectionResult(source_id="gs", items=[item])]

    def fake_persist(items):
        stored.extend(items)
        return len(items), {}

    async def fake_enrich(items):
        enriched.append(len(items))
        for candidate in items:
            candidate.text = "Полный текст статьи, полученный со страницы. " * 10
        return len(items)

    async def fake_outcomes(*_args, **_kwargs):
        return None

    monkeypatch.setattr(s1, "due_sources", lambda: [object()])
    monkeypatch.setattr(s1, "collect_detailed", fake_collect)
    monkeypatch.setattr(s1, "_persist_detailed", fake_persist)
    monkeypatch.setattr(s1, "_record_source_outcomes", fake_outcomes)
    monkeypatch.setattr(s1, "_enrich", fake_enrich)
    monkeypatch.setattr(
        s1, "get_settings", lambda: type("S", (), {"online": True})()
    )

    written = asyncio.run(s1.run())

    assert enriched == [1], "run() skipped the enricher"
    assert written == 1
    assert "Полный текст статьи" in stored[0].text, "the body never reached the store"


def test_enrichment_failure_does_not_stop_ingest(monkeypatch):
    """A broken enricher is a lost repair, not a lost cycle.

    `run()` reaches `_enrich` only after its own settings guard has passed, so the
    failure injected here is the enricher's, not the settings read — which is what
    the guard in `_enrich` exists for.
    """
    item = _item("e2", "Короткий тизер.")
    stored: list[RawItem] = []

    async def fake_collect(_fetchers, _specs):
        from tgfarm.s1_sources.base import SourceCollectionResult

        return [SourceCollectionResult(source_id="gs", items=[item])]

    def fake_persist(items):
        stored.extend(items)
        return len(items), {}

    async def fake_outcomes(*_args, **_kwargs):
        return None

    async def exploding_enrich(*_args, **_kwargs):
        raise RuntimeError("enricher is broken")

    monkeypatch.setattr(s1, "due_sources", lambda: [object()])
    monkeypatch.setattr(s1, "collect_detailed", fake_collect)
    monkeypatch.setattr(s1, "_persist_detailed", fake_persist)
    monkeypatch.setattr(s1, "_record_source_outcomes", fake_outcomes)
    # `_enrich`'s own guard is what is under test here, so the real wrapper stays
    # and only the function it calls is broken.
    monkeypatch.setattr(s1, "enrich_thin_items", exploding_enrich)
    monkeypatch.setattr(
        s1,
        "get_settings",
        lambda: type(
            "S",
            (),
            {
                "online": True,
                "source_enrich_min_chars": 200,
                "source_enrich_max_requests": 40,
            },
        )(),
    )

    written = asyncio.run(s1.run())

    assert written == 1
    assert stored[0].text == "Короткий тизер."


def test_the_real_enricher_survives_an_unreadable_settings_read(monkeypatch):
    """The guard inside `_enrich` itself: a settings failure skips, not raises."""
    item = _item("e3", "Короткий тизер.")

    def exploding_settings():
        raise RuntimeError("settings are broken")

    monkeypatch.setattr(s1, "get_settings", exploding_settings)

    assert asyncio.run(s1._enrich([item])) == 0
    assert item.text == "Короткий тизер."
