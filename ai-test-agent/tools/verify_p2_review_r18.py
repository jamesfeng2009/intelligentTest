#!/usr/bin/env python3
"""R18 对抗回归：CI 目标项目绑定、断言审核/selfheal 历史归属、仓库与 UI 资产授权。"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r18_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/p.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from ci import runner  # noqa: E402
from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402

CHECKS = 0


def check(name: bool | str, condition: bool = True, detail="") -> None:
    global CHECKS
    if isinstance(name, bool):
        condition, name = name, f"check-{CHECKS + 1}"
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    CHECKS += 1
    print(f"  ok - {name}", flush=True)


def login(c: TestClient, username: str) -> dict:
    r = c.post("/api/auth/login", json={"username": username, "password": "123456"})
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


def new_project(db: SessionLocal, name: str, owner="admin") -> m.Project:
    uid = db.query(m.User.id).filter_by(username=owner).scalar()
    row = m.Project(name=name, owner_id=uid)
    db.add(row); db.flush()
    db.add(m.ProjectMember(project_id=row.id, username=owner, member_role="owner"))
    return row


def verify_ci_project_binding() -> None:
    print("== CI 排队目标删除/ID 复用不得执行他项目 ==", flush=True)
    runner.schedule_run = lambda _rid: None  # 保持 queued，由本探针显式执行
    with SessionLocal() as db:
        a = new_project(db, "R18-CI-A"); b = new_project(db, "R18-CI-B")
        b_member = m.ProjectMember(project_id=b.id, username="qa", member_role="viewer")
        db.add(b_member)
        case_a = m.ApiCase(project_id=a.id, name="same", steps=[], variables={},
                           status="enabled", version=1, content_hash="x")
        db.add(case_a); db.flush()
        token = m.ServiceToken(project_id=a.id, name="r18", token_hash="r18", token_prefix="r18",
                               scopes=["ci:trigger", "ci:read"])
        db.add(token); db.commit()
        aid, cid_old = a.id, case_a.id
        run, _created = runner.create_ci_run(
            db, project_id=aid,
            payload={"project_id": aid, "case_ids": [cid_old],
                     "base_url": "http://mock.invalid", "confirm_write_scope": True},
            token=token)
        rid = run.id
        item = db.query(m.CiRunItem).filter_by(ci_run_id=rid).one()
        iid = item.id
        bid = b.id
    with TestClient(app) as client:
        deleted = client.delete(f"/api/api-cases/{cid_old}", headers=login(client, "admin"))
        check("删除 A 用例成功", deleted.status_code in (200, 204), deleted.text)
    with SessionLocal() as db:
        case_b = m.ApiCase(id=cid_old, project_id=bid, name="same", steps=[], variables={},
                           status="enabled", version=1, content_hash="x")
        db.add(case_b); db.commit()
        cid = case_b.id
    with SessionLocal() as db:
        runner.execute_ci_run(db, rid, owner="r18-reuse-worker")
        run = db.get(m.CiRun, rid); item = db.get(m.CiRunItem, iid)
        check("run/item blocked 而非 passed", run.status == "blocked" and item.status == "blocked",
              (run.status, item.status, item.error))
        check("错误码明确 target_project_changed", item.result.get("reason_code") ==
              "target_project_changed", item.result)
        check("没有 AssetRun 落到 B", db.query(m.AssetRun).filter_by(project_id=bid).count() == 0)
        check("B 用例未被执行/修改", db.get(m.ApiCase, cid).version == 1)


def verify_review_and_history(c: TestClient) -> None:
    print("== 旧断言审核与 selfheal 历史归属 ==", flush=True)
    ah, qh = login(c, "admin"), login(c, "qa")
    with SessionLocal() as db:
        a = new_project(db, "R18-REVIEW-A"); b = new_project(db, "R18-REVIEW-B")
        db.add(m.ProjectMember(project_id=b.id, username="qa", member_role="editor"))
        x = 95101
        old = m.TestCase(id=x, project_id=a.id, case_type="api", title="A-old", status="draft")
        db.add(old); db.flush()
        new = m.ApiCase(id=x, project_id=b.id, name="B-new", steps=[], variables={}, status="draft")
        db.add(new)
        import json
        rt = m.ReviewTask(kind="assertion", task_id=None, status="pending",
                          feedback=json.dumps({"case_id": x, "case_type": "api",
                                                "assertion_ref": "A-SECRET"}))
        db.add(rt); db.commit(); rtid = rt.id
    listing = c.get("/api/reviews/assertions", headers=qh)
    visible = listing.status_code == 200 and any(x.get("id") == rtid for x in listing.json())
    resolved = c.post(f"/api/reviews/assertions/{rtid}/resolve", headers=qh,
                      json={"decision": "approve", "note": "cross-project"})
    check("B 成员看不到/不能审批 A 的旧断言审核", not visible and resolved.status_code == 404,
          {"visible": visible, "status": resolved.status_code})

    with SessionLocal() as db:
        a2 = new_project(db, "R18-HEAL-A"); b2 = new_project(db, "R18-HEAL-B")
        old2 = m.TestCase(project_id=a2.id, case_type="api", title="A-heal", status="draft")
        db.add(old2); db.flush(); x2 = old2.id
        rev = m.CaseRevision(project_id=0, case_id=x2, case_type="api", kind="selfheal",
                             status="draft", before={}, after={"expected": "A-PROPOSAL"})
        db.add(rev); db.commit(); revid = rev.id
        aid = a2.id
        c.delete(f"/api/projects/{aid}", headers=ah)
        db.expire_all()
        reused = m.TestCase(id=x2, project_id=b2.id, case_type="api", title="B-reuse",
                            status="draft", expected="B-ORIGINAL")
        db.add(reused); db.commit()
    listing = c.get("/api/selfheal/revisions", headers=qh)
    visible = any(x.get("id") == revid for x in listing.json()) if listing.status_code == 200 else False
    approved = c.post(f"/api/selfheal/{revid}/approve", headers=qh)
    with SessionLocal() as db:
        expected = db.get(m.TestCase, x2).expected
    check("无主 selfheal 不因 ID 复用对 B 可见/可写", not visible and
          approved.status_code == 404 and expected == "B-ORIGINAL",
          {"visible": visible, "approve": approved.status_code, "expected": expected})


def verify_object_routes(c: TestClient) -> None:
    print("== 仓库/脚本/UI 页面元素/App 对象授权 ==", flush=True)
    ah, qh = login(c, "admin"), login(c, "qa")
    with SessionLocal() as db:
        b = new_project(db, "R18-OBJECT-B")
        repo = m.Repository(project_id=b.id, name="b-repo", url="", local_path="/tmp/nonexistent-r18")
        script = m.UiScript(project_id=b.id, name="b-script", language="python", content_hash="x")
        page = m.UiPage(project_id=b.id, name="b-page", url="http://127.0.0.1:9")
        app = m.AppCase(project_id=b.id, name="b-app", steps=[])
        db.add_all([repo, script, page, app]); db.flush()
        element = m.UiElement(project_id=b.id, page_id=page.id, name="b-el",
                              locator_type="css", locator_value="#x")
        storage = m.UiStorageState(project_id=b.id, name="b-state", encrypted_content="x")
        db.add(element); db.add(storage); db.commit()
        ids = {"repo": repo.id, "script": script.id, "page": page.id,
               "element": element.id, "app": app.id, "storage": storage.id}
        bid = b.id
    checks = [
        ("GET /api/repos?project_id=B", c.get(f"/api/repos?project_id={bid}", headers=qh).status_code == 404),
        ("DELETE repo", c.delete(f"/api/repos/{ids['repo']}", headers=qh).status_code == 404),
        ("GET script raw", c.get(f"/api/scripts/{ids['script']}", headers=qh).status_code == 404),
        ("POST script run", c.post(f"/api/scripts/{ids['script']}/run", headers=qh, json={}).status_code == 404),
        ("GET script runs", c.get(f"/api/scripts/{ids['script']}/runs", headers=qh).status_code == 404),
        ("GET storage states", c.get(f"/api/storage-states?project_id={bid}", headers=qh).status_code == 404),
        ("DELETE storage", c.delete(f"/api/storage-states/{ids['storage']}", headers=qh).status_code == 404),
        ("GET ui pages", c.get(f"/api/ui-pages?project_id={bid}", headers=qh).status_code == 404),
        ("UPDATE page", c.put(f"/api/ui-pages/{ids['page']}", headers=qh, json={"name": "x"}).status_code == 404),
        ("DELETE page", c.delete(f"/api/ui-pages/{ids['page']}", headers=qh).status_code == 404),
        ("GET ui elements", c.get(f"/api/ui-elements?project_id={bid}", headers=qh).status_code == 404),
        ("UPDATE element", c.put(f"/api/ui-elements/{ids['element']}", headers=qh,
                                 json={"name": "x"}).status_code == 404),
        ("DELETE element", c.delete(f"/api/ui-elements/{ids['element']}", headers=qh).status_code == 404),
        ("GET app cases", c.get(f"/api/app/cases?project_id={bid}", headers=qh).status_code == 404),
        ("RUN app case", c.post(f"/api/app/cases/{ids['app']}/run", headers=qh, json={}).status_code == 404),
        ("CREATE chat session", c.post("/api/chat/sessions", headers=qh,
                                       json={"project_id": bid}).status_code == 404),
    ]
    for name, ok in checks:
        check(name + " 非成员拒绝", ok, name)
    with SessionLocal() as db:
        check("所有 B 对象仍存在", all(db.get(model, oid) is not None for model, oid in [
            (m.Repository, ids["repo"]), (m.UiScript, ids["script"]),
            (m.UiPage, ids["page"]), (m.UiElement, ids["element"]),
            (m.AppCase, ids["app"]), (m.UiStorageState, ids["storage"])]))


def main() -> None:
    init_db()
    verify_ci_project_binding()
    with TestClient(app) as c:
        verify_review_and_history(c)
        verify_object_routes(c)
    print(f"P2 REVIEW R18 PASS: {CHECKS} checks")
    print("DB:", os.environ["DATABASE_URL"])


if __name__ == "__main__":
    main()
