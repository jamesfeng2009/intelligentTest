#!/usr/bin/env python3
"""R33：JUnit 关联不丢项、追溯事务原子性、裸 ID、门禁 target 作用域。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r33_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402
from web.execution import evaluate_gate  # noqa: E402
from ci.reports import test_rows_for_asset  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def main():
    init_db()
    asset = m.AssetRun(status="failed", total=2, passed=1, failed=0, blocked=1,
                       steps=[{"name": "request", "type": "request", "status": "passed"}],
                       summary={"case_results": [
                           {"case_id": 7, "ref_type": "api_case", "name": "same",
                            "status": "passed", "suite_item_id": 101, "step_count": 1},
                           {"case_id": 7, "ref_type": "api_case", "name": "same",
                            "status": "blocked", "suite_item_id": 102, "error": "aborted"}]},
                       context={}, gate={"case_decisions": []})
    rows = test_rows_for_asset(asset, m.CiRunItem(target_type="api_suite", target_id=1))
    synthetic = [x for x in rows if x.get("synthetic") and x.get("case_id") == 7]
    by_item = {x.get("suite_item_id"): x["status"] for x in synthetic}
    check("JUnit 数据保留两个关联且 blocked 未被 passed 覆盖",
          by_item.get(101) == "passed" and by_item.get(102) == "blocked", by_item)

    expected = [{"ref_type": "ui_case", "case_id": 9, "name": "same",
                 "suite_item_id": 0,
                 "target_refs": [{"target_type": "ui_suite", "target_id": 2}]}]
    observed = [{"ref_type": "ui_case", "case_id": 9, "name": "same", "status": "passed",
                 "suite_item_id": 0,
                 "target_ref": {"target_type": "ui_suite", "target_id": 1}}]
    g = evaluate_gate({"total": 1, "passed": 1, "case_results": observed},
                      expected_cases=expected, min_pass_rate=0, max_failed=999)
    check("套件2槽位0不能由套件1同槽位 passed 证明",
          not g["passed"] and g["critical_missing"], g.get("critical_missing"))

    with TestClient(app, raise_server_exceptions=False) as c:
        h = {"Authorization": "Bearer " + c.post(
            "/api/auth/login", json={"username": "admin", "password": "123456"}).json()["token"]}
        pid = c.post("/api/projects", headers=h, json={"name": "R33"}).json()["id"]
        cid = c.post("/api/api-cases", headers=h,
                     json={"project_id": pid, "name": "trace", "steps": []}).json()["id"]

        for bad in ("abc", 10 ** 100):
            before = None
            with SessionLocal() as db:
                before = db.query(m.RequirementItem).count()
            r = c.post("/api/trace/requirements", headers=h, json={
                "project_id": pid, "req_key": f"bad-{str(bad)[:5]}", "title": "partial",
                "case_ids": [bad]})
            with SessionLocal() as db:
                after = db.query(m.RequirementItem).count()
                links = db.query(m.TraceEdge).count() if hasattr(m, "TraceEdge") else -1
            check(f"追溯非法 case_id={str(bad)[:8]} 返回4xx且需求零新增",
                  400 <= r.status_code < 500 and after == before,
                  {"status": r.status_code, "text": r.text[:300], "before": before, "after": after})

        r = c.post("/api/trace/requirements", headers=h, json={
            "project_id": pid, "req_key": "good", "title": "good", "case_ids": [cid]})
        check("合法追溯创建仍成功", r.status_code in (200, 201), r.text)

        bad_requests = [
            ("/api/scenario-batches", {"project_id": pid, "spec_id": "abc",
                                       "requirement": "x"}, "scenario spec_id"),
            ("/api/ui-pages", {"project_id": pid, "name": "p", "sort_order": 1.9},
             "ui page sort_order"),
            ("/api/notify-channels", {"project_id": "abc", "name": "n",
                                      "channel_type": "dingtalk"}, "notify project_id"),
            ("/api/knowledge/eval-recall", {"project_id": pid, "k": "abc", "gold": {}},
             "knowledge k"),
        ]
        for path, body, label in bad_requests:
            r = c.post(path, headers=h, json=body)
            check(f"{label} 非法输入返回4xx非500", 400 <= r.status_code < 500,
                  (r.status_code, r.text[:300]))

    print(f"\nR33 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
