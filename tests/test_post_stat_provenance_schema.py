"""Nullable metric identity must migrate without inventing historical origin.

Only isolated temporary databases are used. This storage contract does not
authorize writers to fill provenance until their readers/upserts are coordinated.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from tgfarm.db.bootstrap import (
    _scalar_defaults,
    apply_additive_migrations,
    plan_additive_migrations,
)
from tgfarm.db.models import Base, Channel, Post, PostStat

IDENTITY = ("platform", "material_key", "collector", "observed_day")
WIDTHS = {"platform": 32, "collector": 64, "material_key": 256, "observed_day": 10}
INDEX = "uq_post_stats_material_collector_day"
OLD_COLUMNS = (
    "id", "post_id", "impressions", "opens", "views", "reactions", "comments",
    "forwards", "collected_at",
)
OLD_ROWS = [
    (41, 901, 240, 120, 80, 9, 3, 2, "2025-03-04 05:06:07.123456"),
    (42, 901, 240, 120, 80, 9, 3, 2, "2025-03-04 05:06:07.123456"),
    (73, 902, 14, 0, 0, 0, 0, 0, "2024-12-31 23:59:59.000001"),
]
OLD_DDL = """
CREATE TABLE post_stats (
    id INTEGER NOT NULL PRIMARY KEY AUTOINCREMENT,
    post_id INTEGER NOT NULL,
    impressions INTEGER NOT NULL,
    opens INTEGER NOT NULL,
    views INTEGER NOT NULL,
    reactions INTEGER NOT NULL,
    comments INTEGER NOT NULL,
    forwards INTEGER NOT NULL,
    collected_at DATETIME NOT NULL
)
"""


def _legacy_engine(tmp_path, name="legacy.db"):
    engine = create_engine(f"sqlite:///{(tmp_path / name).as_posix()}")
    with engine.begin() as connection:
        connection.execute(text(OLD_DDL))
        connection.execute(text("CREATE INDEX ix_post_stats_post_id ON post_stats (post_id)"))
        connection.execute(text(
            "CREATE INDEX ix_post_stats_post_time ON post_stats (post_id, collected_at)"
        ))
        names = ", ".join(OLD_COLUMNS)
        values = ", ".join(f":{name}" for name in OLD_COLUMNS)
        for row in OLD_ROWS:
            connection.execute(
                text(f"INSERT INTO post_stats ({names}) VALUES ({values})"),
                dict(zip(OLD_COLUMNS, row, strict=True)),
            )
    return engine


def _schema(engine):
    inspector = inspect(engine)
    columns = {
        col["name"]: (str(col["type"]), col["nullable"], col["default"])
        for col in inspector.get_columns("post_stats")
    }
    indexes = {
        ix["name"]: (tuple(ix["column_names"]), bool(ix["unique"]))
        for ix in inspector.get_indexes("post_stats")
    }
    return columns, indexes


def _all_rows(engine):
    with engine.begin() as connection:
        return connection.execute(text("SELECT * FROM post_stats ORDER BY id")).all()


@pytest.fixture(params=["fresh", "migrated"])
def metric_engine(tmp_path, request):
    if request.param == "fresh":
        engine = create_engine(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
        Base.metadata.create_all(engine)
    else:
        engine = _legacy_engine(tmp_path)
        apply_additive_migrations(engine)
    try:
        yield engine
    finally:
        engine.dispose()


def _insert(engine, *, owner=901, **identity):
    values = {
        "post_id": owner, "impressions": 10, "opens": 5, "views": 3,
        "reactions": 2, "comments": 1, "forwards": 0,
        "collected_at": "2026-01-02 03:04:05.000001", **identity,
    }
    names = ", ".join(values)
    bindings = ", ".join(f":{name}" for name in values)
    with engine.begin() as connection:
        connection.execute(text(f"INSERT INTO post_stats ({names}) VALUES ({bindings})"), values)


@pytest.mark.parametrize("name,width", list(WIDTHS.items()))
def test_identity_columns_have_no_fabricated_default(name, width):
    column = PostStat.__table__.c[name]
    assert str(column.type) == f"VARCHAR({width})"
    assert column.nullable is True
    assert column.default is None
    assert column.server_default is None
    assert name not in _scalar_defaults(PostStat.__table__)


def test_fresh_and_migrated_schema_match_and_keep_history(tmp_path):
    fresh = create_engine(f"sqlite:///{(tmp_path / 'fresh.db').as_posix()}")
    legacy = _legacy_engine(tmp_path)
    try:
        Base.metadata.create_all(fresh)
        before = _all_rows(legacy)
        assert [tuple(row) for row in before] == OLD_ROWS
        statements = plan_additive_migrations(legacy)
        expected_columns = {
            f'ALTER TABLE "post_stats" ADD COLUMN "{name}" VARCHAR({width})'
            for name, width in WIDTHS.items()
        }
        assert set(statements) == expected_columns | {
            f"CREATE UNIQUE INDEX {INDEX} ON post_stats "
            "(platform, material_key, collector, observed_day)"
        }
        # All column additions must precede the index that consumes them.
        assert all(statement.startswith("ALTER TABLE") for statement in statements[:4])
        assert statements[4].startswith("CREATE UNIQUE INDEX")
        assert _all_rows(legacy) == before, "migration preview must be read-only"
        assert apply_additive_migrations(legacy) == 4
        assert _schema(legacy) == _schema(fresh)
        columns, indexes = _schema(legacy)
        assert set(columns) == set(OLD_COLUMNS) | set(IDENTITY)
        assert indexes[INDEX] == (IDENTITY, True)
        with legacy.begin() as connection:
            stored = connection.execute(text(
                f"SELECT {', '.join(OLD_COLUMNS)}, platform, collector, material_key, observed_day "
                "FROM post_stats ORDER BY id"
            )).all()
        assert [tuple(row) for row in stored] == [row + (None,) * 4 for row in OLD_ROWS]
    finally:
        legacy.dispose()
        fresh.dispose()


def test_legacy_null_rows_can_continue_to_coexist(metric_engine):
    before = len(_all_rows(metric_engine))
    with metric_engine.begin() as connection:
        existing = connection.execute(text(
            "SELECT COUNT(*) FROM post_stats WHERE post_id=901 AND "
            "platform IS NULL AND collector IS NULL AND material_key IS NULL AND observed_day IS NULL"
        )).scalar()
    _insert(metric_engine)
    _insert(metric_engine)
    with metric_engine.begin() as connection:
        count = connection.execute(text(
            "SELECT COUNT(*) FROM post_stats WHERE post_id=901 AND "
            "platform IS NULL AND collector IS NULL AND material_key IS NULL AND observed_day IS NULL"
        )).scalar()
    assert count == existing + 2
    assert len(_all_rows(metric_engine)) == before + 2


@pytest.mark.parametrize("owner", [901, 902])
def test_known_identity_is_unique_even_for_a_different_local_owner(metric_engine, owner):
    identity = {
        "platform": "dzen", "material_key": "dzen:article-a",
        "collector": "dzen_web", "observed_day": "2026-01-02",
    }
    _insert(metric_engine, **identity)
    before = _all_rows(metric_engine)
    with pytest.raises(IntegrityError, match="UNIQUE constraint failed: post_stats.platform"):
        _insert(metric_engine, owner=owner, **identity)
    assert _all_rows(metric_engine) == before


@pytest.mark.parametrize("changed,value", [
    ("platform", "telegram"), ("material_key", "dzen:article-b"),
    ("collector", "dzen_export"), ("observed_day", "2026-01-03"),
])
def test_distinct_identity_components_do_not_collide(metric_engine, changed, value):
    identity = {
        "platform": "dzen", "material_key": "dzen:article-a",
        "collector": "dzen_web", "observed_day": "2026-01-02",
    }
    before = len(_all_rows(metric_engine))
    _insert(metric_engine, **identity)
    _insert(metric_engine, **{**identity, changed: value})
    assert len(_all_rows(metric_engine)) == before + 2


@pytest.mark.parametrize("unknown", IDENTITY)
def test_any_unknown_identity_component_preserves_null_semantics(metric_engine, unknown):
    identity = {
        "platform": "dzen", "material_key": "dzen:article-a",
        "collector": "dzen_web", "observed_day": "2026-01-02",
        unknown: None,
    }
    before = len(_all_rows(metric_engine))
    _insert(metric_engine, **identity)
    _insert(metric_engine, owner=902, **identity)
    assert len(_all_rows(metric_engine)) == before + 2


def test_old_constructor_keeps_provenance_unknown_on_insert_and_read(tmp_path):
    engine = create_engine(f"sqlite:///{(tmp_path / 'orm.db').as_posix()}")
    Base.metadata.create_all(engine)
    observed = datetime(2025, 4, 3, 2, 1, 0, 123456, tzinfo=UTC)
    try:
        with Session(engine) as session:
            session.add(Channel(id="schema-test", title="Isolated"))
            session.flush()
            post = Post(public_id="schema-post", channel_id="schema-test")
            session.add(post)
            session.flush()
            stat = PostStat(post_id=post.id, views=99, collected_at=observed)
            assert tuple(getattr(stat, name) for name in IDENTITY) == (None,) * 4
            session.add(stat)
            session.commit()
            stat_id = stat.id
        with Session(engine) as session:
            stored = session.get(PostStat, stat_id)
            assert tuple(getattr(stored, name) for name in IDENTITY) == (None,) * 4
            assert (stored.views, stored.impressions, stored.opens) == (99, 0, 0)
            assert stored.collected_at.replace(tzinfo=UTC) == observed
    finally:
        engine.dispose()


def test_second_migration_leaves_exact_rows_and_empty_plan(metric_engine):
    _insert(metric_engine, platform="telegram", material_key="telegram:chat1:message9",
            collector="telegram_user", observed_day="2026-01-02")
    before = _all_rows(metric_engine)
    assert plan_additive_migrations(metric_engine) == []
    assert apply_additive_migrations(metric_engine) == 0
    assert plan_additive_migrations(metric_engine) == []
    assert _all_rows(metric_engine) == before
