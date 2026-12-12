#!/usr/bin/env python3
"""R32：套件关联身份贯穿 gate/CI、严格 ID、副本 link_id、孤儿迁移预检。"""
from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r32_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402
from web.execution import evaluate_gate  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    # 纯门禁：冻结 link 1，只有 link 2 的 passed 不能证明 link 1。
    expected = [{"ref_type": "api_case", "case_id": 7, "name": "same",
                 "suite_item_id": 1, "target_refs": [{"target_type": "api_suite", "target_id": 1}]}]
    observed = [{"ref_type": "api_case", "case_id": 7, "name": "same", "status": "passed",
                 "suite_item_id": 2,
                 "target_ref": {"target_type": "api_suite", "target_id": 1}}]
    g = evaluate_gate({"total": 1, "passed": 1, "failed": 0, "passed_rate": 100,
                       "case_results": observed}, expected_cases=expected,
                      min_pass_rate=0, max_failed=999)
    check("缺失 critical link 不被同 case 另一关联的 passed 掩盖",
          not g["passed"] and g["critical_missing"], g)
    observed[0]["suite_item_id"] = 1
    g = evaluate_gate({"total": 1, "passed": 1, "failed": 0, "passed_rate": 100,
                       "case_results": observed}, expected_cases=expected,
                      min_pass_rate=0, max_failed=999)
    check("精确 critical link 通过时不误判", g["passed"], g)
    # 两个别名只计算一次；非关键项失败不扩大 critical。
    rows = [{"case_id": 7, "name": "same", "status": "passed", "suite_item_id": 1},
            {"case_id": 7, "name": "same", "status": "failed", "suite_item_id": 2}]
    gate_rows = [{**x, "critical": x["suite_item_id"] == 1} for x in rows]
    g = evaluate_gate({"total": 2, "passed": 1, "failed": 1, "passed_rate": 50,
                       "results": gate_rows, "case_results": gate_rows},
                      min_pass_rate=0, max_failed=999)
    check("仅 link1 critical 时 link2 断言失败不产生 critical_failed",
          not g["critical_failed"], g.get("critical_failed"))

    with TestClient(app, raise_server_exceptions=False) as c:
        h = {"Authorization": "Bearer " + c.post(
            "/api/auth/login", json={"username": "admin", "password": "123456"}).json()["token"]}
        pid = c.post("/api/projects", headers=h, json={"name": "R32"}).json()["id"]
        env = c.post("/api/api-environments", headers=h,
                     json={"project_id": pid, "name": "e", "base_url": "http://127.0.0.1:9"}).json()["id"]
        cid = c.post("/api/api-cases", headers=h,
                     json={"project_id": pid, "name": "c", "environment_id": env,
                           "steps": []}).json()["id"]
        huge = 10 ** 100
        for method, path, body, label in [
            ("get", f"/api/api-cases/{huge}", None, "超大 path ID"),
            ("get", f"/api/api-cases?project_id={huge}", None, "超大 query ID"),
            ("post", "/api/api-suites", {"project_id": huge, "name": "x"}, "超大 body ID"),
            ("post", "/api/api-cases", {"project_id": pid, "name": "float",
                                        "environment_id": env + 0.9}, "浮点 environment_id"),
            ("post", "/api/api-cases", {"project_id": pid, "name": "bool",
                                        "environment_id": True}, "bool environment_id"),
        ]:
            r = getattr(c, method)(path, headers=h, json=body) if body is not None else getattr(c, method)(path, headers=h)
            check(f"{label} 返回 4xx 非 500", 400 <= r.status_code < 500,
                  (r.status_code, r.text[:300]))
        r = c.post("/api/api-cases", headers=h,
                   json={"project_id": True, "name": "bool-project", "steps": []})
        check("project_id=true 不被 or 1 吞掉", r.status_code == 400, r.text)

        source = c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "src",
            "cases": [{"case_id": cid, "variables": {"token": "S"}, "critical": True}]}).json()
        sid = source["id"]
        source_link_ids = [x["link_id"] for x in source["cases"]]
        r = c.post(f"/api/api-suites/{sid}/duplicate", headers=h, json={"name": "copy"})
        copy = r.json()
        returned = copy["cases"]
        check("副本响应 link_id 属于新套件且不同于源",
              r.status_code == 201 and len(returned) == 1
              and all(x["link_id"] not in source_link_ids for x in returned), returned)
        r = c.put(f"/api/api-suites/{copy['id']}", headers=h, json={"cases": returned})
        check("用副本响应原样 PUT 成功", r.status_code == 200, r.text)

    # 原始极简孤儿库：迁移必须在写 PG 前明确报告 api_cases.project_id=1 无父项目。
    legacy = TMP / "orphan.db"
    con = sqlite3.connect(legacy)
    con.execute("CREATE TABLE api_cases (id INTEGER PRIMARY KEY, project_id INTEGER, "
                "name VARCHAR(200), description TEXT, status VARCHAR(20))")
    con.execute("INSERT INTO api_cases(id,project_id,name,description,status) "
                "VALUES(1,1,'orphan','','draft')")
    con.commit(); con.close()
    # 只验证预检函数，不需要真实 PG；它在目标 prepare 之前由 migrate 调用，
    # 这里直接准备 SQLite 后检查，避免依赖本机 PG 端口。
    code = f'''
import sys, json
sys.path.insert(0,{str(ROOT)!r})
from sqlalchemy import create_engine
from web.db import _migrate
from scripts.migrate_sqlite_to_pg import _check_orphan_foreign_keys
e=create_engine("sqlite:///{legacy}")
_migrate(e)
print(json.dumps(_check_orphan_foreign_keys(e),ensure_ascii=False))
'''
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    check("孤儿 FK 预检指出 api_cases.project_id 和数量",
          p.returncode == 0 and "api_cases" in p.stdout and "projects.id" in p.stdout
          and "project_id" in p.stdout, (p.stdout or "")[-1500:] + (p.stderr or "")[-1500:])

    print(f"\nR32 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
