"""Twin modules may not drift apart in silence.

`AGENTS.md` §9 names three "близнецы" pairs and the rule that matters: fixing one,
check the other. That rule is only obeyable if the tree states *which* relationship
each pair actually has, because the three are not the same kind of pair and a
blanket "the files must be equal" would be wrong for all three (measured: no pair
is byte-identical, and two of them should not be).

What was measured before writing a single assertion:

* `tgfarm/dzen_web.py` (publisher) ↔ `tgfarm/s8_analytics/dzen_web.py` (Studio
  reader). Two independent implementations, not a shim: neither imports the
  other's helpers for parsing (the analytics side imports only the process-wide
  `DZEN_BROWSER_LOCK`, `tgfarm/s8_analytics/dzen_web.py:989`). They must agree on
  one thing — how a Dzen article id is spelled and how a headline is normalised —
  because the publisher's `remote_id` is the key the analytics side matches on
  (`publication_ref` → journal `remote_id` → `publication_id`/`_remote_from_url`).
  So this file pins that *behaviour*, never the source text: a whitespace tweak
  must pass, a change to the id grammar must fail.
* `tgfarm/editorial.py` (queue / ranking) ↔ `tgfarm/agents/editorial.py`
  (strategist prompt). Different modules that merely share a word in their name.
  They are deliberate independent implementations with disjoint contracts, and
  the drift to catch is someone copying one into the other "for symmetry".
  Pinned as: disjoint public name sets, each keeps its own entry point.
* `tgfarm/editorial_plan.py` (the builder) ↔ `tgfarm/plan_execution.py` (the
  executor). One imports the other (`tgfarm/plan_execution.py:105`), and the one
  fact they both stand on — the slot arithmetic — is *already* shared by import
  (`plan_execution.rebound_for_illegal_booking` → `editorial_plan
  .next_legal_slot_after` at `tgfarm/plan_execution.py:400`). Pinned as: both
  spellings of the correction answer the same instant, so a second copy of the
  walk fails. The snapshot cap tie (`MAX_ENTRIES_PER_RUN` / `snapshot_bound`) is
  restated here in one line because it is the same pair; its source guard lives
  in `tests/test_snapshot_bound_owner.py` and is not duplicated.

No clock, no database write. The slot fixtures pass an empty fake session and a
literal refused instant; nothing here touches the shared SQLite file.
"""

from __future__ import annotations

import ast
import importlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

import tgfarm.dzen_web as dzen_publish
import tgfarm.s8_analytics.dzen_web as dzen_analytics
from tgfarm import editorial, editorial_plan, plan_execution

ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------- helpers

def _public_names(relpath: str) -> set[str]:
    """Module-level names a reader of this file would treat as its API.

    Only top-level `def`/`class`/`NAME =` count. A name bound inside a function is
    an implementation detail, not a contract, and must not make two modules look
    like they overlap.
    """
    tree = ast.parse((ROOT / relpath).read_text(encoding="utf-8"))
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.add(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    names.add(target.id)
    return {name for name in names if not name.startswith("_")}


# ---------------------------------------------------------------- dzen twins
#: Absolute article URLs as the publisher and the Studio table both see them.
#: Root-relative hrefs are here too: the publisher must accept them
#: (`publication_ref`, measured on the post-publish page) and the Studio reader
#: stores `href.split("?")[0]`, which for a table cell is exactly that spelling.
#: The two copies used to disagree on it — this test was the reason the analytics
#: side's grammar was widened to match.
_ARTICLE_URLS = [
    "https://dzen.ru/a/auCMDks643SJZZBM",
    "https://dzen.ru/a/auCMDks643SJZZBM?share=1",
    "https://www.dzen.ru/a/auCMDks643SJZZBM",
    "//dzen.ru/a/auCMDks643SJZZBM",
    "/a/auCMDks643SJZZBM",
    "https://dzen.ru/b/bbCmdks643",
    "https://dzen.ru/media/farm/long-story-slug",
    "https://dzen.ru/media/farm/long-story-slug?utm=1#frag",
    "https://dzen.ru/publisher/271828/a/auCMDks643SJZZBM",
    "/publisher/271828/a/auCMDks643SJZZBM",
]

#: Paths that are emphatically not one article. Both sides must answer None —
#: a wrong id is worse than no id, because attribution trusts an id match and
#: stops looking (`tgfarm/dzen_web.py:151`).
#:
#: The short-id cases are deliberately *not* here: the publisher's `{6,}` floor
#: refuses them and the analytics extractor does not (see
#: `test_the_id_floor_is_the_publishers_and_the_analytics_side_is_wider`). Putting
#: them here would demand an equality neither side claims.
_NON_ARTICLE_URLS = [
    "https://dzen.ru/profile/editor/create",
    "https://dzen.ru/publisher/id/271828/stat-analytics",
    "https://example.com/nope",
    "",
]


def test_the_two_dzen_copies_read_one_article_id_from_absolute_urls():
    """The id grammar is one grammar, proven by behaviour on a corpus.

    Drift this catches: widening or narrowing `PUBLICATION_REF`/`MEDIA_REF` on
    the publisher, or `PUBLICATION_ID_RE`/`MEDIA_ID_RE` on the analytics side, so
    that one copy names an article the other refuses (or names a different id).
    A pure whitespace/comment change cannot fail it.
    """
    for url in _ARTICLE_URLS:
        assert dzen_publish.publication_ref(url) == dzen_analytics.publication_id(url), url


def test_the_two_dzen_copies_refuse_a_link_that_is_not_an_article():
    """The safety half: a non-article path yields None on both sides."""
    for url in _NON_ARTICLE_URLS:
        assert dzen_publish.publication_ref(url) is None, url
        assert dzen_analytics.publication_id(url) is None, url


def test_the_analytics_fallback_reads_the_relative_hrefs_the_studio_reader_stores():
    """`_remote_from_url` is the analytics path for already-stored URLs.

    The Studio reader stores `href.split("?")[0]`, and a stored row can be a
    root-relative `/a/auXXXX` (that is exactly the spelling the publisher once
    failed to learn, `5718327`). This pins that the fallback keeps working *and*
    that the extractor above now answers the same thing, so the two routes to an
    id cannot disagree — a disagreement would attribute one publication's metrics
    to two different posts depending on which route read it first.
    """
    for url in ("/a/auCMDks643SJZZBM", "https://dzen.ru/a/auCMDks643SJZZBM?x=1"):
        assert dzen_analytics._remote_from_url(url) == "auCMDks643SJZZBM", url
        assert dzen_analytics.publication_id(url) == "auCMDks643SJZZBM", url


def test_the_two_dzen_copies_normalise_a_headline_the_same_way():
    """The headline fallback must match across the two copies.

    The publisher normalises with `_title_key` before writing a title it can match
    later; the Studio reader normalises with `_normalise_title` before comparing.
    If they drop different punctuation or handle the ellipsis differently, a
    title-only match silently stops firing — the class of bug `86a4bf1` fixed.
    A punctuation set or ellipsis-handling change on one side fails here; a
    whitespace tweak in the source does not.
    """
    titles = [
        "Привет, мир!",
        "  Много   пробелов  ",
        "«Ёлка» — тест…",
        "A.B:C;D!E?F(G)H[I]J{K}L—M–N-O",
        "Заголовок с неразрывным пробелом",
        "",
    ]
    for title in titles:
        assert dzen_publish._title_key(title) == dzen_analytics._normalise_title(title), title


def test_the_id_floor_is_the_publishers_and_the_analytics_side_is_wider():
    """The one grammar difference that is deliberate, pinned by direction.

    The publisher publishes; its `{6,}` floor is what refuses the editor's own
    two- and four-letter path segments (`/profile/editor/create` style links the
    Studio page is full of). Measured live: all 35 `dzen` `remote_id`s are at
    least six characters (5×6, 17×7, 4×8, 9×16), so the floor drops no real row.

    The analytics side reads already-published rows, where a short id can only
    come from the farm's own journal — dropping it would silently lose coverage
    rather than reject a wrong link. So the asymmetry is real and must stay one
    way: analytics may accept strictly more than the publisher, never less. A
    publisher that starts accepting a short id, or an analytics extractor that
    starts refusing one the publisher accepts, fails here.
    """
    short_ids = ["https://dzen.ru/a/ab", "https://dzen.ru/b/xy", "https://dzen.ru/media/farm/x"]
    for url in short_ids:
        assert dzen_publish.publication_ref(url) is None, url
        assert dzen_analytics.publication_id(url) is not None, url
    for url in _ARTICLE_URLS:
        assert dzen_publish.publication_ref(url) == dzen_analytics.publication_id(url), url


def test_the_canonical_url_round_trips_the_id_both_copies_agree_on():
    """Whatever id the two copies names, the publisher rebuilds one share URL."""
    for url in _ARTICLE_URLS:
        ref = dzen_publish.publication_ref(url)
        assert ref is not None, url
        assert dzen_publish.canonical_publication_url(ref) == f"https://dzen.ru/a/{ref}"


# ---------------------------------------------------------- editorial twins
def test_the_editorial_queue_and_the_strategist_stay_different_modules():
    """Two modules that share a word and nothing else.

    `tgfarm/editorial.py` ranks ready clusters; `tgfarm/agents/editorial.py` is the
    S4 strategist prompt. They are independent on purpose, so the drift worth
    catching is a copy-paste "to make them symmetric": if any public top-level
    name appears in both, one of them has absorbed the other's job.
    """
    queue_names = _public_names("tgfarm/editorial.py")
    strategist_names = _public_names("tgfarm/agents/editorial.py")
    shared = queue_names & strategist_names
    assert shared == set(), sorted(shared)


def test_each_editorial_module_keeps_its_own_entry_point():
    """The specific contracts, so a rename cannot hide behind the set test."""
    assert callable(editorial.queue)
    assert callable(editorial.open_order_cluster_ids)
    assert callable(dzen_editorial_module().create_editorial_strategy)
    assert callable(dzen_editorial_module().render_strategy)


def dzen_editorial_module():
    return importlib.import_module("tgfarm.agents.editorial")


# ----------------------------------------------------------- plan twins
#: One refused instant and one narrow window, both literal. The walk is the
#: subject, not the clock: `next_legal_slot_after` floors at the refused minute,
#: so this result is a function of the two literals and nothing else.
_REFUSED = datetime(2026, 12, 11, 21, 0, tzinfo=UTC)
_WINDOW = {"mode": "interval", "active_hours": [9, 18]}


class _EmptySession:
    """`occupied_slots` reads `session.execute(select(...))`; none are taken."""

    def execute(self, *_args, **_kwargs):
        return []


def _channel(channel_id: int = 7):
    return SimpleNamespace(id=channel_id, timezone="UTC")


def _cadence_config(active_hours):
    return SimpleNamespace(
        schedule=SimpleNamespace(
            cadence={"mode": "interval", "active_hours": active_hours},
        )
    )


def test_the_plan_builder_and_the_executor_correct_a_booking_to_one_instant():
    """One slot arithmetic, two callers, one answer.

    `plan_execution.rebound_for_illegal_booking` is documented as "the planner's
    own arithmetic" (`tgfarm/plan_execution.py:393`). If either module grows its
    own walk — a different step, a different floor, a different window read — the
    two answers diverge and this fails. Both must also land inside the legal
    local hours, because substituting an illegal instant just moves the refusal.
    """
    config = _cadence_config(_WINDOW["active_hours"])
    builder = editorial_plan.next_legal_slot_after(
        _channel(), {}, _REFUSED, config=config
    )
    executor = plan_execution.rebound_for_illegal_booking(
        _EmptySession(), _channel(), _REFUSED, config=config
    )
    assert builder is not None
    assert builder == executor
    assert 9 <= builder.hour < 18
    assert builder >= _REFUSED


def test_the_two_plan_copies_agree_on_the_full_horizon_walk():
    """24/7 path (no window) still yields the same instant from both.

    This is the branch an operator's default config actually runs, and the one
    whose grid (`SLOT_STEP_MINUTES` from the refused minute) must not be copied.
    """
    config = _cadence_config(None)
    builder = editorial_plan.next_legal_slot_after(
        _channel(), {}, _REFUSED, config=config
    )
    executor = plan_execution.rebound_for_illegal_booking(
        _EmptySession(), _channel(), _REFUSED, config=config
    )
    assert builder == executor == _REFUSED


def test_the_snapshot_cap_is_one_number_across_the_plan_copies():
    """`editorial_plan.MAX_ENTRIES` is the owner; the other two read it.

    Restated here because it is the plan pair's shared fact. The strict source
    guard (no re-hard-coded literal) lives in `tests/test_snapshot_bound_owner.py`.
    """
    assert plan_execution.MAX_ENTRIES_PER_RUN == editorial_plan.MAX_ENTRIES
    assert editorial.snapshot_bound() == editorial_plan.MAX_ENTRIES
