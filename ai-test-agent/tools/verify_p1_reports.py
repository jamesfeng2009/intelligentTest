"""P1-02 统一状态、等待超时、JUnit 与授权产物验证。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_reports_"))
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/reports.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "artifacts")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient
from web.app import app
from web.db import init_db, SessionLocal
from web import models as m

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1500]}")
    return r.json() if r.content else None


def token_for(c, headers, pid, name, scopes=None):
    data = must(c.post("/api/ci/service-tokens", headers=headers,
                       json={"project_id": pid, "name": name, "scopes": scopes}), 201)
    return {"Authorization": "Bearer " + data["token"]}, data


def make_ci(db, pid, status, gate, item_status=None, steps=None):
    run = m.CiRun(project_id=pid, status=status, gate=gate, policy_snapshot={"version": "test"},
                  requested_by="test")
    db.add(run); db.flush()
    item = m.CiRunItem(ci_run_id=run.id, project_id=pid, target_type="api_case", target_id=1,
                       target_name="中文 <特殊> & \"用例\"", status=item_status or status)
    db.add(item); db.flush()
    asset = None
    if steps is not None:
        asset = m.AssetRun(project_id=pid, target_type="api_case", target_id=1,
                           status=status, steps=steps, total=len(steps),
                           passed=sum(x.get("status") == "passed" for x in steps),
                           failed=sum(x.get("status") == "failed" for x in steps),
                           error=sum(x.get("status") == "error" for x in steps),
                           timeout=sum(x.get("status") == "timeout" for x in steps),
                           blocked=sum(x.get("status") == "blocked" for x in steps),
                           skipped=sum(x.get("status") == "skipped" for x in steps),
                           passed_rate=14.29,
                           gate={"passed": False, "exit_code": 1, "reason_code": "assertion_failed"},
                           finished_at=datetime.now())
        db.add(asset); db.flush()
        item.run_id = asset.id
    db.commit()
    return run, item, asset


def main():
    init_db()
    artifacts = TMP / "artifacts"; artifacts.mkdir(parents=True, exist_ok=True)
    secret_png = artifacts / "evidence.png"; secret_png.write_bytes(b"fake-png-for-auth-test")
    outside = TMP / "outside.png"; outside.write_bytes(b"must-not-download")
    with TestClient(app) as c:
        admin = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        ah = {"Authorization": "Bearer " + admin}
        pid = must(c.post("/api/projects", headers=ah, json={"name": "reports"}), 201)["id"]
        other = must(c.post("/api/projects", headers=ah, json={"name": "reports-other"}), 201)["id"]
        ch, ct = token_for(c, ah, pid, "report")
        report_only, _ = token_for(c, ah, pid, "junit", ["ci:report"])
        read_only, _ = token_for(c, ah, pid, "read", ["ci:read"])
        oh, _ = token_for(c, ah, other, "other")

        print("== JUnit 特殊字符、状态与计数 ==")
        steps = [
            {"name": "正常 登录", "status": "passed", "duration_ms": 12},
            {"name": "断言 <失败> & \"引号\"", "status": "failed", "error": "expected 200 <>&",
             "assertions": [{"expected": "<ok>"}]},
            {"name": "环境错误", "status": "error", "error": "connection refused"},
            {"name": "超时", "status": "timeout", "error": "timed out"},
            {"name": "阻断", "status": "blocked", "error": "missing variable"},
            {"name": "跳过", "status": "skipped", "error": "aborted"},
            {"name": "非法\x00控制字符", "status": "failed", "error": "bad\x00char"},
        ]
        db = SessionLocal()
        run, item, asset = make_ci(db, pid, "failed", {
            "passed": False, "exit_code": 1, "reason_code": "assertion_failed",
            "counts": {"total": 7, "passed": 1, "failed": 2, "error": 1, "timeout": 1,
                       "blocked": 1, "skipped": 1, "passed_rate": 14.29}}, "failed", steps)
        run_id, asset_id = run.id, asset.id
        ar = m.RunArtifact(project_id=pid, run_id=asset.id, kind="screenshot",
                           filename="evidence.png", storage_path="evidence.png",
                           content_type="image/png", size_bytes=secret_png.stat().st_size)
        db.add(ar)
        outside_artifact = m.RunArtifact(project_id=other, run_id=asset.id, kind="screenshot",
                                         filename="outside.png", storage_path=str(outside),
                                         content_type="image/png", size_bytes=outside.stat().st_size)
        db.add(outside_artifact); db.commit()
        artifact_id = ar.id
        db.close()

        r = c.get(f"/api/ci/runs/{run_id}/junit", headers=report_only)
        check("ci:report 可下载 JUnit", r.status_code == 200 and r.content.startswith(b"<?xml"), r.text[:300])
        root = ET.fromstring(r.content)
        suites = root.findall("testsuite"); cases = root.findall(".//testcase")
        check("JUnit XML 可解析且中文/特殊字符已清洗", len(cases) == 7 and
              "断言 <失败> & \"引号\"" in cases[1].get("name") and
              "\ufffd" in cases[-1].get("name") and "\x00" not in r.content.decode("utf-8"))
        check("JUnit failure/error/skipped 与步骤一致",
              len(root.findall(".//failure")) == 2 and len(root.findall(".//error")) == 3 and
              len(root.findall(".//skipped")) == 1 and
              root.get("failures") == "2" and root.get("errors") == "3" and root.get("skipped") == "1" and
              root.get("tests") == "7",
              f"failure={len(root.findall('.//failure'))} error={len(root.findall('.//error'))}")
        check("timeout/blocked 写 error 而非通过",
              cases[3].find("error") is not None and cases[4].find("error") is not None and
              cases[0].find("failure") is None and cases[0].find("error") is None)
        denied = c.get(f"/api/ci/runs/{run_id}/junit", headers=read_only)
        check("ci:read 不含 report scope 时不能下载 JUnit", denied.status_code == 403)
        cross = c.get(f"/api/ci/runs/{run_id}/junit", headers=oh)
        check("跨项目 JUnit 404", cross.status_code == 404)
        html_r = c.get(f"/api/ci/runs/{run_id}/report", headers=report_only)
        check("HTML 报告包含状态和转义后的名称", html_r.status_code == 200 and
              "CI Run" in html_r.text and "中文 &lt;特殊&gt; &amp; &quot;用例&quot;" in html_r.text,
              html_r.text[:1800])

        print("== 产物索引、授权与路径边界 ==")
        listing = must(c.get(f"/api/ci/runs/{run_id}/artifacts", headers=ch))
        check("运行步骤中的受控产物可索引", any(x["artifact_id"] == artifact_id for x in listing["items"]),
              listing)
        download = c.get(f"/api/ci/artifacts/{artifact_id}/download", headers=report_only)
        check("授权下载产物成功且内容一致", download.status_code == 200 and
              download.content == secret_png.read_bytes() and download.headers["content-type"].startswith("image/png"))
        cross_file = c.get(f"/api/ci/artifacts/{artifact_id}/download", headers=oh)
        check("跨项目产物 ID 不可下载", cross_file.status_code == 404)
        db = SessionLocal()
        foreign = db.query(m.RunArtifact).filter_by(project_id=other).one()
        foreign.storage_path = "../../outside.png"; db.commit(); foreign_id = foreign.id; db.close()
        traversal = c.get(f"/api/ci/artifacts/{foreign_id}/download", headers=oh)
        check("数据库中的路径穿越/绝对路径不能读出文件", traversal.status_code == 404, traversal.text)
        direct = c.get("/api/ci/artifacts/../etc/passwd", headers=ch)
        check("URL 路径穿越不命中文件", direct.status_code in (404, 400))

        print("== 统一 Task/AssetRun 状态 ==")
        task = m.Task(project_id=pid, title="中文任务", task_type="api", status="failed",
                      result={"execution_status": "failed", "total": 2, "passed": 1, "failed": 1,
                              "gate": {"passed": False, "exit_code": 1, "reason_code": "assertion_failed"}})
        db = SessionLocal(); db.add(task); db.commit(); task_id = task.id; db.close()
        us = must(c.get(f"/api/ci/unified-status?ref_type=run&ref_id={asset_id}", headers=ch))
        ut = must(c.get(f"/api/ci/unified-status?ref_type=task&ref_id={task_id}", headers=ch))
        check("AssetRun 统一状态保留计数和 gate", us["run_id"] == asset_id and us["total"] == 7 and
              us["failed"] == 2 and us["timeout"] == 1 and us["gate"]["passed"] is False, us)
        check("Task 统一状态兼容失败结论", ut["task_id"] == task_id and ut["status"] == "failed" and
              ut["exit_code"] == 1, ut)
        legacy = m.Task(project_id=pid, title="legacy-error", task_type="api", status="done",
                         result={"execution_status": "done", "total": 1, "passed": 0,
                                 "error": 1, "gate": {}})
        db = SessionLocal(); db.add(legacy); db.commit(); legacy_id = legacy.id; db.close()
        legacy_status = must(c.get(f"/api/ci/unified-status?ref_type=task&ref_id={legacy_id}", headers=ch))
        check("旧 done+error 且无 gate 的 Task 不得误报 passed/exit 0",
              legacy_status["status"] in ("blocked", "error") and
              legacy_status["exit_code"] == 2 and legacy_status["gate"]["passed"] is False,
              legacy_status)
        bad_ref = c.get("/api/ci/unified-status?ref_type=secret&ref_id=1", headers=ch)
        check("非法 ref_type 明确 400", bad_ref.status_code == 400)

        print("== fail-fast 未执行用例进入 JUnit ==")
        db = SessionLocal()
        partial_steps = [{"name": "case-1-passed", "case_id": 1, "ref_type": "api_case",
                          "status": "passed", "duration_ms": 3}]
        run2, item2, asset2 = make_ci(db, pid, "blocked", {
            "passed": False, "exit_code": 2, "reason_code": "execution_error"},
            "blocked", partial_steps)
        asset2.summary = json.dumps({"case_results": [
            {"ref_type": "api_case", "case_id": 2, "name": "case-2-blocked", "status": "blocked"},
            {"ref_type": "api_case", "case_id": 3, "name": "case-3-timeout", "status": "timeout"}]},
            ensure_ascii=False)
        asset2.gate = {"passed": False, "case_decisions": []}
        db.commit(); run2_id = run2.id
        db.close()
        junit2 = c.get(f"/api/ci/runs/{run2_id}/junit", headers=report_only)
        check("fail-fast JUnit 可下载", junit2.status_code == 200, junit2.text[:500])
        root2 = ET.fromstring(junit2.text)
        names2 = {x.attrib.get("name") for x in root2.iter("testcase")}
        check("JUnit 合并 case_results 中 blocked/timeout，不漏未执行用例",
              any("case-1-passed" in (x or "") for x in names2) and
              any("case-2-blocked" in (x or "") for x in names2) and
              any("case-3-timeout" in (x or "") for x in names2), names2)

        print("== 等待超时不改运行；CLI 读取 JUnit ==")
        db = SessionLocal()
        waiting = m.CiRun(project_id=pid, status="running", requested_by="test",
                          gate={}, policy_snapshot={})
        db.add(waiting); db.commit(); waiting_id = waiting.id; db.close()
        import socket
        import threading
        import uvicorn
        sock = socket.socket(); sock.bind(("127.0.0.1", 0)); web_port = sock.getsockname()[1]; sock.close()
        web_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="error"))
        web_thread = threading.Thread(target=web_server.run, daemon=True); web_thread.start()
        import requests as http_requests
        for _ in range(80):
            try:
                if http_requests.get(f"http://127.0.0.1:{web_port}/api/auth/me", timeout=0.3).status_code < 500:
                    break
            except Exception:
                time.sleep(0.05)
        env = dict(os.environ, AI_TEST_CI_TOKEN=ct["token"], PYTHONPATH=str(ROOT))
        proc = subprocess.run([sys.executable, "-m", "ci.gate", "--ci-run-id", str(waiting_id),
                               "--wait", "--base-url", f"http://127.0.0.1:{web_port}", "--token", ct["token"],
                               "--wait-timeout", "0.3", "--poll-interval", "0.05", "--json"],
                              cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        check("真实 HTTP 等待超时返回 5/wait_timeout", proc.returncode == 5 and
              "wait_timeout" in (proc.stdout + proc.stderr), f"rc={proc.returncode} out={proc.stdout} err={proc.stderr}")
        db = SessionLocal(); still = db.get(m.CiRun, waiting_id); db.close()
        check("等待超时不修改运行、不写 finished_at", still.status == "running" and not still.finished_at)
        failed_wait = subprocess.run([sys.executable, "-m", "ci.gate", "--ci-run-id", str(run_id),
                                      "--wait", "--base-url", f"http://127.0.0.1:{web_port}",
                                      "--token", ct["token"], "--wait-timeout", "2",
                                      "--poll-interval", "0.05", "--json"],
                                     cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        failed_wait_json = json.loads(failed_wait.stdout)
        check("真实 HTTP 轮询失败终态返回 1", failed_wait.returncode == 1 and
              failed_wait_json["status"] == "failed" and failed_wait_json["exit_code"] == 1,
              failed_wait.stdout + failed_wait.stderr)
        db = SessionLocal()
        passed_wait = m.CiRun(project_id=pid, status="passed", requested_by="test",
                              gate={"passed": True, "exit_code": 0, "reason_code": "passed",
                                    "counts": {"total": 1, "passed": 1, "failed": 0, "error": 0,
                                               "timeout": 0, "blocked": 0, "skipped": 0,
                                               "passed_rate": 100}},
                              policy_snapshot={})
        db.add(passed_wait); db.commit(); passed_wait_id = passed_wait.id; db.close()
        passed_proc = subprocess.run([sys.executable, "-m", "ci.gate", "--ci-run-id", str(passed_wait_id),
                                       "--wait", "--base-url", f"http://127.0.0.1:{web_port}",
                                       "--token", ct["token"], "--wait-timeout", "2",
                                       "--poll-interval", "0.05", "--json"],
                                      cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        passed_wait_json = json.loads(passed_proc.stdout)
        check("真实 HTTP 轮询通过终态返回 0", passed_proc.returncode == 0 and
              passed_wait_json["status"] == "passed" and passed_wait_json["exit_code"] == 0 and
              passed_wait_json["total"] == 1,
              f"rc={passed_proc.returncode} stdout={passed_proc.stdout} stderr={passed_proc.stderr}")

        unreachable = subprocess.run([sys.executable, "-m", "ci.gate", "--ci-run-id", str(waiting_id),
                                      "--wait", "--base-url", "http://127.0.0.1:1", "--token", ct["token"],
                                      "--wait-timeout", "0.2", "--poll-interval", "0.05", "--json"],
                                     cwd=ROOT, env=env, capture_output=True, text=True, timeout=30)
        check("CI 查询网络错误返回 5 而非通过", unreachable.returncode == 5 and
              "ci_query_failed" in (unreachable.stdout + unreachable.stderr),
              f"rc={unreachable.returncode} out={unreachable.stdout} err={unreachable.stderr}")
        web_server.should_exit = True

        junit_path = TMP / "cli-junit.xml"
        proc2 = subprocess.run([sys.executable, "-m", "ci.gate", "--ci-run-id", str(run_id),
                                "--database-url", os.environ["DATABASE_URL"], "--junit", str(junit_path),
                                "--json"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        check("CLI --ci-run-id 读取门禁并生成 JUnit，退出 1", proc2.returncode == 1 and
              junit_path.is_file(), f"rc={proc2.returncode} out={proc2.stdout} err={proc2.stderr}")
        cli_json = json.loads(proc2.stdout)
        check("CLI JSON 计数来自 gate.counts", cli_json["counts"]["total"] == 7 and
              cli_json["counts"]["failed"] == 2 and cli_json["exit_code"] == 1, cli_json)

        print("== 状态矩阵与 fail-fast 多目标 ==")
        for status in ("queued", "running", "cancelled", "blocked"):
            db = SessionLocal()
            matrix_run = m.CiRun(project_id=pid, status=status, requested_by="test", gate={},
                                 policy_snapshot={})
            db.add(matrix_run); db.commit(); matrix_id = matrix_run.id; db.close()
            data = must(c.get(f"/api/ci/runs/{matrix_id}", headers=ch))
            expected_terminal = status != "queued" and status != "running"
            check(f"批次状态 {status} 原样返回且不误报 exit=0", data["status"] == status and
                  (data["exit_code"] is None or data["exit_code"] != 0), data)

        # 用真实 runner 执行两个目标：第一个断言失败，第二个不得执行。
        from ci import runner as ci_runner
        db = SessionLocal()
        token_row = db.query(m.ServiceToken).filter_by(project_id=pid).first()
        fast_run = m.CiRun(project_id=pid, status="queued", requested_by=f"service-token:{token_row.id}",
                           trigger_snapshot={"fail_fast": True}, policy_snapshot={"version": "ci-gate-v1"})
        db.add(fast_run); db.flush()
        first = m.CiRunItem(ci_run_id=fast_run.id, project_id=pid, target_type="api_case", target_id=1,
                            target_name="first", status="queued")
        second = m.CiRunItem(ci_run_id=fast_run.id, project_id=pid, target_type="api_case", target_id=2,
                             target_name="second-must-not-run", status="queued")
        db.add_all([first, second]); db.commit(); fast_id = fast_run.id
        original_execute = ci_runner._execute_item
        calls = []

        def fake_execute(db, run, item, token):
            calls.append(item.target_id)
            if item.target_id == 1:
                return {"status": "failed", "total": 1, "passed": 0, "failed": 1,
                        "error": 0, "timeout": 0, "blocked": 0, "skipped": 0,
                        "gate": {"passed": False, "exit_code": 1}}
            raise AssertionError("fail_fast 后第二个目标不应执行")

        ci_runner._execute_item = fake_execute
        try:
            ci_runner.execute_ci_run(db, fast_id)
        finally:
            ci_runner._execute_item = original_execute
            db.close()
        data = must(c.get(f"/api/ci/runs/{fast_id}", headers=ch))
        check("fail-fast 只执行首个目标，后续 blocked 且不进入 total",
              calls == [1] and data["targets"][1]["status"] == "blocked" and
              data["blocked"] == 1 and data["total"] == 1, data)
        check("断言失败伴随 fail-fast blocked 时沿用 blocked/2 严重度",
              data["exit_code"] == 2 and data["status"] == "blocked" and
              data["failed"] == 1 and data["blocked"] == 1 and
              data["gate"]["passed"] is False, data)

    print("== CLI fail-fast 退出码严重度 ==")
    import ci.gate as ci_gate
    import requests as real_requests
    class FakeGateResponse:
        status_code = 200
        def __init__(self, targets): self.payload = {"status": "running", "targets": targets}
        def json(self): return self.payload
    original_get = real_requests.get
    try:
        real_requests.get = lambda *a, **k: FakeGateResponse([{"status": "timeout"}])
        _, rc_timeout = ci_gate._wait_for_ci_run("http://ci.invalid", "t", 1, 1, 0.01, True)
        real_requests.get = lambda *a, **k: FakeGateResponse(
            [{"status": "error"}, {"status": "timeout"}])
        _, rc_mixed = ci_gate._wait_for_ci_run("http://ci.invalid", "t", 1, 1, 0.01, True)
        real_requests.get = lambda *a, **k: FakeGateResponse([{"status": "failed"}])
        _, rc_failed = ci_gate._wait_for_ci_run("http://ci.invalid", "t", 1, 1, 0.01, True)
    finally:
        real_requests.get = original_get
    check("fail-fast timeout=3、混合 error+timeout=3、普通 failed=1",
          rc_timeout == 3 and rc_mixed == 3 and rc_failed == 1,
          {"timeout": rc_timeout, "mixed": rc_mixed, "failed": rc_failed})

    print(f"\nP1 REPORTS VERIFY: {PASS} passed, 0 failed")
    print(f"ARTIFACTS/TMP: {TMP}")


if __name__ == "__main__":
    main()
