"""P1 第三轮独立 Review 反例回归。

秘密落库/掩码执行、JUnit 重复漏报与 UUID、旧库重复键唯一约束、
默认环境/Endpoint 指纹、严格 ID 校验。
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r3_"))
DB_PATH = TMP / "review.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

con = sqlite3.connect(DB_PATH)
con.execute("CREATE TABLE webhook_deliveries (id INTEGER PRIMARY KEY, delivery_id VARCHAR(128), task_ids JSON)")
con.execute("CREATE TABLE schedule_runs (id INTEGER PRIMARY KEY, schedule_id INTEGER, dedupe_key VARCHAR(128))")
con.execute("INSERT INTO webhook_deliveries(id,delivery_id,task_ids) VALUES(1,'dup', '[1]')")
con.execute("INSERT INTO webhook_deliveries(id,delivery_id,task_ids) VALUES(2,'dup', '[2]')")
con.execute("INSERT INTO schedule_runs(id,schedule_id,dedupe_key) VALUES(1,7,'same')")
con.execute("INSERT INTO schedule_runs(id,schedule_id,dedupe_key) VALUES(2,7,'same')")
con.commit(); con.close()

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import inspect  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal, engine  # noqa: E402
from web import models as m  # noqa: E402
from ci import runner  # noqa: E402
from ci.reports import test_rows_for_asset  # noqa: E402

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
    init_db()  # 唯一索引/补列必须幂等
    insp = inspect(engine)
    wh_indexes = {x["name"]: x.get("unique") for x in insp.get_indexes("webhook_deliveries")}
    sr_indexes = {x["name"]: x.get("unique") for x in insp.get_indexes("schedule_runs")}
    db = SessionLocal()
    deliveries = db.query(m.WebhookDelivery).filter_by(delivery_id="dup").all()
    runs = db.query(m.ScheduleRun).filter_by(schedule_id=7, dedupe_key="same").all()
    check("旧 delivery 重复行合并为一条、task_ids 合并且唯一索引存在",
          len(deliveries) == 1 and sorted(deliveries[0].task_ids or []) == [1, 2] and
          bool(wh_indexes.get("uq_webhook_delivery_id")),
          {"count": len(deliveries), "task_ids": deliveries[0].task_ids, "indexes": wh_indexes})
    check("旧 schedule_run 重复键去重且唯一索引存在",
          len(runs) == 1 and bool(sr_indexes.get("uq_schedule_run_dedupe")),
          {"count": len(runs), "indexes": sr_indexes})
    db.close()

    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        h = {"Authorization": "Bearer " + token}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r3"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "default", "base_url": "http://127.0.0.1:9",
            "is_default": True}), 201)
        endpoint = must(c.post("/api/api-endpoints", headers=h, json={
            "project_id": pid, "name": "ep", "method": "GET", "path": "/from-endpoint",
            "base_url": "http://127.0.0.1:9"}), 201)
        case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "secret-case", "environment_id": 0,
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "method": "GET", "endpoint_id": endpoint["id"],
                       "path": "/from-endpoint"}]}), 201)
        suite = must(c.post("/api/api-suites", headers=h, json={
            "project_id": pid, "name": "secret-suite", "case_ids": [case["id"]],
            "variables": {"suite_password": "SUITE-PW"}}), 201)
        db = SessionLocal()
        link = db.query(m.ApiSuiteCase).filter_by(suite_id=suite["id"]).first()
        link.variables = {"token": "LINK-SECRET", "password": "LINK-PW"}
        db.commit(); db.close()
        ci_token = must(c.post("/api/ci/service-tokens", headers=h,
                               json={"project_id": pid, "name": "r3-ci"}), 201)["token"]
        cih = {"Authorization": "Bearer " + ci_token}

        print("== 秘密落库与真实执行变量 ==")
        original_schedule = runner.schedule_run
        runner.schedule_run = lambda cid: None
        try:
            payload = {"project_id": pid, "suite_ids": [suite["id"]],
                       "variables": {"token": "REQUEST-SECRET", "nested": {"password": "REQUEST-PW"}},
                       "confirm_write_scope": True}
            run, created = runner.create_ci_run(
                SessionLocal(), project_id=pid, payload=payload,
                token=m.ServiceToken(id=1, project_id=pid))
            run_id = run.id
            item_id = run.items[0].id if getattr(run, "items", None) else None
            db = SessionLocal()
            run = db.get(m.CiRun, run_id)
            item = db.query(m.CiRunItem).filter_by(ci_run_id=run_id).first()
            raw_safe = json.dumps({"trigger": run.trigger_snapshot,
                                    "members": item.member_versions}, ensure_ascii=False)
            enc = run.execution_variables_enc or ""
            check("trigger_snapshot/member_versions 不含秘密明文，变量加密存储",
                  all(x not in raw_safe for x in ("REQUEST-SECRET", "REQUEST-PW",
                                                  "LINK-SECRET", "LINK-PW")) and
                  enc not in ("REQUEST-SECRET", "REQUEST-PW") and
                  not enc.startswith("REQUEST-") and
                  enc.startswith("fernet::") and
                  '"link_variables":' not in json.dumps(item.member_versions),
                  {"safe": raw_safe[:600], "enc_len": len(enc), "enc_prefix": enc[:20]})
            from web.storage_crypto import decrypt_str
            decrypted = json.loads(decrypt_str(run.execution_variables_enc))
            check("加密副本可解密为原始执行变量",
                  decrypted["token"] == "REQUEST-SECRET" and
                  decrypted["nested"]["password"] == "REQUEST-PW")

            captured = {}
            def fake_suite(sid, body, db=None, user=None):
                captured.update(body)
                return {"status": "passed", "total": 1, "passed": 1, "failed": 0,
                        "error": 0, "timeout": 0, "blocked": 0, "skipped": 0,
                        "passed_rate": 100.0, "steps": [], "case_results": []}
            original_suite = __import__("web.routers.api_core", fromlist=["api_core"]).run_api_suite
            __import__("web.routers.api_core", fromlist=["api_core"]).run_api_suite = fake_suite
            try:
                result = runner._execute_item(db, run, item, m.ServiceToken(id=1, project_id=pid))
            finally:
                __import__("web.routers.api_core", fromlist=["api_core"]).run_api_suite = original_suite
            check("后台执行收到真实变量而非 ********，且指纹未误判漂移",
                  result.get("status") != "blocked" and
                  captured.get("variables", {}).get("token") == "REQUEST-SECRET" and
                  captured["variables"]["nested"]["password"] == "REQUEST-PW",
                  {"result": result, "variables": captured.get("variables")})
            db.close()
        finally:
            runner.schedule_run = original_schedule

        print("== 默认环境与 Endpoint 指纹 ==")
        db = SessionLocal()
        case_row = db.get(m.ApiCase, case["id"])
        fp1, _ = runner.target_content(db, "api_case", case["id"], case_row, {})
        db.get(m.ApiEnvironment, env["id"]).base_url = "http://127.0.0.1:10"
        db.commit(); db.expire_all()
        fp2, _ = runner.target_content(db, "api_case", case["id"], db.get(m.ApiCase, case["id"]), {})
        check("case.environment_id=0 时默认环境 BaseURL 变化改变指纹", fp1 != fp2)
        db.get(m.ApiEndpoint, endpoint["id"]).base_url = "http://127.0.0.1:11"
        db.commit(); db.expire_all()
        fp3, _ = runner.target_content(db, "api_case", case["id"], db.get(m.ApiCase, case["id"]), {})
        check("步骤引用 Endpoint 的 BaseURL 变化改变指纹", fp2 != fp3)
        db.close()

        print("== 真实 API abort 套件的 blocked 后续与 JUnit ==")
        case2 = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "api-blocked-second", "environment_id": 0,
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "method": "GET", "path": "/second"}]}), 201)
        must(c.put(f"/api/api-suites/{suite['id']}", headers=h, json={
            "name": suite["name"], "case_ids": [case["id"], case2["id"]],
            "fail_strategy": "abort", "variables": {"suite_password": "SUITE-PW"}}))
        from agents import api_flow
        original_run_case = api_flow.run_case
        real_calls = []
        def fake_failed_case(*args, **kwargs):
            real_calls.append(1)
            return {"status": "failed", "total": 1, "passed": 0, "failed": 1,
                    "error": 0, "timeout": 0, "blocked": 0, "skipped": 0,
                    "steps": [{"id": "real-request-uuid", "name": "real-failed-request",
                               "status": "failed", "error": "injected"}]}
        api_flow.run_case = fake_failed_case
        try:
            aborted = must(c.post(f"/api/api-suites/{suite['id']}/run", headers=h,
                                  json={"fail_fast": True}), 200)
        finally:
            api_flow.run_case = original_run_case
        check("真实 abort 只执行首个 case 并返回父 run",
              len(real_calls) == 1 and aborted.get("run_id"), aborted)
        db = SessionLocal()
        parent_asset = db.get(m.AssetRun, aborted["run_id"])
        summaries = (parent_asset.context or {}).get("case_summaries") or []
        parent_item = m.CiRunItem(ci_run_id=0, project_id=pid, target_type="api_suite",
                                  target_id=suite["id"], target_name=suite["name"], status="failed")
        real_rows = test_rows_for_asset(parent_asset, parent_item)
        check("真实 parent context 保存 blocked 摘要，JUnit 不重复 failed 且补 blocked error",
              any(x.get("case_id") == case2["id"] and x.get("step_count") == 0
                  for x in summaries) and
              len(real_rows) == 2 and
              sum(x.get("status") == "failed" for x in real_rows) == 1 and
              any(x.get("case_id") == case2["id"] and x.get("status") == "blocked"
                  for x in real_rows), {"summaries": summaries, "rows": real_rows})
        db.close()

        print("== JUnit 旧字符串 ID 不 500 ==")
        db = SessionLocal()
        asset = m.AssetRun(project_id=pid, target_type="api_suite", target_id=suite["id"],
                           status="failed", steps=[
                               {"id": "legacy-step-uuid", "name": "request-1", "status": "failed"}],
                           context={"case_summaries": [
                               {"case_id": case["id"], "name": "secret-case", "status": "failed",
                                "step_count": 1, "ref_type": "api_case"},
                               {"case_id": 999999, "name": "blocked-case", "status": "blocked",
                                "step_count": 0, "error": "abort", "ref_type": "api_case"}]})
        item = m.CiRunItem(ci_run_id=0, project_id=pid, target_type="api_suite",
                           target_id=suite["id"], target_name="secret-suite", status="failed")
        db.add(asset); db.commit()
        rows = test_rows_for_asset(asset, item)
        check("已执行 failed 不重复生成合成 failure，blocked 后续用例补 error，UUID 不 500",
              len(rows) == 2 and sum(x.get("status") == "failed" for x in rows) == 1 and
              any(x.get("case_id") == 999999 and x.get("status") == "blocked" for x in rows), rows)
        db.close()

        print("== 严格 ID/输入校验 ==")
        bad_requests = [
            ({"project_id": "abc"}, "project_id"),
            ({"project_id": pid, "case_ids": [10 ** 100]}, "case_ids"),
            ({"project_id": pid, "case_ids": [case["id"]], "environment_id": 10 ** 100}, "environment_id"),
            ({"project_id": pid, "case_ids": [case["id"]], "auth_id": 10 ** 100}, "auth_id"),
            ({"project_id": pid, "case_ids": [1.9]}, "case_ids float"),
            ({"project_id": pid, "case_ids": [True]}, "case_ids bool"),
            ({"project_id": pid, "case_ids": [case["id"]],
              "gate": {"critical_case_ids": [10 ** 100]}}, "critical_case_ids"),
        ]
        for body, label in bad_requests:
            r = c.post("/api/ci/trigger", headers=cih, json=body)
            check(f"{label} 返回 400 而非 202/500",
                  r.status_code == 400 and isinstance(r.json().get("detail"), dict) and
                  r.json()["detail"].get("code") in ("invalid_target", "invalid_gate_policy"),
                  f"{r.status_code} {r.text[:300]}")

    print(f"\nP1 REVIEW R3 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
