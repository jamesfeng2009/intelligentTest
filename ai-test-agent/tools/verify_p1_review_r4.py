"""P1 第四轮独立 Review 反例回归。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r4_"))
DB_PATH = TMP / "review.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from ci import runner  # noqa: E402

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}", flush=True)


def must(r, code=200):
    if r.status_code != code:
        raise AssertionError(f"{r.status_code} {r.text[:1200]}")
    return r.json() if r.content else None


def main():
    init_db()
    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        h = {"Authorization": "Bearer " + token}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r4"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "env", "base_url": "http://127.0.0.1:9"}), 201)
        case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "runtime-secret", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "method": "GET", "path": "/ok"}]}), 201)
        ci_token = must(c.post("/api/ci/service-tokens", headers=h,
                               json={"project_id": pid, "name": "r4-ci"}), 201)["token"]
        cih = {"Authorization": "Bearer " + ci_token}

        from agents import api_flow
        original = api_flow.run_case

        def failed_evidence(secret_value):
            return {"status": "failed", "total": 1, "passed": 0, "failed": 1,
                    "error": 0, "timeout": 0, "blocked": 0, "skipped": 0,
                    "steps": [{"id": "step-1", "name": "request", "status": "failed",
                               "request": {"url": f"http://demo/ok?token={secret_value}",
                                           "headers": {"Authorization": f"Bearer {secret_value}"}},
                               "response": {"status": 500}}]}

        print("== 运行时秘密证据脱敏 ==")
        secret = "PATH-SECRET-7391"
        api_flow.run_case = lambda *a, **k: failed_evidence(secret)
        try:
            evidence = must(c.post(f"/api/api-cases/{case['id']}/run", headers=h, json={
                "environment_id": env["id"], "variables": {"token": secret}}), 200)
        finally:
            api_flow.run_case = original
        detail = must(c.get(f"/api/asset-runs/{evidence['run_id']}", headers=h), 200)
        raw_detail = json.dumps(detail, ensure_ascii=False)
        check("URL/Header 中由请求变量替换出的 secret 不落库、不出现在 AssetRun 详情",
              secret not in raw_detail and "********" in raw_detail, raw_detail[:700])

        print("== deferred quality gate 不假绿 ==")
        api_flow.run_case = lambda *a, **k: failed_evidence("ordinary-failure")
        try:
            deferred = must(c.post(f"/api/api-cases/{case['id']}/run", headers=h, json={
                "environment_id": env["id"], "defer_quality_gate": True}), 200)
        finally:
            api_flow.run_case = original
        run_id = deferred["run_id"]
        unified = must(c.get(f"/api/ci/unified-status?ref_type=run&ref_id={run_id}", headers=cih))
        check("defer_quality_gate 下真实 failed 仍为 failed/exit 1，不写 passed",
              deferred["gate"]["passed"] is False and deferred["gate"]["exit_code"] == 1 and
              unified["status"] == "failed" and unified["exit_code"] == 1,
              {"gate": deferred["gate"], "unified": unified})

        print("== secret:// 运行时解析 ==")
        db = SessionLocal()
        pool = m.ApiVariablePool(project_id=pid, environment_id=env["id"],
                                 key="pool_token", value="RESOLVED-POOL-SECRET", source="manual")
        db.add(pool); db.commit(); pool_id = pool.id; db.close()
        captured = {}
        def capture_case(case_obj, *args, **kwargs):
            captured.update(kwargs.get("variable_pool") or {})
            return {"status": "passed", "total": 1, "passed": 1, "failed": 0,
                    "error": 0, "timeout": 0, "blocked": 0, "skipped": 0, "steps": []}
        api_flow.run_case = capture_case
        try:
            must(c.post(f"/api/api-cases/{case['id']}/run", headers=h, json={
                "environment_id": env["id"],
                "variables": {"token": f"secret://pool/{pool_id}/pool_token"}}), 200)
        finally:
            api_flow.run_case = original
        check("secret://pool/<id>/<key> 在执行前解析为真实值，不发送引用字面量",
              captured.get("token") == "RESOLVED-POOL-SECRET", captured)

        print("== 旧 endpoint_id 指纹 ==")
        endpoint = must(c.post("/api/api-endpoints", headers=h, json={
            "project_id": pid, "name": "legacy-ep", "method": "GET", "path": "/legacy",
            "base_url": "http://127.0.0.1:9"}), 201)
        db = SessionLocal()
        row = db.get(m.ApiCase, case["id"])
        row.steps = []
        row.endpoint_id = endpoint["id"]
        db.commit()
        fp1, _ = runner.target_content(db, "api_case", case["id"], row, {})
        db.get(m.ApiEndpoint, endpoint["id"]).base_url = "http://127.0.0.1:12"
        db.commit(); db.expire_all()
        fp2, _ = runner.target_content(db, "api_case", case["id"], db.get(m.ApiCase, case["id"]), {})
        db.close()
        check("steps=[] 但 case.endpoint_id 引用的 Endpoint 内容变化改变指纹", fp1 != fp2)

        print("== CI 查询超大 ID 与幂等非法变更 ==")
        huge = 10 ** 30
        for path in (f"/api/ci/runs/{huge}", f"/api/ci/runs/{huge}/junit",
                     f"/api/ci/runs/{huge}/report", f"/api/ci/runs/{huge}/artifacts",
                     f"/api/ci/artifacts/{huge}/download",
                     f"/api/ci/unified-status?ref_type=run&ref_id={huge}"):
            r = c.get(path, headers=cih)
            check(f"{path.split('?')[0]} 超大 ID 返回 4xx 而非 500",
                  400 <= r.status_code < 500, f"{r.status_code} {r.text[:200]}")
        idem = "r4-idem-stable"
        first = c.post("/api/ci/trigger", headers=cih, json={
            "project_id": pid, "case_ids": [case["id"]], "idempotency_key": idem})
        check("幂等首次触发 202", first.status_code == 202, first.text[:300])
        for bad in ([1.9], [True], [huge]):
            r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": bad, "idempotency_key": idem})
            check(f"同幂等键非法 case_ids={bad!r} 返回 400，不 replayed",
                  r.status_code == 400, f"{r.status_code} {r.text[:300]}")

    print("== 旧 schedule 重复行保留关联 + 5 进程并发迁移 ==")
    concurrent_db = TMP / "concurrent.db"
    con = sqlite3.connect(concurrent_db)
    con.execute("CREATE TABLE schedule_runs (id INTEGER PRIMARY KEY, schedule_id INTEGER, "
                "dedupe_key VARCHAR(128), run_id INTEGER, task_id INTEGER)")
    con.execute("INSERT INTO schedule_runs(id,schedule_id,dedupe_key,run_id,task_id) "
                "VALUES(1,7,'same',11,22),(2,7,'same',42,99)")
    con.commit(); con.close()
    env = {**os.environ, "DATABASE_URL": f"sqlite:///{concurrent_db}",
           "AI_TEST_DISABLE_SCHEDULER": "1"}
    code = "from web.db import init_db; init_db(); print('OK')"
    procs = [subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
             for _ in range(5)]
    results = [p.communicate(timeout=120) + (p.returncode,) for p in procs]
    check("5 个独立进程并发 init_db 全部成功（文件锁）",
          all(rc == 0 for _out, _err, rc in results),
          [{"rc": rc, "err": err[-500:]} for out, err, rc in results if rc])
    raw = sqlite3.connect(concurrent_db)
    rows = raw.execute("SELECT id,dedupe_key,run_id,task_id FROM schedule_runs ORDER BY id").fetchall()
    indexes = raw.execute("PRAGMA index_list('schedule_runs')").fetchall()
    raw.close()
    check("重复 schedule 历史两行均保留，第二行 run_id/task_id 不丢，唯一索引存在",
          len(rows) == 2 and rows[1][2:] == (42, 99) and
          str(rows[1][1]).startswith("__legacy_dup__:2:") and
          any("uq_schedule_run_dedupe" in str(x) for x in indexes), rows)

    print(f"\nP1 REVIEW R4 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
