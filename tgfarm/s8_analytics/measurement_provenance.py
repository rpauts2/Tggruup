"""Validate stored metric identity and choose complete observation snapshots.

``known`` means a complete stored identity satisfies this version's contract. It
does not establish that a collector actually observed a live publication: that
claim belongs to its writer and receipt binding. No historical origin is guessed
from channel settings, counters or a post's current destination.

This module is pure with respect to persistence: it neither reads nor writes a
database. Callers must supply every potentially conflicting owner for the target
material, including other observation days, and independently check publication
receipt ownership. A filtered input cannot prove globally unique ownership.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, TypeVar


PROVENANCE_VERSION = "metric-provenance-v1"
SUPPORTED_COLLECTORS: dict[str, frozenset[str]] = {
    "telegram": frozenset({"tg_mtproto_v1"}),
    "dzen": frozenset({"dzen_studio_v1"}),
    "vk": frozenset({"vk_wall_v1"}),
}
_IDENTITY_FIELDS = ("platform", "material_key", "collector", "observed_day")
_TELEGRAM_MATERIAL = re.compile(r"tg:(-?[1-9][0-9]*):([1-9][0-9]*)")
_UTC_DAY = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_Snapshot = TypeVar("_Snapshot")


@dataclass(frozen=True)
class MetricIdentity:
    platform: str
    material_key: str
    collector: str
    observed_day: str


@dataclass(frozen=True)
class SnapshotProvenance:
    kind: Literal["known", "legacy", "invalid"]
    identity: MetricIdentity | None = None
    reason: str | None = None


def _utc(value: object) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    try:
        return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)
    except (OverflowError, ValueError):
        return None


def _positive_integer(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _canonical_material(platform: str, material: str) -> bool:
    if platform == "telegram":
        match = _TELEGRAM_MATERIAL.fullmatch(material)
        if match is None:
            return False
        # Reuse the repository's placeholder rule. The lexical contract above
        # excludes bools, floats, leading zeros and other int() coercions.
        from tgfarm.tg_sync import real_tg_chat_id

        return real_tg_chat_id(match.group(1)) is not None
    # One owner for publication URL validation: do not fork S7's Dzen/VK parser.
    # Exact equality matters: aliases/query URLs must be canonicalized by the
    # writer, never silently repaired while declaring stored provenance known.
    from tgfarm.s7_publish import _verified_material_url

    return _verified_material_url(platform, material) == material


def classify_snapshot(row: object) -> SnapshotProvenance:
    """Classify a persisted PostStat-like object without changing its values.

    All-null identity is always legacy UNKNOWN, even if its old timestamp or
    counters cannot be read. Partially populated and unsupported identities are
    invalid; neither can enter the trusted decision cohort. SQLite's naive
    stored timestamps are UTC. Observation day names the successful observation,
    not the publication date and not a collector machine's local calendar day.
    """
    fields = tuple(getattr(row, field, None) for field in _IDENTITY_FIELDS)
    if all(value is None for value in fields):
        return SnapshotProvenance("legacy", reason="legacy_unknown")
    if any(not isinstance(value, str) or not value for value in fields):
        return SnapshotProvenance("invalid", reason="incomplete_identity")
    platform, material, collector, observed_day = fields
    if platform not in SUPPORTED_COLLECTORS:
        return SnapshotProvenance("invalid", reason="unsupported_platform")
    if collector not in SUPPORTED_COLLECTORS[platform]:
        return SnapshotProvenance("invalid", reason="unsupported_collector")
    if len(material) > 256 or not _canonical_material(platform, material):
        return SnapshotProvenance("invalid", reason="invalid_material")
    collected_at = _utc(getattr(row, "collected_at", None))
    if (
        _UTC_DAY.fullmatch(observed_day) is None
        or collected_at is None
        or observed_day != collected_at.date().isoformat()
    ):
        return SnapshotProvenance("invalid", reason="invalid_observation_day")
    if not _positive_integer(getattr(row, "id", None)) or not _positive_integer(
        getattr(row, "post_id", None)
    ):
        return SnapshotProvenance("invalid", reason="invalid_persisted_owner")
    return SnapshotProvenance(
        "known", MetricIdentity(platform, material, collector, observed_day)
    )


def select_latest_snapshots(
    rows: Iterable[_Snapshot],
    *,
    platform: str | None = None,
    material_key: str | None = None,
    post_id: int | None = None,
    per_day: bool = False,
) -> list[_Snapshot]:
    """Return original, whole known snapshots, never per-counter maxima.

    The latest ``(collected_at UTC, persisted id)`` wins across all supported
    collectors for each material. Default mode selects one row across days for
    publication-level decisions. ``per_day=True`` selects one row per observed
    UTC day for a daily report; neither mode doubles materials across collectors.

    A material with multiple owners anywhere in the supplied known rows is
    excluded *before* optional target filters and daily grouping. Callers must
    provide the complete ownership scope and check receipt conflicts separately.
    Input order does not affect selection or the sorted output, and no object
    is copied, modified or reassigned to another owner.
    """
    known: list[tuple[_Snapshot, MetricIdentity]] = []
    owners: dict[tuple[str, str], set[int]] = {}
    for row in rows:
        result = classify_snapshot(row)
        identity = result.identity
        if result.kind != "known" or identity is None:
            continue
        known.append((row, identity))
        key = (identity.platform, identity.material_key)
        owners.setdefault(key, set()).add(row.post_id)

    selected: dict[tuple[str, ...], _Snapshot] = {}
    for row, identity in known:
        material = (identity.platform, identity.material_key)
        if len(owners[material]) != 1:
            continue
        if platform is not None and identity.platform != platform:
            continue
        if material_key is not None and identity.material_key != material_key:
            continue
        if post_id is not None and row.post_id != post_id:
            continue
        key = (*material, identity.observed_day) if per_day else material
        previous = selected.get(key)
        if previous is None or (_utc(row.collected_at), row.id) > (
            _utc(previous.collected_at), previous.id
        ):
            selected[key] = row
    return [selected[key] for key in sorted(selected)]


__all__ = [
    "PROVENANCE_VERSION", "SUPPORTED_COLLECTORS", "MetricIdentity",
    "SnapshotProvenance", "classify_snapshot", "select_latest_snapshots",
]
