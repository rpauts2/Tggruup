"""The warmed vector index keeps the newest rows when the cap bites.

``sync_from_db`` is bounded by a row cap. A bare ``LIMIT`` walks the table in
rowid order, so on an archive past the cap the index held the *oldest* rows and
none of the recent history that deduplication and clustering are judged against.
"""

from __future__ import annotations

import numpy as np
import pytest
from sqlalchemy import LargeBinary, create_engine
from sqlalchemy.orm import DeclarativeBase, Mapped, Session, mapped_column

from tgfarm.db.vector import get_index, pack, sync_from_db

DIM = 4


class _Base(DeclarativeBase):
    pass


class _Item(_Base):
    __tablename__ = "warm_index_items"

    id: Mapped[int] = mapped_column(primary_key=True)
    embedding: Mapped[bytes | None] = mapped_column(LargeBinary)


@pytest.fixture
def index():
    get_index(dim=DIM).clear()
    yield get_index()
    get_index().clear()


def _seed(session: Session, rows: int, *, embedded_from: int = 1) -> None:
    for row_id in range(1, rows + 1):
        blob = None
        if row_id >= embedded_from:
            # A constant vector (``full``) is collinear for every row, so cosine
            # is 1.0 against every neighbour and the search tie-break is
            # arbitrary. Squaring one axis gives each row a distinct direction
            # while keeping the query buildable from the row id alone.
            vec = np.full(DIM, float(row_id), dtype=np.float32)
            vec[0] = float(row_id) ** 2
            blob = pack(vec)
        session.add(_Item(id=row_id, embedding=blob))
    session.commit()


def _session():
    engine = create_engine("sqlite://")
    _Base.metadata.create_all(engine)
    return Session(engine)


def test_cap_keeps_the_newest_rows(index):
    with _session() as session:
        _seed(session, 12)
        assert sync_from_db(session, _Item, limit=5) == 5

    assert sorted(index.keys) == [8, 9, 10, 11, 12]


def test_under_the_cap_every_embedded_row_is_loaded(index):
    with _session() as session:
        _seed(session, 6, embedded_from=3)  # rows 1-2 carry no embedding
        assert sync_from_db(session, _Item, limit=100) == 4

    assert sorted(index.keys) == [3, 4, 5, 6]


def test_a_search_on_the_capped_index_still_answers(index):
    with _session() as session:
        _seed(session, 20)
        sync_from_db(session, _Item, limit=3)

    query = np.full(DIM, 20.0, dtype=np.float32)
    query[0] = 20.0**2
    top = index.search(query, top_k=1)
    assert [key for key, _ in top] == [20]
