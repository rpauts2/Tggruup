"""The S6 stage must count covers it actually saved, not covers it rendered.

History: the live base carried 304 `error` rows for `s6_visual` (2026-10-31..11-02,
283x ``AttributeError: 'dict' object has no attribute 'id'`` and 21x
``KeyError: 'channel_id'``), all fixed in git henceforth; what was missing is a
regression test that pins the stage's contract.

The live defect this file guards: `run()` incremented `rendered` whenever the
rendered asset had a path, but `persist_media` silently returns when the post row
is gone (deleted between `load_draft` and persist, a restore, a manual cleanup).
The stage then reported a cover as rendered that was never written to the
database, and `_posts_with_primary_media` would still be empty on the next cycle.
The count must reflect what was persisted.
"""

from __future__ import annotations

from uuid import uuid4

import pytest

import tgfarm.s5_quality as s5_quality
import tgfarm.s6_visual as s6_visual
from tgfarm.core.schemas import DraftPost, MediaAsset
from tgfarm.db.models import Media as MediaRow
from tgfarm.db.models import Post as PostRow
from tgfarm.db.session import session_scope


def _cover(tmp_path) -> MediaAsset:
    path = tmp_path / "cover.png"
    path.write_bytes(b"not-a-real-png")
    return MediaAsset(kind="template", path=str(path), width=1280, height=720, sha="a" * 40)


async def _no_inline(_ids) -> int:
    return 0


def _drop_post(public_id: str) -> None:
    with session_scope() as session:
        post = session.query(PostRow).filter(PostRow.public_id == public_id).one_or_none()
        if post is not None:
            session.query(MediaRow).filter(MediaRow.post_id == post.id).delete()
            session.delete(post)


def test_persist_media_reports_whether_it_saved(tmp_path):
    """`persist_media` is the only place that knows if the row was written; it
    must say so instead of succeeding-or-failing silently."""
    missing = "missing-post-" + uuid4().hex[:8]
    assert s6_visual.persist_media(missing, _cover(tmp_path)) is False

    public_id = "s6-persist-" + uuid4().hex[:8]
    with session_scope() as session:
        session.add(PostRow(public_id=public_id, channel_id="zen_misc_ru", hook="h", body="b"))
    try:
        asset = _cover(tmp_path)
        assert s6_visual.persist_media(public_id, asset) is True
        assert s6_visual.primary_media(public_id) == asset.path
    finally:
        _drop_post(public_id)


async def test_post_whose_id_does_not_exist_is_not_counted_as_rendered(monkeypatch, tmp_path):
    """A post id with no row must not land in `rendered`.

    Reproduces the live window directly: `load_draft` still returns a draft (the
    read happened before the row vanished), the renderer still produces a file,
    but persistence finds no post. The stage must report 0, not 1.
    """
    fake_id = "vanished-" + uuid4().hex[:8]
    draft = DraftPost(hook="Hook", body="Body.", sources=[])
    monkeypatch.setattr(s5_quality, "load_draft", lambda _pid: (draft, "zen_misc_ru"))
    monkeypatch.setattr(s6_visual, "render_for_post", lambda _d, _p: _cover(tmp_path))
    monkeypatch.setattr(
        "tgfarm.s6_visual.article_images.attach_inline_images", _no_inline
    )

    result = await s6_visual.run([fake_id])

    assert result["rendered"] == 0, "a cover that was never persisted is not rendered"
    assert s6_visual.primary_media(fake_id) is None


async def test_a_successfully_persisted_cover_counts(monkeypatch, tmp_path):
    """The honest case still counts: a real post row plus a real media row."""
    public_id = "s6-cover-" + uuid4().hex[:8]
    with session_scope() as session:
        session.add(PostRow(public_id=public_id, channel_id="zen_misc_ru", hook="h", body="b"))
    try:
        asset = _cover(tmp_path)
        monkeypatch.setattr(s6_visual, "render_for_post", lambda _d, _p: asset)
        monkeypatch.setattr(
            "tgfarm.s6_visual.article_images.attach_inline_images", _no_inline
        )

        result = await s6_visual.run([public_id])

        assert result["rendered"] == 1
        assert s6_visual.primary_media(public_id) == asset.path
    finally:
        _drop_post(public_id)


async def test_stage_result_carries_rendered_generated_inline(monkeypatch):
    """The returned dict keeps its three-key shape — the pipeline reads it."""
    monkeypatch.setattr(
        "tgfarm.s6_visual.article_images.attach_inline_images", _no_inline
    )

    result = await s6_visual.run([])

    assert set(result) == {"rendered", "generated", "inline"}
    assert result == {"rendered": 0, "generated": 0, "inline": 0}
