"""Known Dzen metric snapshots require an exact published receipt."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import sessionmaker

from tgfarm.db import session as session_mod
from tgfarm.db.models import Base
from tgfarm.db.models import Channel, CrosspostLog, Post, PostStat
from tgfarm.db.session import session_scope
from tgfarm.s8_analytics import dzen_web
from tgfarm.s8_analytics.dzen_web import DzenPublicationMetrics, record_publication_metrics
from tgfarm.s8_analytics.measurement_provenance import classify_snapshot


@pytest.fixture(autouse=True)
def _isolated_store(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{(tmp_path / 'dzen-metrics.db').as_posix()}")
    Base.metadata.create_all(engine)
    monkeypatch.setattr(session_mod, "_engine", engine)
    monkeypatch.setattr(session_mod, "_SessionFactory", sessionmaker(bind=engine, expire_on_commit=False))
    yield
    engine.dispose()


def _seed(*, public_id: str, hook: str, url: str, remote_id: str | None = None) -> None:
    with session_scope() as session:
        session.add(Channel(id=f"ch-{public_id}", title="Dzen", platform="dzen"))
        session.add(Post(
            public_id=public_id, channel_id=f"ch-{public_id}", status="published",
            published_at=datetime.now(UTC), hook=hook, body="text",
        ))
        session.add(CrosspostLog(
            post_public_id=public_id, platform="dzen", status="posted",
            remote_id=remote_id, url=url, created_at=datetime.now(UTC),
        ))


def _item(url: str, *, title: str, views: int) -> DzenPublicationMetrics:
    return DzenPublicationMetrics(
        url=url, remote_id=None, title=title, impressions=100, opens=20, views=views,
        reactions=5, comments=2, forwards=1,
    )


def _rows(public_id: str) -> list[PostStat]:
    with session_scope() as session:
        return list(session.scalars(
            select(PostStat).join(Post, Post.id == PostStat.post_id)
            .where(Post.public_id == public_id).order_by(PostStat.id)
        ).all())


def test_title_only_match_stays_unknown_and_does_not_mutate_receipt():
    hook = "Достаточно длинный заголовок для title-only Dzen matching"
    public_id = "dzen-title-only-provenance"
    _seed(public_id=public_id, hook=hook, url="https://dzen.ru/a/auOriginalReceipt")

    result = record_publication_metrics([_item(
        "https://dzen.ru/a/auScrapedArticle", title=hook, views=77,
    )])

    assert result["saved"] == 1
    assert result["matched_by_title"] == 1
    rows = _rows(public_id)
    assert len(rows) == 1
    assert (rows[0].platform, rows[0].collector, rows[0].material_key, rows[0].observed_day) == (None, None, None, None)
    with session_scope() as session:
        receipt = session.execute(
            select(CrosspostLog).where(CrosspostLog.post_public_id == public_id)
        ).scalar_one()
        assert receipt.remote_id is None
        assert receipt.url == "https://dzen.ru/a/auOriginalReceipt"


def test_exact_receipt_upserts_same_day_and_creates_next_day_snapshot(monkeypatch):
    public_id = "dzen-known-provenance"
    url = "https://dzen.ru/a/auKnownReceipt"
    _seed(public_id=public_id, hook="unrelated title", url=url, remote_id="auKnownReceipt")

    class Clock(datetime):
        value = datetime(2026, 12, 14, 10, tzinfo=UTC)

        @classmethod
        def now(cls, tz=None):
            return cls.value if tz else cls.value.replace(tzinfo=None)

    monkeypatch.setattr(dzen_web, "datetime", Clock)

    assert record_publication_metrics([_item(url, title="changed", views=10)])["saved"] == 1
    assert record_publication_metrics([_item(url, title="changed", views=20)])["saved"] == 1
    rows = _rows(public_id)
    assert len(rows) == 1
    assert (rows[0].views, rows[0].platform, rows[0].collector, rows[0].material_key, rows[0].observed_day) == (20, "dzen", "dzen_studio_v1", url, "2026-12-14")
    assert classify_snapshot(rows[0]).kind == "known"

    Clock.value = Clock.value + timedelta(days=1)
    assert record_publication_metrics([_item(url, title="changed", views=30)])["saved"] == 1
    rows = _rows(public_id)
    assert len(rows) == 2
    assert [row.observed_day for row in rows] == ["2026-12-14", "2026-12-15"]
    assert [row.views for row in rows] == [20, 30]


def test_duplicate_published_receipt_owner_refuses_known_snapshot():
    url = "https://dzen.ru/a/auCollisionReceipt"
    _seed(public_id="dzen-owner-a", hook="a", url=url, remote_id="auCollisionReceipt")
    _seed(public_id="dzen-owner-b", hook="b", url=url, remote_id="auCollisionReceipt")

    result = record_publication_metrics([_item(url, title="no matching title", views=11)])

    assert result["saved"] == 0
    assert result["unmatched"] == 1
    assert result["unmatched_samples"][0]["reason"] == "material_ownership_conflict"
    assert _rows("dzen-owner-a") == []
    assert _rows("dzen-owner-b") == []
