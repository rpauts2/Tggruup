"""Format display remains inspectable while decisions use bound snapshots."""

from datetime import timedelta

from tgfarm.s8_analytics.formats import format_performance, planner_history
from tests.test_analytics_metric_provenance import NOW, add_stat, known, receipt, seeded


def test_legacy_whole_snapshot_never_composes_counter_maxima(seeded):
    post = seeded(fmt="prov_whole")
    add_stat(post, reactions=50, comments=1, forwards=2, when=NOW - timedelta(hours=1))
    add_stat(post, reactions=1, comments=6, forwards=3)
    report = format_performance(7, platform="telegram", now=NOW)
    row = report["formats"]["prov_whole"]
    assert (row["measured"], row["avg_engagement"]) == (1, 10.0)
    assert row["trusted_measured"] == 0
    assert row["provenance"] == "UNKNOWN"
    history = planner_history("telegram", days=7, now=NOW)["prov_whole"]
    assert (history["measured"], history["avg_engagement"], history["reliable"]) == (0, None, False)


def test_known_cohort_is_separate_and_uses_latest_whole_observation(seeded):
    post = seeded(fmt="prov_known")
    receipt(post, "telegram", "https://t.me/c/901/17")
    known(post, reactions=90, comments=1, forwards=2, when=NOW - timedelta(days=1))
    known(post, reactions=2, comments=3, forwards=4)
    add_stat(post, reactions=9999)
    report = format_performance(7, platform="telegram", now=NOW)
    row = report["formats"]["prov_known"]
    assert (row["measured"], row["avg_engagement"], row["trusted_measured"]) == (1, 9.0, 1)
    history = planner_history("telegram", days=7, now=NOW)["prov_known"]
    assert (history["measured"], history["avg_engagement"]) == (1, 9.0)
    assert history["provenance"] == "metric-provenance-v1"


def test_foreign_known_crosspost_never_counts_as_primary_format_measurement(seeded):
    post = seeded(fmt="prov_foreign")
    add_stat(post, platform="dzen", material="https://dzen.ru/a/abcdef12",
             collector="dzen_studio_v1", day=NOW.date().isoformat(), reactions=900)
    row = format_performance(7, platform="telegram", now=NOW)["formats"]["prov_foreign"]
    assert (row["measured"], row["trusted_measured"], row["avg_engagement"]) == (0, 0, None)
