#!/usr/bin/env python3
"""R25：旧审批复用、API PUT 并发冲突、旧库 ci_runs 迁移。"""
from __future__ import annotations

import os
import sqlite3
import sys
import tempfile
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r25_"))
DB_PATH = TMP / "p.db"
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{DB_PATH}"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db, engine  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c, username):
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def main():
    if not os.environ["DATABASE_URL"].startswith("sqlite"):
        # PG 旧列迁移由独立 R25 PG 探针/全新库覆盖；此处只跳过 SQLite 旧库删列场景。
        print("PG 模式：跳过 SQLite 删列夹具，其余 API 场景继续")
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        ah = login(c, "admin")
        qh = login(c, "qa")
        with SessionLocal() as db:
            p = m.Project(name="R25-API")
            db.add(p); db.flush()
            db.add(m.ProjectMember(project_id=p.id, username="qa", member_role="editor"))
            case = m.ApiCase(project_id=p.id, name="approval", description="V1", steps=[],
                             status="draft", version=1, review={})
            db.add(case); db.commit(); pid, cid = p.id, case.id
        r = c.post("/api/api-cases/batch-review", headers=ah, json={
            "project_id": pid, "case_ids": [cid], "status": "enabled", "reviewed_by": "admin"})
        check("v1 审批启用", r.status_code == 200, r.text)
        r = c.put(f"/api/api-cases/{cid}", headers=ah, json={"status": "disabled", "version": 2})
        check("停用成功", r.status_code == 200, r.text)
        r = c.put(f"/api/api-cases/{cid}", headers=qh,
                  json={"description": "NEW-CONTENT-AFTER-APPROVAL", "version": 3})
        check("qa editor 可修改停用用例", r.status_code == 200, r.text)
        current = r.json()
        r = c.put(f"/api/api-cases/{cid}", headers=qh,
                  json={"status": "enabled", "version": current["version"]})
        check("停用后新内容不能沿用旧 reviewer 启用 409", r.status_code == 409, r.text)
        with SessionLocal() as db:
            row = db.get(m.ApiCase, cid)
            check("新内容仍 disabled 且旧审批未被当成新审批", row.status == "disabled" and
                  row.description == "NEW-CONTENT-AFTER-APPROVAL", row.status)
        r = c.put(f"/api/api-cases/{cid}", headers=qh,
                  json={"status": "enabled", "version": current["version"],
                        "review": {"reviewed_by": "qa", "note": "review new content"}})
        check("本次显式评审后可启用", r.status_code == 200 and r.json()["status"] == "enabled", r.text)

        # 两个同 version 的普通 PUT，不能再出现 500。
        with SessionLocal() as db:
            row = db.get(m.ApiCase, cid)
            row.status = "draft"; row.version = 10; row.row_version = 10
            base_version = row.version
            db.commit()
        responses = []
        barrier = threading.Barrier(2)

        def update(label):
            barrier.wait()
            resp = c.put(f"/api/api-cases/{cid}", headers=ah,
                          json={"version": base_version, "description": label})
            responses.append((label, resp.status_code))

        threads = [threading.Thread(target=update, args=(x,)) for x in ("FIRST", "SECOND")]
        for t in threads: t.start()
        for t in threads: t.join()
        check("并发普通 PUT 为 200+409 而非 500",
              sorted(code for _, code in responses) == [200, 409], responses)

    if os.environ["DATABASE_URL"].startswith("sqlite"):
        # 独立旧库：删除 ci_runs.run_uid 后 init_db 必须补回（防止迁移字典重复键）。
        old_path = TMP / "old.db"
        old_url = f"sqlite:///{old_path}"
        os.environ["DATABASE_URL"] = old_url
        # 新进程的全局 engine 已绑定原库，因此直接用 sqlite3 构造最小旧表不现实；
        # 使用独立子进程执行旧库迁移探针的核心逻辑。
        import subprocess
        code = f'''
import os,sys,sqlite3
sys.path.insert(0,{str(ROOT)!r})
os.environ["DATABASE_URL"]={old_url!r}
from web.db import init_db,engine
from web import models as m
init_db()
with engine.begin() as c:
    c.exec_driver_sql("DROP INDEX IF EXISTS ix_ci_runs_run_uid")
    c.exec_driver_sql("ALTER TABLE ci_runs DROP COLUMN run_uid")
init_db()
from sqlalchemy import inspect
cols={{x["name"] for x in inspect(engine).get_columns("ci_runs")}}
assert "run_uid" in cols, cols
from web.db import SessionLocal
with SessionLocal() as db: db.query(m.CiRun).all()
print("OLD_DB_MIGRATION_OK")
'''
        p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
        check("旧 SQLite ci_runs 缺 run_uid 自动补列且 ORM 可查",
              p.returncode == 0 and "OLD_DB_MIGRATION_OK" in p.stdout, p.stdout[-1000:] + p.stderr[-1000:])

    print(f"\nR25 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
