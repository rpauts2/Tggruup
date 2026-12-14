"""Pure provenance contracts; these fixtures are observations, never live proof."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from itertools import permutations
from types import SimpleNamespace

import pytest

from tgfarm.s8_analytics import measurement_provenance as provenance


STAMP = datetime(2026, 12, 13, 12, 0, tzinfo=UTC)
MATERIAL = "tg:-1001234567890:42"


def snapshot(**changes):
    values = dict(
        id=1, post_id=10, platform="telegram", material_key=MATERIAL,
        collector="tg_mtproto_v1", observed_day="2026-12-13", collected_at=STAMP,
        impressions=20, opens=10, views=9, reactions=4, comments=2, forwards=1,
    )
    values.update(changes)
    return SimpleNamespace(**values)


def test_known_identity_and_version_are_explicit():
    result = provenance.classify_snapshot(snapshot())
    assert result.kind == "known"
    assert result.reason is None
    assert result.identity == provenance.MetricIdentity(
        "telegram", MATERIAL, "tg_mtproto_v1", "2026-12-13"
    )
    assert provenance.PROVENANCE_VERSION == "metric-provenance-v1"


@pytest.mark.parametrize("collected_at", [STAMP, None, "invalid"])
def test_all_null_is_legacy_even_without_timestamp_or_persisted_id(collected_at):
    result = provenance.classify_snapshot(snapshot(
        platform=None, material_key=None, collector=None, observed_day=None,
        collected_at=collected_at, id=None, post_id=None,
    ))
    assert result.kind == "legacy"
    assert result.identity is None
    assert result.reason == "legacy_unknown"


@pytest.mark.parametrize("field", ["platform", "material_key", "collector", "observed_day"])
@pytest.mark.parametrize("value", [None, ""])
def test_partial_identity_is_invalid(field, value):
    result = provenance.classify_snapshot(snapshot(**{field: value}))
    assert result.kind == "invalid"
    assert result.identity is None
    assert provenance.select_latest_snapshots([snapshot(**{field: value})]) == []


@pytest.mark.parametrize("changes", [
    {"platform": "Telegram"}, {"platform": " telegram"}, {"platform": "reddit"},
    {"platform": 7}, {"collector": "tg_mtproto_v2"},
    {"collector": "tg_mtproto"}, {"collector": "tg_botapi_v1"},
    {"collector": "dzen_studio_v1"}, {"collector": "tg_mtproto_v1 "},
    {"collector": True}, {"material_key": "tg:-1:42"},
    {"material_key": "tg:0:42"}, {"material_key": "tg:-1001234567890:0"},
    {"material_key": "tg:-1001234567890:-2"},
    {"material_key": "tg:-01001234567890:42"},
    {"material_key": "tg:-1001234567890:042"},
    {"material_key": "tg:+1001234567890:42"},
    {"material_key": "tg:-1001234567890.0:42"},
    {"material_key": "tg:True:42"}, {"material_key": "tg:-1001234567890:42 "},
    {"material_key": "https://t.me/channel/42"}, {"material_key": 42},
    {"material_key": "tg:" + "9" * 260 + ":42"},
    {"observed_day": "2026-12-12"}, {"observed_day": "2026-02-30"},
    {"observed_day": "2026-12-13T00:00:00Z"}, {"observed_day": "2026-12-13 "},
    {"observed_day": 20261213}, {"collected_at": None},
    {"collected_at": "2026-12-13T12:00:00Z"}, {"collected_at": 0},
    {"id": None}, {"id": 0}, {"id": True}, {"id": 1.0},
    {"post_id": None}, {"post_id": 0}, {"post_id": True}, {"post_id": 10.0},
])
def test_complete_but_invalid_identity_cannot_enter_known_cohort(changes):
    result = provenance.classify_snapshot(snapshot(**changes))
    assert result.kind == "invalid"
    assert result.identity is None
    assert isinstance(result.reason, str) and result.reason
    assert provenance.select_latest_snapshots([snapshot(**changes)]) == []


@pytest.mark.parametrize("material", ["tg:123456:1", "tg:-1001234567890:42"])
def test_real_signed_telegram_chat_identity_is_accepted(material):
    assert provenance.classify_snapshot(snapshot(material_key=material)).kind == "known"


@pytest.mark.parametrize("platform,collector,material", [
    ("dzen", "dzen_studio_v1", "https://dzen.ru/a/ABCdef_123"),
    ("vk", "vk_wall_v1", "https://vk.com/wall-12345_42"),
    ("vk", "vk_wall_v1", "https://vk.com/wall12345_42"),
])
def test_publisher_canonical_material_contract_is_reused(platform, collector, material):
    row = snapshot(platform=platform, collector=collector, material_key=material)
    result = provenance.classify_snapshot(row)
    assert result.kind == "known"
    assert result.identity.material_key == material


@pytest.mark.parametrize("platform,collector,material", [
    ("dzen", "dzen_studio_v1", "https://dzen.ru/b/ABCdef_123"),
    ("dzen", "dzen_studio_v1", "https://dzen.ru/media/test/ABCdef_123"),
    ("dzen", "dzen_studio_v1", "https://dzen.ru/a/ABCdef_123?x=1"),
    ("dzen", "dzen_studio_v1", "https://dzen.ru/a/ABCdef_123#part"),
    ("dzen", "dzen_studio_v1", "http://dzen.ru/a/ABCdef_123"),
    ("dzen", "dzen_studio_v1", "https://dzen.ru.evil/a/ABCdef_123"),
    ("dzen", "dzen_studio_v1", "https://secret@dzen.ru/a/ABCdef_123"),
    ("dzen", "dzen_studio_v1", "https://dzen.ru/"),
    ("vk", "vk_wall_v1", "https://www.vk.com/wall-12345_42"),
    ("vk", "vk_wall_v1", "https://vk.com/wall-012345_42"),
    ("vk", "vk_wall_v1", "https://vk.com/wall0_42"),
    ("vk", "vk_wall_v1", "https://vk.com/wall-12345_42?x=1"),
    ("vk", "vk_wall_v1", "42"),
    ("vk", "vk_wall_v1", "https://dzen.ru/a/ABCdef_123"),
])
def test_material_storage_must_already_be_exact_publisher_canonical_url(platform, collector, material):
    row = snapshot(platform=platform, collector=collector, material_key=material)
    assert provenance.classify_snapshot(row).kind == "invalid"


def test_naive_database_timestamp_means_utc():
    assert provenance.classify_snapshot(snapshot(collected_at=STAMP.replace(tzinfo=None))).kind == "known"


def test_observation_day_is_utc_day_not_local_or_publication_day():
    local_stamp = datetime(2026, 12, 14, 1, 15, tzinfo=timezone(timedelta(hours=3)))
    assert provenance.classify_snapshot(snapshot(collected_at=local_stamp)).kind == "known"
    assert provenance.classify_snapshot(snapshot(
        collected_at=local_stamp, observed_day="2026-12-14"
    )).kind == "invalid"


def test_latest_entire_snapshot_wins_without_counter_maxima_or_input_mutation():
    old = snapshot(id=1, views=500, reactions=100)
    new = snapshot(id=2, collected_at=STAMP + timedelta(minutes=1), views=0, reactions=1)
    rows = [new, old]
    assert provenance.select_latest_snapshots(rows) == [new]
    assert provenance.select_latest_snapshots(rows)[0] is new
    assert rows == [new, old]
    assert (new.views, new.reactions, old.views, old.reactions) == (0, 1, 500, 100)


def test_same_time_tie_uses_persisted_id_independent_of_input_order():
    low = snapshot(id=2, reactions=50)
    high = snapshot(id=3, reactions=0)
    for rows in permutations([low, high]):
        assert provenance.select_latest_snapshots(rows) == [high]


def test_selection_compares_timestamps_in_utc_and_supports_naive_database_rows():
    earlier = snapshot(id=2, collected_at=STAMP.replace(tzinfo=None))
    later = snapshot(
        id=1, collected_at=datetime(2026, 12, 13, 16, 0, tzinfo=timezone(timedelta(hours=3)))
    )
    assert provenance.select_latest_snapshots([earlier, later]) == [later]


def test_publication_selected_once_across_days_but_daily_mode_retains_daily_observations():
    old = snapshot(id=1)
    new = snapshot(id=2, collected_at=STAMP + timedelta(days=1), observed_day="2026-12-14")
    assert provenance.select_latest_snapshots([old, new]) == [new]
    assert provenance.select_latest_snapshots([new, old], per_day=True) == [old, new]


def test_future_registered_collector_still_selects_one_whole_material_snapshot(monkeypatch):
    monkeypatch.setattr(provenance, "SUPPORTED_COLLECTORS", {
        **provenance.SUPPORTED_COLLECTORS,
        "telegram": frozenset({"tg_mtproto_v1", "tg_mtproto_v2"}),
    })
    old = snapshot(id=1, reactions=500)
    new = snapshot(id=2, collector="tg_mtproto_v2", reactions=0)
    assert provenance.select_latest_snapshots([old, new], per_day=True) == [new]


@pytest.mark.parametrize("filters", [{}, {"post_id": 10}, {"platform": "telegram"},
                                      {"material_key": MATERIAL}, {"per_day": True}])
def test_owner_conflict_cannot_be_hidden_by_filters_or_a_different_observation_day(filters):
    old = snapshot(id=1)
    other_owner = snapshot(
        id=2, post_id=11, collected_at=STAMP + timedelta(days=1), observed_day="2026-12-14"
    )
    assert provenance.select_latest_snapshots([old, other_owner], **filters) == []


def test_untrusted_rows_never_replace_known_or_create_owner_conflicts():
    valid = snapshot(id=1)
    legacy = snapshot(id=2, post_id=11, platform=None, collector=None, material_key=None,
                      observed_day=None, collected_at=STAMP + timedelta(days=2))
    invalid = snapshot(id=3, post_id=11, collector="tg_mtproto_v99")
    assert provenance.select_latest_snapshots([valid, legacy, invalid]) == [valid]


def test_explicit_target_filters_do_not_infer_identity_from_mutable_channel():
    first = snapshot(id=1)
    second = snapshot(id=2, material_key="tg:-1001234567890:43", post_id=11)
    other = snapshot(id=3, platform="vk", collector="vk_wall_v1",
                     material_key="https://vk.com/wall-12345_42", post_id=12)
    rows = [other, second, first]
    assert provenance.select_latest_snapshots(rows, platform="telegram") == [first, second]
    assert provenance.select_latest_snapshots(rows, material_key=MATERIAL, post_id=10) == [first]
    assert provenance.select_latest_snapshots(rows, platform="dzen") == []
    assert provenance.select_latest_snapshots(rows, post_id=999) == []


def test_material_scopes_and_output_order_are_deterministic():
    first = snapshot(id=1)
    second = snapshot(id=2, material_key="tg:-1001234567890:43", post_id=11)
    third = snapshot(id=3, platform="dzen", collector="dzen_studio_v1",
                     material_key="https://dzen.ru/a/ABCdef_123", post_id=12)
    for rows in permutations([first, second, third]):
        assert provenance.select_latest_snapshots(rows) == [third, first, second]


def test_empty_selection_is_empty():
    assert provenance.select_latest_snapshots([]) == []
