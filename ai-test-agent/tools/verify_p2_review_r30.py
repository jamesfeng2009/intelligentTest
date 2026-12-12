#!/usr/bin/env python3
"""R30：套件关联语义/重复编排、掩码结构匹配、详情归属、非法 ID、极简旧表。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r30_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402
from web.app import app  # noqa: E402
from web.db import init_db, SessionLocal  # noqa: E402
from web import models as m  # noqa: E402

CHECKS = 0


def check(name, ok, detail=""):
    global CHECKS
    if not ok:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c, username="admin"):
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def main():
    init_db()
    with TestClient(app, raise_server_exceptions=False) as c:
        admin = login(c); qa = login(c, "qa")
        with SessionLocal() as db:
            a = m.Project(name="R30-A"); b = m.Project(name="R30-B")
            db.add_all([a, b]); db.flush()
            db.add(m.ProjectMember(project_id=a.id, username="qa", member_role="editor"))
            cross = m.ApiCase(project_id=b.id, name="B-SECRET-NAME", description="",
                              steps=[], version=1, review={})
            db.add(cross); db.commit()
            pid, cross_id = a.id, cross.id
        r = c.post("/api/api-cases", headers=admin, json={
            "project_id": pid, "name": "linked", "steps": []})
        cid = r.json()["id"]

        r = c.post("/api/api-suites", headers=admin, json={
            "project_id": pid, "name": "preserve-link",
            "cases": [{"case_id": cid, "variables": {"token": "R30-KEEP"},
                       "critical": True, "enabled": False}]})
        sid = r.json()["id"]
        r = c.put(f"/api/api-suites/{sid}", headers=admin, json={"case_ids": [cid]})
        check("仅提交 case_ids 更新成功", r.status_code == 200, r.text)
        with SessionLocal() as db:
            link = db.query(m.ApiSuiteCase).filter_by(suite_id=sid).one()
            check("关联变量/critical/enabled 完整保留",
                  link.variables.get("token") == "R30-KEEP"
                  and link.critical is True and link.enabled is False,
                  {"variables": link.variables, "critical": link.critical, "enabled": link.enabled})

        r = c.post("/api/api-suites", headers=admin, json={
            "project_id": pid, "name": "duplicate-links",
            "cases": [{"case_id": cid, "variables": {"token": "R30-LINK-A"}},
                      {"case_id": cid, "variables": {"token": "R30-LINK-B"}}]})
        sid2 = r.json()["id"]
        r = c.put(f"/api/api-suites/{sid2}", headers=admin, json={
            "cases": [{"case_id": cid}, {"case_id": cid}]})
        check("无 link_id 的重复关联无法判断继承项时 409", r.status_code == 409, r.text)
        detail = c.get(f"/api/api-suites/{sid2}", headers=admin).json()
        masked_cases = detail["cases"]
        r = c.put(f"/api/api-suites/{sid2}", headers=admin, json={"cases": masked_cases})
        check("重复关联带 link_id 回传掩码 PUT 成功", r.status_code == 200, r.text[:800])
        with SessionLocal() as db:
            links = db.query(m.ApiSuiteCase).filter_by(suite_id=sid2).order_by(
                m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()
            values = [x.variables.get("token") for x in links]
            check("掩码恢复仍保持各关联项独立", values == ["R30-LINK-A", "R30-LINK-B"], values)

        # 重复 name/id 但 path/assertion 不同，GET→PUT 和重排均可恢复。
        steps = []
        for i, path in enumerate(("/unique-a", "/unique-b")):
            steps.append({"id": "dup", "type": "request", "name": "same", "method": "GET",
                          "path": path, "headers": {"X-Token": f"R30-SECRET-{i}"},
                          "assertions": [{"target": "status_code", "comparator": "equals",
                                          "expected": 200 + i}]})
        r = c.post("/api/api-cases", headers=admin, json={
            "project_id": pid, "name": "identity", "steps": steps})
        iid = r.json()["id"]
        got = c.get(f"/api/api-cases/{iid}", headers=admin).json()
        r = c.put(f"/api/api-cases/{iid}", headers=admin,
                  json={"version": 1, "description": "ordinary", "steps": got["steps"]})
        check("重复身份但结构唯一的原样 PUT 不阻断", r.status_code == 200, r.text[:600])
        got = c.get(f"/api/api-cases/{iid}", headers=admin).json()
        r = c.put(f"/api/api-cases/{iid}", headers=admin,
                  json={"version": got["version"], "steps": list(reversed(got["steps"]))})
        check("重复身份结构唯一时重排可恢复", r.status_code == 200, r.text[:600])
        with SessionLocal() as db:
            row = db.get(m.ApiCase, iid)
            by_path = {x["path"]: x["headers"]["X-Token"] for x in row.steps}
            check("重排后两个密钥各自跟随原 path",
                  by_path == {"/unique-a": "R30-SECRET-0", "/unique-b": "R30-SECRET-1"}, by_path)

        # 历史污染的跨项目关联：详情不返回 B 名称/path。
        with SessionLocal() as db:
            db.add(m.ApiSuiteCase(suite_id=sid, case_id=cross_id, sort_order=99,
                                  enabled=True, critical=False, variables={}))
            db.commit()
        detail = c.get(f"/api/api-suites/{sid}", headers=qa).json()
        serialized = str(detail.get("case_details") or [])
        check("A 套件详情不泄露 B 用例名称/路径",
              "B-SECRET-NAME" not in serialized and str(cross_id) not in serialized,
              detail.get("case_details"))

        r = c.post("/api/schedules", headers=admin, json={
            "project_id": "abc", "name": "bad", "target_type": "api_case",
            "target_id": 1, "cron": "* * * * *"})
        check("调度 project_id=abc 返回 400", r.status_code == 400, r.text)
        r = c.post("/api/ui-cases", headers=admin, json={
            "project_id": pid, "name": "bad-suite", "suite_id": []})
        check("UI suite_id=[] 返回 400", r.status_code == 400, r.text)

    # 极简旧 api_cases 表：通用补列必须先于 version/steps 数据迁移。
    import sqlite3
    import subprocess
    legacy = TMP / "minimal_legacy.db"
    conn = sqlite3.connect(legacy)
    conn.execute("CREATE TABLE api_cases (id INTEGER PRIMARY KEY, project_id INTEGER, "
                 "name VARCHAR(200), description TEXT, status VARCHAR(20))")
    conn.execute("INSERT INTO api_cases(id,project_id,name,description,status) "
                 "VALUES(1,1,'min','','draft')")
    conn.commit(); conn.close()
    code = f'''
import os,sys
sys.path.insert(0,{str(ROOT)!r})
os.environ["DATABASE_URL"]="sqlite:///{legacy}"
from web.db import init_db,SessionLocal
from web import models as m
init_db()
with SessionLocal() as db:
    o=db.get(m.ApiCase,1)
    assert o.name=="min" and o.version==1 and o.steps==[] and o.review=={{}}
print("MINIMAL_LEGACY_OK")
'''
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    check("极简旧 api_cases 表可启动并 ORM 读取",
          p.returncode == 0 and "MINIMAL_LEGACY_OK" in p.stdout,
          p.stdout[-800:] + p.stderr[-1200:])

    print(f"\nR30 REVIEW PASS: {CHECKS} checks")


if __name__ == "__main__":
    main()
