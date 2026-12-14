"""Dzen journal receipts identify materials, not independent publications.

These tests cover receipt identity only. The legacy PostStat join retained for
unambiguous ownership does not establish historical measurement provenance.
"""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from tgfarm.db.models import Base, Channel, CrosspostLog, Post, PostStat
from tgfarm.s8_analytics import attribution

NOW = datetime(2026, 12, 13, 12, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=1)
ARTICLE = "auMaterial12345"
OTHER_ARTICLE = "auDifferent67890"


@pytest.fixture
def journal(monkeypatch, tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'attribution.db').as_posix()}")
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    monkeypatch.setattr(attribution, "session_scope", scope)

    def post(public_id):
        with scope() as session:
            session.add(Channel(id=public_id, title=public_id, platform="dzen"))
            session.flush()
            row = Post(
                public_id=public_id, channel_id=public_id, status="published", published_at=NOW,
            )
            session.add(row)
            session.flush()
            session.add(PostStat(post_id=row.id, views=17, collected_at=NOW))

    def receipt(public_id="owner", *, url=None, remote_id=ARTICLE, created_at=NOW, status="posted"):
        with scope() as session:
            row = CrosspostLog(
                post_public_id=public_id, platform="dzen", status=status,
                remote_id=remote_id, url=url or f"https://dzen.ru/a/{ARTICLE}",
                created_at=created_at,
            )
            session.add(row)
            session.flush()
            return row.id

    yield post, receipt
    engine.dispose()


def _read():
    return attribution.collect_refs_and_measurements(cutoff=CUTOFF)


def _keys(rows):
    return [row.key for row in rows]


def test_repeated_receipts_count_one_material_and_join_stats_to_canonical_receipt(journal):
    post, receipt = journal
    post("owner")
    first = receipt()
    receipt(created_at=NOW + timedelta(minutes=1))

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert _keys(measurements) == [f"cp:{first}"]
    bucket = attribution.summarize_attribution(refs, measurements)["platforms"]["dzen"]
    assert bucket["publications"] == 1
    assert bucket["with_stats"] == 1
    assert bucket["coverage"] == 1.0


@pytest.mark.parametrize("alias", [
    f"https://dzen.ru/a/{ARTICLE}?utm_source=fixture#part",
    f"https://dzen.ru/b/{ARTICLE}",
    f"https://dzen.ru/media/editor/{ARTICLE}",
    f"https://DZEN.RU:443/a/{ARTICLE}",
])
def test_supported_url_aliases_are_one_article_identity(journal, alias):
    _, receipt = journal
    first = receipt()
    receipt(url=alias)

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert measurements == []


def test_distinct_article_ids_remain_distinct_even_for_one_owner(journal):
    _, receipt = journal
    first = receipt()
    second = receipt(url=f"https://dzen.ru/a/{OTHER_ARTICLE}", remote_id=OTHER_ARTICLE)

    refs, measurements = _read()

    assert refs == [
        attribution.PublicationRef("dzen", f"cp:{first}", True),
        attribution.PublicationRef("dzen", f"cp:{second}", True),
    ]
    assert measurements == []


def test_one_owner_multiple_materials_does_not_choose_a_snapshot_recipient(journal):
    post, receipt = journal
    post("owner")
    first = receipt()
    second = receipt(url=f"https://dzen.ru/a/{OTHER_ARTICLE}", remote_id=OTHER_ARTICLE)

    refs, measurements = _read()

    assert _keys(refs) == [f"cp:{first}", f"cp:{second}"]
    assert measurements == []
    bucket = attribution.summarize_attribution(refs, measurements)["platforms"]["dzen"]
    assert (bucket["publications"], bucket["with_stats"], bucket["coverage"]) == (2, 0, 0.0)


def test_same_material_with_different_owners_does_not_guess_measurements(journal):
    post, receipt = journal
    post("owner-a")
    post("owner-b")
    first = receipt("owner-a")
    receipt("owner-b", url=f"https://dzen.ru/b/{ARTICLE}")

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert measurements == []


@pytest.mark.parametrize("missing_owner", ["", " "])
def test_missing_owner_alongside_known_owner_is_ambiguous(journal, missing_owner):
    post, receipt = journal
    post("owner")
    first = receipt("owner")
    receipt(missing_owner)

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert measurements == []


def test_smallest_receipt_id_wins_even_when_it_has_later_time_and_no_remote_id(journal):
    post, receipt = journal
    post("owner")
    first = receipt(remote_id=None, created_at=NOW + timedelta(minutes=1))
    receipt(created_at=NOW)

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert _keys(measurements) == [f"cp:{first}"]


def test_material_without_any_remote_id_keeps_unknowable_semantics(journal):
    _, receipt = journal
    first = receipt(remote_id=None)
    receipt(remote_id="")

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", False)]
    assert measurements == []


def test_unrelated_material_owners_keep_their_own_legacy_snapshot_joins(journal):
    post, receipt = journal
    post("owner-a")
    post("owner-b")
    first = receipt("owner-a")
    second = receipt(
        "owner-b", url=f"https://dzen.ru/a/{OTHER_ARTICLE}", remote_id=OTHER_ARTICLE,
    )

    refs, measurements = _read()

    assert _keys(refs) == [f"cp:{first}", f"cp:{second}"]
    assert _keys(measurements) == [f"cp:{first}", f"cp:{second}"]


@pytest.mark.parametrize("invalid_url", [
    f"https://dzen.ru.evil.invalid/a/{ARTICLE}",
    "https://dzen.ru/profile/editor/create",
])
def test_invalid_material_urls_do_not_count_or_poison_valid_identity(journal, invalid_url):
    post, receipt = journal
    post("owner")
    first = receipt("owner")
    receipt("other-owner", url=invalid_url)

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert _keys(measurements) == [f"cp:{first}"]


@pytest.mark.parametrize("ignored", ["old", "failed"])
def test_dedup_and_owner_ambiguity_are_scoped_to_posted_in_window_receipts(journal, ignored):
    post, receipt = journal
    post("owner")
    first = receipt("owner")
    receipt(
        "other-owner",
        created_at=CUTOFF - timedelta(seconds=1) if ignored == "old" else NOW,
        status="failed" if ignored == "failed" else "posted",
    )

    refs, measurements = _read()

    assert refs == [attribution.PublicationRef("dzen", f"cp:{first}", True)]
    assert _keys(measurements) == [f"cp:{first}"]
