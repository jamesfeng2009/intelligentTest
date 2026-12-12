"""P1-03 门禁边界、关键/必需用例、策略快照与真实 CI 退出码验证。

真实部分：FastAPI TestClient + 真实 demo HTTP API + 后台 CI runner + 真实 CLI。
故障注入仅用于不可达/执行器异常等难以稳定构造的场景，均明确标注。
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p1_gate_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/gate.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m
from web.execution import evaluate_gate, summarize
from examples.demo_api import app as demo_app

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(r, code=200, label=""):
    if r.status_code != code:
        raise AssertionError(f"{label}: {r.status_code} {r.text[:1800]}")
    return r.json() if r.content else None


def wait_run(c, run_id, headers, timeout=60):
    deadline = time.time() + timeout
    data = {}
    while time.time() < deadline:
        data = must(c.get(f"/api/ci/runs/{run_id}", headers=headers))
        if data["status"] in ("passed", "failed", "error", "timeout", "blocked", "cancelled"):
            return data
        time.sleep(0.08)
    raise AssertionError(f"run {run_id} timeout: {data}")


def trigger(c, headers, pid, case_ids, env_id, gate, **extra):
    r = c.post("/api/ci/trigger", headers=headers, json={
        "project_id": pid, "case_ids": case_ids, "environment_id": env_id,
        "gate": gate, "confirm_write_scope": True, **extra})
    return r


def real_cli(run_id, token, port, junit=None):
    cmd = [sys.executable, "-m", "ci.gate", "--ci-run-id", str(run_id),
           "--base-url", f"http://127.0.0.1:{port}", "--token", token, "--json"]
    if junit:
        cmd += ["--junit", str(junit)]
    return subprocess.run(cmd, cwd=ROOT, env=dict(os.environ), text=True,
                           capture_output=True, timeout=40)


def unit_matrix():
    print("== 参数化阈值、状态与关键集合 ==")
    rows = [{"name": "p", "case_id": 1, "status": "passed"},
            {"name": "f", "case_id": 2, "status": "failed"}]
    summary = {**summarize(rows), "case_results": rows}
    at = evaluate_gate(summary, min_pass_rate=50, max_failed=1)
    check("通过率恰好 50% 且失败数 1/1：通过", at["passed"] is True and
          at["exit_code"] == 0 and at["thresholds"]["min_pass_rate"] == 50.0, at)
    below = evaluate_gate(summary, min_pass_rate=50.01, max_failed=1)
    check("通过率 50% < 50.01%：exit=1", below["passed"] is False and
          below["exit_code"] == 1 and below["reason_code"] == "quality_gate_failed", below)
    budget0 = evaluate_gate(summary, min_pass_rate=0, max_failed=0)
    check("max_failed=0 时一个断言失败阻断", budget0["exit_code"] == 1 and
          "断言失败" in " ".join(budget0["reasons"]), budget0)
    budget1 = evaluate_gate(summary, min_pass_rate=0, max_failed=1)
    check("max_failed=1 且通过率阈值 0 时允许该失败", budget1["passed"] is True, budget1)

    skipped = {**summarize([{"name": "p", "status": "passed"}, {"name": "s", "status": "skipped"}]),
               "case_results": [{"case_id": 1, "status": "passed"}, {"case_id": 2, "status": "skipped"}]}
    deny = evaluate_gate(skipped)
    allow = evaluate_gate(skipped, allow_skipped=True)
    check("普通 skipped 默认阻断、显式允许且有真实 passed 时通过",
          deny["exit_code"] == 1 and allow["passed"] is True, (deny, allow))
    all_skip = summarize([{"name": "s", "status": "skipped"}])
    check("全部 skipped 即使允许仍为无有效执行 exit=4",
          evaluate_gate(all_skip, allow_skipped=True)["exit_code"] == 4)

    for status, code, rate in (("error", 2, 0), ("timeout", 3, 0), ("blocked", 2, 0)):
        s = summarize([{"name": "p", "status": "passed"}, {"name": "x", "status": status}])
        g = evaluate_gate(s, min_pass_rate=0, max_failed=999, allow_skipped=True)
        check(f"{status} 即使阈值 0/预算 999 也 exit={code}",
              not g["passed"] and g["exit_code"] == code, g)
    empty = evaluate_gate({"total": 0, "results": []}, min_pass_rate=0, max_failed=999)
    check("空结果 exit=4，不被阈值放行", empty["exit_code"] == 4 and
          empty["reason_code"] == "no_effective_tests", empty)

    frozen = [{"ref_type": "api_case", "case_id": 1, "name": "critical", "version": 3,
               "matched_by": ["critical_tag:smoke"]}]
    ok_summary = {"total": 1, "passed": 1, "passed_rate": 100,
                  "case_results": [{"case_id": 1, "name": "critical", "status": "passed"}]}
    check("冻结关键用例通过且版本/来源进入逐项判定",
          evaluate_gate(ok_summary, expected_cases=frozen)["case_decisions"][0]["version"] == 3)
    for observed, label in (([], "缺失"), ([{"case_id": 1, "name": "critical", "status": "skipped"}], "跳过"),
                            ([{"case_id": 1, "name": "critical", "status": "blocked"}], "阻断")):
        g = evaluate_gate({"total": 0 if not observed else 1, "passed": 0,
                           "passed_rate": 0, "blocked": 1 if label == "阻断" else 0,
                           "case_results": observed}, expected_cases=frozen)
        expected_code = 2 if label == "阻断" else 4
        check(f"关键用例{label}不可豁免且 exit={expected_code}", not g["passed"] and
              g["exit_code"] == expected_code and (g["critical_missing"] or g["critical_failed"]), g)
    failed_critical = evaluate_gate({"total": 1, "failed": 1, "passed_rate": 0,
                                     "case_results": [{"case_id": 1, "status": "failed"}]},
                                    min_pass_rate=0, max_failed=999, expected_cases=frozen)
    check("关键用例断言失败不被 max_failed=999 豁免，exit=1",
          failed_critical["exit_code"] == 1 and
          failed_critical["reason_code"] == "critical_case_not_passed", failed_critical)
    required = [{"ref_type": "api_case", "case_id": 9, "name": "required"}]
    missing_required = evaluate_gate(ok_summary, required_cases=required)
    check("必须执行集合缺失 exit=4；不等同关键断言失败",
          missing_required["exit_code"] == 4 and
          missing_required["reason_code"] == "required_case_not_executed" and
          missing_required["required_missing"], missing_required)
    executed_required = evaluate_gate({**ok_summary, "case_results": [
        {"case_id": 1, "status": "passed"}, {"case_id": 9, "status": "failed"}]},
        min_pass_rate=0, max_failed=1,
        required_cases=[{"ref_type": "api_case", "case_id": 9, "name": "required"}])
    check("required 只要求执行，其 failed 可在预算内；critical 才强制通过",
          executed_required["passed"] is True and
          executed_required["case_decisions"][0]["executed"] is True, executed_required)
    same_id_ui = [{"ref_type": "ui_case", "case_id": 1, "name": "ui-critical",
                   "target_refs": [{"target_type": "ui_case", "target_id": 1}]}]
    api_only = {"total": 1, "passed": 1, "passed_rate": 100,
                "case_results": [{"ref_type": "api_case", "case_id": 1, "status": "passed",
                                   "target_ref": {"target_type": "api_case", "target_id": 1}}]}
    ambiguous = evaluate_gate(api_only, expected_cases=same_id_ui)
    check("API/UI 同号不能互相冒充关键用例通过", ambiguous["exit_code"] == 4 and
          ambiguous["case_decisions"][0]["ref"] == "ui_case:1" and
          ambiguous["case_decisions"][0]["status"] == "missing", ambiguous)
    name_only = evaluate_gate({"total": 1, "failed": 1, "passed_rate": 0,
                               "case_results": [{"case_id": 7, "name": "下单主链路",
                                                  "status": "failed"}]},
                              min_pass_rate=0, max_failed=999,
                              critical_names=["下单主链路"])
    check("旧执行结果只有 case_results 时 critical_names 仍不可绕过",
          name_only["exit_code"] == 1 and "下单主链路" in name_only["critical_failed"], name_only)


def live_tests(c, ah, ch, rh, read_h, report_h, pid, other, env, passing, failing, unreachable, empty):
    print("== Review 回归：跨项目 ID、非法 ID、名称关键用例 ==")
    other_env = must(c.post("/api/api-environments", headers=ah,
                            json={"project_id": other, "name": "other-env",
                                  "base_url": "http://127.0.0.1:1"}), 201)
    secret_name = "OTHER-PROJECT-SECRET-CASE-NAME"
    other_case = must(c.post("/api/api-cases", headers=ah, json={
        "project_id": other, "name": secret_name, "environment_id": other_env["id"],
        "status": "enabled", "reviewed_by": "qa",
        "steps": [{"type": "request", "name": "x", "method": "GET", "path": "/"}]}), 201)
    cross = trigger(c, ch, pid, [passing["id"]], env["id"],
                    {"critical_case_ids": [other_case["id"]]})
    cross_run = wait_run(c, must(cross, 202)["ci_run_id"], ch)
    snap_text = json.dumps(cross_run.get("policy_snapshot") or {}, ensure_ascii=False)
    check("跨项目 critical ID 不泄漏名称/版本，且按缺失阻断",
          secret_name not in snap_text and
          any(x.get("case_id") == other_case["id"] and x.get("name") == f"#{other_case['id']}"
              for x in cross_run["policy_snapshot"].get("critical_cases", [])) and
          cross_run["exit_code"] == 4, cross_run.get("policy_snapshot"))
    before_runs = len(c.get(f"/api/ci/runs?project_id={pid}", headers=ch).json().get("items", []))
    bad = c.post("/api/ci/trigger", headers=ch, json={
        "project_id": pid, "case_ids": ["abc"], "environment_id": env["id"]})
    after_runs = len(c.get(f"/api/ci/runs?project_id={pid}", headers=ch).json().get("items", []))
    check("非法 case_ids 在幂等/执行前返回 400，不 500、不创建运行",
          bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_target" and
          after_runs == before_runs, bad.text)

    from web.db import SessionLocal as ReviewSession
    from ci.runner import target_content, _execute_item
    db = ReviewSession()
    case_row = db.get(m.ApiCase, passing["id"])
    original_steps = copy.deepcopy(case_row.steps)
    original_version, original_hash = case_row.version, case_row.content_hash
    fp, members = target_content(db, "api_case", case_row.id, case_row)
    ci_run = m.CiRun(project_id=pid, status="queued", idempotency_key="review-drift",
                    trigger_snapshot={}, policy_snapshot={})
    db.add(ci_run); db.flush()
    item = m.CiRunItem(ci_run_id=ci_run.id, project_id=pid,
                       target_type="api_case", target_id=case_row.id,
                       target_name=case_row.name, asset_version=case_row.version,
                       content_fingerprint=fp, member_versions=members, status="queued")
    db.add(item); db.commit()
    item_id, run_id = item.id, ci_run.id
    case_row.steps = [{"type": "request", "name": "changed-after-trigger", "method": "GET",
                       "path": "/definitely-not-executed"}]
    case_row.version = original_version + 1
    case_row.content_hash = "changed-after-trigger"
    db.commit()
    token_row = db.query(m.ServiceToken).filter_by(project_id=pid).first()
    result = _execute_item(db, ci_run, item, token_row)
    db.refresh(item)
    check("排队后用例内容变化：执行前 blocked/exit 4，不按 v2 发起请求",
          item.status == "blocked" and result.get("exit_code") == 4 and
          result.get("reason_code") == "target_content_changed", result)
    case_row = db.get(m.ApiCase, passing["id"])
    case_row.steps = original_steps
    case_row.version, case_row.content_hash = original_version, original_hash
    db.commit(); db.close()

    print("== 真实 CI：阈值/预算/失败摘要 ==")
    both = [passing["id"], failing["id"]]
    r = trigger(c, ch, pid, both, env["id"], {"min_pass_rate": 50, "max_failed": 1})
    accepted = must(r, 202, "threshold accepted")
    run = wait_run(c, accepted["ci_run_id"], ch)
    check("真实两用例 50% 恰好阈值 + max_failed=1 可通过", run["exit_code"] == 0 and
          run["status"] == "passed" and run["total"] == 2 and run["failed"] == 1 and
          run["gate"]["passed"] is True and not run["gate"]["failed_targets"], run)
    check("gate 保存 v2 策略指纹和逐项结果", run["policy_snapshot"]["version"] == "ci-gate-v2" and
          len(run["policy_snapshot"]["fingerprint"]) == 64 and
          run["gate"]["policy"]["immutable_snapshot"] is True and
          len(run["gate"]["case_decisions"]) == 0, run["gate"].get("policy"))

    r = trigger(c, ch, pid, both, env["id"], {"min_pass_rate": 50.01, "max_failed": 1})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("真实阈值 50.01 阻断 exit=1 且保留失败用例/原因", run["exit_code"] == 1 and
          run["status"] == "failed" and run["gate"]["reason_code"] == "quality_gate_failed" and
          any((x.get("result") or {}).get("failed") == 1 for x in run["targets"]) and
          "通过率" in " ".join(run["gate"]["reasons"]), run)
    proc = real_cli(run["ci_run_id"], ch["Authorization"].split(" ", 1)[1], 0) if False else None

    r = trigger(c, ch, pid, [unreachable["id"]], env["id"],
                {"min_pass_rate": 0, "max_failed": 999}, base_url="http://127.0.0.1:1")
    # 显式不可达 base_url 覆盖环境；确认目标本身无写操作。
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("真实连接错误即使宽松阈值也 exit=2", run["exit_code"] == 2 and
          run["status"] == "error" and run["error"] >= 1 and
          run["gate"]["reason_code"] == "execution_error", run)

    r = trigger(c, ch, pid, [empty["id"]], env["id"], {})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("真实空步骤用例不伪造通过，exit=2/4 且非 0", run["exit_code"] in (2, 4) and
          run["status"] in ("blocked", "error") and run["gate"]["passed"] is False, run)

    print("== 标签/显式关键 ID/必须执行集合 ==")
    r = trigger(c, ch, pid, [passing["id"]], env["id"], {"critical_tags": ["smoke"]})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("critical_tags 在触发时命中并随版本冻结，通过 exit=0", run["exit_code"] == 0 and
          any(x["case_id"] == passing["id"] for x in run["policy_snapshot"]["critical_cases"]) and
          any("critical_tag:smoke" in x.get("matched_by", [])
              for x in run["gate"]["case_decisions"]), run)

    r = trigger(c, ch, pid, [passing["id"], failing["id"]], env["id"],
                {"min_pass_rate": 0, "max_failed": 999,
                 "critical_case_ids": [failing["id"]]})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("真实关键用例失败不受预算豁免 exit=1", run["exit_code"] == 1 and
          run["gate"]["reason_code"] == "critical_case_not_passed" and
          failing["name"] in run["gate"]["critical_failed"], run)

    r = trigger(c, ch, pid, [passing["id"]], env["id"],
                {"critical_case_ids": [failing["id"]]})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("显式关键 ID 未包含在目标中：创建仍可诊断，运行后 exit=4",
          run["exit_code"] == 4 and run["gate"]["reason_code"] == "critical_case_missing" and
          any(x["case_id"] == failing["id"] and x["status"] == "missing"
              for x in run["gate"]["case_decisions"]), run)

    r = trigger(c, ch, pid, [passing["id"]], env["id"],
                {"required_case_ids": [failing["id"]]})
    run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("required 未选中 exit=4 且原因可定位", run["exit_code"] == 4 and
          run["gate"]["reason_code"] == "required_case_not_executed" and
          run["gate"]["required_missing"], run)

    bad = c.post("/api/ci/trigger", headers=ch, json={
        "project_id": pid, "case_ids": [passing["id"]], "environment_id": env["id"],
        "gate": {"min_pass_rate": 101}})
    check("非法阈值创建时 400 invalid_gate_policy，不产生 running", bad.status_code == 400 and
          bad.json()["detail"]["code"] == "invalid_gate_policy", bad.text)

    print("== 默认策略版本、历史不变与权限 ==")
    policy = {"min_pass_rate": 0, "max_failed": 1, "critical_tags": ["smoke"]}
    saved = must(c.put(f"/api/projects/{pid}/gate-policy", headers=ah, json=policy))
    check("项目默认策略 revision=1 且规范化", saved["revision"] == 1 and
          saved["policy"]["min_pass_rate"] == 0 and
          saved["policy"]["critical_case_ids"] == [], saved)
    same = must(c.put(f"/api/projects/{pid}/gate-policy", headers=ah, json=policy))
    check("相同策略重复保存不增加 revision", same["revision"] == 1)
    viewer = must(c.post("/api/auth/login", json={"username": "viewer", "password": "123456"})) \
        if False else None
    # read-only CI token 不是用户项目成员权限；使用普通 qa editor 验证不能改项目策略。
    qa_login = must(c.post("/api/auth/login", json={"username": "qa", "password": "123456"}))
    qh = {"Authorization": "Bearer " + qa_login["token"]}
    denied = c.put(f"/api/projects/{other}/gate-policy", headers=qh, json=policy)
    check("非项目成员修改默认策略被拒", denied.status_code in (403, 404), denied.text)

    # 新运行继承项目默认；请求只覆盖一个字段，其余字段继承。
    r = trigger(c, ch, pid, both, env["id"], {"min_pass_rate": 50})
    inherited = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("新运行继承默认 max_failed=1/tags 且请求覆盖通过率，revision=1",
          inherited["exit_code"] == 0 and inherited["policy_snapshot"]["max_failed"] == 1 and
          inherited["policy_snapshot"]["revision"] == 1 and
          inherited["policy_snapshot"]["source"] == "project_default+request" and
          inherited["policy_snapshot"]["request_overrides"] == ["min_pass_rate"], inherited)
    old_fingerprint = inherited["policy_snapshot"]["fingerprint"]
    old_gate = json.loads(json.dumps(inherited["gate"], sort_keys=True))
    old_policy = json.loads(json.dumps(inherited["policy_snapshot"], sort_keys=True))

    changed = must(c.put(f"/api/projects/{pid}/gate-policy", headers=ah,
                         json={"min_pass_rate": 100, "max_failed": 0, "critical_tags": ["p0"]}))
    check("默认策略变化使 revision=2", changed["revision"] == 2)
    # 事后修改用例标签/名称也不能重算旧快照。
    db = SessionLocal()
    row = db.get(m.ApiCase, passing["id"])
    row.tags = ["changed-after-run"]
    row.name = "renamed-after-run"
    db.commit(); db.close()
    historical = must(c.get(f"/api/ci/runs/{inherited['ci_run_id']}", headers=ch))
    check("修改默认策略与用例标签后历史 gate/policy/原因完全不变",
          json.dumps(historical["gate"], sort_keys=True) == json.dumps(old_gate, sort_keys=True) and
          json.dumps(historical["policy_snapshot"], sort_keys=True) ==
          json.dumps(old_policy, sort_keys=True) and
          historical["gate"]["policy_fingerprint"] == old_fingerprint, historical)
    r = trigger(c, ch, pid, both, env["id"], None) if False else c.post(
        "/api/ci/trigger", headers=ch,
        json={"project_id": pid, "case_ids": both, "environment_id": env["id"]})
    new_run = wait_run(c, must(r, 202)["ci_run_id"], ch)
    check("新运行使用 revision=2 且因 max_failed=0 失败；旧运行仍为通过",
          new_run["exit_code"] == 1 and new_run["policy_snapshot"]["revision"] == 2 and
          new_run["policy_snapshot"]["max_failed"] == 0 and
          must(c.get(f"/api/ci/runs/{inherited['ci_run_id']}", headers=ch))["exit_code"] == 0, new_run)

    print("== CLI/JSON/报告摘要与 scope ==")
    # 用最新的失败 run：真实 HTTP 等待并生成 JUnit。
    junit = Path(TMP) / "failed.xml"
    # 启动真实 uvicorn 在 main 中提供端口；port 通过环境传入。
    port = int(os.environ["P1_WEB_PORT"])
    proc = real_cli(new_run["ci_run_id"], os.environ["P1_CI_TOKEN"], port, junit)
    payload = json.loads(proc.stdout)
    check("真实 CLI 失败退出 1 且 JSON 含 ID/reason/失败目标/报告 URL",
          proc.returncode == 1 and payload["ci_run_id"] == new_run["ci_run_id"] and
          payload["reason_code"] and (payload["failed_cases"] or payload["failed_targets"]) and
          payload["report_url"].endswith("/report") and payload["junit"] == str(junit),
          f"rc={proc.returncode} out={proc.stdout[-1500:]} err={proc.stderr[-800:]}")
    check("JUnit 文件真实生成且非空", junit.exists() and junit.stat().st_size > 200)
    report_response = c.get(f"/api/ci/runs/{new_run['ci_run_id']}/report", headers=ch)
    check("报告含失败用例名与阻断原因", report_response.status_code == 200 and
          failing["name"] in report_response.text and
          new_run["gate"]["reason_code"] in report_response.text and
          "失败/未执行用例" in report_response.text, report_response.text[:1000])
    read_denied = c.get(f"/api/ci/runs/{new_run['ci_run_id']}", headers=rh)
    # rh 创建于 P1-01 式 matrix：此处它是 trigger-only，必须不能 read。
    check("trigger-only token 不能读取运行/报告", read_denied.status_code == 403 and
          read_denied.json()["detail"]["code"] == "ci_scope_denied", read_denied.text)
    report_denied = c.get(f"/api/ci/runs/{new_run['ci_run_id']}/junit", headers=rh)
    check("trigger-only token 不能下载报告", report_denied.status_code == 403, report_denied.text)
    read_allowed = c.get(f"/api/ci/runs/{new_run['ci_run_id']}", headers=read_h)
    read_list = c.get(f"/api/ci/runs?project_id={pid}", headers=read_h)
    read_artifacts = c.get(f"/api/ci/runs/{new_run['ci_run_id']}/artifacts", headers=read_h)
    read_unified = c.get(f"/api/ci/unified-status?ref_type=ci&ref_id={new_run['ci_run_id']}",
                         headers=read_h)
    check("ci:read 可读取详情/列表/产物索引/统一状态",
          read_allowed.status_code == 200 and read_list.status_code == 200 and
          read_artifacts.status_code == 200 and read_unified.status_code == 200,
          (read_allowed.status_code, read_list.status_code, read_artifacts.status_code,
           read_unified.status_code))
    read_cannot_report = c.get(f"/api/ci/runs/{new_run['ci_run_id']}/junit", headers=read_h)
    check("ci:read 不含 ci:report，不能下载 JUnit", read_cannot_report.status_code == 403 and
          read_cannot_report.json()["detail"]["code"] == "ci_scope_denied", read_cannot_report.text)
    report_cannot_read = c.get(f"/api/ci/runs/{new_run['ci_run_id']}", headers=report_h)
    report_cannot_list = c.get(f"/api/ci/runs?project_id={pid}", headers=report_h)
    check("ci:report 不含 ci:read，不能查询详情或列表",
          report_cannot_read.status_code == 403 and report_cannot_list.status_code == 403,
          (report_cannot_read.text, report_cannot_list.text))
    report_allowed = c.get(f"/api/ci/runs/{new_run['ci_run_id']}/report", headers=report_h)
    check("ci:report 可下载 HTML 报告", report_allowed.status_code == 200)


def ui_wiring_check(c, ch, pid):
    """模拟 UI 执行器（非 Chromium），验证 CI→UI 路由→冻结门禁接线。"""
    print("== UI 关键用例接线（模拟执行器响应，非 Chromium 证据） ==")
    from web.routers import ui_orch
    db = SessionLocal()
    ok_case = m.UiCase(project_id=pid, name="ui-critical-pass", status="enabled",
                       tags=["ui-smoke"], steps=[{"action": "goto", "params": {"url": "https://example.test"}}],
                       variables={"base_url": "https://example.test"})
    blocked_case = m.UiCase(project_id=pid, name="ui-not-run", status="enabled",
                            steps=[{"action": "goto", "params": {"url": "https://example.test"}}],
                            variables={"base_url": "https://example.test"})
    db.add_all([ok_case, blocked_case]); db.commit()
    ok_id, blocked_id = ok_case.id, blocked_case.id
    suite = m.UiSuite(project_id=pid, name="ui-suite-fail-fast", case_ids=[ok_id, blocked_id],
                      pre_fail_skip=True)
    db.add(suite); db.commit(); suite_id = suite.id; db.close()

    original = ui_orch._post_ui

    async def fake_post(path, payload, timeout=0):
        task = str(payload.get("task_id") or "")
        if task == f"ui-case-{ok_id}":
            return {"status": "success", "steps": [{"name": "ui ok", "status": "passed",
                                                     "screenshot": ""}]}
        if task == f"ui-suite-{suite_id}-case-{ok_id}":
            # 套件按顺序执行：第一个用例失败，第二个由 pre_fail_skip 阻断。
            return {"status": "failed", "steps": [{"name": "ui first failed", "status": "failed",
                                                    "error": "injected assertion"}]}
        raise AssertionError(f"未预期的 UI 调用: {task}")

    ui_orch._post_ui = fake_post
    try:
        r = c.post("/api/ci/trigger", headers=ch,
                   json={"project_id": pid, "ui_case_ids": [ok_id],
                         "gate": {"critical_case_ids": [ok_id]}, "confirm_write_scope": True})
        run = wait_run(c, must(r, 202)["ci_run_id"], ch)
        check("CI 单 UI 用例携带 body 执行，关键 ui_case 通过 exit=0",
              run["exit_code"] == 0 and run["total"] == 1 and
              any(x["ref"] == f"ui_case:{ok_id}" and x["passed"]
                  for x in run["gate"]["case_decisions"]) and
              run["targets"][0]["run_id"], run)
        asset_id = run["targets"][0]["run_id"]
        db = SessionLocal(); asset = db.get(m.AssetRun, asset_id); db.close()
        check("UI AssetRun 落库保存 ci_run_id 上下文和通过 gate",
              asset is not None and (asset.context or {}).get("ci_run_id") == run["ci_run_id"] and
              (asset.gate or {}).get("passed") is True and
              "critical_case_ids" in ((asset.context or {}).get("gate_policy", {})
                                      .get("request_overrides") or []),
              {"context": asset.context if asset else None, "gate": asset.gate if asset else None})

        r = c.post("/api/ci/trigger", headers=ch,
                   json={"project_id": pid, "ui_suite_ids": [suite_id],
                         "gate": {"critical_case_ids": [blocked_id], "min_pass_rate": 0,
                                  "max_failed": 999}, "confirm_write_scope": True})
        run = wait_run(c, must(r, 202)["ci_run_id"], ch)
        decision = next((x for x in run["gate"]["case_decisions"]
                         if x["case_id"] == blocked_id), {})
        check("UI 套件 fail-fast 后续关键用例记 blocked/missing 且不可豁免",
              run["exit_code"] == 2 and decision.get("status") == "blocked" and
              decision.get("passed") is False and run["blocked"] >= 1, run)
        asset_ids = [x.get("run_id") for x in run["targets"] if x.get("run_id")]
        db = SessionLocal(); assets = [db.get(m.AssetRun, x) for x in asset_ids]; db.close()
        check("UI 套件每个 AssetRun 均保存 ci_run_id 上下文和未通过 gate",
              len(assets) >= 1 and all(a is not None and
              (a.context or {}).get("ci_run_id") == run["ci_run_id"] and
              (a.gate or {}).get("passed") is False for a in assets),
              [{"id": a.id if a else None, "context": a.context if a else None,
                "gate_passed": (a.gate or {}).get("passed") if a else None} for a in assets])
    finally:
        ui_orch._post_ui = original


def migration_check():
    print("== 旧 projects 表迁移 ==")
    import sqlite3
    from web.db import _migrate_p0_assets
    legacy = Path(TMP) / "legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE projects (id INTEGER PRIMARY KEY, name VARCHAR(128))")
    conn.execute("INSERT INTO projects(id,name) VALUES(1,'legacy')")
    conn.commit(); conn.close()
    os.environ["P1_LEGACY_DB"] = f"sqlite:///{legacy}"
    # 使用独立 engine，避免改动当前 SessionLocal。
    from sqlalchemy import create_engine, inspect
    engine = create_engine(f"sqlite:///{legacy}")
    _migrate_p0_assets(engine)
    cols = {x["name"] for x in inspect(engine).get_columns("projects")}
    check("旧 projects 幂等补 gate_policy/revision 且保留数据",
          {"gate_policy", "gate_policy_revision"} <= cols)
    _migrate_p0_assets(engine)
    with engine.begin() as conn2:
        value = conn2.exec_driver_sql("SELECT name, gate_policy_revision FROM projects WHERE id=1").one()
    check("重复迁移不丢项目、默认 revision=0", value[0] == "legacy" and value[1] in (0, None))


def main():
    init_db()
    unit_matrix()
    migration_check()

    import socket
    s = socket.socket(); s.bind(("127.0.0.1", 0)); demo_port = s.getsockname()[1]; s.close()
    demo_server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1",
                                                port=demo_port, log_level="error"))
    threading.Thread(target=demo_server.run, daemon=True).start()
    base = f"http://127.0.0.1:{demo_port}"
    for _ in range(80):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                break
        except requests.RequestException:
            time.sleep(0.1)

    with TestClient(app) as c:
        admin = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        ah = {"Authorization": "Bearer " + admin}
        pid = must(c.post("/api/projects", headers=ah, json={"name": "p1-gate"}), 201)["id"]
        other = must(c.post("/api/projects", headers=ah, json={"name": "p1-gate-other"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=ah,
                          json={"project_id": pid, "name": "demo", "base_url": base}), 201)
        passing = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "gate-pass", "environment_id": env["id"],
            "status": "enabled", "tags": ["smoke"], "reviewed_by": "qa",
            "steps": [{"type": "request", "name": "ok", "method": "GET", "path": "/healthz",
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]}), 201)
        failing = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "gate-fail", "environment_id": env["id"],
            "status": "enabled", "tags": ["critical"], "reviewed_by": "qa",
            "steps": [{"type": "request", "name": "bad", "method": "GET", "path": "/healthz",
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 201}]}]}), 201)
        unreachable = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "gate-unreachable", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "name": "down", "method": "GET", "path": "/x",
                       "timeout": 1}]}), 201)
        empty = must(c.post("/api/api-cases", headers=ah, json={
            "project_id": pid, "name": "gate-empty", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa", "steps": []}), 201)
        token = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "ci-all",
            "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)
        ch = {"Authorization": "Bearer " + token["token"]}
        limited = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "trigger-only", "scopes": ["ci:trigger"]}), 201)
        rh = {"Authorization": "Bearer " + limited["token"]}
        read_only = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "read-only", "scopes": ["ci:read"]}), 201)
        read_h = {"Authorization": "Bearer " + read_only["token"]}
        report_only = must(c.post("/api/ci/service-tokens", headers=ah, json={
            "project_id": pid, "name": "report-only", "scopes": ["ci:report"]}), 201)
        report_h = {"Authorization": "Bearer " + report_only["token"]}
        os.environ["P1_CI_TOKEN"] = token["token"]

        # CLI 真实 HTTP 使用独立 uvicorn 端口；TestClient 负责其余真实路由。
        import socket
        s2 = socket.socket(); s2.bind(("127.0.0.1", 0)); web_port = s2.getsockname()[1]; s2.close()
        web_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1",
                                                   port=web_port, log_level="error"))
        threading.Thread(target=web_server.run, daemon=True).start()
        os.environ["P1_WEB_PORT"] = str(web_port)
        for _ in range(80):
            try:
                if requests.get(f"http://127.0.0.1:{web_port}/healthz", timeout=0.3).ok:
                    break
            except requests.RequestException:
                time.sleep(0.1)
        try:
            live_tests(c, ah, ch, rh, read_h, report_h, pid, other, env,
                       passing, failing, unreachable, empty)
            ui_wiring_check(c, ch, pid)
        finally:
            web_server.should_exit = True
    demo_server.should_exit = True
    print(f"\nP1 GATE VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
