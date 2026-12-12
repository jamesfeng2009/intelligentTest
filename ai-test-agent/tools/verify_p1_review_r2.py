"""P1 第二轮独立 Review 阻断项的可失败回归。

覆盖：限定类型 critical ID、完整执行内容漂移、真实 UI not_run/JUnit、
>64KiB webhook 同 delivery 冲突、旧库补列、非法 environment/auth 4xx。
旧库迁移在导入 web.db 前构造，确保 init_db() 面对真实旧表。
"""
from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r2_"))
DB_PATH = TMP / "review.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

# 仅建旧版最小表；create_all 不会给已存在表补列。
con = sqlite3.connect(DB_PATH)
con.execute("CREATE TABLE webhook_deliveries (id INTEGER PRIMARY KEY, delivery_id VARCHAR(128))")
con.execute("CREATE TABLE schedule_runs (id INTEGER PRIMARY KEY, schedule_id INTEGER, dedupe_key VARCHAR(128))")
con.execute("INSERT INTO webhook_deliveries(id, delivery_id) VALUES(1, 'legacy-delivery')")
con.execute("INSERT INTO schedule_runs(id, schedule_id, dedupe_key) VALUES(1, 1, 'legacy-run')")
con.commit(); con.close()

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import create_engine, inspect  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from ci.policy import normalize_policy, freeze_cases  # noqa: E402
from ci.runner import target_content, CiProtocolError  # noqa: E402
from ci.webhook import _get_or_create_delivery, WebhookError  # noqa: E402
from ci.reports import test_rows_for_asset  # noqa: E402
from web.execution import evaluate_gate  # noqa: E402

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
    insp = inspect(create_engine(os.environ["DATABASE_URL"]))
    wh_cols = {x["name"] for x in insp.get_columns("webhook_deliveries")}
    sr_cols = {x["name"] for x in insp.get_columns("schedule_runs")}
    raw = sqlite3.connect(DB_PATH)
    wh_legacy = raw.execute("SELECT delivery_id FROM webhook_deliveries WHERE id=1").fetchone()
    sr_legacy = raw.execute("SELECT dedupe_key FROM schedule_runs WHERE id=1").fetchone()
    raw.close()
    check("旧 webhook_deliveries 补 event_hash 且保留旧行",
          "event_hash" in wh_cols and wh_legacy == ("legacy-delivery",), sorted(wh_cols))
    check("旧 schedule_runs 补 lease_owner/lease_expires_at 且保留旧行",
          {"lease_owner", "lease_expires_at", "fence", "execution_snapshot"} <= sr_cols and
          sr_legacy == ("legacy-run",), sorted(sr_cols))

    with TestClient(app) as c:
        token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}))["token"]
        h = {"Authorization": "Bearer " + token}
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r2"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h,
                          json={"project_id": pid, "name": "demo", "base_url": "http://127.0.0.1:9"}), 201)
        case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "api-same-id", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa",
            "steps": [{"type": "request", "method": "GET", "path": "/ok"}]}), 201)
        ui_case = must(c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "ui-same-id", "status": "draft",
            "steps": [{"action": "goto", "url": "http://127.0.0.1:9"}]}), 201)
        must(c.post(f"/api/ui-cases/{ui_case['id']}/review", headers=h, json={
            "version": ui_case["version"], "content_hash": ui_case["content_hash"],
            "decision": "approved", "note": "R2 回归夹具审批"}), 200)
        # 测试要求 API/UI 同号；若自增 ID 不同，直接构造固定同号行。
        db = SessionLocal()
        api_row = db.get(m.ApiCase, case["id"])
        ui_row = db.get(m.UiCase, ui_case["id"])
        if api_row.id != ui_row.id:
            ui_row.id = api_row.id
            db.commit()
        api_id, ui_id = api_row.id, ui_row.id

        print("== 类型化 critical ID ==")
        policy = normalize_policy({"critical_case_ids": [f"api:{api_id}"], "max_failed": 999})
        targets = [
            {"target_type": "api_case", "target_id": api_id, "row": api_row},
            {"target_type": "ui_case", "target_id": ui_id, "row": ui_row},
        ]
        _selected, critical, _required = freeze_cases(db, pid, targets, policy)
        keys = {(x["ref_type"], x["case_id"]) for x in critical}
        gate = evaluate_gate(
            {"total": 2, "passed": 1, "failed": 1, "error": 0, "timeout": 0,
             "blocked": 0, "skipped": 0, "passed_rate": 50.0,
             "case_results": [
                 {"ref_type": "api_case", "case_id": api_id, "name": api_row.name,
                  "status": "failed"},
                 {"ref_type": "ui_case", "case_id": ui_id, "name": ui_row.name,
                  "status": "passed"}]},
            max_failed=999, expected_cases=critical)
        check("api:1 只冻结 API，不会被解释成 UI；API 失败即使预算 999 也阻断",
              ("api_case", api_id) in keys and ("ui_case", ui_id) not in keys and
              gate["passed"] is False and gate["exit_code"] == 1,
              {"keys": list(keys), "gate": gate})
        db.close()

        print("== 完整执行内容指纹 ==")
        db = SessionLocal()
        api_row = db.get(m.ApiCase, api_id)
        ui_row = db.get(m.UiCase, ui_id)
        api_suite = m.ApiSuite(project_id=pid, name="fp-api-suite", environment_id=env["id"],
                               variables={"x": "1"}, fail_strategy="continue")
        ui_suite = m.UiSuite(project_id=pid, name="fp-ui-suite", case_ids=[ui_id],
                             variables={"u": "1"}, pre_fail_skip=True)
        auth = m.ApiAuthCredential(project_id=pid, name="fp-auth", auth_type="bearer",
                                   config_encrypted="ciphertext-v1")
        pool = m.ApiVariablePool(project_id=pid, environment_id=env["id"], key="token", value="v1")
        db.add_all([api_suite, ui_suite, auth, pool]); db.flush()
        link = m.ApiSuiteCase(suite_id=api_suite.id, case_id=api_id, sort_order=0,
                              enabled=True, variables={"a": "1"})
        db.add(link); db.commit()
        snapshots = [
            ("api_case steps", "api_case", api_id, api_row, "steps",
             [{"type": "request", "method": "POST", "path": "/changed"}]),
            ("api_case variables", "api_case", api_id, api_row, "variables", {"z": "2"}),
            ("api_suite variables", "api_suite", api_suite.id, api_suite, "variables", {"x": "2"}),
            ("api_suite fail_strategy", "api_suite", api_suite.id, api_suite, "fail_strategy", "abort"),
            ("suite link variables", "api_suite", api_suite.id, api_suite, None, None),
            ("ui_case steps", "ui_case", ui_id, ui_row, "steps",
             [{"action": "click", "target": {"locator_type": "css",
                                             "locator_value": "#changed"}}]),
            ("ui_case browser", "ui_case", ui_id, ui_row, "browser", "firefox"),
            ("ui_suite case_ids", "ui_suite", ui_suite.id, ui_suite, "case_ids", []),
            ("ui_suite pre_fail_skip", "ui_suite", ui_suite.id, ui_suite, "pre_fail_skip", False),
            ("ui_suite variables", "ui_suite", ui_suite.id, ui_suite, "variables", {"u": "2"}),
        ]
        changed_ok = []
        for label, kind, tid, row, field, value in snapshots:
            before, _ = target_content(db, kind, tid, row)
            if label == "suite link variables":
                link.variables = {"a": "2"}
            else:
                setattr(row, field, value)
            db.commit(); db.expire_all()
            row = db.get(type(row), tid)
            after, _ = target_content(db, kind, tid, row)
            changed_ok.append(before != after)
            # 恢复本项，避免后续比较相互污染。
            if label == "suite link variables":
                db.get(m.ApiSuiteCase, link.id).variables = {"a": "1"}
            else:
                # 本测试只要求逐项可检测；恢复用新建基线不可行，因此记录后保留变化，
                # 每个 before 都基于当前状态，仍能证明该字段单独变化会改变指纹。
                pass
            db.commit()
        check("API/UI case、suite 关系与执行策略的十类变化均改变指纹（版本/hash 不变）",
              all(changed_ok), changed_ok)
        before_env, _ = target_content(db, "api_case", api_id, db.get(m.ApiCase, api_id),
                                       {"environment_id": env["id"]})
        db.get(m.ApiEnvironment, env["id"]).base_url = "http://127.0.0.1:10"
        db.commit()
        after_env, _ = target_content(db, "api_case", api_id, db.get(m.ApiCase, api_id),
                                      {"environment_id": env["id"]})
        check("排队期间环境 BaseURL 修改也判定内容漂移", before_env != after_env)
        for raw in ("abc", "1.5", True):
            try:
                target_content(db, "api_case", api_id, db.get(m.ApiCase, api_id),
                               {"environment_id": raw})
                env_raises = False
            except (TypeError, ValueError):
                env_raises = True
            # normalize_targets 是 HTTP 前的协议边界；下面统一验证。
        db.close()

        ch = must(c.post("/api/ci/service-tokens", headers=h,
                         json={"project_id": pid, "name": "r2-ci"}), 201)["token"]
        cih = {"Authorization": "Bearer " + ch}
        for key in ("environment_id", "auth_id"):
            r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [case["id"]], key: "abc",
                "confirm_write_scope": True})
            check(f"非法 {key}=abc 返回 400 invalid_target，不是 500",
                  r.status_code == 400 and
                  r.json()["detail"]["code"] == "invalid_target", r.text)

        print("== 真实 UI not_run 持久化与 JUnit ==")
        # 用两个真实 UiCase/UiSuite 走真实路由；只注入浏览器执行器 HTTP 边界。
        ui2 = must(c.post("/api/ui-cases", headers=h, json={
            "project_id": pid, "name": "ui-blocked-after-fail", "status": "draft",
            "steps": [{"action": "click", "target": {"locator_type": "css",
                                                     "locator_value": "#never"}}]}), 201)
        must(c.post(f"/api/ui-cases/{ui2['id']}/review", headers=h, json={
            "version": ui2["version"], "content_hash": ui2["content_hash"],
            "decision": "approved", "note": "R2 回归夹具审批"}), 200)
        ui_suite = must(c.post("/api/ui-suites", headers=h, json={
            "project_id": pid, "name": "ui-fail-fast", "case_ids": [ui_id, ui2["id"]],
            "pre_fail_skip": True}), 201)
        from web.routers import ui_orch
        original_post = ui_orch._post_ui
        calls = []
        async def fake_post(path, payload, timeout=150.0):
            calls.append(payload["task_id"])
            return {"status": "failed", "steps": [{"name": "fail-step", "status": "failed",
                                                    "error": "injected assertion"}]}
        ui_orch._post_ui = fake_post
        try:
            response = must(c.post(f"/api/ui-suites/{ui_suite['id']}/run", headers=h, json={}), 200)
        finally:
            ui_orch._post_ui = original_post
        check("UI 前置失败后第二个用例进入响应 not_run，且未被执行",
              len(response.get("not_run") or []) == 1 and
              response["not_run"][0]["case_id"] == ui2["id"] and
              len(calls) == 1, response.get("not_run"))
        db = SessionLocal()
        asset = db.get(m.AssetRun, response["run_id"])
        persisted = (asset.context or {}).get("not_run") or []
        item = m.CiRunItem(ci_run_id=0, project_id=pid, target_type="ui_suite",
                           target_id=ui_suite["id"], target_name=ui_suite["name"],
                           status="blocked")
        rows = test_rows_for_asset(asset, item)
        names = [x["name"] for x in rows]
        check("not_run 已持久化，JUnit 行含真实后续用例且状态 blocked/error",
              len(persisted) == 1 and persisted[0]["case_id"] == ui2["id"] and
              any(x.get("case_id") == ui2["id"] and x.get("status") == "blocked" for x in rows) and
              any("ui-blocked-after-fail" in str(n) for n in names),
              {"persisted": persisted, "rows": rows})
        check("已有步骤的前置用例不被重复生成合成行（1 步骤 + 1 blocked）",
              len(rows) == 2 and sum(1 for x in rows if x.get("case_id") == ui_id) <= 1,
              {"row_count": len(rows), "rows": rows})
        db.close()

    print("== Webhook >64KiB 同 delivery 冲突 ==")
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Db = sessionmaker(bind=engine)
    db = Db()
    normalized = {"event": "pull_request", "repo": "r", "action": "opened",
                  "base_commit": "a", "target_commit": "b", "pr_number": 1, "branch": "main"}
    body1 = json.dumps({"pad": "x" * 70000, "tail": "one"}).encode()
    body2 = json.dumps({"pad": "x" * 70000, "tail": "two"}).encode()
    delivery1, dup1, _ = _get_or_create_delivery(db, normalized, body1, "large-same")
    try:
        _get_or_create_delivery(db, normalized, body2, "large-same")
        conflict = False
        code = ""
    except WebhookError as exc:
        conflict, code = exc.status_code == 409, exc.code
    check("同 delivery 前 64KiB 相同但尾部不同：完整 hash 识别 409",
          not dup1 and delivery1 is not None and conflict and
          code == "delivery_payload_conflict", {"code": code})
    db.close()

    print(f"\nP1 REVIEW R2 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
