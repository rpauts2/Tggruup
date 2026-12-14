"""Execute the shipped coverage renderer: primary posts are not destinations."""

import json
import shutil
import subprocess
from pathlib import Path


UI = Path(__file__).resolve().parents[1] / "tgfarm" / "ui" / "app.js"


def render(payload, *, root_exists=True):
    script = UI.read_text(encoding="utf-8")
    start = script.index("const COVERAGE_GAP = {")
    end = script.index("// The machine answer", start)
    renderer = script[start:end]
    harness = r'''
const nodes = {
  "#metrics-coverage": {innerHTML: "", textContent: ""},
  "#metrics-coverage-meta": {innerHTML: "", textContent: ""},
};
const $ = id => nodes[id] || null;
const n = value => String(Math.round(Number(value) || 0));
const items = value => typeof value === "number" ? `${n(value)} шт` : "— (нет отчёта)";
const esc = value => String(value ?? "").replace(/[&<>"']/g,
  char => ({"&":"&amp;", "<":"&lt;", ">":"&gt;", '"':"&quot;", "'":"&#39;"}[char]));
const dt = value => value || "—";
'''
    if not root_exists:
        harness += 'delete nodes["#metrics-coverage"];\n'
    harness += renderer + "\nrenderMetricsCoverage(" + json.dumps(payload) + " );\n"
    harness += "process.stdout.write(JSON.stringify(nodes));"
    node = shutil.which("node")
    assert node is not None, "Node is required to verify the actual coverage renderer"
    result = subprocess.run([node, "-"], input=harness, text=True, encoding="utf-8",
                            capture_output=True, check=True, timeout=15)
    return json.loads(result.stdout)


def payload():
    return {"totals": {"published": 1, "measured_published": 1,
                       "measured_posts": 3, "measured_with_signal": 3},
            "platforms": {"telegram": {
                "platform": "telegram", "published": 1, "measured_published": 1,
                "measured_posts": 3, "measured_with_signal": 3, "stat_rows": 6,
                "crosspost_with_remote": 3, "crosspost_posted": 3, "askable_posts": 1,
                "status": "measured", "collector": "collect_post_stats",
                "collector_state": "scheduled_running", "trusted_measured": 2,
                "published_materials": 3, "legacy_inferred": 1,
            }}}


def test_primary_ratio_uses_primary_count_and_destinations_are_separate():
    nodes = render(payload())
    meta = nodes["#metrics-coverage-meta"]["textContent"]
    body = nodes["#metrics-coverage"]["innerHTML"]
    assert "основных публикаций со снимком: 1 из 1" in meta
    assert "материалов со снимком по площадкам: 3" in meta
    assert "основных публикаций со снимком: 1 из 1" in body
    assert "по площадкам: со снимком 3 · со значимым числом 3 · строк метрик 6" in body
    assert "доверенных материалов: 2 из 3 · legacy UNKNOWN: 1 строк" in body
    assert "3 из 1" not in meta + body


def test_absent_primary_count_is_unknown_even_when_destination_count_exists():
    data = payload()
    del data["totals"]["measured_published"]
    del data["platforms"]["telegram"]["measured_published"]
    nodes = render(data)
    for text in (nodes["#metrics-coverage-meta"]["textContent"],
                 nodes["#metrics-coverage"]["innerHTML"]):
        assert "основных публикаций со снимком: нет отчёта из 1" in text
        assert "со снимком: 0 из 1" not in text


def test_read_error_has_no_counters_and_escapes_server_message():
    data = payload()
    data["error"] = "<bad>&failed"
    nodes = render(data)
    body = nodes["#metrics-coverage"]["innerHTML"]
    assert "&lt;bad&gt;&amp;failed" in body
    assert "<bad>" not in body
    assert "Аудит не выполнен" in nodes["#metrics-coverage-meta"]["textContent"]
    assert "со снимком" not in body


def test_missing_coverage_mount_is_harmless():
    nodes = render(payload(), root_exists=False)
    assert nodes == {"#metrics-coverage-meta": {"innerHTML": "", "textContent": ""}}


def test_zero_primary_count_remains_zero_and_missing_provenance_is_unknown():
    data = payload()
    data["totals"]["measured_published"] = 0
    row = data["platforms"]["telegram"]
    row["measured_published"] = 0
    for key in ("trusted_measured", "published_materials", "legacy_inferred"):
        del row[key]
    nodes = render(data)
    assert "основных публикаций со снимком: 0 из 1" in nodes["#metrics-coverage-meta"]["textContent"]
    body = nodes["#metrics-coverage"]["innerHTML"]
    assert "основных публикаций со снимком: 0 из 1" in body
    assert "доверенных материалов: нет отчёта из нет отчёта · legacy UNKNOWN: нет отчёта строк" in body
