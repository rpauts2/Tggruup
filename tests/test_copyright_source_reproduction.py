"""Local source reproduction evidence reaches the actual S5 consumers."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.orm import Session

from tgfarm import s5_quality as quality
from tgfarm.config import Persona
from tgfarm.core.schemas import Claim, DraftPost
from tgfarm.db.models import Base, Post, RawItem

URL = "https://research.example/local-study"
PROSE = (
    "The research team inspected maintenance records from several coastal stations before "
    "designing a quieter ventilation system for laboratory buildings. Their report explains "
    "how seasonal humidity changes affect delicate instruments during overnight observations. "
    "Engineers compared alternative materials under controlled conditions and documented "
    "unexpected vibration patterns near the eastern observation room. Independent reviewers "
    "recommended repeating these measurements before adapting the design for smaller facilities."
)
PERSONA = Persona(id="copy_test", title="Copy test", niche="tech", language="en",
                  min_chars=100, max_chars=3000, max_sources=3, always_cite_sources=True)
UNKNOWN = "copyright_source_text: UNKNOWN"


def draft(body=PROSE, *, sources=None, provider="offline", **kwargs):
    return DraftPost(
        hook="A laboratory planning update.", body=body,
        sources=sources if sources is not None else [{"url": URL, "title": "Coastal report"}],
        language="en", angle="analysis", generation_provider=provider,
        claims=[Claim(claim="A report was released", source_url=URL, verified=True)],
        **kwargs,
    )


@pytest.fixture
def archive(tmp_path, monkeypatch):
    """Each test owns a complete DB; no rows escape into the shared suite DB."""
    engine = create_engine(f"sqlite:///{(tmp_path / 'copy.db').as_posix()}",
                           connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    @contextmanager
    def scope():
        with Session(engine, expire_on_commit=False) as session:
            yield session
            session.commit()

    monkeypatch.setattr(quality, "session_scope", scope)
    monkeypatch.setattr(quality, "get_config", lambda: SimpleNamespace(persona=lambda _: PERSONA))
    # The actual reject persistence may record a learning signal; isolate that writer too.
    from tgfarm import s12_learning
    monkeypatch.setattr(s12_learning, "session_scope", scope)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = datetime(2026, 12, 13, 12, tzinfo=UTC)
            return fixed.astimezone(tz) if tz else fixed.replace(tzinfo=None)

    monkeypatch.setattr(quality, "datetime", FrozenDatetime)

    def add(text=PROSE, url=URL, *, title="Coastal report"):
        with scope() as session:
            count = session.execute(select(func.count()).select_from(RawItem)).scalar_one()
            row = RawItem(source_id="copy-test", external_id=str(count),
                          url=url, title=title, text=text)
            session.add(row)

    yield SimpleNamespace(add=add, scope=scope, engine=engine)
    engine.dispose()


@pytest.mark.parametrize("provider", ["offline", "scripted_online"])
def test_different_headline_does_not_hide_copied_paragraph(archive, provider):
    archive.add()
    result = quality.gate_copyright(draft(provider=provider), PERSONA)
    assert result.passed is False
    assert result.gate == "copyright"
    assert "source prose" in result.reason
    assert result.scores == {"source_reproduction": 0.0}


@pytest.mark.parametrize("transform", [str.upper, lambda text: text.replace(" ", " ,\n\t")])
def test_case_whitespace_and_punctuation_are_normalized(archive, transform):
    archive.add()
    assert quality.gate_copyright(draft(transform(PROSE)), PERSONA).passed is False


@pytest.mark.parametrize("body", [
    "The scientists propose additional tests of airflow in coastal laboratories. "
    "Humidity and vibration both deserve further monitoring before the equipment is replaced.",
    "Alice Smith reported a temperature of 20 degrees. Bob Jones measured the same room.",
    "Energy equals mass times the square of light speed: E = m c 2. " * 10,
    "The instrument remained stable under controlled conditions. " * 10,
])
def test_paraphrase_short_facts_formulas_and_repeated_generic_phrase_do_not_trigger(archive, body):
    archive.add(body if "Energy" in body or "instrument remained" in body else PROSE)
    result = quality.gate_copyright(draft(body), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0, "source_reproduction": 1.0}
    assert result.issues is None


@pytest.mark.parametrize("url", [URL + "?other=1", URL + "/", URL.upper()])
def test_only_exact_attached_url_supplies_text(archive, url):
    archive.add(url=url)
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (missing source text)"]


@pytest.mark.parametrize("text", [None, "", "   ", "\u00a0\u2003\u3000"])
def test_absent_text_is_unknown_not_originality(archive, text):
    if text is not None:
        archive.add(text)
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (missing source text)"]


def test_duplicate_archive_identity_is_ambiguous_even_if_text_matches(archive):
    archive.add()
    archive.add()
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (ambiguous source text)"]


def test_separate_sources_cannot_form_a_single_copied_span(archive):
    words = PROSE.split()
    archive.add(" ".join(words[:30]))
    archive.add(" ".join(words[30:]), URL + "-other")
    result = quality.gate_copyright(draft(sources=[
        {"url": URL, "title": "One"}, {"url": URL + "-other", "title": "Two"},
    ]), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0, "source_reproduction": 1.0}


@pytest.mark.parametrize("suffix", ["\nSource: " + URL, '\n"Quoted" with permission',
                                    "\nThis source has a permissive license."])
def test_citation_or_untyped_permission_is_no_waiver(archive, suffix):
    archive.add()
    assert quality.gate_copyright(draft(PROSE + suffix), PERSONA).passed is False


@pytest.mark.parametrize("field", ["hook", "cta"])
def test_source_copy_in_published_prose_fields_is_checked(archive, field):
    archive.add()
    item = draft("The team will review the laboratory design before any further changes.")
    setattr(item, field, PROSE)
    assert quality.gate_copyright(item, PERSONA).passed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["offline", "scripted_online"])
async def test_actual_evaluate_rejects_before_any_critic_call(archive, monkeypatch, provider):
    archive.add()
    def unexpected(*args, **kwargs):
        pytest.fail("a copied paragraph must reject before requesting a critic")
    monkeypatch.setattr(quality, "get_llm", unexpected)
    result = await quality.evaluate(draft(provider=provider), PERSONA, generation_provider=provider)
    assert (result.passed, result.gate) == (False, "copyright")
    assert result.review_provenance == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["offline", "scripted_online"])
async def test_actual_gate_post_persists_rejection(archive, monkeypatch, provider):
    archive.add()
    item = draft(provider=provider)
    with archive.scope() as session:
        session.add(Post(public_id="copy-owned", channel_id=PERSONA.id,
                         hook=item.hook, body=item.body, sources=item.sources,
                         claims=[claim.model_dump() for claim in item.claims],
                         angle=item.angle, language=item.language, status="draft",
                         generation_provider=provider))
    # No model request or rewrite permission is supplied by this test.
    monkeypatch.setattr(quality.policy, "should_use_ai", lambda *a, **k: (False, "offline test"))
    result = await quality.gate_post("copy-owned")
    assert (result.passed, result.gate) == (False, "copyright")
    with archive.scope() as session:
        row = session.execute(select(Post).where(Post.public_id == "copy-owned")).scalar_one()
        assert row.status == "rejected"
        assert row.quality["gate"] == "copyright"
        assert row.quality["agent_team"]["roles"]["review_board"]["status"] == "rejected"


@pytest.mark.asyncio
async def test_unknown_issue_survives_later_deterministic_rejection(archive):
    item = draft()
    item.claims = []
    result = await quality.evaluate(item, PERSONA)
    assert result.gate == "facts"
    assert result.issues == [UNKNOWN + " (missing source text)"]
    assert "source_reproduction" not in result.scores


def test_source_limit_and_overlong_identity_are_unknown(archive):
    item = draft()
    item.sources = [{"url": URL + str(index), "title": "Archive"} for index in range(20)]
    for source in item.sources:
        archive.add("Distinct text with no copied paragraph.", source["url"])
    result = quality.gate_copyright(item, PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert UNKNOWN in result.issues[0]
    assert quality.COPYRIGHT_MAX_SOURCES == 3
    item.sources = [{"url": URL + "x" * 3000, "title": "Archive"}]
    archive.add(url=item.sources[0]["url"])
    result = quality.gate_copyright(item, PERSONA)
    assert result.passed is True
    assert result.issues == [UNKNOWN + " (source bounds exceeded)"]


def test_unicode_source_byte_bound_does_not_claim_unseen_suffix_checked(archive, monkeypatch):
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_SOURCE_BYTES", 2000, raising=False)
    archive.add("Ж" * 1500 + " " + PROSE)
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]


def test_positive_prefix_still_rejects_when_source_suffix_is_unchecked(archive, monkeypatch):
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_SOURCE_BYTES", 2000, raising=False)
    archive.add(PROSE + " " + "Ж" * 5000)
    assert quality.gate_copyright(draft(), PERSONA).passed is False


def test_draft_byte_and_token_limits_are_explicit_unknown(archive, monkeypatch):
    archive.add()
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_DRAFT_BYTES", 2000, raising=False)
    result = quality.gate_copyright(draft("Ж" * 1500 + " " + PROSE), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_TOKENS", 45, raising=False)
    result = quality.gate_copyright(draft("background " * 100 + PROSE), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]


def test_detector_work_limit_is_explicit_unknown(archive, monkeypatch):
    archive.add()
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_WINDOWS", 1, raising=False)
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (detector work bounds exceeded)"]


def test_existing_headline_rejection_survives_unknown_source_evidence(archive):
    title = "regulator revised reporting requirements for technology companies"
    result = quality.gate_copyright(draft(title, sources=[{"url": URL, "title": title}]), PERSONA)
    assert (result.passed, result.gate) == (False, "copyright")
    assert "source headline" in result.reason


def test_archive_queries_limit_rows_and_return_only_bounded_text_bytes(archive):
    for _ in range(7):
        archive.add(PROSE + "Ж" * 50_000)
    calls = []

    @event.listens_for(archive.engine, "before_cursor_execute")
    def observed(conn, cursor, statement, parameters, context, executemany):
        calls.append((statement, parameters))

    result = quality.gate_copyright(draft(), PERSONA)
    assert result.issues == [UNKNOWN + " (ambiguous source text)"]
    assert len(calls) == 1
    statement, params = calls[0]
    assert statement.startswith("SELECT substr(CAST(raw_items.text AS BLOB)")
    assert "raw_items.url = ?" in statement
    assert params == (1, quality.COPYRIGHT_MAX_SOURCE_BYTES + 1, URL, 2, 0)


def test_exact_copy_word_threshold_and_character_threshold(archive):
    words = PROSE.split()
    archive.add()
    assert quality.gate_copyright(draft(" ".join(words[:39])), PERSONA).passed is True
    assert quality.gate_copyright(draft(" ".join(words[:40])), PERSONA).passed is False


def test_short_character_window_and_name_number_formula_lists_are_not_prose(archive):
    short = " ".join(["cat", "dog", "fox", "bat", "rat", "cow", "pig", "hen",
                      "owl", "emu", "ape", "elk", "gnu", "yak", "ant", "deer"] * 3)
    archive.add(short)
    assert len(" ".join(short.split()[:40])) < quality.COPYRIGHT_SPAN_CHARS
    assert quality.gate_copyright(draft(short), PERSONA).passed is True
    names_numbers = " ".join(["Alice", "Bob", "Carol", "David", "Eve"]
                             + [str(number) for number in range(50)])
    archive.add(names_numbers, URL + "-names")
    result = quality.gate_copyright(draft(names_numbers, sources=[
        {"url": URL + "-names", "title": "Number list"},
    ]), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0, "source_reproduction": 1.0}


def test_distinct_prose_field_boundaries_do_not_invent_one_contiguous_span(archive):
    archive.add()
    words = PROSE.split()
    item = draft(" ".join(words[30:]))
    item.hook = " ".join(words[:30])
    assert quality.gate_copyright(item, PERSONA).passed is True


def test_reordered_source_vocabulary_is_not_a_contiguous_copy(archive):
    archive.add()
    result = quality.gate_copyright(draft(" ".join(reversed(PROSE.split()))), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0, "source_reproduction": 1.0}


def test_source_token_limit_marks_unseen_suffix_unknown(archive, monkeypatch):
    archive.add("preface " * 100 + PROSE)
    monkeypatch.setattr(quality, "COPYRIGHT_MAX_TOKENS", 45)
    result = quality.gate_copyright(draft(), PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]


@pytest.mark.asyncio
async def test_unknown_issue_survives_completed_offline_evaluation(archive, monkeypatch):
    # No source archive means there is no measured source-text verdict.
    # Keep the real deterministic gates and replace only the history input.
    from tgfarm import s3_router
    monkeypatch.setattr(s3_router, "channel_load", lambda _: {
        "recent_tokens": [], "recent_embeds": [],
    })
    result = await quality.evaluate(draft(), PERSONA)
    assert result.passed is True
    assert result.issues == [UNKNOWN + " (missing source text)"]
    assert "source_reproduction" not in result.scores


def test_unknown_for_one_material_does_not_hide_copy_from_another(archive):
    archive.add()
    result = quality.gate_copyright(draft(sources=[
        {"url": URL + "missing", "title": "Missing"}, {"url": URL, "title": "Known"},
    ]), PERSONA)
    assert (result.passed, result.gate) == (False, "copyright")


def test_legacy_title_check_still_inspects_fourth_source(archive):
    title = "regulator revised reporting requirements for technology companies"
    item = draft(title)
    item.sources = [{"url": URL + str(index), "title": "Unrelated evidence"}
                    for index in range(3)] + [{"url": URL, "title": title}]
    result = quality.gate_copyright(item, PERSONA)
    assert (result.passed, result.gate) == (False, "copyright")
    assert "source headline" in result.reason


def test_legacy_substantive_suffix_after_detector_limit_is_not_discarded(archive):
    item = draft("a " * quality.COPYRIGHT_MAX_DRAFT_BYTES + "Substantive evidence remains available.")
    result = quality.gate_copyright(item, PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]


@pytest.mark.parametrize("bounded_field", ["source", "draft"])
def test_byte_cut_inside_a_word_cannot_invent_a_matching_token(archive, monkeypatch, bounded_field):
    prefix = " ".join(PROSE.split()[:40])
    if bounded_field == "source":
        archive.add(prefix + "Extended beyond the prefix.")
        monkeypatch.setattr(quality, "COPYRIGHT_MAX_SOURCE_BYTES", len(prefix.encode("utf-8")))
        item = draft(prefix)
    else:
        archive.add(prefix)
        item = draft(prefix + "Extended beyond the prefix.")
        monkeypatch.setattr(quality, "COPYRIGHT_MAX_DRAFT_BYTES",
                            len(item.hook.encode("utf-8")) + len(prefix.encode("utf-8")))
    result = quality.gate_copyright(item, PERSONA)
    assert result.passed is True
    assert result.scores == {"copyright": 1.0}
    assert result.issues == [UNKNOWN + " (text bounds exceeded)"]
