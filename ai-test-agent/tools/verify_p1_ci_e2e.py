"""P1-04 真实本地 CI 脚本、commit 透传与 GitHub-compatible PR 回流验证。

不是真实 GitHub 云端 PR，也不验证云端分支保护。webhook enqueue 使用明确测试桩，
仅避免启动与本项无关的 LLM/白盒执行器；CI 测试目标走真实 demo HTTP + 后台 runner。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p1_ci_e2e_")
os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/e2e.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_WEBHOOK_SECRET"] = "verify-webhook-secret"
os.environ["GITHUB_TOKEN"] = "mock-github-token"
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m

PASS = 0
COMMENTS = []
REQUESTS = []


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def free_port():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


def wait_http(url, timeout=15):
    end = time.time() + timeout
    while time.time() < end:
        try:
            if requests.get(url, timeout=0.3).ok:
                return
        except requests.RequestException:
            time.sleep(0.08)
    raise RuntimeError(f"server not ready: {url}")


class GitHubMock(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, code, data):
        raw = json.dumps(data).encode()
        self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw))); self.end_headers(); self.wfile.write(raw)

    def _body(self):
        return json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")

    def do_GET(self):
        if self.path.endswith("/comments?per_page=100"):
            REQUESTS.append(("GET", self.path, ""))
            self._send(200, COMMENTS)
        else:
            self._send(404, {"message": "not found"})

    def do_POST(self):
        body = self._body(); REQUESTS.append(("POST", self.path, body.get("body", "")))
        if self.path.endswith("/comments"):
            row = {"id": 5001, "body": body["body"], "html_url": "http://github-mock/comment/5001"}
            COMMENTS.append(row); self._send(201, row)
        else:
            self._send(404, {})

    def do_PATCH(self):
        body = self._body(); REQUESTS.append(("PATCH", self.path, body.get("body", "")))
        if "/issues/comments/5001" in self.path:
            COMMENTS[0]["body"] = body["body"]; self._send(200, COMMENTS[0])
        else:
            self._send(404, {})


def sign(raw):
    return "sha256=" + hmac.new(b"verify-webhook-secret", raw, hashlib.sha256).hexdigest()


def main():
    init_db()
    gh_port = free_port()
    gh_server = ThreadingHTTPServer(("127.0.0.1", gh_port), GitHubMock)
    threading.Thread(target=gh_server.serve_forever, daemon=True).start()
    os.environ["GITHUB_API_URL"] = f"http://127.0.0.1:{gh_port}"

    demo_port = free_port()
    from examples.demo_api import app as demo_app
    demo_server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=demo_port, log_level="error"))
    threading.Thread(target=demo_server.run, daemon=True).start()
    wait_http(f"http://127.0.0.1:{demo_port}/healthz")

    web_port = free_port()
    web_server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=web_port, log_level="warning"))
    threading.Thread(target=web_server.run, daemon=True).start()
    base = f"http://127.0.0.1:{web_port}"
    wait_http(base + "/api/health")

    enqueued = []
    import ci.webhook as webhook_mod
    original_enqueue = webhook_mod.enqueue
    webhook_mod.enqueue = lambda task_id: enqueued.append(task_id)
    try:
        with TestClient(app) as c:
            login = c.post("/api/auth/login", json={"username": "admin", "password": "123456"}).json()
            ah = {"Authorization": "Bearer " + login["token"]}
            pid = c.post("/api/projects", headers=ah, json={"name": "p1-e2e"}).json()["id"]
            env = c.post("/api/api-environments", headers=ah,
                         json={"project_id": pid, "name": "demo",
                               "base_url": f"http://127.0.0.1:{demo_port}"}).json()
            passing = c.post("/api/api-cases", headers=ah, json={
                "project_id": pid, "name": "e2e-pass", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "name": "health", "method": "GET", "path": "/healthz",
                           "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200}]}]
            }).json()
            failing = c.post("/api/api-cases", headers=ah, json={
                "project_id": pid, "name": "e2e-fail", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "name": "bad", "method": "GET", "path": "/healthz",
                           "assertions": [{"target": "status_code", "comparator": "equals", "expected": 201}]}]
            }).json()
            token_row = c.post("/api/ci/service-tokens", headers=ah, json={
                "project_id": pid, "name": "e2e-token",
                "scopes": ["ci:trigger", "ci:read", "ci:report"]}).json()
            token = token_row["token"]
            db = SessionLocal()
            repo = m.Repository(project_id=pid, name="owner/e2e-repo", local_path=str(ROOT),
                                default_branch="main")
            db.add(repo); db.commit(); repo_id = repo.id
            rule = m.TriggerRule(repo_id=repo_id, trigger_type="pr", pattern="feature/*",
                                 actions=["api"], pr_actions=["opened", "synchronize"],
                                 paths=["src/**"], enabled=True)
            db.add(rule); db.commit(); db.close()

            print("== 签名 PR commit/元数据与幂等 ==")
            event = {"action": "synchronize", "number": 77,
                     "repository": {"full_name": "owner/e2e-repo"},
                     "pull_request": {"number": 77, "html_url": "https://github.test/owner/e2e-repo/pull/77",
                                      "base": {"ref": "main", "sha": "a" * 40},
                                      "head": {"ref": "feature/login", "sha": "b" * 40}},
                     "changed_files": ["src/login.py"]}
            raw = json.dumps(event).encode()
            headers = {"Content-Type": "application/json", "X-GitHub-Event": "pull_request",
                       "X-GitHub-Delivery": "delivery-e2e-1", "X-Hub-Signature-256": sign(raw)}
            r = c.post("/api/ci/webhook", content=raw, headers=headers)
            data = r.json()
            check("签名 PR 创建任务并返回完整 commit/pr 信息", r.status_code == 200 and
                  data["created"] == 1 and data["base_commit"] == "a" * 40 and
                  data["target_commit"] == "b" * 40 and data["pr_number"] == 77 and
                  len(enqueued) == 1, data)
            task_id = data["tasks"][0]
            db = SessionLocal(); task = db.get(m.Task, task_id); meta = task.meta or {}
            snapshot = meta.get("input_snapshot") or {}
            check("Task meta/input_snapshot 冻结白盒执行所需 commit/repo",
                  meta["repo_path"] == str(ROOT) and
                  meta["base_commit"] == "a" * 40 and meta["target_commit"] == "b" * 40 and
                  meta["pr_number"] == 77 and meta["repo"] == "owner/e2e-repo" and
                  snapshot["base_commit"] == "a" * 40 and snapshot["target_commit"] == "b" * 40 and
                  snapshot["pr_url"].endswith("/pull/77"), meta)
            # 行为验证：真实 run_task 将 Task.meta 映射为 WhiteboxTester 的 TestTask。
            import web.runner as runner_module
            from agents.whitebox_tester import WhiteboxTester
            original_run = WhiteboxTester.run
            captured = []
            def capture_task(self, task, plan):
                captured.append((task.repo_path, task.base_commit, task.target_commit))
                return {"summary": "commit probe captured", "results": []}
            WhiteboxTester.run = capture_task
            try:
                probe_meta = {**meta, "input_snapshot": snapshot}
                runner_module.run_task("commit probe", "whitebox", probe_meta)
            finally:
                WhiteboxTester.run = original_run
            check("run_task 真实映射 meta repo/base/target 到白盒 TestTask",
                  captured == [(str(ROOT), "a" * 40, "b" * 40)], captured)
            db.close()
            r2 = c.post("/api/ci/webhook", content=raw, headers=headers)
            check("相同 delivery 重复投递不重复建任务/enqueue", r2.status_code == 200 and
                  r2.json().get("duplicate") is True and r2.json()["tasks"] == [task_id] and
                  len(enqueued) == 1, r2.text)
            bad = c.post("/api/ci/webhook", content=raw,
                         headers={**headers, "X-Hub-Signature-256": "sha256=" + "0" * 64})
            check("错误签名 401 且不建任务", bad.status_code == 401 and len(enqueued) == 1)
            no_commit = json.loads(raw)
            no_commit["pull_request"]["head"]["sha"] = ""
            raw3 = json.dumps(no_commit).encode()
            r3 = c.post("/api/ci/webhook", content=raw3,
                         headers={**headers, "X-GitHub-Delivery": "delivery-e2e-2",
                                  "X-Hub-Signature-256": sign(raw3)})
            check("缺 target commit 明确 blocked/missing_commit，不创建任务",
                  r3.status_code == 200 and r3.json().get("code") == "missing_commit" and
                  r3.json()["missing_commit"] == ["target_commit"] and len(enqueued) == 1, r3.text)
            non_pr = json.loads(raw)
            raw4 = json.dumps({"repository": {"full_name": "owner/e2e-repo"},
                               "after": "c" * 40, "ref": "refs/heads/feature/login",
                               "changed_files": ["src/a.py"]}).encode()
            r4 = c.post("/api/ci/webhook", content=raw4,
                        headers={"Content-Type": "application/json", "X-GitHub-Event": "push",
                                 "X-GitHub-Delivery": "delivery-e2e-3",
                                 "X-Hub-Signature-256": sign(raw4)})
            # push 归为 pr 但没有 PR 号；base 缺失且 actions=api 时不强制 base，可创建。
            check("非 PR push 不伪造 pr_number", r4.status_code == 200 and
                  r4.json().get("pr_number") is None, r4.text)

            print("== 真实 ci_curl.sh：成功/失败、JUnit、PR 评论 upsert ==")
            trigger_ok = {"project_id": pid, "case_ids": [passing["id"]],
                           "environment_id": env["id"], "confirm_write_scope": True,
                           "repo": "owner/e2e-repo", "pr_number": 77,
                           "base_commit": "a" * 40, "target_commit": "b" * 40}
            ok_file = Path(TMP) / "ok.json"; ok_file.write_text(json.dumps(trigger_ok))
            env_cmd = dict(os.environ, AI_TEST_BASE_URL=base, AI_TEST_CI_TOKEN=token,
                           AI_TEST_AGENT_DIR=str(ROOT), AI_TEST_TRIGGER_FILE=str(ok_file),
                           AI_TEST_JUNIT=f"{TMP}/ok.xml", AI_TEST_POLL_INTERVAL="0.05",
                           AI_TEST_EXIT_CODE_FILE=f"{TMP}/exit-code",
                           AI_TEST_WAIT_TIMEOUT="30", AI_TEST_PR_NUMBER="77",
                           AI_TEST_FEEDBACK="runner",
                           GITHUB_TOKEN="mock-github-token", GITHUB_API_URL=f"http://127.0.0.1:{gh_port}")
            proc = subprocess.run(["bash", str(ROOT / "ci/examples/ci_curl.sh")], cwd=ROOT,
                                  env=env_cmd, capture_output=True, text=True, timeout=90)
            junit_ok = Path(f"{TMP}/ok.xml")
            check("真实 curl 脚本成功退出 0 并生成 JUnit", proc.returncode == 0 and
                  junit_ok.exists(), f"rc={proc.returncode} exists={junit_ok.exists()} "
                  f"tmp={TMP} files={[x.name for x in Path(TMP).iterdir()]}\n{proc.stdout}\n{proc.stderr}")
            root = ET.parse(f"{TMP}/ok.xml").getroot()
            check("JUnit 可解析且根节点含 commit/gate 结论", root.tag == "testsuites" and
                  root.get("commit") == "b" * 40 and root.get("exit_code") == "0" and
                  root.get("gate_passed") == "true" and
                  any(x.tag == "testcase" for x in root.iter("testcase")))
            check("第一次 PR 回流 POST 创建一条通过评论", len(COMMENTS) == 1 and
                  REQUESTS[-1][0] == "POST" and "CI Run #" in COMMENTS[0]["body"] and
                  "✅ 通过" in COMMENTS[0]["body"],
                  [(x[0], x[1]) for x in REQUESTS[-3:]])

            trigger_bad = {**trigger_ok, "case_ids": [failing["id"]]}
            bad_file = Path(TMP) / "bad.json"; bad_file.write_text(json.dumps(trigger_bad))
            proc2 = subprocess.run(["bash", str(ROOT / "ci/examples/ci_curl.sh")], cwd=ROOT,
                                   env=dict(env_cmd, AI_TEST_TRIGGER_FILE=str(bad_file),
                                            AI_TEST_JUNIT=f"{TMP}/bad.xml"),
                                   capture_output=True, text=True, timeout=90)
            failed_run_line = next((x for x in proc2.stdout.splitlines() if x.startswith("CI run_id=")), "")
            failed_run_id = int(failed_run_line.split("=")[1])
            check("真实 curl 脚本门禁失败退出 1，而非被评论步骤吞掉", proc2.returncode == 1 and
                  Path(f"{TMP}/exit-code").read_text().strip() == "1",
                  f"rc={proc2.returncode}\n{proc2.stdout[-2000:]}\n{proc2.stderr[-1000:]}")
            check("第二次同 PR 回流 PATCH 原评论，评论总数仍为 1", len(COMMENTS) == 1 and
                  any(x[0] == "PATCH" for x in REQUESTS) and "e2e-fail" in COMMENTS[0]["body"] and
                  "quality_gate_failed" in COMMENTS[0]["body"],
                  {"comments": len(COMMENTS), "requests": [(x[0], x[1]) for x in REQUESTS[-4:]]})
            check("评论含 marker、commit、授权报告路径且不含 token",
                  "<!-- ai-test-agent:pr-regression:v1 -->" in COMMENTS[0]["body"] and
                  "b" * 40 in COMMENTS[0]["body"] and "/api/ci/runs/" in COMMENTS[0]["body"] and
                  token not in COMMENTS[0]["body"] and "mock-github-token" not in COMMENTS[0]["body"])
            server_feedback = c.post("/api/ci/feedback", headers={"Authorization": f"Bearer {token}"},
                                     json={"ref_type": "ci", "ci_run_id": failed_run_id,
                                           "base_url": base, "dry_run": False})
            check("server 模式仍可由平台环境 token 更新同一评论",
                  server_feedback.status_code == 200 and
                  server_feedback.json()["action"] == "updated" and len(COMMENTS) == 1,
                  server_feedback.text)

            other = c.post("/api/projects", headers=ah, json={"name": "other"}).json()["id"]
            other_token = c.post("/api/ci/service-tokens", headers=ah, json={
                "project_id": other, "name": "other", "scopes": ["ci:report"]}).json()["token"]
            denied = c.post("/api/ci/feedback", headers={"Authorization": "Bearer " + other_token},
                            json={"ref_type": "ci", "ci_run_id": failed_run_id, "dry_run": True})
            check("跨项目反馈统一 404，不能读取运行/评论内容", denied.status_code == 404, denied.text)
            no_pr = c.post("/api/ci/trigger", headers={"Authorization": "Bearer " + token},
                           json={"project_id": pid, "case_ids": [passing["id"]],
                                 "environment_id": env["id"], "confirm_write_scope": True})
            if no_pr.status_code != 202:
                raise AssertionError(f"no_pr trigger failed: {no_pr.status_code} {no_pr.text}")
            # 等待完成后请求反馈，缺少 PR 元数据必须 422，不向默认 PR 写入。
            run_id = no_pr.json()["ci_run_id"]
            for _ in range(100):
                if c.get(f"/api/ci/runs/{run_id}", headers={"Authorization": f"Bearer {token}"}).json()["status"] in ("passed", "failed"):
                    break
                time.sleep(0.05)
            missing = c.post("/api/ci/feedback", headers={"Authorization": f"Bearer {token}"},
                             json={"ci_run_id": run_id, "dry_run": True})
            check("非 PR 运行不伪造 pr_number/不回写", missing.status_code == 422 and
                  missing.json()["detail"]["code"] == "pr_metadata_missing", missing.text)

            print("== Actions 示例结构与密钥来源 ==")
            import yaml
            workflow_path = ROOT / "ci/examples/ci-workflow.yml"
            workflow_text = workflow_path.read_text()
            workflow = yaml.safe_load(workflow_text)
            steps = workflow["jobs"]["ai-test"]["steps"]
            gate_step = next(x for x in steps if x.get("id") == "gate")
            upload_step = next(x for x in steps if x.get("uses", "").startswith("actions/upload-artifact"))
            enforce_step = next(x for x in steps if "Enforce CI gate" in x.get("name", ""))
            check("YAML gate 保留 outcome，upload always，失败由独立步骤恢复精确退出码",
                  gate_step.get("continue-on-error") is True and
                  upload_step.get("if") == "always()" and
                  "always()" in enforce_step.get("if", "") and
                  "steps.gate.outcome != 'success'" in enforce_step.get("if", "") and
                  gate_step.get("env", {}).get("AI_TEST_EXIT_CODE_FILE") == "/tmp/ai-test-exit-code" and
                  'case "$rc" in 1|2|3|4|5) exit "$rc"' in enforce_step.get("run", ""),
                  {"gate": gate_step, "enforce": enforce_step})
            secret_refs = ["secrets.AI_TEST_BASE_URL", "secrets.AI_TEST_CI_TOKEN", "secrets.GITHUB_TOKEN"]
            check("平台/GitHub 密钥仅来自 secrets 或 github.token，无明文 token",
                  all(x in workflow_text for x in secret_refs) and
                  "cit_" not in workflow_text and "AI_TEST_CI_TOKEN: cit_" not in workflow_text)
    finally:
        webhook_mod.enqueue = original_enqueue
        web_server.should_exit = True; demo_server.should_exit = True; gh_server.shutdown()
    print(f"\nP1 CI E2E VERIFY: {PASS} passed, 0 failed")
    print("NOTE: GitHub-compatible local mock only; no real GitHub cloud PR verified.")


if __name__ == "__main__":
    main()
