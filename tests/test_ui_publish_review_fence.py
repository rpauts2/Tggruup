"""Execute the actual drawer/review handlers with offline browser boundaries."""
import json
from pathlib import Path
import subprocess

import pytest


@pytest.mark.parametrize("entry", ["drawer", "board"])
@pytest.mark.parametrize("action", ["confirm_published", "retry_after_check"])
@pytest.mark.parametrize("claim_token", [None, "a" * 32])
def test_review_handlers_submit_the_version_read_before_operator_confirmation(entry, action, claim_token):
    script = Path("tgfarm/ui/app.js").read_text(encoding="utf-8")
    start, end = (
        ("window.tgfarmReconcile =", "window.tgfarmRecommendCommunityTarget =")
        if entry == "drawer" else
        ("async function runReviewAction(", "// Rows one click may return")
    )
    body = script[script.index(start):]
    body = body[:body.index(end)]
    errors = script[script.index("function reconcileError("):]
    body = errors[:errors.index("window.tgfarmReconcileCrosspost =")] + body
    harness = r"""
const spec = JSON.parse(require("fs").readFileSync(0, "utf8"));
const calls = [];
const window = {};
const version = "2026-12-22T12:00:00.123456";
const context = {
  ok: true, status: "publish_unknown", expected_claim_token: spec.claim_token, expected_updated_at: version,
  expected_context_version: "1a".repeat(32),
};
const api = async url => { calls.push(["read", url]); return context; };
const post = async (url, body) => { calls.push(["write", url, body]); return {ok:true}; };
const confirm = () => {
  calls.push(["confirm"]);
  context.expected_context_version = "cd".repeat(32);
  context.expected_updated_at = "2026-12-22T13:00:00.654321";
  return true;
};
const prompt = () => "https://t.me/testchannel/17";
const noop = () => {};
const toast = (message, kind) => { if (kind === "err") calls.push(["error", message]); };
const run = new Function("window", "api", "post", "confirm", "prompt", "toast",
  "closeDrawer", "refresh", "loadReviewBoard", "REVIEW_ACTION_LABELS",
  spec.body + (spec.entry === "drawer" ? ";return window.tgfarmReconcile;" : ";return runReviewAction;")
)(window, api, post, confirm, prompt, toast, noop, noop, noop, {});
run("reviewed-post", spec.action).then(() => process.stdout.write(JSON.stringify(calls)));
"""
    result = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps({"body": body, "entry": entry, "action": action, "claim_token": claim_token}),
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    calls = json.loads(result.stdout)
    assert calls[0] == ["read", "/api/posts/reviewed-post/publish-recovery"]
    if claim_token is not None:
        assert [call[0] for call in calls] == ["read", "error"]
        assert "worker" in calls[1][1]
        assert "Откройте материал" in calls[1][1]
        assert claim_token not in calls[1][1]
        return
    assert calls[1] == ["confirm"]
    expected = {
        "action": action, "expected_updated_at": "2026-12-22T12:00:00.123456",
        "expected_context_version": "1a" * 32,
    }
    if action == "confirm_published":
        expected["publication_url"] = "https://t.me/testchannel/17"
    else:
        expected["confirm_not_published"] = True
    assert calls[2:] == [["write", "/api/posts/reviewed-post/reconcile", expected]]


@pytest.mark.parametrize("accept", [False, True])
@pytest.mark.parametrize("action", ["confirm_takeover_published", "recover_after_restart"])
def test_found_post_drawer_submits_exact_claim_only_after_worker_confirmation(accept, action):
    script = Path("tgfarm/ui/app.js").read_text(encoding="utf-8")
    body = script[script.index("window.tgfarmReconcile ="):]
    body = body[:body.index("window.tgfarmRecommendCommunityTarget =")]
    harness = r"""
const spec = JSON.parse(require("fs").readFileSync(0, "utf8"));
const calls = []; const window = {}; const noop = () => {};
const context = {
  status: "scheduled", expected_claim_token: "a".repeat(32),
  expected_updated_at: "2026-12-22T12:00:00.123456",
  expected_context_version: "1a".repeat(32),
};
const api = async url => { calls.push(["read", url]); return context; };
const post = async (url, body) => { calls.push(["write", url, body]); };
const confirm = message => {
  calls.push(["confirm", message]);
  context.expected_context_version = "cd".repeat(32);
  context.expected_updated_at = "2026-12-22T13:00:00.654321";
  context.expected_claim_token = "b".repeat(32);
  return spec.accept;
};
const prompt = () => "https://t.me/testchannel/17";
const run = new Function("window", "api", "post", "confirm", "prompt", "toast",
  "closeDrawer", "refresh", "reconcileError",
  spec.body + ";return window.tgfarmReconcile;"
)(window, api, post, confirm, prompt, noop, noop, noop, String);
run("reviewed-post", spec.action).then(() => process.stdout.write(JSON.stringify(calls)));
"""
    result = subprocess.run(
        ["node", "-e", harness], input=json.dumps({"body": body, "accept": accept, "action": action}),
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    calls = json.loads(result.stdout)
    assert calls[0] == ["read", "/api/posts/reviewed-post/publish-recovery"]
    assert calls[1][0] == "confirm"
    assert "активного worker нет" in calls[1][1]
    assert "aaaaaaaa…aaaa" in calls[1][1]
    assert "scheduled" in calls[1][1]
    assert "2026-12-22T12:00:00.123456" in calls[1][1]
    if not accept:
        assert len(calls) == 2
    else:
        expected = {
            "action": action,
            "confirm_no_active_worker": True,
            "expected_claim_token": "a" * 32,
            "expected_updated_at": "2026-12-22T12:00:00.123456",
            "expected_context_version": "1a" * 32,
        }
        if action == "confirm_takeover_published":
            expected["publication_url"] = "https://t.me/testchannel/17"
        else:
            expected["confirm_not_published"] = True
        assert calls[2:] == [["write", "/api/posts/reviewed-post/reconcile", expected]]


@pytest.mark.parametrize("entry, action", [
    ("drawer", "confirm_published"),
    ("drawer", "retry_after_check"),
    ("drawer", "recover_after_restart"),
    ("drawer", "confirm_takeover_published"),
    ("board", "confirm_published"),
    ("board", "retry_after_check"),
])
@pytest.mark.parametrize("context_version", [
    None, "A" * 64, "g" * 64, "a" * 63, "a" * 65,
    pytest.param("a" * 64 + "\n", id="trailing-newline"),
])
def test_review_stops_before_confirmation_if_context_version_is_invalid(entry, action, context_version):
    script = Path("tgfarm/ui/app.js").read_text(encoding="utf-8")
    start, end = (
        ("window.tgfarmReconcile =", "window.tgfarmRecommendCommunityTarget =")
        if entry == "drawer" else
        ("async function runReviewAction(", "// Rows one click may return")
    )
    body = script[script.index(start):]
    body = body[:body.index(end)]
    harness = r"""
const spec = JSON.parse(require("fs").readFileSync(0, "utf8"));
const calls = []; const window = {}; const noop = () => {};
const api = async url => {
  calls.push(["read", url]);
  const context = {
    status: "publish_unknown", expected_updated_at: "2026-12-22T12:00:00.123456",
    expected_claim_token: ["recover_after_restart", "confirm_takeover_published"].includes(spec.action)
      ? "a".repeat(32) : null,
  };
  if (spec.context_version !== null) context.expected_context_version = spec.context_version;
  return context;
};
const post = async () => calls.push(["write"]);
const confirm = () => { calls.push(["confirm"]); return true; };
const prompt = () => { calls.push(["prompt"]); return "https://t.me/testchannel/17"; };
const toast = (message, kind) => calls.push(["toast", kind]);
const run = new Function("window", "api", "post", "confirm", "prompt", "toast",
  "closeDrawer", "refresh", "reconcileError", "loadReviewBoard", "REVIEW_ACTION_LABELS",
  spec.body + (spec.entry === "drawer" ? ";return window.tgfarmReconcile;" : ";return runReviewAction;")
)(window, api, post, confirm, prompt, toast, noop, noop, String, noop, {});
run("reviewed-post", spec.action).then(() => process.stdout.write(JSON.stringify(calls)));
"""
    result = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps({"body": body, "entry": entry, "action": action, "context_version": context_version}),
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    assert json.loads(result.stdout) == [
        ["read", "/api/posts/reviewed-post/publish-recovery"], ["toast", "err"],
    ]


@pytest.mark.parametrize("status", ["publish_unknown", "draft", "gated", "scheduled"])
def test_restart_recovery_explains_that_reconciliation_and_separate_retry_are_required(status):
    script = Path("tgfarm/ui/app.js").read_text(encoding="utf-8")
    body = script[script.index("window.tgfarmReconcile ="):]
    body = body[:body.index("window.tgfarmRecommendCommunityTarget =")]
    harness = r"""
const spec = JSON.parse(require("fs").readFileSync(0, "utf8"));
const calls = []; const window = {}; const noop = () => {};
const api = async url => { calls.push(["read", url]); return {
  status: spec.status, expected_claim_token: "a".repeat(32),
  expected_updated_at: "2026-12-22T12:00:00.123456", expected_context_version: "1a".repeat(32),
}; };
const confirm = message => { calls.push(["confirm", message]); return true; };
const post = async (url, body) => {
  calls.push(["write", url, body]); return {ok: true, status: "publish_unknown"};
};
const toast = (message, kind) => calls.push(["toast", message, kind]);
const run = new Function("window", "api", "post", "confirm", "prompt", "toast",
  "closeDrawer", "refresh", "reconcileError", spec.body + ";return window.tgfarmReconcile;"
)(window, api, post, confirm, noop, toast, noop, noop, String);
run("reviewed-post", "recover_after_restart").then(() => process.stdout.write(JSON.stringify(calls)));
"""
    result = subprocess.run(
        ["node", "-e", harness], input=json.dumps({"body": body, "status": status}),
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    calls = json.loads(result.stdout)
    assert [call[0] for call in calls] == ["read", "confirm", "write", "toast"]
    assert "нужна сверка" in calls[1][1]
    assert "отдельным действием" in calls[1][1]
    assert "Статус не изменится" not in calls[1][1]
    assert calls[3] == [
        "toast", "Блокировка снята. Материал ожидает сверки; повтор разрешается отдельным действием после проверки площадки.", "ok",
    ]


@pytest.mark.parametrize("code, message", [
    ("attempt_active", "Предыдущая попытка ещё может выполняться. Дождитесь завершения worker. Откройте материал для отдельной сверки после перезапуска."),
    ("claim_changed", "Блокировка попытки изменилась. Откройте материал заново и повторно проверьте площадку."),
    ("reconcile_state_changed", "Материал изменился после проверки. Откройте его заново и повторно проверьте площадку."),
    ("no_active_claim", "Блокировка попытки уже снята. Откройте материал заново для сверки текущего состояния."),
    ("recovery_unavailable", "Текущее состояние материала не допускает восстановления. Откройте материал заново."),
])
def test_reconcile_conflicts_explain_the_required_fresh_review(code, message):
    script = Path("tgfarm/ui/app.js").read_text(encoding="utf-8")
    body = script[script.index("function reconcileError("):]
    body = body[:body.index("window.tgfarmReconcileCrosspost =")]
    harness = r"""
const spec = JSON.parse(require("fs").readFileSync(0, "utf8"));
const explain = new Function(spec.body + ";return reconcileError;")();
process.stdout.write(JSON.stringify(explain(new Error(spec.code))));
"""
    result = subprocess.run(
        ["node", "-e", harness], input=json.dumps({"body": body, "code": code}),
        capture_output=True, text=True, encoding="utf-8", check=True,
    )
    assert json.loads(result.stdout) == message
