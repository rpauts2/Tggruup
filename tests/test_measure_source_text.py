"""The measurement tool must stay a reader, and it must measure the right thing.

Two contracts, both cheap to break and both expensive to break silently:

* **Read-only.** A diagnostic that can write is a diagnostic an operator has to
  think twice before running against the live base. `tools/measure_source_text.py`
  must never open the database without `mode=ro`, and must never issue anything
  but a `SELECT`.
* **The numbers are real.** Handing it a small database with known lengths must
  produce the counts the lengths imply — not a plausible-looking report built from
  the wrong column.
"""

from __future__ import annotations

import importlib.util
import re
import sqlite3
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "measure_source_text.py"


def _load():
    spec = importlib.util.spec_from_file_location("measure_source_text", TOOL)
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


def test_the_tool_never_opens_a_writable_connection():
    """The connection string is an f-string, so the check reads the source text.

    A `mode=ro` string without `uri=True` is treated by sqlite3 as a *filename*,
    which is how a "read-only" tool quietly creates a new database file. Both
    tokens have to be on the same call.
    """
    source = TOOL.read_text(encoding="utf-8")
    calls = list(re.finditer(r"sqlite3\.connect\(", source))
    assert calls, "the tool stopped connecting at all — did it move?"
    for match in calls:
        window = source[match.start() : match.start() + 300]
        assert "mode=ro" in window, f"writable connection near: {window[:120]}"
        assert "uri=True" in window, f"mode=ro without uri=True near: {window[:120]}"


def test_the_tool_issues_no_writes():
    """Any real write statement, in code or in SQL, is a broken contract."""
    source = TOOL.read_text(encoding="utf-8").upper()
    statements = re.findall(
        r"\b(?:INSERT\s+INTO|UPDATE\s+\w+\s+SET|DELETE\s+FROM|DROP\s+TABLE"
        r"|CREATE\s+TABLE|ALTER\s+TABLE|VACUUM)\b",
        source,
    )
    assert not statements, f"a diagnostic must not write: {statements}"


@pytest.fixture()
def seeded(tmp_path):
    db = tmp_path / "sample.db"
    connection = sqlite3.connect(db)
    connection.execute("create table raw_items (id integer primary key, text text)")
    connection.execute(
        "create table posts (id integer primary key, status text, reject_reason text)"
    )
    texts = ["короткий тизер"] * 6 + ["д" * 350] * 3 + ["д" * 900]
    connection.executemany("insert into raw_items (text) values (?)", [(t,) for t in texts])
    connection.executemany(
        "insert into posts (status, reject_reason) values ('rejected', ?)",
        [("length: 150 chars < min 200",), ("length: 280 chars < min 300",), ("copyright: x",)],
    )
    connection.execute("insert into posts (status, reject_reason) values ('published', null)")
    connection.commit()
    connection.close()
    return db


def test_counts_follow_the_stored_lengths(seeded):
    module = _load()
    connection = module._connect(seeded)
    try:
        report = module.measure(connection)
    finally:
        connection.close()

    assert report["raw_items_total"] == 10
    assert report["thin_items"] == 6
    assert report["usable_items"] == 4
    # The median is the length of the six short rows, measured from the stored
    # value rather than assumed from the literal above.
    short = len("короткий тизер")
    assert report["text_length"]["median"] == short
    assert report["text_length"]["max"] == 900


def test_length_shortfalls_are_measured_not_guessed(seeded):
    module = _load()
    connection = module._connect(seeded)
    try:
        report = module.measure(connection)
    finally:
        connection.close()

    # Shortfalls are 50 (150 < 200) and 20 (280 < 300); the median of two is the
    # midpoint, (50 + 20) / 2 = 35.
    gaps = report["length_reject_gaps"]
    assert gaps["count"] == 2
    assert gaps["within_50"] == 2
    assert gaps["within_20"] == 1
    assert gaps["median"] == 35
    assert report["reject_reasons"]["copyright"] == 1


def test_json_output_is_parseable(seeded, capsys):
    import json

    module = _load()
    assert module.main(["--db", str(seeded), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["raw_items_total"] == 10
