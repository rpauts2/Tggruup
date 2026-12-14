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
import json
import re
import sqlite3
from copy import deepcopy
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


@pytest.fixture()
def source_db(tmp_path):
    db = tmp_path / "sources #1.db"
    with sqlite3.connect(db) as connection:
        connection.execute(
            "create table raw_items (id integer primary key, source_id text, "
            "external_id text, url text, text text, fetched_at text)"
        )
        connection.execute("create table posts (status text, reject_reason text)")
        connection.executemany(
            "insert into raw_items values (?, ?, ?, ?, ?, ?)",
            [
                (1, "feed", "one", "https://user:password@NEWS.example/a?token=private", " x ", "2026-12-01"),
                (2, "feed", "two", "https://news.example/b", "a" * 350, "2026-12-02"),
                (3, "feed", "three", "file:///private", " " * 500, None),
            ],
        )
        connection.executemany(
            "insert into posts values ('rejected', ?)",
            [("length: 150 chars < min 200",), ("password=hidden: secret",)],
        )
    return db


def _snapshot(module, db, *, as_of="2026-12-13T10:00:00+00:00", **kwargs):
    connection = module._connect(db)
    try:
        return module.snapshot(connection, as_of=as_of, dataset_id="fixture-lineage", **kwargs)
    finally:
        connection.close()


def test_snapshot_counts_trimmed_text_domains_and_unstored_evidence(source_db):
    module = _load()
    report = _snapshot(module, source_db)
    assert report["as_of"] == "2026-12-13T10:00:00+00:00"
    assert report["thresholds"] == {"thin_below_chars": 200, "usable_at_least_chars": 300}
    assert report["summary"] == {
        "total": 3, "with_text": 2, "thin": 2, "usable": 1,
        "thin_share": 0.6667, "usable_share": 0.3333,
    }
    assert report["domains"]["news.example"]["total"] == 2
    assert report["domains"]["<unknown>"]["thin"] == 1
    assert report["reject_reasons"] == {"<other>": 1, "length": 1}
    assert report["enrichment_outcomes"] == "UNKNOWN"
    assert report["causal_lift"] == "UNKNOWN"
    serialized = json.dumps(report, allow_nan=False)
    for secret in ("password", "private", "hidden", "secret", "token", "https://", "feed", "one"):
        assert secret not in serialized
    assert [row["chars"] for row in report["items"]] == [1, 350, 0]


def test_snapshot_uses_settings_declared_default_and_explicit_override(source_db, monkeypatch):
    from tgfarm.core.settings import Settings

    monkeypatch.setenv("SOURCE_ENRICH_MIN_CHARS", "999")
    module = _load()
    default = int(Settings.model_fields["source_enrich_min_chars"].default)
    assert _snapshot(module, source_db)["thresholds"]["thin_below_chars"] == default
    custom = _snapshot(module, source_db, min_chars=400)
    assert custom["summary"]["thin"] == 3
    assert custom["thresholds"] == {"thin_below_chars": 400, "usable_at_least_chars": 400}


def test_connect_handles_uri_characters_and_rejects_writes(source_db):
    module = _load()
    connection = module._connect(source_db)
    try:
        assert connection.execute("select count(*) from raw_items").fetchone()[0] == 3
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            connection.execute("delete from raw_items")
    finally:
        connection.close()


def test_missing_db_does_not_create_a_file(tmp_path):
    module = _load()
    db = tmp_path / "absent.db"
    with pytest.raises(SystemExit):
        module._connect(db)
    assert db.exists() is False


def test_comparison_keeps_common_cohort_separate_from_new_items(source_db):
    module = _load()
    before = _snapshot(module, source_db)
    with sqlite3.connect(source_db) as connection:
        connection.execute("update raw_items set text=? where id=1", ("b" * 400,))
        connection.execute("delete from raw_items where id=3")
        connection.execute(
            "insert into raw_items values (4, 'feed', 'four', 'https://new.example/a', ?, null)",
            ("c" * 400,),
        )
    after = _snapshot(module, source_db, as_of="2026-12-13T11:00:00+00:00")
    result = module.compare_snapshots(before, after)
    assert result["status"] == "comparable"
    assert result["cohort"] == {"common": 2, "added": 1, "removed": 1}
    assert result["common_cohort"] == {
        "before": {
            "total": 2, "with_text": 2, "thin": 1, "usable": 1,
            "thin_share": 0.5, "usable_share": 0.5,
        },
        "after": {"total": 2, "with_text": 2, "thin": 0, "usable": 2, "thin_share": 0.0, "usable_share": 1.0},
        "thin_share_delta": -0.5, "usable_share_delta": 0.5,
    }
    assert result["transitions"] == {
        "thin_to_usable": 1, "usable_to_thin": 0, "length_increased": 1, "length_decreased": 0,
    }
    assert result["common_domains"]["news.example"] == result["common_cohort"]
    assert result["causal_lift"] == "UNKNOWN"


@pytest.mark.parametrize("change", ["dataset", "threshold", "time", "identity", "empty", "domain"])
def test_incomparable_snapshots_do_not_report_deltas(source_db, change):
    module = _load()
    before = _snapshot(module, source_db)
    after = deepcopy(before)
    after["as_of"] = "2026-12-13T11:00:00+00:00"
    if change == "dataset":
        after["dataset_sha256"] = "0" * 64
    elif change == "threshold":
        after = _snapshot(module, source_db, as_of=after["as_of"], min_chars=400)
    elif change == "time":
        after["as_of"] = "2026-12-13T09:00:00+00:00"
    elif change == "identity":
        after["identity_complete"] = False
    elif change == "empty":
        after["items"] = []
        after["summary"] = {
            "total": 0, "with_text": 0, "thin": 0, "usable": 0,
            "thin_share": None, "usable_share": None,
        }
        after["domains"] = {}
    elif change == "domain":
        after["items"][0]["domain"] = "changed.example"
        after["domains"]["changed.example"] = {
            "total": 1, "with_text": 1, "thin": 1, "usable": 0,
            "thin_share": 1.0, "usable_share": 0.0,
        }
        after["domains"]["news.example"] = {
            "total": 1, "with_text": 1, "thin": 0, "usable": 1,
            "thin_share": 0.0, "usable_share": 1.0,
        }
    report = module.compare_snapshots(before, after)
    assert report["status"] == "incomparable"
    assert report["common_cohort"] is None
    if change == "identity":
        assert report["cohort"] == {"common": None, "added": None, "removed": None}


def test_duplicate_material_identity_cannot_be_paired(source_db):
    module = _load()
    with sqlite3.connect(source_db) as connection:
        connection.execute(
            "insert into raw_items values (4, 'feed', 'one', 'https://news.example/a', 'other', null)"
        )
    report = _snapshot(module, source_db)
    assert report["identity_complete"] is False
    assert report["items"] == []


@pytest.mark.parametrize("field,value", [("chars", -1), ("chars", True), ("key_sha256", "bad")])
def test_malformed_snapshot_fails_closed(source_db, field, value):
    module = _load()
    before = _snapshot(module, source_db)
    after = deepcopy(before)
    after["items"][0][field] = value
    with pytest.raises(ValueError, match="snapshot"):
        module.compare_snapshots(before, after)


@pytest.mark.parametrize("change", [
    "bool_total", "wrong_total", "wrong_share", "nan", "domain_count", "lineage", "bool_identity",
])
def test_inconsistent_snapshot_counters_are_rejected(source_db, change):
    module = _load()
    before = _snapshot(module, source_db)
    after = deepcopy(before)
    if change == "bool_total":
        after["summary"]["total"] = True
    elif change == "wrong_total":
        after["summary"]["total"] = 10
    elif change == "wrong_share":
        after["summary"]["thin_share"] = 0.0
    elif change == "nan":
        after["summary"]["thin_share"] = float("nan")
    elif change == "domain_count":
        after["domains"]["news.example"]["total"] = 9
    elif change == "lineage":
        after["dataset_sha256"] = None
    elif change == "bool_identity":
        after["identity_complete"] = 1
    with pytest.raises(ValueError, match="snapshot"):
        module.compare_snapshots(before, after)


@pytest.mark.parametrize("field,value", [
    ("schema_version", True), ("evidence_kind", "live_approved"), ("length_basis", "bad"),
])
def test_two_snapshots_with_the_same_malformed_markers_are_rejected(source_db, field, value):
    module = _load()
    before = _snapshot(module, source_db)
    before[field] = value
    after = deepcopy(before)
    after["as_of"] = "2026-12-13T11:00:00+00:00"
    with pytest.raises(ValueError, match="snapshot"):
        module.compare_snapshots(before, after)


def test_loaded_snapshot_domain_cannot_echo_arbitrary_data(source_db):
    module = _load()
    before = _snapshot(module, source_db)
    before["items"][0]["domain"] = "password=hidden"
    before["domains"]["password=hidden"] = before["domains"].pop("news.example")
    with pytest.raises(ValueError, match="snapshot"):
        module.compare_snapshots(before, deepcopy(before))


def test_huge_share_is_rejected_as_safe_value_error(source_db):
    module = _load()
    before = _snapshot(module, source_db)
    before["summary"]["thin_share"] = 10 ** 1000
    with pytest.raises(ValueError, match="snapshot"):
        module.compare_snapshots(before, deepcopy(before))


def test_snapshot_missing_identity_is_explicit_unknown(seeded):
    module = _load()
    snapshot = _snapshot(module, seeded)
    assert snapshot["identity_complete"] is False
    assert snapshot["items"] == []
    assert snapshot["summary"]["total"] == 10
    assert snapshot["domains"]["<unknown>"]["total"] == 10


@pytest.mark.parametrize("as_of", ["2026-12-13", "invalid", "2026-12-13T12:00:00"])
def test_snapshot_requires_explicit_timezone(source_db, as_of):
    module = _load()
    with pytest.raises(ValueError, match="timestamp"):
        _snapshot(module, source_db, as_of=as_of)


def test_snapshot_empty_denominators_are_unknown(tmp_path):
    module = _load()
    db = tmp_path / "empty.db"
    with sqlite3.connect(db) as connection:
        connection.execute("create table raw_items (text text)")
    report = _snapshot(module, db)
    assert report["summary"]["thin_share"] is None
    assert report["summary"]["usable_share"] is None
    assert report["reject_reasons"] == "UNKNOWN"


def test_snapshot_is_one_read_transaction_during_concurrent_write(source_db):
    module = _load()
    with sqlite3.connect(source_db) as writer:
        writer.execute("pragma journal_mode=wal")
    connection = module._connect(source_db)
    writes = []

    def on_read(statement):
        if statement == "select reject_reason from posts where status='rejected'":
            with sqlite3.connect(source_db) as writer:
                writer.execute("insert into posts values ('rejected', 'quality: later')")
            writes.append(1)

    connection.set_trace_callback(on_read)
    try:
        report = module.snapshot(
            connection, as_of="2026-12-13T10:00:00+00:00", dataset_id="fixture",
        )
    finally:
        connection.close()
    assert writes == [1]
    assert report["reject_reasons"] == {"<other>": 1, "length": 1}
    with sqlite3.connect(source_db) as writer:
        assert writer.execute("select count(*) from posts").fetchone()[0] == 3


def test_cli_snapshot_and_comparison_reach_real_consumers(source_db, tmp_path, capsys):
    module = _load()
    before_file = tmp_path / "before.json"
    args = ["--db", str(source_db), "--snapshot", "--dataset-id", "fixture-lineage"]
    assert module.main([
        *args, "--as-of", "2026-12-13T10:00:00+00:00", "--output", str(before_file),
    ]) == 0
    after_file = tmp_path / "after.json"
    assert module.main([
        *args, "--as-of", "2026-12-13T11:00:00+00:00", "--output", str(after_file),
    ]) == 0
    assert module.main(["--before", str(before_file), "--after", str(after_file)]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "comparable"
    assert report["common_cohort"]["thin_share_delta"] == 0


def test_cli_cannot_overwrite_database_or_existing_report(source_db, tmp_path, capsys):
    module = _load()
    original = source_db.read_bytes()
    args = [
        "--db", str(source_db), "--snapshot", "--dataset-id", "fixture",
        "--as-of", "2026-12-13T10:00:00+00:00",
    ]
    assert module.main([*args, "--output", str(source_db)]) == 2
    assert source_db.read_bytes() == original
    target = tmp_path / "existing.json"
    target.write_text("keep", encoding="utf-8")
    assert module.main([*args, "--output", str(target)]) == 2
    assert target.read_text(encoding="utf-8") == "keep"
    captured = capsys.readouterr()
    assert str(source_db) not in captured.err
