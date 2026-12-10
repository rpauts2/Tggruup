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

Output is a report an operator can compare before/after an enrichment run:

  total items, how many are "thin" (<200 chars, the composer's floor),
  how many are "usable" (>=300, enough for the smallest real post),
  the reject-reason histogram that this thinness feeds,
  and, for the length rejects, how far below the floor the draft fell.

Usage:

    python tools/measure_source_text.py                     # tgfarm.db, read-only
    python tools/measure_source_text.py --db /path/x.db
    python tools/measure_source_text.py --json
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import statistics
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_DB = REPO_ROOT / "tgfarm.db"

#: The composer's floor for the smallest channel. Below this, a feed item cannot
#: produce a draft that passes the length gate on its own text.
THIN_THRESHOLD = 200
#: Enough body for the smallest real post even after the gate trims it.
USABLE_THRESHOLD = 300

_LENGTH_REASON = re.compile(r"(\d+)\s*chars\s*<\s*min\s+(\d+)")


def _connect(db: Path) -> sqlite3.Connection:
    """A read-only connection. Never a plain path: that can create the file."""
    if not db.exists():
        raise SystemExit(f"database not found: {db}")
    return sqlite3.connect(f"file:{db.as_posix()}?mode=ro", uri=True)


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
    args = parser.parse_args(argv)

    connection = _connect(args.db)
    try:
        report = measure(connection)
    finally:
        connection.close()

    if args.json:
        json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
        print()
    else:
        _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
