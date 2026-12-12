#!/usr/bin/env bash
# 通用 curl CI 入口：触发、等待、JUnit、PR 评论、恢复门禁退出码。
# 必需：AI_TEST_BASE_URL、AI_TEST_CI_TOKEN、AI_TEST_TRIGGER_FILE（JSON）。
# 可选：AI_TEST_JUNIT=/tmp/ai-test-junit.xml、AI_TEST_WAIT_TIMEOUT=1800、
#       AI_TEST_POLL_INTERVAL=2、AI_TEST_FEEDBACK=auto|runner|server|1|0。
# runner 模式仅从平台取评论正文，GITHUB_TOKEN 留在 CI Runner；server 模式需平台配置 GitHub token。
# 退出：0 通过；1 质量；2 error/blocked；3 timeout；4 配置/空结果；5 协议/等待/反馈。
set -u

BASE_URL="${AI_TEST_BASE_URL:-http://127.0.0.1:8000}"
TOKEN="${AI_TEST_CI_TOKEN:-}"
TRIGGER_FILE="${AI_TEST_TRIGGER_FILE:-}"
JUNIT="${AI_TEST_JUNIT:-/tmp/ai-test-junit.xml}"
WAIT_TIMEOUT="${AI_TEST_WAIT_TIMEOUT:-1800}"
POLL_INTERVAL="${AI_TEST_POLL_INTERVAL:-2}"
FEEDBACK="${AI_TEST_FEEDBACK:-auto}"
ROOT="${AI_TEST_AGENT_DIR:-$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)}"
TMP_DIR="$(mktemp -d)"
CURL_CONFIG="$TMP_DIR/curl.conf"
trap 'rm -rf "$TMP_DIR"' EXIT
umask 077

if [ -z "$TOKEN" ] || [ -z "$TRIGGER_FILE" ] || [ ! -s "$TRIGGER_FILE" ]; then
  echo "缺少 AI_TEST_CI_TOKEN 或非空 AI_TEST_TRIGGER_FILE" >&2
  exit 4
fi
printf 'silent\nshow-error\nheader = "Authorization: Bearer %s"\n' "$TOKEN" > "$CURL_CONFIG"

HTTP_CODE=$(curl --config "$CURL_CONFIG" -o "$TMP_DIR/trigger.json" -w '%{http_code}' \
  -H 'Content-Type: application/json' \
  --data-binary "@$TRIGGER_FILE" "$BASE_URL/api/ci/trigger")
if [ "$HTTP_CODE" != "202" ]; then
  echo "CI trigger failed: HTTP $HTTP_CODE" >&2
  python3 -c 'import json,sys; p=sys.argv[1]; print(json.dumps(json.load(open(p)), ensure_ascii=False)[:2000])' \
    "$TMP_DIR/trigger.json" 2>/dev/null || true
  exit 5
fi
RUN_ID=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["ci_run_id"])' \
  "$TMP_DIR/trigger.json" 2>/dev/null) || {
  echo "trigger 响应缺少 ci_run_id" >&2
  head -c 2000 "$TMP_DIR/trigger.json" >&2 || true
  exit 5; }
echo "CI run_id=$RUN_ID"
cd "$ROOT"

GATE_RC=0
python3 -m ci.gate --ci-run-id "$RUN_ID" --wait \
  --base-url "$BASE_URL" --token "$TOKEN" \
  --wait-timeout "$WAIT_TIMEOUT" --poll-interval "$POLL_INTERVAL" \
  --junit "$JUNIT" --json > "$TMP_DIR/gate.json" || GATE_RC=$?
python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); g=p.get("gate") or {}; p.setdefault("counts",g.get("counts") or {}); p.setdefault("failed_cases",[]); print(json.dumps({k:p.get(k) for k in ("ci_run_id","status","exit_code","reason_code","counts","failed_cases","report_url")}, ensure_ascii=False))' \
  "$TMP_DIR/gate.json" 2>/dev/null || cat "$TMP_DIR/gate.json"

FEEDBACK_RC=0
if [ "$FEEDBACK" != "0" ] && { [ "$FEEDBACK" = "1" ] || [ "$FEEDBACK" = "runner" ] || [ "$FEEDBACK" = "server" ] || [ -n "${AI_TEST_PR_NUMBER:-}" ]; }; then
  python3 - "$RUN_ID" "$BASE_URL" > "$TMP_DIR/feedback-request.json" <<'PY'
import json, sys
print(json.dumps({"ref_type": "ci", "ci_run_id": int(sys.argv[1]),
                  "base_url": sys.argv[2], "dry_run": True}))
PY
  FEEDBACK_HTTP=$(curl --config "$CURL_CONFIG" -o "$TMP_DIR/feedback-dry.json" -w '%{http_code}' \
    -H 'Content-Type: application/json' --data-binary "@$TMP_DIR/feedback-request.json" \
    "$BASE_URL/api/ci/feedback") || FEEDBACK_HTTP=000
  if [ "$FEEDBACK_HTTP" != "200" ]; then
    echo "PR feedback content failed: HTTP $FEEDBACK_HTTP" >&2
    python3 -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])), ensure_ascii=False)[:1200])' \
      "$TMP_DIR/feedback-dry.json" 2>/dev/null || true
    FEEDBACK_RC=5
  elif [ "$FEEDBACK" = "server" ]; then
    python3 - "$RUN_ID" "$BASE_URL" > "$TMP_DIR/feedback-request.json" <<'PY'
import json, sys
print(json.dumps({"ref_type": "ci", "ci_run_id": int(sys.argv[1]),
                  "base_url": sys.argv[2], "dry_run": False}))
PY
    FEEDBACK_HTTP=$(curl --config "$CURL_CONFIG" -o "$TMP_DIR/feedback.json" -w '%{http_code}' \
      -H 'Content-Type: application/json' --data-binary "@$TMP_DIR/feedback-request.json" \
      "$BASE_URL/api/ci/feedback") || FEEDBACK_HTTP=000
    if [ "$FEEDBACK_HTTP" != "200" ]; then
      echo "PR feedback failed: HTTP $FEEDBACK_HTTP" >&2; FEEDBACK_RC=5
    else
      python3 -c 'import json,sys; p=json.load(open(sys.argv[1])); print("PR comment:",p.get("action"),p.get("comment_id"))' \
        "$TMP_DIR/feedback.json"
    fi
  else
    # runner/auto：GitHub token 只存在于当前 CI Runner，不发送给平台。
    export AI_TEST_FEEDBACK_DRY_FILE="$TMP_DIR/feedback-dry.json"
    python3 - <<'PY' || FEEDBACK_RC=5
import json, os
from ci.github_feedback import upsert_pr_comment
p = json.load(open(os.environ["AI_TEST_FEEDBACK_DRY_FILE"]))
result = upsert_pr_comment(p["repo"], p["pr_number"], p["content"])
print("PR comment:", result["action"], result["comment_id"])
PY
  fi
fi

# 测试门禁码优先；测试本身通过但评论失败时返回协议错误 5，避免“无反馈却显示成功”。
FINAL_RC="$FEEDBACK_RC"
if [ "$GATE_RC" != "0" ]; then FINAL_RC="$GATE_RC"; fi
if [ -n "${AI_TEST_EXIT_CODE_FILE:-}" ]; then
  printf '%s\n' "$FINAL_RC" > "$AI_TEST_EXIT_CODE_FILE"
fi
exit "$FINAL_RC"
