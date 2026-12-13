"""Publications that carry no evidence are reported, and only history rewrites
with the operator's consent.

Live measurement (2026-11-05, read-only): every one of the 15 telegram rows with
`status = 'published'` had `tg_chat_id = -1` and `tg_message_id IS NULL` — the
dry-run fall-through in `_publish_one`. `posts.status` is the denominator of
`format_performance`, `measurement_coverage`, the S12 lessons and the panel cards,
so those rows made a farm that sent nothing look like a farm that has evidence.

The repair follows the `duplicate_of` precedent: preview by default, `--apply`
plus a consent env flag, and a refusal to write at all without a fresh copy in
`backup/`. Nothing here opens the live database: every row under test is seeded
in the throwaway session database the conftest builds.

Two things keep these tests honest inside that shared database, and both are
load-bearing:

* every row this file seeds is deleted again by the autouse fixture, so the file
  cannot leave evidence-free `published` rows for someone else's test to trip on;
* the candidate counts are asserted as a delta against a preview taken before the
  seeding, never as absolute numbers. Other test files leave their own `published`
  rows behind, so `by_platform["telegram"] == 1` measures the residue of the whole
  suite rather than the behaviour under test — that is how this file failed as
  written (`assert 5 == 1`). A delta states the claim the fix actually makes:
  seeding this one row raised the candidate count by exactly one.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, select

from tgfarm.db.models import Channel, CrosspostLog, Post
from tgfarm.db.session import session_scope
from tgfarm.maintenance import (
    PUBLICATION_EVIDENCE_APPLY_ENV,
    publication_evidence_repair,
    run_maintenance,
)

#: What this file owns, so the teardown can hand the database back as it found it.
_seeded_channels: list[str] = []
_seeded_public_ids: list[str] = []


@pytest.fixture(autouse=True)
def _drop_own_rows():
    """Leave no residue: the suite shares one session database."""
    yield
    with session_scope() as session:
        if _seeded_public_ids:
            session.execute(
                delete(CrosspostLog).where(CrosspostLog.post_public_id.in_(_seeded_public_ids))
            )
            post_ids = list(
                session.scalars(select(Post.id).where(Post.public_id.in_(_seeded_public_ids))).all()
            )
            if post_ids:
                session.execute(delete(Post).where(Post.id.in_(post_ids)))
        if _seeded_channels:
            session.execute(delete(Channel).where(Channel.id.in_(_seeded_channels)))
    _seeded_channels.clear()
    _seeded_public_ids.clear()


def _slug() -> str:
    return uuid4().hex[:8]


def _seed_post(
    *,
    platform: str,
    status: str = "published",
    tg_message_id: int | None = None,
    tg_chat_id: int | None = None,
    generation_provider: str | None = "offline",
    published_minutes_ago: int = 60,
) -> str:
    """One post, on its own channel, with the evidence shape the test asks for."""
    suffix = _slug()
    channel_id = f"pe_{platform}_{suffix}"
    public_id = f"pe{suffix}"
    _seeded_channels.append(channel_id)
    _seeded_public_ids.append(public_id)
    with session_scope() as session:
        session.add(
            Channel(
                id=channel_id,
                title="Evidence test",
                niche="test",
                platform=platform,
                tg_chat_id=-1001234567890 if platform == "telegram" else None,
            )
        )
        session.add(
            Post(
                public_id=public_id,
                channel_id=channel_id,
                hook="Заголовок",
                body="Тело поста.",
                status=status,
                published_at=(
                    datetime.now(UTC) - timedelta(minutes=published_minutes_ago)
                    if status == "published"
                    else None
                ),
                tg_message_id=tg_message_id,
                tg_chat_id=tg_chat_id,
                generation_provider=generation_provider,
            )
        )
    return public_id


def _journal(
    public_id: str,
    platform: str,
    *,
    status: str,
    remote_id: str | None,
    url: str | None = None,
) -> None:
    with session_scope() as session:
        session.add(
            CrosspostLog(
                post_public_id=public_id,
                platform=platform,
                status=status,
                remote_id=remote_id,
                url=url,
            )
        )


def _row(public_id: str) -> Post:
    with session_scope() as session:
        return session.execute(
            select(Post).where(Post.public_id == public_id)
        ).scalar_one()


def _plan() -> dict:
    """A read-only preview, taken before the seeding, to measure against."""
    return publication_evidence_repair()


def _delta(base: dict, report: dict, platform: str) -> int:
    """How many candidates this test's own rows added, on one platform."""
    return int(report["by_platform"][platform]) - int(base["by_platform"][platform])


def _consented(tmp_path, monkeypatch, *, backup: bool = True) -> None:
    """Consent flag on, plus a `backup/` copy that is fresh enough to trust."""
    from tgfarm.core import settings as settings_mod

    monkeypatch.setenv(PUBLICATION_EVIDENCE_APPLY_ENV, "1")
    settings = settings_mod.get_settings()
    monkeypatch.setattr(settings, "backup_dir", str(tmp_path), raising=False)
    if backup:
        (tmp_path / f"tgfarm-{_slug()}.db").write_bytes(b"copy")


def test_preview_reports_the_evidence_free_rows_and_writes_nothing(monkeypatch):
    monkeypatch.delenv(PUBLICATION_EVIDENCE_APPLY_ENV, raising=False)
    base = _plan()
    ghost = _seed_post(platform="telegram", tg_chat_id=-1)
    id_only = _seed_post(platform="telegram", tg_message_id=4241, tg_chat_id=-100123)
    real = _seed_post(platform="telegram", tg_message_id=4242, tg_chat_id=-100123)
    _journal(real, "telegram", status="posted", remote_id="4242",
             url="https://t.me/c/123/4242")

    report = publication_evidence_repair()

    assert report["apply"] is False
    assert report["moved"] == 0
    assert _delta(base, report, "telegram") == 2, "missing id and missing permalink"
    assert _row(ghost).status == "published", "предпросмотр не трогает историю"
    assert _row(id_only).status == "published"
    assert _row(real).status == "published"
    assert report["placeholder_chat_ids_all"] >= base["placeholder_chat_ids_all"] + 1


def test_a_real_publication_is_not_a_candidate():
    base = _plan()
    public_id = _seed_post(platform="telegram", tg_message_id=999, tg_chat_id=-100123)
    _journal(public_id, "telegram", status="posted", remote_id="999",
             url="https://t.me/c/123/999")

    report = publication_evidence_repair()

    assert _delta(base, report, "telegram") == 0
    assert report["scanned"] == base["scanned"]


def test_imported_history_is_never_touched():
    """Archive rows are *told* to be published and own no farm-side id by design."""
    base = _plan()
    imported = _seed_post(platform="telegram", generation_provider="history_import")

    report = publication_evidence_repair()

    assert _delta(base, report, "telegram") == 0
    assert imported not in report["sample"]
    assert report["imported_history_excluded"] == base["imported_history_excluded"] + 1


def test_dzen_posted_without_a_material_url_is_a_reconciliation_candidate():
    """A posted journal status without an article URL cannot prove publication."""
    base = _plan()
    posted_no_id = _seed_post(platform="dzen")
    _journal(posted_no_id, "dzen", status="posted", remote_id=None, url=None)

    report = publication_evidence_repair()

    assert _delta(base, report, "dzen") == 1
    # `posted_without_id` is a coverage attribution count, and the new proof rule
    # excludes a URL-less row from that bucket even though it is a repair candidate.
    assert report["posted_without_id"] == base["posted_without_id"]
    assert _row(posted_no_id).status == "published", "preview must not write"


def test_apply_parks_dzen_posted_without_a_material_url_as_unknown(tmp_path, monkeypatch):
    _consented(tmp_path, monkeypatch)
    posted_no_url = _seed_post(platform="dzen")
    _journal(posted_no_url, "dzen", status="posted", remote_id=None, url=None)
    plan = _plan()

    report = publication_evidence_repair(apply=True, limit=max(1, plan["scanned"]))

    row = _row(posted_no_url)
    assert report["moved"] >= 1, report
    assert row.status == "publish_unknown", row
    assert row.published_at is None, row
    assert "no remote evidence" in (row.publish_error or ""), row


def test_dry_run_journal_is_not_evidence():
    """A `dry_run` row says the opposite of `posted`: the post is a candidate."""
    base = _plan()
    dry = _seed_post(platform="dzen")
    _journal(dry, "dzen", status="dry_run", remote_id=f"dry-{_slug()}")

    report = publication_evidence_repair()

    assert _delta(base, report, "dzen") == 1
    assert report["scanned"] == base["scanned"] + 1


def test_apply_refuses_without_the_consent_flag(tmp_path, monkeypatch):
    monkeypatch.delenv(PUBLICATION_EVIDENCE_APPLY_ENV, raising=False)
    ghost = _seed_post(platform="telegram", tg_chat_id=-1)

    report = publication_evidence_repair(apply=True)

    assert report["consent"] is False
    assert report["moved"] == 0
    assert "refused" in report
    assert _row(ghost).status == "published", "без согласия история не переписывается (§80)"


def test_apply_refuses_without_a_fresh_backup_copy(tmp_path, monkeypatch):
    _consented(tmp_path, monkeypatch, backup=False)
    ghost = _seed_post(platform="telegram", tg_chat_id=-1)

    report = publication_evidence_repair(apply=True)

    assert report["moved"] == 0
    assert "backup" in str(report.get("refused", "")).lower()
    assert _row(ghost).status == "published"


def test_apply_moves_the_row_to_the_state_that_admits_the_uncertainty(tmp_path, monkeypatch):
    """`publish_unknown`, and the invented values go with the invented status.

    The pass is sized to the whole candidate list, so the arithmetic closes: the
    second preview proves it was the write, and not the seeding, that ended each
    row's candidacy.
    """
    _consented(tmp_path, monkeypatch)
    ghost = _seed_post(platform="telegram", tg_chat_id=-1)
    plan = _plan()

    report = publication_evidence_repair(apply=True, limit=max(1, plan["scanned"]))

    assert report["remaining"] == 0
    assert report["cleared_chat_ids"] >= 1
    row = _row(ghost)
    assert row.status == "publish_unknown"
    assert row.published_at is None
    assert row.tg_chat_id is None, "`-1` was never an observed chat"
    assert "no remote evidence" in (row.publish_error or "")
    assert _plan()["scanned"] == plan["scanned"] - report["moved"]


def test_apply_is_bounded_and_reports_the_remainder(tmp_path, monkeypatch):
    _consented(tmp_path, monkeypatch)
    plan = _plan()
    for _ in range(3):
        _seed_post(platform="telegram", tg_chat_id=-1)

    report = publication_evidence_repair(apply=True, limit=2)

    assert report["moved"] <= 2
    assert report["scanned"] == plan["scanned"] + 3
    assert report["remaining"] == report["scanned"] - 2
    assert _plan()["scanned"] == report["scanned"] - report["moved"]


def test_the_step_is_registered_and_reports_zero_without_consent(monkeypatch):
    monkeypatch.delenv(PUBLICATION_EVIDENCE_APPLY_ENV, raising=False)
    assert os.environ.get(PUBLICATION_EVIDENCE_APPLY_ENV) is None

    report = run_maintenance()

    assert "publication_evidence_repair" in report
    assert report["publication_evidence_repair"] == 0


def test_the_maintenance_hook_writes_only_under_consent(tmp_path, monkeypatch):
    _consented(tmp_path, monkeypatch)
    ghost = _seed_post(platform="telegram", tg_chat_id=-1)

    report = run_maintenance()

    assert report["publication_evidence_repair"] >= 1
    assert _row(ghost).status == "publish_unknown"


@pytest.mark.parametrize("value", ["1", "true", "yes", "on", "apply"])
def test_consent_vocabulary_is_explicit(monkeypatch, value):
    monkeypatch.setenv(PUBLICATION_EVIDENCE_APPLY_ENV, value)
    from tgfarm.maintenance import _truthy_env

    assert _truthy_env(PUBLICATION_EVIDENCE_APPLY_ENV) is True


@pytest.mark.parametrize("value", ["", "0", "no", "false", "off"])
def test_anything_else_is_not_consent(monkeypatch, value):
    monkeypatch.setenv(PUBLICATION_EVIDENCE_APPLY_ENV, value)
    from tgfarm.maintenance import _truthy_env

    assert _truthy_env(PUBLICATION_EVIDENCE_APPLY_ENV) is False


def test_report_counts_are_exact_across_platforms():
    base = _plan()
    _seed_post(platform="telegram", tg_chat_id=-1)
    _seed_post(platform="vk")
    _seed_post(platform="dzen")
    _journal(_seed_post(platform="vk"), "vk", status="posted", remote_id="123_456", url="https://vk.com/wall-123_456")

    report = publication_evidence_repair()

    assert report["by_platform"] == {
        platform: int(base["by_platform"][platform]) + 1 for platform in ("telegram", "dzen", "vk")
    }
    assert report["scanned"] == base["scanned"] + 3
