#!/usr/bin/env python3
"""How much source text does the farm actually have, and what does it cost?

This is the read-only measurement P40-B asks for: the length and copyright gates
reject drafts *because* the text they were written from is a headline. Before the
enrichment step (S1 `enrich_thin_items`) can be called a fix, the shape of the
problem has to be a number, not an adjective.

What it reads: `raw_items.text` and the reject reasons on `posts`. What it never
does: open a network connection, write a row, or touch a database that is not
opened with `mode=ro`. There is no `sqlite3.connect` without the URI here — that
is the point, and `tests/test_measure_source_text.py` asserts it on this file's
own source so the guarantee cannot rot.

Legacy output describes whole-base lengths and rejection categories. Dated
snapshots use trimmed text, S1's declared enrichment threshold (or --min-chars),
and a diagnostic usable length of at least 300. Length alone proves neither
article quality nor a successful enrichment request. Stored fetch/redirect/
paywall outcomes are unavailable and remain UNKNOWN.

  total items, how many are "thin" (<200 chars, the composer's floor),
  how many are "usable" (>=300, enough for the smallest real post),
  the reject-reason histogram that this thinness feeds,
  and, for the length rejects, how far below the floor the draft fell.

Usage:

    python tools/measure_source_text.py                     # tgfarm.db, read-only
    python tools/measure_source_text.py --db /path/x.db
    python tools/measure_source_text.py --json
    python tools/measure_source_text.py --snapshot --dataset-id my-copy \
        --as-of 2026-12-13T10:00:00+00:00 --output before.json
    python tools/measure_source_text.py --before before.json --after after.json
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sqlite3
import statistics
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / "tgfarm.db"
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tgfarm.core.settings import Settings  # noqa: E402 - standalone tool bootstrap

#: Declared S1 default, without loading operator credentials or .env settings.
THIN_THRESHOLD = int(Settings.model_fields["source_enrich_min_chars"].default)
#: Enough body for the smallest real post even after the gate trims it.
USABLE_THRESHOLD = 300

_LENGTH_REASON = re.compile(r"(\d+)\s*chars\s*<\s*min\s+(\d+)")
_KNOWN_REASONS = frozenset({
    "length", "copyright", "structure", "language", "vocabulary", "links",
    "source_freshness", "facts", "disclaimer", "redundancy", "cliches",
    "tone", "relevance", "quality", "uniqueness", "<none>",
})


def _connect(db: Path) -> sqlite3.Connection:
    """A read-only connection. Never a plain path: that can create the file."""
    if not db.exists():
        raise SystemExit("database not found")
    return sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True)


def _timestamp(value: str) -> str:
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError
        return parsed.astimezone(UTC).isoformat()
    except (TypeError, ValueError) as exc:
        raise ValueError("A timezone-aware timestamp is required.") from exc


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value, ensure_ascii=True, sort_keys=True).encode()).hexdigest()


def _domain(url: str | None) -> str:
    try:
        parsed = urlsplit(url or "")
        host = (parsed.hostname or "").rstrip(".").lower().encode("idna").decode("ascii")
        if parsed.scheme.lower() not in {"http", "https"} or not host:
            return "<unknown>"
        if re.fullmatch(r"[a-z0-9.-]+", host) is None:
            return "<unknown>"
        return host
    except (ValueError, UnicodeError):
        return "<unknown>"


def _counts(lengths: list[int], thin: int, usable: int) -> dict:
    total = len(lengths)
    thin_count = sum(value < thin for value in lengths)
    usable_count = sum(value >= usable for value in lengths)
    return {
        "total": total, "with_text": sum(value > 0 for value in lengths),
        "thin": thin_count, "usable": usable_count,
        "thin_share": round(thin_count / total, 4) if total else None,
        "usable_share": round(usable_count / total, 4) if total else None,
    }


def _reject_reasons(connection: sqlite3.Connection) -> dict | str:
    columns = {row[0] for row in connection.execute("select * from posts limit 0").description}
    if not {"status", "reject_reason"} <= columns:
        return "UNKNOWN"
    reasons: dict[str, int] = {}
    for (reason,) in connection.execute("select reject_reason from posts where status='rejected'"):
        head = str(reason or "<none>").split(":", 1)[0].strip() or "<none>"
        safe = head if head in _KNOWN_REASONS else "<other>"
        reasons[safe] = reasons.get(safe, 0) + 1
    return dict(sorted(reasons.items()))


def snapshot(
    connection: sqlite3.Connection, *, as_of: str, dataset_id: str,
    min_chars: int = THIN_THRESHOLD,
) -> dict:
    """Read a dated corpus snapshot; never claim stored text proves a fetch.

    ``dataset_id`` is an operator-supplied stable lineage label, hashed in output.
    Thin means stripped text below S1's declared default, or an explicit override.
    Usable is a diagnostic length threshold, not a generation-quality verdict.
    No timestamp defaults to the current clock. Post reasons are a whole-base
    histogram: the schema does not tie a rejection to an enrichment attempt.
    """
    observed_at = _timestamp(as_of)
    if not isinstance(dataset_id, str) or not dataset_id.strip():
        raise ValueError("A dataset lineage is required.")
    if type(min_chars) is not int or min_chars < 1:
        raise ValueError("A positive text threshold is required.")
    usable = max(USABLE_THRESHOLD, min_chars)
    lineage = _digest(dataset_id)
    started = not connection.in_transaction
    if started:
        connection.execute("begin")
    try:
        columns = {row[0] for row in connection.execute("select * from raw_items limit 0").description}
        if "text" not in columns:
            raise ValueError("Source text schema is unavailable.")
        available = [name for name in ("source_id", "external_id", "url", "text") if name in columns]
        lengths: list[int] = []
        domains: dict[str, list[int]] = {}
        items: list[dict] = []
        identities: set[str] = set()
        complete = {"source_id", "external_id"} <= columns
        for values in connection.execute("select " + ", ".join(available) + " from raw_items order by rowid"):
            row = dict(zip(available, values, strict=True))
            chars = len((row.get("text") or "").strip())
            domain = _domain(row.get("url"))
            lengths.append(chars)
            domains.setdefault(domain, []).append(chars)
            if not row.get("source_id") or not row.get("external_id"):
                complete = False
                continue
            key = _digest([lineage, row["source_id"], row["external_id"]])
            if key in identities:
                complete = False
            identities.add(key)
            items.append({"key_sha256": key, "domain": domain, "chars": chars})
        tables = {row[0] for row in connection.execute("select name from sqlite_master where type='table'")}
        reasons = _reject_reasons(connection) if "posts" in tables else "UNKNOWN"
        return {
            "schema_version": 1, "kind": "source_text_snapshot",
            "evidence_kind": "read_only_snapshot", "as_of": observed_at,
            "dataset_sha256": lineage,
            "thresholds": {"thin_below_chars": min_chars, "usable_at_least_chars": usable},
            "length_basis": "python_unicode_strip_chars",
            "summary": _counts(lengths, min_chars, usable),
            "domains": {
                domain: _counts(group, min_chars, usable)
                for domain, group in sorted(domains.items())
            },
            "identity_complete": complete, "items": items if complete else [],
            "reject_reasons": reasons, "reject_reasons_scope": "all_current_rejected_posts",
            "enrichment_outcomes": "UNKNOWN", "causal_lift": "UNKNOWN",
        }
    finally:
        if started:
            connection.rollback()


def _snapshot_items(value: dict) -> dict[str, dict]:
    if (
        type(value.get("schema_version")) is not int or value["schema_version"] != 1
        or value.get("kind") != "source_text_snapshot"
        or value.get("evidence_kind") != "read_only_snapshot"
        or value.get("length_basis") != "python_unicode_strip_chars"
    ):
        raise ValueError("Unsupported source snapshot.")
    _timestamp(value.get("as_of"))
    thresholds = value.get("thresholds") or {}
    thin = thresholds.get("thin_below_chars")
    usable = thresholds.get("usable_at_least_chars")
    if type(thin) is not int or type(usable) is not int or not 0 < thin <= usable:
        raise ValueError("Invalid snapshot thresholds.")
    lineage = value.get("dataset_sha256")
    if not isinstance(lineage, str) or re.fullmatch(r"[a-f0-9]{64}", lineage) is None:
        raise ValueError("Invalid snapshot lineage.")
    if type(value.get("identity_complete")) is not bool:
        raise ValueError("Invalid snapshot identity state.")
    items = value.get("items")
    if not isinstance(items, list):
        raise ValueError("Invalid snapshot items.")
    result: dict[str, dict] = {}
    for item in items:
        key = item.get("key_sha256") if isinstance(item, dict) else None
        if not isinstance(key, str) or re.fullmatch(r"[a-f0-9]{64}", key) is None:
            raise ValueError("Invalid snapshot identity.")
        if key in result or type(item.get("chars")) is not int or item["chars"] < 0:
            raise ValueError("Invalid snapshot length or duplicate identity.")
        if not _safe_domain(item.get("domain")):
            raise ValueError("Invalid snapshot domain.")
        result[key] = item
    summary = value.get("summary")
    domains = value.get("domains")
    _validate_counts(summary)
    if not isinstance(domains, dict):
        raise ValueError("Invalid snapshot domain counters.")
    for domain, counters in domains.items():
        if not _safe_domain(domain):
            raise ValueError("Invalid snapshot domain.")
        _validate_counts(counters)
    for field in ("total", "with_text", "thin", "usable"):
        if sum(counters[field] for counters in domains.values()) != summary[field]:
            raise ValueError("Inconsistent snapshot domain counters.")
    if value["identity_complete"]:
        expected = _counts([item["chars"] for item in items], thin, usable)
        if summary != expected:
            raise ValueError("Inconsistent snapshot summary.")
        groups: dict[str, list[int]] = {}
        for item in items:
            groups.setdefault(item["domain"], []).append(item["chars"])
        if domains != {domain: _counts(lengths, thin, usable) for domain, lengths in groups.items()}:
            raise ValueError("Inconsistent snapshot domain counters.")
    return result


def _validate_counts(value: dict) -> None:
    if not isinstance(value, dict):
        raise ValueError("Invalid snapshot counters.")
    for field in ("total", "with_text", "thin", "usable"):
        if type(value.get(field)) is not int or value[field] < 0:
            raise ValueError("Invalid snapshot counters.")
    total = value["total"]
    if any(value[field] > total for field in ("with_text", "thin", "usable")):
        raise ValueError("Invalid snapshot denominator.")
    for field in ("thin", "usable"):
        share = value.get(field + "_share")
        expected = round(value[field] / total, 4) if total else None
        if total:
            # Range-check first: a huge integer must not reach float conversion.
            if (
                type(share) not in (int, float) or not 0 <= share <= 1
                or not math.isfinite(share) or share != expected
            ):
                raise ValueError("Invalid snapshot share.")
        elif share is not None:
            raise ValueError("Invalid snapshot empty denominator.")


def _safe_domain(value: str) -> bool:
    return isinstance(value, str) and (
        value == "<unknown>" or (
            re.fullmatch(r"[a-z0-9.-]+", value) is not None
            and _domain("https://" + value) == value
        )
    )


def compare_snapshots(before: dict, after: dict) -> dict:
    """Compare text lengths only for a common, provable corpus lineage.

    Added/removed rows are separate denominators. Even a common item's growth
    cannot establish enrichment success: it may have changed for other reasons.
    """
    old, new = _snapshot_items(before), _snapshot_items(after)
    common = old.keys() & new.keys()
    reasons: list[str] = []
    if before.get("dataset_sha256") != after.get("dataset_sha256"):
        reasons.append("different_dataset_lineage")
    if (
        before.get("thresholds") != after.get("thresholds")
        or before.get("length_basis") != after.get("length_basis")
    ):
        reasons.append("different_measurement_definition")
    before_at = datetime.fromisoformat(_timestamp(before["as_of"]))
    after_at = datetime.fromisoformat(_timestamp(after["as_of"]))
    if before_at >= after_at:
        reasons.append("timestamps_not_increasing")
    identity_known = before["identity_complete"] and after["identity_complete"]
    if not identity_known:
        reasons.append("identity_unknown")
    if not common:
        reasons.append("no_common_cohort")
    if any(old[key]["domain"] != new[key]["domain"] for key in common):
        reasons.append("material_domain_changed")
    result = {
        "schema_version": 1, "kind": "source_text_comparison",
        "status": "incomparable" if reasons else "comparable",
        "before_as_of": before["as_of"], "after_as_of": after["as_of"],
        "reasons": reasons, "common_cohort": None, "common_domains": None,
        "cohort": {
            "common": len(common), "added": len(new.keys() - old.keys()),
            "removed": len(old.keys() - new.keys()),
        },
        "transitions": None, "causal_lift": "UNKNOWN", "enrichment_outcomes": "UNKNOWN",
    }
    if not identity_known:
        result["cohort"] = {"common": None, "added": None, "removed": None}
    if reasons:
        return result
    thin = before["thresholds"]["thin_below_chars"]
    usable = before["thresholds"]["usable_at_least_chars"]

    def delta(keys) -> dict:
        a = _counts([old[key]["chars"] for key in keys], thin, usable)
        b = _counts([new[key]["chars"] for key in keys], thin, usable)
        return {
            "before": a, "after": b,
            "thin_share_delta": round(b["thin_share"] - a["thin_share"], 4),
            "usable_share_delta": round(b["usable_share"] - a["usable_share"], 4),
        }

    result["common_cohort"] = delta(common)
    result["common_domains"] = {
        domain: delta([key for key in common if old[key]["domain"] == domain])
        for domain in sorted({old[key]["domain"] for key in common})
    }
    result["transitions"] = {
        "thin_to_usable": sum(old[key]["chars"] < thin and new[key]["chars"] >= usable for key in common),
        "usable_to_thin": sum(old[key]["chars"] >= usable and new[key]["chars"] < thin for key in common),
        "length_increased": sum(new[key]["chars"] > old[key]["chars"] for key in common),
        "length_decreased": sum(new[key]["chars"] < old[key]["chars"] for key in common),
    }
    return result


def measure(connection: sqlite3.Connection) -> dict:
    cur = connection.cursor()
    total = cur.execute("select count(*) from raw_items").fetchone()[0]
    with_text = cur.execute(
        "select count(*) from raw_items where length(coalesce(text,'')) > 0"
    ).fetchone()[0]
    thin = cur.execute(
        "select count(*) from raw_items where length(coalesce(text,'')) < ?",
        (THIN_THRESHOLD,),
    ).fetchone()[0]
    usable = cur.execute(
        "select count(*) from raw_items where length(coalesce(text,'')) >= ?",
        (USABLE_THRESHOLD,),
    ).fetchone()[0]

    lengths = [
        row[0]
        for row in cur.execute(
            "select length(coalesce(text,'')) from raw_items where length(coalesce(text,'')) > 0"
        )
    ]
    lengths.sort()

    reasons: dict[str, int] = {}
    for reason, count in cur.execute(
        "select coalesce(reject_reason, '<none>'), count(*) from posts "
        "where status = 'rejected' group by 1 order by 2 desc"
    ):
        head = str(reason).split(":", 1)[0].strip() or "<none>"
        head = head if head in _KNOWN_REASONS else "<other>"
        reasons[head] = reasons.get(head, 0) + int(count)

    # How far below its floor each length reject fell. This is the number that
    # says whether a small amount of extra text would have saved the draft.
    gaps: list[int] = []
    for (reason,) in cur.execute(
        "select reject_reason from posts where status = 'rejected' "
        "and reject_reason like 'length:%'"
    ):
        found = _LENGTH_REASON.search(reason or "")
        if found:
            gaps.append(int(found.group(2)) - int(found.group(1)))
    gaps.sort()

    def _share(part: int) -> float:
        return round(part / total, 4) if total else 0.0

    def _pct(values: list[int], fraction: float) -> int:
        if not values:
            return 0
        return values[min(len(values) - 1, int(len(values) * fraction))]

    return {
        "raw_items_total": total,
        "raw_items_with_text": with_text,
        "thin_items": thin,
        "thin_share": _share(thin),
        "usable_items": usable,
        "usable_share": _share(usable),
        "text_length": {
            "median": int(statistics.median(lengths)) if lengths else 0,
            "p10": _pct(lengths, 0.10),
            "p90": _pct(lengths, 0.90),
            "max": lengths[-1] if lengths else 0,
        },
        "reject_reasons": reasons,
        "length_reject_gaps": {
            "count": len(gaps),
            "median": int(statistics.median(gaps)) if gaps else 0,
            "within_5": sum(1 for gap in gaps if gap <= 5),
            "within_20": sum(1 for gap in gaps if gap <= 20),
            "within_50": sum(1 for gap in gaps if gap <= 50),
            "within_200": sum(1 for gap in gaps if gap <= 200),
        },
    }


def _print_report(report: dict) -> None:
    total = report["raw_items_total"]
    print(f"raw_items: {total:,}")
    print(
        f"  thin (<{THIN_THRESHOLD} chars): {report['thin_items']:,} "
        f"({report['thin_share']:.1%})"
    )
    print(
        f"  usable (>={USABLE_THRESHOLD} chars): {report['usable_items']:,} "
        f"({report['usable_share']:.1%})"
    )
    length = report["text_length"]
    print(
        f"  text length: median {length['median']}, p10 {length['p10']}, "
        f"p90 {length['p90']}, max {length['max']}"
    )
    print("\nrejects by reason:")
    for reason, count in sorted(
        report["reject_reasons"].items(), key=lambda item: item[1], reverse=True
    )[:12]:
        print(f"  {count:>7,}  {reason}")
    gaps = report["length_reject_gaps"]
    if gaps["count"]:
        print(f"\nlength rejects: {gaps['count']:,}, median shortfall {gaps['median']} chars")
        for bound in ("within_5", "within_20", "within_50", "within_200"):
            print(f"  {bound.replace('_', ' ')}: {gaps[bound]:,}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", type=Path, default=DEFAULT_DB, help="database to read")
    parser.add_argument("--json", action="store_true", help="machine-readable output")
    parser.add_argument("--snapshot", action="store_true", help="dated source-text snapshot")
    parser.add_argument("--as-of", help="explicit timezone-aware observation timestamp")
    parser.add_argument("--dataset-id", help="stable operator-chosen database lineage")
    parser.add_argument(
        "--min-chars", type=int, default=THIN_THRESHOLD,
        help="S1 thin threshold; default is declared code value",
    )
    parser.add_argument("--before", type=Path, help="earlier JSON snapshot")
    parser.add_argument("--after", type=Path, help="later JSON snapshot")
    parser.add_argument("--output", type=Path, help="new JSON file; existing files are never overwritten")
    args = parser.parse_args(argv)
    try:
        comparing = args.before is not None or args.after is not None
        if comparing:
            if not args.before or not args.after or args.snapshot:
                raise ValueError("Both snapshot paths are required for comparison.")
            before = json.loads(args.before.read_text(encoding="utf-8"))
            after = json.loads(args.after.read_text(encoding="utf-8"))
            report = compare_snapshots(before, after)
        else:
            if args.snapshot and (not args.as_of or not args.dataset_id):
                raise ValueError("Snapshot timestamp and dataset lineage are required.")
            connection = _connect(args.db)
            try:
                if args.snapshot:
                    report = snapshot(
                        connection, as_of=args.as_of, dataset_id=args.dataset_id,
                        min_chars=args.min_chars,
                    )
                else:
                    report = measure(connection)
            finally:
                connection.close()
        if args.output:
            protected = [args.db, args.before, args.after]
            if args.output.suffix.lower() != ".json" or any(
                path and path.resolve() == args.output.resolve() for path in protected
            ):
                raise ValueError("Output must be a new JSON report.")
            with args.output.open("x", encoding="utf-8") as stream:
                json.dump(report, stream, ensure_ascii=False, indent=2, allow_nan=False)
        elif args.json or args.snapshot or comparing:
            json.dump(report, sys.stdout, ensure_ascii=False, indent=2, allow_nan=False)
            print()
        else:
            _print_report(report)
    except (OSError, ValueError, TypeError, AttributeError, sqlite3.Error):
        print(
            "Source-text measurement failed; check input schema, timestamps and new report path.",
            file=sys.stderr,
        )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
