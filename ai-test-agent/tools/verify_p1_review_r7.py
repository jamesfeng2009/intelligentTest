"""P1 第七轮独立 Review 反例：结构 ID、嵌套秘密、幂等空值、variables 校验。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p1_review_r7_"))
DB_PATH = TMP / "review.db"
os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from web import api_assets  # noqa: E402
from ci import runner  # noqa: E402

PASS = 0
MUTATED = "MUTATED-HANDLE-73194"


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
        pid = must(c.post("/api/projects", headers=h, json={"name": "review-r7"}), 201)["id"]
        env = must(c.post("/api/api-environments", headers=h, json={
            "project_id": pid, "name": "env", "base_url": "http://127.0.0.1:9"}), 201)
        ci_token = must(c.post("/api/ci/service-tokens", headers=h, json={
            "project_id": pid, "name": "ci", "scopes": ["ci:trigger", "ci:read", "ci:report"]}), 201)["token"]
        cih = {"Authorization": "Bearer " + ci_token}

        print("== 数字提取值不破坏结构 ID / critical 裁决 ==")
        from agents import api_flow
        original = api_flow.run_case

        def numeric_evidence(case_obj, *args, **kwargs):
            cid = case_obj["id"]
            return {"status": "passed", "execution_status": "passed", "total": 1,
                    "passed": 1, "failed": 0, "error": 0, "timeout": 0, "blocked": 0,
                    "skipped": 0, "variables": {"resource_id": 1},
                    "steps": [{"name": "request", "status": "passed",
                               "extracted": [{"name": "resource_id", "from": "body", "value": 1}],
                               "request": {"url": "http://demo/1"}}]}

        api_flow.run_case = numeric_evidence
        try:
            first = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "numeric-extract", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET", "path": "/x"}]}), 201)
            second = must(c.post("/api/api-cases", headers=h, json={
                "project_id": pid, "name": "second", "environment_id": env["id"],
                "status": "enabled", "reviewed_by": "qa",
                "steps": [{"type": "request", "method": "GET", "path": "/y"}]}), 201)
            r = c.post("/api/ci/trigger", headers=cih, json={
                "project_id": pid, "case_ids": [first["id"], second["id"]],
                "gate": {"critical_case_ids": [first["id"], second["id"]]}})
            run = must(r, 202)
            import time
            for _ in range(100):
                detail = must(c.get(f"/api/ci/runs/{run['ci_run_id']}", headers=cih))
                if detail["status"] not in ("queued", "running"):
                    break
                time.sleep(0.05)
            check("数字 1 作为秘密收集后，CI case_id/version 未被掩码且 critical 不 missing",
                  detail["status"] == "passed" and detail["exit_code"] == 0 and
                  not detail["gate"].get("critical_missing") and
                  all(x["target_id"] in (first["id"], second["id"]) for x in detail["targets"]),
                  {"status": detail["status"], "gate": detail["gate"], "targets": detail["targets"]})
        finally:
            api_flow.run_case = original

        print("== 嵌套变量原地修改 ==")
        nested_case = must(c.post("/api/api-cases", headers=h, json={
            "project_id": pid, "name": "nested-mutation", "environment_id": env["id"],
            "status": "enabled", "reviewed_by": "qa",
            "variables": {"config": {"renamed_handle": "initial"}},
            "steps": [{"type": "request", "method": "GET", "path": "/nested"}]}), 201)

        def mutate_nested(case_obj, *args, **kwargs):
            pool = kwargs["variable_pool"]
            pool["config"]["renamed_handle"] = MUTATED
            return {"status": "failed", "execution_status": "failed", "total": 1,
                    "passed": 0, "failed": 1, "error": 0, "timeout": 0, "blocked": 0,
                    "skipped": 0, "variables": pool,
                    "steps": [{"name": "request", "status": "failed",
                               "request": {"url": f"http://demo/use/{MUTATED}"},
                               "assertions": [{"target": "body", "actual": MUTATED,
                                               "expected": "ok", "passed": False,
                                               "message": f"actual={MUTATED}"}]}]}

        api_flow.run_case = mutate_nested
        try:
            single = must(c.post(f"/api/api-cases/{nested_case['id']}/run", headers=h, json={
                "environment_id": env["id"], "defer_quality_gate": True}), 200)
        finally:
            api_flow.run_case = original
        raw_response = json.dumps(single, ensure_ascii=False)
        check("嵌套原地修改值不出现在执行响应/counts/variables",
              MUTATED not in raw_response, raw_response[:1600])
        db = SessionLocal(); row = db.get(m.AssetRun, single["run_id"])
        raw_orm = json.dumps({"steps": row.steps, "context": row.context, "gate": row.gate},
                             ensure_ascii=False)
        ci_context = row.context or {}
        row.context = {**ci_context, "ci_run_id": 999999}
        db.commit(); db.close()
        check("嵌套修改值不落 AssetRun ORM", MUTATED not in raw_orm, raw_orm[:1600])
        asset_detail = must(c.get(f"/api/asset-runs/{single['run_id']}", headers=h), 200)
        check("AssetRun 详情不泄露嵌套修改值", MUTATED not in json.dumps(asset_detail))
        html = c.get(f"/api/asset-runs/{single['run_id']}/report", headers=h)
        check("AssetRun HTML 报告不泄露", MUTATED not in html.text and html.status_code == 200)

        # 将真实 AssetRun 关联到临时 CI run/item，验证 CI JUnit/JSON 出口。
        db = SessionLocal()
        token_row = db.query(m.ServiceToken).filter_by(project_id=pid).first()
        ci_run = m.CiRun(project_id=pid, status="failed", trigger_source="ci",
                         requested_by=f"service-token:{token_row.id}",
                         trigger_snapshot={}, policy_snapshot={})
        db.add(ci_run); db.commit()
        item = m.CiRunItem(ci_run_id=ci_run.id, project_id=pid, target_type="api_case",
                           target_id=nested_case["id"], target_name="nested", status="failed",
                           run_id=single["run_id"],
                           result={"cases": [{"case_id": nested_case["id"], "status": "failed"}],
                                   "gate": {"passed": False}})
        db.add(item); db.commit(); ci_id = ci_run.id; db.close()
        junit = c.get(f"/api/ci/runs/{ci_id}/junit", headers=cih)
        check("CI JUnit failure actual 不泄露嵌套秘密",
              junit.status_code == 200 and MUTATED not in junit.text, junit.text[:1200])
        ci_detail = must(c.get(f"/api/ci/runs/{ci_id}", headers=cih))
        check("CI run detail/item.result 不泄露", MUTATED not in json.dumps(ci_detail))

        print("== 等价空值幂等重放 ==")
        idem = "r7-empty-equivalence"
        base_payload = {"project_id": pid, "case_ids": [second["id"]],
                        "confirm_write_scope": True}
        first_r = c.post("/api/ci/trigger", headers=cih,
                         json={**base_payload, "idempotency_key": idem})
        check("首次 trigger 202", first_r.status_code == 202, first_r.text[:400])
        equivalent = {**base_payload, "idempotency_key": idem, "suite_ids": [],
                      "ui_suite_ids": [], "ui_case_ids": [], "variables": {}, "gate": {},
                      "commit": "", "base_commit": "", "target_commit": "", "branch": "",
                      "repo": "", "pr_url": "", "environment_id": "", "auth_id": "",
                      "base_url": "", "pr_number": None, "fail_fast": False}
        second_r = c.post("/api/ci/trigger", headers=cih, json=equivalent)
        check("省略与 []/{}/\"\"/null 的等价请求 replayed，不 409",
              second_r.status_code == 202 and second_r.json().get("replayed") is True,
              f"{second_r.status_code} {second_r.text[:600]}")

        bad = c.post("/api/ci/trigger", headers=cih, json={
            "project_id": pid, "case_ids": [second["id"]], "variables": "x",
            "idempotency_key": "r7-bad-variables"})
        check("variables='x' 在触发阶段返回 400 invalid_variables，不入队",
              bad.status_code == 400 and bad.json()["detail"]["code"] == "invalid_variables",
              f"{bad.status_code} {bad.text[:500]}")

    before = {"config": {"a": "initial", "list": [1, {"x": "y"}]}}
    import copy
    snapshot = copy.deepcopy(before)
    after = copy.deepcopy(before)
    after["config"]["renamed_handle"] = MUTATED
    secrets = api_assets.collect_execution_secrets({"variables": after}, snapshot)
    check("纯函数：嵌套新增叶子被收集且未变化普通值不被收集",
          MUTATED in secrets and "initial" not in secrets and "y" not in secrets, secrets)

    print(f"\nP1 REVIEW R7 VERIFY: {PASS} passed, 0 failed")
    print(f"TMP: {TMP}")


if __name__ == "__main__":
    main()
