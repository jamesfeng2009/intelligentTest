#!/usr/bin/env python3
"""R20 UI 迟建 child run 动态围栏：恢复后旧 owner 必须被拒；活跃 owner 可执行。"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_r20_ui_race_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "artifacts")
sys.path.insert(0, str(ROOT))

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import ui_orch  # noqa: E402
from web.execution import CiWriteFenceLost  # noqa: E402
from ci.runner import recover_interrupted_runs  # noqa: E402

CHECKS = 0


def check(name: str, ok: bool, detail="") -> None:
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def make_ci_run(db, project_id: int, suite_id: int, owner: str, stale: bool):
    stamp = datetime.now() - timedelta(seconds=180) if stale else datetime.now()
    run = m.CiRun(project_id=project_id, status="running", worker_owner=owner,
                  heartbeat_at=stamp, started_at=stamp, trigger_snapshot={},
                  policy_snapshot={})
    db.add(run); db.flush()
    item = m.CiRunItem(ci_run_id=run.id, project_id=project_id, target_type="ui_suite",
                       target_id=suite_id, target_name="R20-UI", status="running",
                       attempts=1)
    db.add(item); db.commit()
    return run.id, item.id


def body(run_id: int, item_id: int, owner: str) -> dict:
    return {"ci_run_id": run_id, "ci_item_id": item_id, "ci_attempt": 1,
            "ci_worker_owner": owner, "trigger_type": "ci", "browser": "chromium",
            "defer_quality_gate": True}


def main() -> None:
    init_db()
    with SessionLocal() as db:
        project = m.Project(name="R20-UI-RACE")
        db.add(project); db.flush()
        case = m.UiCase(project_id=project.id, name="R20-UI-CASE", status="enabled",
                        engine="playwright", steps=[{"name": "s", "action": "noop"}],
                        content_hash="r20-hash", version=1,
                        review={"decision": "approved", "reviewed_by": "admin",
                                "content_hash": "r20-hash"})
        db.add(case); db.flush()
        suite = m.UiSuite(project_id=project.id, name="R20-UI-SUITE",
                          case_ids=[case.id], variables={}, engine="playwright")
        db.add(suite); db.commit()
        pid, sid = project.id, suite.id
        stale_rid, stale_iid = make_ci_run(db, pid, sid, "old-ui-owner", True)
        active_rid, active_iid = make_ci_run(db, pid, sid, "active-ui-owner", False)

    print("== 恢复后的迟到 UI 写入 ==", flush=True)
    with SessionLocal() as db:
        recovered = recover_interrupted_runs(db, now=datetime.now(), stale_after_seconds=60)
        check("真实恢复扫描收口 stale run", stale_rid in recovered, recovered)
        run = db.get(m.CiRun, stale_rid)
        item = db.get(m.CiRunItem, stale_iid)
        check("run/item 均为恢复 error", run.status == "error" and item.status == "error",
              (run.status, item.status))

    async def forbidden_post(*args, **kwargs):
        raise AssertionError("失去租约后不应调用 UI 执行器")

    original_post = ui_orch._post_ui
    ui_orch._post_ui = forbidden_post
    try:
        with SessionLocal() as db:
            try:
                asyncio.run(ui_orch.run_ui_suite(
                    sid, body=body(stale_rid, stale_iid, "old-ui-owner"), db=db,
                    user={"username": "ci", "role": "admin", "service_execution": True}))
                fenced = False
                detail = "未抛 CiWriteFenceLost"
            except CiWriteFenceLost as exc:
                fenced = True
                detail = str(exc)
        check("旧 owner 创建 UI run 被围栏拒绝", fenced, detail)
    finally:
        ui_orch._post_ui = original_post
    with SessionLocal() as db:
        count = db.query(m.AssetRun).filter_by(project_id=pid).count()
        check("没有迟建父/子 AssetRun", count == 0, count)

    print("== 活跃租约正向 UI 套件 ==", flush=True)
    async def fake_post(*args, **kwargs):
        return {"status": "success", "steps": [
            {"name": "s", "status": "passed", "screenshot": "", "logs": []}]}

    ui_orch._post_ui = fake_post
    try:
        with SessionLocal() as db:
            result = asyncio.run(ui_orch.run_ui_suite(
                sid, body=body(active_rid, active_iid, "active-ui-owner"), db=db,
                user={"username": "ci", "role": "admin", "service_execution": True}))
        check("活跃 owner 套件执行成功", result.get("status") == "passed" and
              result.get("passed") == 1 and result.get("child_run_ids"), result)
    finally:
        ui_orch._post_ui = original_post
    with SessionLocal() as db:
        runs = db.query(m.AssetRun).filter_by(project_id=pid).all()
        check("活跃路径创建父+子 run", len(runs) == 2 and
              {x.target_type for x in runs} == {"ui_suite", "ui_case"},
              [(x.id, x.target_type, x.status) for x in runs])

    print(f"\nR20 UI RACE PASS: {CHECKS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
