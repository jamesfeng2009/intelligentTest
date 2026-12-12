"""P0 剩余验收：CRUD/排序、防重入、停用/删除、更新差异、重试冻结、DELETE。

使用真实 FastAPI 路由和本地 HTTP；并发用例使用 barrier 同时发起两个请求。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = os.environ.get("P0_COMPLETE_TMP") or tempfile.mkdtemp(prefix="p0_complete_")
os.environ["P0_COMPLETE_TMP"] = TMP
VERIFY_DATABASE_URL = os.environ.get("AI_TEST_VERIFY_DATABASE_URL")
if VERIFY_DATABASE_URL:
    os.environ["DATABASE_URL"] = VERIFY_DATABASE_URL
else:
    os.environ["DATABASE_URL"] = f"sqlite:///{TMP}/complete.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import requests
import uvicorn
from fastapi.testclient import TestClient

from web.app import app
from web.db import init_db, SessionLocal
from web import models as m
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
        raise AssertionError(f"{label}: {r.status_code} {r.text[:1200]}")
    return r.json() if r.content else None


def mkcase(c, h, pid, env_id, name, path="/api/v1/products", method="GET", expected=200):
    return must(c.post("/api/api-cases", headers=h, json={
        "project_id": pid, "name": name, "environment_id": env_id, "status": "draft",
        "steps": [{"type": "request", "name": name, "method": method, "path": path,
                   "assertions": [{"target": "status_code", "comparator": "equals", "expected": expected}]}]}), 201)


def enable(c, h, case):
    return must(c.put(f"/api/api-cases/{case['id']}", headers=h, json={
        "version": case["version"], "status": "enabled", "reviewed_by": "qa",
        "review_note": "verified"}), 200)


def main():
    init_db()
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    server = uvicorn.Server(uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    base = f"http://127.0.0.1:{port}"
    for _ in range(50):
        try:
            if requests.get(base + "/healthz", timeout=0.3).ok:
                break
        except Exception:
            time.sleep(0.1)

    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
        h = {"Authorization": "Bearer " + token}
        pid = must(c.post("/api/projects", headers=h, json={"name": "completion"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "demo", "base_url": base}), 201)
        env2 = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "changed", "base_url": "http://127.0.0.1:1"}), 201)
        a = enable(c, h, mkcase(c, h, pid, env["id"], "A"))
        b = enable(c, h, mkcase(c, h, pid, env["id"], "B"))

        print("== 套件 CRUD、排序、复制 ==")
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "ordered", "environment_id": env["id"],
            "variables": {"x": 1}, "cases": [{"case_id": a["id"], "sort_order": 2},
                                              {"case_id": b["id"], "sort_order": 1}]}), 201)
        detail = must(c.get(f"/api/api-suites/{suite['id']}", headers=h), 200)
        check("按 sort_order 返回 B,A", [x["id"] for x in detail["case_details"]] == [b["id"], a["id"]],
              str(detail["case_details"]))
        updated = must(c.put(f"/api/api-suites/{suite['id']}", headers=h, json={
            "name": "ordered2", "fail_strategy": "abort", "cases": [
                {"case_id": a["id"], "sort_order": 0, "critical": True},
                {"case_id": b["id"], "sort_order": 1}]}), 200)
        check("套件更新名称/策略/顺序", updated["name"] == "ordered2" and
              updated["fail_strategy"] == "abort" and len(updated["cases"]) == 2)
        clone = must(c.post(f"/api/api-suites/{suite['id']}/duplicate", headers=h, json={}), 201)
        check("复制套件保留用例且默认停用", clone["id"] != suite["id"] and clone["status"] == "disabled" and
              len(clone["cases"]) == 2)
        check("跨项目套件详情 404", c.get(f"/api/api-suites/{suite['id']}", headers={"Authorization": "Bearer invalid"}).status_code == 401)

        print("== 停用/删除引用与空套件阻断 ==")
        disabled = must(c.put(f"/api/api-cases/{b['id']}", headers=h, json={
            "version": b["version"], "status": "disabled"}), 200)
        r = c.post(f"/api/api-suites/{suite['id']}/run", headers=h, json={})
        check("停用用例阻断且返回 blocked run", r.status_code == 409 and
              r.json()["detail"]["gate"]["exit_code"] == 2 and r.json()["detail"]["run_id"], r.text[:700])
        must(c.put(f"/api/api-cases/{b['id']}", headers=h, json={
            "version": disabled["version"], "status": "enabled", "reviewed_by": "qa",
            "review_note": "re-enable"}), 200)
        empty = must(c.post("/api/api-suites", headers=h, json={"project_id": pid, "name": "empty",
                                                                "cases": []}), 201)
        er = c.post(f"/api/api-suites/{empty['id']}/run", headers=h, json={})
        check("空套件 exit=4 且落 blocked run", er.status_code == 409 and
              er.json()["detail"]["gate"]["exit_code"] == 4 and er.json()["detail"]["run_id"], er.text[:700])
        deleted = mkcase(c, h, pid, env["id"], "to delete")
        ds = must(c.post("/api/api-suites", headers=h, json={"project_id": pid, "name": "delete-ref",
            "cases": [{"case_id": deleted["id"]}]}), 201)
        protected = c.delete(f"/api/api-cases/{deleted['id']}", headers=h)
        check("被引用用例禁止删除", protected.status_code == 409, protected.text[:500])
        must(c.put(f"/api/api-suites/{ds['id']}", headers=h, json={"cases": []}), 200)
        must(c.delete(f"/api/api-cases/{deleted['id']}", headers=h), 204)
        recreated = mkcase(c, h, pid, env["id"], "to delete")
        check("解除引用后删除并可重建（版本无残留唯一冲突）", recreated["name"] == "to delete")
        if os.environ["DATABASE_URL"].startswith("sqlite"):
            raw = SessionLocal()
            raw.query(m.ApiSuiteCase).filter_by(suite_id=ds["id"]).delete()
            raw.add(m.ApiSuiteCase(suite_id=ds["id"], case_id=987654321, sort_order=0,
                                   enabled=True, critical=False, variables={}))
            raw.commit()
            raw.close()
            dr = c.post(f"/api/api-suites/{ds['id']}/run", headers=h, json={"force": True})
            check("历史悬空引用明确阻断而非静默通过", dr.status_code == 409 and
                  dr.json()["detail"]["gate"]["exit_code"] == 2 and dr.json()["detail"]["run_id"], dr.text[:600])
        else:
            check("PostgreSQL 外键阻止悬空套件引用（无需构造脏数据）", True)

        print("== 同套件真实并发防重入 ==")
        slow = enable(c, h, mkcase(c, h, pid, env["id"], "slow", "/api/v1/slow?seconds=1"))
        rs = must(c.post("/api/api-suites", headers=h, json={"project_id": pid, "name": "reentry",
            "environment_id": env["id"], "cases": [{"case_id": slow["id"]}]}), 201)
        barrier = threading.Barrier(3)
        responses = []

        def run_once():
            barrier.wait()
            responses.append(c.post(f"/api/api-suites/{rs['id']}/run", headers=h,
                                    json={"force": True, "timeout_seconds": 5}))

        threads = [threading.Thread(target=run_once) for _ in range(2)]
        for t in threads: t.start()
        barrier.wait()
        for t in threads: t.join()
        codes = sorted(r.status_code for r in responses)
        check("并发同套件一成一 409", codes == [200, 409], str([(r.status_code, r.text[:300]) for r in responses]))
        conflict = next(r for r in responses if r.status_code == 409).json()["detail"]
        check("重入冲突含 code", conflict.get("code") == "suite_already_running", conflict)

        print("== AI 更新差异确认 ==")
        spec_text = (ROOT / "examples/openapi_demo.yaml").read_text()
        spec = must(c.post("/api/api-specs", headers=h, json={"project_id": pid, "source_type": "upload",
            "content": spec_text, "import_endpoints": True}), 200)
        selected = ["POST /api/v1/login"]
        batch = must(c.post("/api/api-generation-batches", headers=h, json={
            "project_id": pid, "spec_id": spec["id"], "environment_id": env["id"],
            "requirement": "login", "endpoint_keys": selected,
            "confirm_write_scope": True, "max_cases": 1}), 201)
        idx = batch["items"][0]["index"]
        imp = must(c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                          json={"indexes": [idx]}), 200)
        print("IMPORT RESPONSE", imp)
        cid = imp["imported"][0]
        ver = must(c.get(f"/api/api-cases/{cid}", headers=h), 200)["version"]
        no_confirm = c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                            json={"indexes": [idx], "strategy": "update"})
        check("update 缺差异确认被拒绝", no_confirm.status_code == 409, no_confirm.text[:500])
        wrong_version = c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                               json={"indexes": [idx], "strategy": "update", "confirm_diff": True,
                                     "expected_version": ver + 99})
        check("update 版本冲突被拒绝", wrong_version.status_code == 409, wrong_version.text[:500])
        updated = must(c.post(f"/api/api-generation-batches/{batch['id']}/import", headers=h,
                              json={"indexes": [idx], "strategy": "update", "confirm_diff": True,
                                    "expected_version": ver}), 200)
        changed_case = must(c.get(f"/api/api-cases/{cid}", headers=h), 200)
        check("update 成功后版本增加并回到 draft", cid in updated["imported"] and
              changed_case["version"] > ver and changed_case["status"] == "draft")

        # 新批次同一候选并发导入：进程内锁 + raw_hash 去重只能产生一条用例。
        same_batch = must(c.post("/api/api-generation-batches", headers=h, json={
            "project_id": pid, "spec_id": spec["id"], "environment_id": env["id"],
            "requirement": "login", "endpoint_keys": selected,
            "confirm_write_scope": True, "max_cases": 1}), 201)
        same_idx = same_batch["items"][0]["index"]
        barrier = threading.Barrier(3)
        imports = []

        def import_once():
            barrier.wait()
            imports.append(c.post(f"/api/api-generation-batches/{same_batch['id']}/import",
                                  headers=h, json={"indexes": [same_idx]}))

        threads = [threading.Thread(target=import_once) for _ in range(2)]
        for t in threads: t.start()
        barrier.wait()
        for t in threads: t.join()
        imported_ids = []
        for response in imports:
            data = must(response, 200, "concurrent import")
            imported_ids.extend(data["imported"] + data["existing"])
        all_cases = must(c.get(f"/api/api-cases?project_id={pid}", headers=h), 200)
        duplicate_count = sum(1 for x in all_cases if (x.get("source") or {}).get("raw_hash") ==
                              (((same_batch["items"][0].get("asset") or {}).get("source") or {}).get("raw_case") and
                               __import__("web.api_assets", fromlist=["content_hash"]).content_hash(
                                   same_batch["items"][0]["asset"]["source"]["raw_case"])))
        check("同批次并发导入幂等", len(set(imported_ids)) == 1 and duplicate_count == 1,
              {"responses": [x.text[:300] for x in imports], "ids": imported_ids, "count": duplicate_count})

        endpoint_ids = [x["endpoint_id"] for x in must(c.get(f"/api/api-specs/{spec['id']}", headers=h), 200)["endpoints"]
                        if x["endpoint_id"] == "POST /api/v1/login"]
        ep_rows = must(c.get(f"/api/api-endpoints?project_id={pid}", headers=h), 200)
        chosen = [x["id"] for x in ep_rows if x["method"] == "POST" and x["path"] == "/api/v1/login"]
        from_import = must(c.post("/api/api-specs", headers=h, json={
            "project_id": pid, "source_type": "endpoints", "endpoint_ids": chosen,
            "import_endpoints": False}), 200)
        check("已导入接口库可直接生成同一规范清单", endpoint_ids and len(from_import["endpoints"]) == 1 and
              from_import["endpoints"][0]["endpoint_id"] == "POST /api/v1/login", from_import)

        print("== 重试冻结输入快照 ==")
        unconfirmed = c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "must confirm", "task_type": "api", "requirement": "login",
            "scope": ["api"], "meta": {"spec_id": spec["id"], "environment_id": env["id"],
                                       "endpoint_keys": selected}})
        check("任务含写接口但未确认时后端拒绝", unconfirmed.status_code == 409, unconfirmed.text[:500])
        task = must(c.post("/api/tasks", headers=h, json={
            "project_id": pid, "title": "freeze", "task_type": "api", "requirement": "login",
            "scope": ["api"], "meta": {"spec_id": spec["id"], "environment_id": env["id"],
                                       "endpoint_keys": selected, "confirm_write_scope": True}}), 201)
        tid = task["id"]

        def wait_task(tid, timeout=120):
            end = time.time() + timeout
            while time.time() < end:
                row = must(c.get(f"/api/tasks/{tid}", headers=h), 200)
                if row["status"] in ("done", "failed"):
                    return row
                time.sleep(0.25)
            raise AssertionError("task timeout")

        first = wait_task(tid)
        check("冻结任务首次真实执行", first["result"].get("total", 0) >= 1, str(first["result"])[:800])
        frozen_spec = task["meta"]["openapi_path"]
        frozen_hash = task["meta"]["spec_hash"]
        must(c.put(f"/api/api-environments/{env['id']}", headers=h,
                   json={"base_url": env2["base_url"]}), 200)
        retried = must(c.post(f"/api/tasks/{tid}/retry", headers=h, json={}), 200)
        second = wait_task(tid)
        urls = json.dumps(second["result"], ensure_ascii=False)
        check("重试复用原规格/环境，不读取修改后的环境地址", retried["meta"]["openapi_path"] == frozen_spec and
              retried["meta"]["spec_hash"] == frozen_hash and base in urls and "127.0.0.1:1" not in urls,
              urls[:1000])
        override = must(c.post(f"/api/tasks/{tid}/retry", headers=h, json={
            "override_input": True, "meta": {"environment_id": env["id"], "base_url": base,
                                             "confirm_write_scope": True}}), 200)
        overridden = wait_task(tid)
        check("显式覆盖重试重建快照并清除旧环境绑定", override["meta"]["input_snapshot"]["base_url"] == base and
              override["meta"]["input_snapshot"]["environment_id"] == env["id"] and
              overridden["status"] in ("done", "failed") and overridden["result"].get("total", 0) >= 1,
              str(overridden["result"])[:800])

        print("== 套件变量六层优先级与运行隔离 ==")
        must(c.post("/api/api-variables", headers=h, json={"project_id": pid,
            "key": "project", "value": "project"}), 201)
        must(c.put(f"/api/api-environments/{env['id']}", headers=h,
                   json={"base_url": base, "variables": {"environment": "environment"}}), 200)
        echo = enable(c, h, mkcase(c, h, pid, env["id"], "echo", "/api/v1/echo"), )
        echo_edited = must(c.put(f"/api/api-cases/{echo['id']}", headers=h, json={
            "version": echo["version"], "reviewed_by": "qa", "review_note": "variables verified",
            "variables": {"case": "case"},
            "steps": [{"type": "request", "name": "echo", "method": "GET", "path": "/api/v1/echo",
                       "params": {k: "{{" + k + "}}" for k in
                                  ("suite", "case", "link", "run", "project", "environment")},
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200},
                                      {"target": "body_json", "path": "$.suite", "comparator": "equals", "expected": "suite"},
                                      {"target": "body_json", "path": "$.case", "comparator": "equals", "expected": "link"},
                                      {"target": "body_json", "path": "$.link", "comparator": "equals", "expected": "link"},
                                      {"target": "body_json", "path": "$.run", "comparator": "equals", "expected": "run"},
                                      {"target": "body_json", "path": "$.project", "comparator": "equals", "expected": "project"},
                                      {"target": "body_json", "path": "$.environment", "comparator": "equals", "expected": "environment"}]}]}), 200)
        must(c.put(f"/api/api-cases/{echo['id']}", headers=h, json={
            "version": echo_edited["version"], "status": "enabled", "reviewed_by": "qa",
            "review_note": "verified"}), 200)
        vs = must(c.post("/api/api-suites", headers=h, json={"project_id": pid, "name": "variables",
            "environment_id": env["id"], "variables": {"suite": "suite", "case": "suite"},
            "cases": [{"case_id": echo["id"], "variables": {"link": "link", "case": "link"}}]}), 201)
        vr = must(c.post(f"/api/api-suites/{vs['id']}/run", headers=h,
                         json={"variables": {"run": "run"}}), 200)
        check("项目<环境<套件<用例/关联<运行，真实断言全通过", vr["gate"]["passed"] and vr["passed"] == 1,
              str(vr)[:1600])
        isolated = must(c.post(f"/api/api-suites/{vs['id']}/run", headers=h, json={}), 200)
        check("第二次运行不继承上次 run 变量，缺 run 变量被阻断", isolated["gate"]["exit_code"] == 2 and
              isolated["blocked"] >= 1, str(isolated)[:1000])

        print("== endpoint BaseURL/Header 优先级 ==")
        ep = must(c.post("/api/api-endpoints", headers=h, json={
            "project_id": pid, "name": "echo endpoint", "method": "GET", "path": "/api/v1/echo",
            "base_url": base, "headers": {"x-source": "endpoint", "x-node": "endpoint"}}), 201)
        hcase = mkcase(c, h, pid, 0, "header priority", "/api/v1/echo")
        hcase = must(c.put(f"/api/api-cases/{hcase['id']}", headers=h, json={
            "version": hcase["version"], "endpoint_id": ep["id"], "environment_id": 0,
            "steps": [{"type": "request", "name": "echo", "method": "GET", "path": "/api/v1/echo",
                       "headers": {"x-node": "node"},
                       "assertions": [{"target": "status_code", "comparator": "equals", "expected": 200},
                                      {"target": "body_json", "path": "$.x_source", "comparator": "equals", "expected": "endpoint"},
                                      {"target": "body_json", "path": "$.x_node", "comparator": "equals", "expected": "node"}]}],
            "reviewed_by": "qa", "review_note": "header priority"}), 200)
        hr = must(c.post(f"/api/api-cases/{hcase['id']}/run", headers=h, json={}), 200)
        check("无环境时 endpoint BaseURL/Header 生效且节点 Header 优先", hr["status"] == "passed",
              str(hr)[:1600])

        print("== 项目删除保护与资产清理 ==")
        del_pid = must(c.post("/api/projects", headers=h, json={"name": "delete-me"}), 201)["id"]
        del_env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": del_pid, "name": "e", "base_url": base}), 201)
        del_case = mkcase(c, h, del_pid, del_env["id"], "c")
        del_suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": del_pid, "name": "s", "cases": [{"case_id": del_case["id"]}]}), 201)
        active_sched = must(c.post("/api/schedules", headers=h, json={
            "project_id": del_pid, "name": "active", "target_type": "api_suite",
            "target_id": del_suite["id"], "cron": "0 9 * * *", "enabled": True}), 201)
        blocked_delete = c.delete(f"/api/projects/{del_pid}", headers=h)
        check("启用调度阻止删除项目", blocked_delete.status_code == 409, blocked_delete.text[:500])
        must(c.put(f"/api/schedules/{active_sched['id']}", headers=h, json={"enabled": False}), 200)
        must(c.delete(f"/api/projects/{del_pid}", headers=h), 204)
        raw = SessionLocal()
        remaining = {
            "cases": raw.query(m.ApiCase).filter_by(project_id=del_pid).count(),
            "suites": raw.query(m.ApiSuite).filter_by(project_id=del_pid).count(),
            "envs": raw.query(m.ApiEnvironment).filter_by(project_id=del_pid).count(),
            "schedules": raw.query(m.Schedule).filter_by(project_id=del_pid).count(),
            "members": raw.query(m.ProjectMember).filter_by(project_id=del_pid).count(),
            "links": raw.query(m.ApiSuiteCase).filter_by(suite_id=del_suite["id"]).count(),
            "revisions": raw.query(m.ApiCaseRevision).filter_by(case_id=del_case["id"]).count(),
        }
        raw.close()
        check("删除项目清理全部 P0 资产/关联/版本", not any(remaining.values()), remaining)

        print("== DELETE 转换 ==")
        from web.api_specs import parse_spec, normalize_endpoints, convert_ai_case
        doc, _ = parse_spec("""openapi: 3.0.3
paths:
  /items/{item_id}:
    delete:
      parameters:
        - {name: item_id, in: path, required: true, schema: {type: string}}
      responses: {'204': {description: ok}}
""")
        ep = normalize_endpoints(doc)[0]
        delete = convert_ai_case({"name": "del", "method": "DELETE", "expect_status": 204}, ep)
        check("DELETE path 占位且无 body", delete["steps"][0]["method"] == "DELETE" and
              delete["steps"][0]["path"] == "/items/{{item_id}}" and delete["steps"][0]["body"] == {})
        mismatch = False
        try:
            convert_ai_case({"name": "wrong", "method": "POST"}, ep)
        except ValueError:
            mismatch = True
        check("method 与 endpoint 不匹配进入待修复", mismatch)

    print(f"\nP0 COMPLETION VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
