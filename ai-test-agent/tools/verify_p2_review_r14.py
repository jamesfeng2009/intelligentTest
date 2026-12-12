#!/usr/bin/env python3
"""Review R14 阻断回归：知识对象授权、项目全树删除、CI 失联恢复。

默认使用全新 SQLite；可用 AI_TEST_VERIFY_DATABASE_URL 指向全新 PG17 数据库。
本脚本会自行 init_db，不应指向开发库。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_review_r14_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/r14.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
os.environ["AI_TEST_ARTIFACTS"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

from fastapi.testclient import TestClient  # noqa: E402

from web import models as m  # noqa: E402
from web.app import app  # noqa: E402
from web.db import Base, SessionLocal, engine, init_db  # noqa: E402

PASS = 0


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1200]}")
    return resp.json() if resp.content else None


def login(c, username):
    body = must(c.post("/api/auth/login", json={"username": username, "password": "123456"}), 200)
    return {"Authorization": "Bearer " + body["token"]}


def verify_knowledge(c):
    print("== I-R14-01 知识对象级授权 ==")
    admin, dev, qa = login(c, "admin"), login(c, "developer"), login(c, "qa")
    a = must(c.post("/api/projects", headers=admin, json={"name": "R14-KB-A"}), 201)["id"]
    b = must(c.post("/api/projects", headers=admin, json={"name": "R14-KB-B"}), 201)["id"]
    must(c.post(f"/api/projects/{a}/members", headers=admin,
                json={"username": "developer", "member_role": "editor"}), 201)
    secret = "R14-CROSS-PROJECT-SECRET-9f3a"
    doc = must(c.post("/api/knowledge/upload", headers=admin, json={
        "project_id": b, "doc_type": "prd", "name": "B-only",
        "content": secret + "\n# 需求\nB 项目机密"}), 201)
    chunks = must(c.get(f"/api/knowledge/{doc['id']}/chunks", headers=admin))
    check("B 项目知识存在可授权读取的 chunk", bool(chunks))
    denied = [
        c.get(f"/api/knowledge?project_id={b}", headers=dev),
        c.get(f"/api/knowledge/{doc['id']}/chunks", headers=dev),
        c.post("/api/knowledge/upload", headers=qa, json={
            "project_id": b, "doc_type": "prd", "name": "inject", "content": "unauthorized"}),
        c.post("/api/knowledge/retrieve", headers=dev,
               json={"project_id": b, "question": secret, "top_k": 3}),
        c.post("/api/knowledge/rag", headers=dev,
               json={"project_id": b, "question": secret, "top_k": 3}),
        c.post("/api/knowledge/eval-recall", headers=qa,
               json={"project_id": b, "gold": {}, "k": 3}),
        c.post("/api/knowledge/feedback", headers=qa,
               json={"chunk_id": 1, "vote": 1}),
    ]
    # feedback 必须使用真实 chunk，避免先因不存在而 404 造成假覆盖。
    chunk_id = None
    with SessionLocal() as db:
        row = db.query(m.KnowledgeChunk).filter_by(doc_id=doc["id"]).first()
        chunk_id = row.id
    denied[-1] = c.post("/api/knowledge/feedback", headers=qa,
                        json={"chunk_id": chunk_id, "vote": 1})
    check("非成员读/写/检索/RAG/评测/反馈全部拒绝且不泄露",
          all(r.status_code == 404 for r in denied),
          [(r.request.url.path, r.status_code, r.text[:100]) for r in denied])
    visible = must(c.get("/api/knowledge", headers=dev))
    check("未指定项目的知识列表只含可访问项目",
          all(x["project_id"] == a for x in visible) and len(visible) == 0, visible)
    own = must(c.post("/api/knowledge/upload", headers=admin, json={
        "project_id": a, "doc_type": "prd", "name": "A-own", "content": "A 项目合法内容"}), 201)
    check("A 成员可读取 A 项目文档，管理员可合法上传",
          must(c.get(f"/api/knowledge/{own['id']}/chunks", headers=dev)) is not None)


def verify_delete(c):
    print("== I-R14-02 项目全树删除与 ID 复用 ==")
    admin = login(c, "admin")
    with SessionLocal() as db:
        users_before = db.query(m.User).count()
    other = must(c.post("/api/projects", headers=admin, json={"name": "R14-OTHER-KEEP"}), 201)["id"]
    pid = must(c.post("/api/projects", headers=admin, json={"name": "R14-DELETE"}), 201)["id"]
    with SessionLocal() as db:
        ids = {}
        for model, kwargs in (
            (m.KnowledgeDoc, dict(doc_type="prd", name="OLD-KB", status="ready")),
            (m.MetricSnapshot, dict(name="quality", value=1)),
            (m.TestCase, dict(case_type="api", title="old legacy api case", status="draft")),
            (m.UiPage, dict(name="old page")),
            (m.UiScript, dict(name="old script")),
            (m.UiStorageState, dict(name="old storage")),
            (m.RootCause, dict(root_cause="OLD-ROOTCAUSE")),
            (m.ChatSession, dict(user_id="admin", title="OLD-CHAT")),
            (m.ChatMemory, dict(user_id="admin", topic="old", content="OLD-MEMORY")),
            (m.PendingAction, dict(user_id="admin", tool_name="x", args={})),
            (m.BusinessEntity, dict(name="old entity")),
            (m.AppCase, dict(name="old appcase")),
            (m.Repository, dict(name="old repo", url="")),
            (m.RequirementItem, dict(req_key="REQ-OLD", title="old req")),
            (m.UiElement, dict(name="old element", locator_type="css", locator_value="#old")),
        ):
            row = model(project_id=pid, **kwargs)
            db.add(row); db.flush()
            ids[model.__name__] = row.id
        doc = db.get(m.KnowledgeDoc, ids["KnowledgeDoc"])
        chunk = m.KnowledgeChunk(doc_id=doc.id, seq=0, content="OLD-KB-SECRET", is_parent=True)
        db.add(chunk); db.flush()
        db.add(m.KnowledgeFeedback(chunk_id=chunk.id, vote=1, query="old"))
        task = m.Task(project_id=pid, title="old task", task_type="api", status="done",
                      trace_id="r14-old-trace")
        db.add(task); db.flush()
        db.add(m.Report(task_id=task.id, report_type="api", summary="old"))
        db.add(m.ReviewTask(task_id=task.id, kind="report"))
        db.add(m.TraceEntry(trace_id=task.trace_id, agent="x", step="old", output="OLD-TRACE"))
        for comment_project in (pid, None):
            db.add(m.CaseRevision(case_id=ids["TestCase"], case_type="api", kind="x",
                                  before={}, after={}))
            db.add(m.ReviewComment(project_id=comment_project, case_id=ids["TestCase"],
                                   case_type="api", author="admin", content="OLD-COMMENT"))
        db.add(m.UiScriptRun(script_id=ids["UiScript"], status="passed"))
        db.add(m.AppRun(app_case_id=ids["AppCase"], status="passed"))
        running_asset = m.AssetRun(project_id=pid, target_type="api_case",
                                   target_id=ids["TestCase"], engine="api_flow", status="running")
        db.add(running_asset); db.flush()
        running_asset_id = running_asset.id
        global_channel = m.NotifyChannel(project_id=0, name="global-old", channel_type="dingtalk",
                                         config={"webhook": "http://127.0.0.1:1/hook"}, enabled=True)
        db.add(global_channel); db.flush()
        global_rule = m.NotifyRule(project_id=0, name="global-old", channel_ids=[global_channel.id],
                                   enabled=True, on_success=True, on_failure=True)
        db.add(global_rule); db.flush()
        project_channel = m.NotifyChannel(project_id=pid, name="project-old", channel_type="dingtalk",
                                          config={"webhook": "http://127.0.0.1:1/hook"}, enabled=True)
        db.add(project_channel); db.flush()
        project_rule = m.NotifyRule(project_id=pid, name="project-old",
                                    channel_ids=[project_channel.id], enabled=True,
                                    on_success=True, on_failure=True)
        db.add(project_rule); db.flush()
        db.add(m.NotifyRecord(rule_id=project_rule.id, channel_id=project_channel.id,
                              project_id=0, run_type="", run_id=running_asset.id,
                              task_event="success", delivered=True, detail="old"))
        old_notify_ids = (global_rule.id, global_channel.id)
        # 另一项目的同类型数据和全局用户必须保留。
        db.add(m.KnowledgeDoc(project_id=other, doc_type="prd", name="KEEP-OTHER", status="ready"))
        db.commit()
        old_task_id = task.id
        old_repo_id = ids["Repository"]
    blocked_delete = c.delete(f"/api/projects/{pid}", headers=admin)
    check("运行中 AssetRun 阻止删项目，避免后台执行重新写回孤儿数据",
          blocked_delete.status_code == 409, blocked_delete.text)
    with SessionLocal() as db:
        db.get(m.AssetRun, running_asset_id).status = "error"
        db.commit()
    must(c.delete(f"/api/projects/{pid}", headers=admin), 204)
    with SessionLocal() as db:
        project_tables = [t for t in Base.metadata.sorted_tables if "project_id" in t.c]
        leftovers = {}
        for table in project_tables:
            n = db.execute(table.select().where(table.c.project_id == pid)).first()
            if n is not None:
                leftovers[table.name] = True
        check("所有带 project_id 的表均无残留", not leftovers, leftovers)
        checks = [
            ("knowledge_chunks", m.KnowledgeChunk, m.KnowledgeChunk.doc_id == ids["KnowledgeDoc"]),
            ("knowledge_feedback", m.KnowledgeFeedback, m.KnowledgeFeedback.chunk_id == chunk.id),
            ("reports", m.Report, m.Report.task_id == old_task_id),
            ("review_tasks", m.ReviewTask, m.ReviewTask.task_id == old_task_id),
            ("trace_entries", m.TraceEntry, m.TraceEntry.trace_id == "r14-old-trace"),
            ("case_revisions", m.CaseRevision, m.CaseRevision.case_id == ids["TestCase"]),
            ("ui_script_runs", m.UiScriptRun, m.UiScriptRun.script_id == ids["UiScript"]),
            ("app_runs", m.AppRun, m.AppRun.app_case_id == ids["AppCase"]),
            ("trigger_rules", m.TriggerRule, m.TriggerRule.repo_id == old_repo_id),
        ]
        remaining = {name: db.query(model).filter(criterion).count()
                     for name, model, criterion in checks}
        check("无 project_id 的子表/多态记录同步清理", all(v == 0 for v in remaining.values()), remaining)
        check("本项目规则产生的历史通知记录已清理",
              db.query(m.NotifyRecord).filter_by(run_id=running_asset_id,
                                                 task_event="success").count() == 0)
        check("全局规则/通道定义与其他项目知识、用户未误删",
              db.get(m.NotifyRule, old_notify_ids[0]) is not None and
              db.get(m.NotifyChannel, old_notify_ids[1]) is not None and
              db.query(m.KnowledgeDoc).filter_by(project_id=other).count() == 1 and
              db.query(m.User).count() == users_before)
    # SQLite 无 AUTOINCREMENT 时可能复用 ID；无论是否复用，新项目都不能读到旧数据。
    new_pid = must(c.post("/api/projects", headers=admin, json={"name": "R14-NEW"}), 201)["id"]
    docs = must(c.get(f"/api/knowledge?project_id={new_pid}", headers=admin))
    check("项目 ID 复用后旧知识不可见", docs == [], {"old": pid, "new": new_pid})
    with SessionLocal() as db:
        reused = m.AssetRun(id=running_asset_id, project_id=new_pid, target_type="api_case",
                            target_id=1, engine="api_flow", status="passed", total=1, passed=1)
        db.add(reused); db.commit()
        from web.routers.notify import evaluate_and_dispatch
        created = evaluate_and_dispatch(db, reused.id)
        fresh_records = db.query(m.NotifyRecord).filter_by(
            run_type="asset", run_id=running_asset_id, project_id=new_pid).count()
        check("AssetRun ID 复用后通知不被旧项目去重记录抑制",
              created >= 1 and fresh_records >= 1,
              {"created": created, "fresh_records": fresh_records})
    # 严格命名空间：A 新 ApiCase 与 B 旧 TestCase(api) 同 ID，删 A 不得删 B；
    # A 自己的旧 TestCase(ui) 即使评论 project_id=NULL 也必须随项目清理。
    ns_a = must(c.post("/api/projects", headers=admin, json={"name": "R16-NS-A"}), 201)["id"]
    ns_b = must(c.post("/api/projects", headers=admin, json={"name": "R16-NS-B"}), 201)["id"]
    with SessionLocal() as db:
        legacy_b = m.TestCase(project_id=ns_b, case_type="api", title="B-legacy-api", status="draft")
        legacy_a_ui = m.TestCase(project_id=ns_a, case_type="ui", title="A-legacy-ui", status="draft")
        db.add_all([legacy_b, legacy_a_ui]); db.flush()
        shared_id = legacy_b.id
        db.add(m.ApiCase(id=shared_id, project_id=ns_a, name="A-new-api-same-id"))
        db.add(m.CaseRevision(case_id=shared_id, case_type="api", kind="x", before={}, after={}))
        db.add(m.ReviewComment(project_id=ns_b, case_id=shared_id, case_type="api",
                               asset_type="test_case", author="qa", content="KEEP-B"))
        db.add(m.ReviewComment(project_id=None, case_id=legacy_a_ui.id, case_type="ui",
                               asset_type="test_case", author="admin", content="DELETE-A-NULL"))
        db.commit()
        b_comment_id = db.query(m.ReviewComment).filter_by(content="KEEP-B").first().id
        b_revision_count = db.query(m.CaseRevision).filter_by(case_id=shared_id, case_type="api").count()
    must(c.delete(f"/api/projects/{ns_a}", headers=admin), 204)
    with SessionLocal() as db:
        after_revisions = db.query(m.CaseRevision).filter_by(case_id=shared_id, case_type="api").count()
        after_comment = db.get(m.ReviewComment, b_comment_id)
        check("删 A 新 ApiCase 不误删 B 同 ID 旧 TestCase 评论/修订",
              after_comment is not None and after_revisions == b_revision_count,
              {"comment": bool(after_comment), "revisions_before": b_revision_count,
               "revisions_after": after_revisions})
        check("A 旧 UI TestCase 的 NULL project 评论已删除",
              db.query(m.ReviewComment).filter_by(content="DELETE-A-NULL").count() == 0)


def verify_review_notify_authz(c):
    print("== R15-03 评论与通知对象级授权 ==")
    admin, qa, dev = login(c, "admin"), login(c, "qa"), login(c, "developer")
    a = must(c.post("/api/projects", headers=admin, json={"name": "R15-AUTH-A"}), 201)["id"]
    b = must(c.post("/api/projects", headers=admin, json={"name": "R15-AUTH-B"}), 201)["id"]
    must(c.post(f"/api/projects/{b}/members", headers=admin,
                json={"username": "qa", "member_role": "viewer"}), 201)
    ui_case = must(c.post("/api/ui-cases", headers=admin, json={
        "project_id": a, "name": "A-ui", "steps": [], "variables": {}}), 201)
    old_case = None
    with SessionLocal() as db:
        row = m.TestCase(project_id=a, case_type="api", title="A-legacy-api", status="draft")
        db.add(row); db.commit(); old_case = row.id
    denied = [
        c.get(f"/api/review-comments?case_id={ui_case['id']}&case_type=ui", headers=qa),
        c.post("/api/review-comments", headers=qa, json={
            "case_id": ui_case["id"], "case_type": "ui", "content": "cross-project"}),
        c.get(f"/api/review-comments?case_id={old_case}&case_type=api", headers=qa),
        c.post("/api/review-comments", headers=qa, json={
            "case_id": old_case, "case_type": "api", "content": "cross-project"}),
        c.get(f"/api/notify-channels?project_id={a}", headers=qa),
        c.get(f"/api/notify-rules?project_id={a}", headers=qa),
    ]
    check("非成员不能读/写评论或列出 A 项目通知配置",
          all(r.status_code == 404 for r in denied),
          [(r.request.url.path, r.status_code) for r in denied])
    ch = must(c.post("/api/notify-channels", headers=admin, json={
        "project_id": a, "name": "A-channel", "channel_type": "dingtalk",
        "config": {"webhook": "http://127.0.0.1:1/hook"}}), 201)
    rule = must(c.post("/api/notify-rules", headers=admin, json={
        "project_id": a, "name": "A-rule", "channel_ids": [ch["id"]]}), 201)
    writes = [
        c.put(f"/api/notify-channels/{ch['id']}", headers=dev, json={"name": "hack"}),
        c.delete(f"/api/notify-channels/{ch['id']}", headers=dev),
        c.put(f"/api/notify-rules/{rule['id']}", headers=dev, json={"name": "hack"}),
        c.delete(f"/api/notify-rules/{rule['id']}", headers=dev),
    ]
    check("非成员写请求被全局角色或对象授权拒绝",
          all(r.status_code in (403, 404) for r in writes),
          [(r.request.method, r.request.url.path, r.status_code) for r in writes])
    from web.routers.notify import _channel, _rule
    with SessionLocal() as db:
        for label, fn, oid in (("channel", _channel, ch["id"]), ("rule", _rule, rule["id"])):
            try:
                fn(db, oid, {"id": 0, "username": "qa", "role": "qa"}, write=True)
                raise AssertionError(f"{label} helper allowed nonmember")
            except Exception as exc:
                check(f"通知 {label} 对象级写校验对非成员 404",
                      getattr(exc, "status_code", None) == 404, str(exc))
    own_comment = must(c.post("/api/review-comments", headers=admin, json={
        "case_id": ui_case["id"], "case_type": "ui", "project_id": a,
        "content": "合法评论"}), 201)
    with SessionLocal() as db:
        old_asset = m.AssetRun(project_id=a, target_type="api_case", target_id=old_case,
                               engine="api_flow", status="passed", total=1, passed=1)
        db.add(old_asset); db.flush()
        old_rec = m.NotifyRecord(rule_id=rule["id"], channel_id=ch["id"], project_id=0,
                                 run_type="", run_id=old_asset.id, task_event="success",
                                 delivered=True, detail="legacy")
        orphan_rec = m.NotifyRecord(rule_id=0, channel_id=ch["id"], project_id=0,
                                    run_type="", run_id=987654321, task_event="success",
                                    delivered=False, detail="orphan")
        db.add_all([old_rec, orphan_rec]); db.commit()
        old_asset_id, old_rec_id, orphan_id = old_asset.id, old_rec.id, orphan_rec.id
    from web.db import _backfill_legacy_ownership
    _backfill_legacy_ownership(engine)
    with SessionLocal() as db:
        migrated = db.get(m.NotifyRecord, old_rec_id)
        orphan = db.get(m.NotifyRecord, orphan_id)
        check("历史通知按 rule/run 回填项目与 run_type，歧义记录保持无主",
              migrated.project_id == a and migrated.run_type == "asset" and
              orphan.project_id == 0 and not orphan.run_type,
              {"migrated": (migrated.project_id, migrated.run_type),
               "orphan": (orphan.project_id, orphan.run_type)})
        from web.routers.notify import evaluate_and_dispatch
        before = db.query(m.NotifyRecord).filter_by(run_id=old_asset_id).count()
        added = evaluate_and_dispatch(db, old_asset_id)
        after = db.query(m.NotifyRecord).filter_by(run_id=old_asset_id).count()
        check("迁移后的旧通知继续参与幂等去重", added == 0 and before == after,
              {"added": added, "before": before, "after": after})
    record_denied = [c.get(f"/api/notify-records?run_id={old_asset_id}", headers=qa),
                     c.get("/api/notify-records?project_id=0", headers=qa)]
    check("非成员不能按 run_id 读他项目历史通知，也不能显式读无主全局记录",
          record_denied[0].status_code == 404 or
          (record_denied[0].status_code == 200 and record_denied[0].json() == []) and
          record_denied[1].status_code == 404,
          [(r.request.url, r.status_code, r.text[:160]) for r in record_denied])
    from web.api_assets import can_access_project
    with SessionLocal() as db:
        legacy = m.Project(name="R16-NO-OWNER", owner_id=None)
        db.add(legacy); db.flush()
        qa_user = {"username": "qa", "role": "qa"}
        before = can_access_project(db, legacy, user=qa_user, write=False)
        db.add(m.ProjectMember(project_id=legacy.id, username="qa", member_role="viewer"))
        db.flush()
        after = can_access_project(db, legacy, user=qa_user, write=False)
        admin_ok = can_access_project(db, legacy, user={"username": "admin", "role": "admin"})
    check("无 owner 项目不对普通登录用户默认公开，明确成员后可读，admin 可管理",
          before is False and after is True and admin_ok is True,
          {"before": before, "after": after, "admin": admin_ok})
    check("评论强制使用用例所属项目，伪造 project_id 拒绝",
          c.post("/api/review-comments", headers=admin, json={
              "case_id": ui_case["id"], "case_type": "ui", "project_id": b,
              "content": "wrong-project"}).status_code == 422 and own_comment["id"] > 0)
    # 构造 B 旧 TestCase(ui) 与 A UiCase 同 ID；qa 只能看到 B 命名空间，不能串读 A。
    with SessionLocal() as db:
        if ui_case["id"] > 1:
            legacy_b = m.TestCase(id=ui_case["id"], project_id=b, case_type="ui",
                                  title="B-legacy-ui-same-id", status="draft")
            db.add(legacy_b)
            db.add(m.ReviewComment(project_id=b, case_id=ui_case["id"], case_type="ui",
                                   asset_type="test_case", author="qa", content="B-ONLY-COMMENT"))
            db.commit()
            same_id = ui_case["id"]
        else:
            same_id = None
    if same_id:
        visible_b = must(c.get(f"/api/review-comments?case_id={same_id}&case_type=ui", headers=qa))
        check("同 ID 跨表评论只返回当前可访问的 B TestCase 流",
              all(x["content"] != "合法评论" for x in visible_b) and
              any(x["content"] == "B-ONLY-COMMENT" for x in visible_b), visible_b)
        check("显式 ui_case 对非成员仍 404",
              c.get(f"/api/review-comments?case_id={same_id}&case_type=ui_case",
                    headers=qa).status_code == 404)


def verify_ci_recovery():
    print("== I-R14-04 CI 中断恢复 ==")
    from ci import runner
    init_db()
    with SessionLocal() as db:
        project = m.Project(name="R14-CI", owner_id=None)
        db.add(project); db.flush()
        token = m.ServiceToken(project_id=project.id, name="r14", token_hash="x",
                               token_prefix="r14", scopes=["ci:trigger", "ci:read"])
        db.add(token); db.flush()
        run = m.CiRun(project_id=project.id, status="running", requested_by=f"service-token:{token.id}",
                      started_at=datetime.now() - timedelta(minutes=5), gate={})
        db.add(run); db.flush()
        asset = m.AssetRun(project_id=project.id, target_type="api_case", target_id=999999,
                           engine="api_flow", status="running")
        db.add(asset); db.flush()
        child_asset = m.AssetRun(project_id=project.id, parent_run_id=asset.id,
                                 target_type="api_case", target_id=999999,
                                 engine="api_flow", status="running")
        db.add(child_asset); db.flush()
        context_asset = m.AssetRun(project_id=project.id, target_type="api_case", target_id=999995,
                                   engine="api_flow", status="running", trigger_type="ci",
                                   context={"ci_run_id": -1, "ci_item_id": -1})
        db.add(context_asset); db.flush()
        context_asset.context = {"ci_run_id": run.id, "ci_item_id": None}
        item = m.CiRunItem(ci_run_id=run.id, project_id=project.id, target_type="api_case",
                           target_id=999999, target_name="interrupted", status="running",
                           run_id=asset.id, attempts=1)
        db.add(item); db.flush()
        done_item = m.CiRunItem(ci_run_id=run.id, project_id=project.id, target_type="api_case",
                                target_id=999997, target_name="already-passed", status="passed",
                                result={"total": 2, "passed": 2, "failed": 0, "error_count": 0,
                                        "timeout": 0, "blocked": 0, "skipped": 0})
        db.add(done_item)
        attempt = m.CiRunAttempt(ci_run_id=run.id, ci_run_item_id=item.id, attempt=1,
                                 status="running", started_at=datetime.now())
        db.add(attempt); db.commit()
        rid, iid, aid = run.id, item.id, attempt.id
        asset_ids = (asset.id, child_asset.id, context_asset.id)
        recovered = runner.recover_interrupted_runs(db, startup=True)
        check("启动恢复精确收口中断批次", recovered == [rid], recovered)
        run = db.get(m.CiRun, rid); item = db.get(m.CiRunItem, iid); attempt = db.get(m.CiRunAttempt, aid)
        check("run/item/attempt 均 error+finished，gate 不放行且不自动重放",
              run.status == "error" and run.finished_at is not None and
              run.gate.get("passed") is False and run.gate.get("exit_code") == 2 and
              run.gate.get("reason_code") == "ci_worker_interrupted" and
              item.status == "error" and item.finished_at is not None and
              attempt.status == "error" and attempt.finished_at is not None and
              run.gate.get("recovery", {}).get("automatic_replay") is False and
              run.gate.get("counts", {}).get("passed") == 2 and
              run.gate.get("counts", {}).get("error") == 1 and
              run.gate.get("counts", {}).get("total") == 3 and
              all(db.get(m.AssetRun, x).status == "error" and
                  db.get(m.AssetRun, x).finished_at is not None and
                  db.get(m.AssetRun, x).gate.get("reason_code") == "ci_worker_interrupted"
                  for x in asset_ids),
              {"run": run.status, "item": item.status, "attempt": attempt.status, "gate": run.gate})
        second = runner.recover_interrupted_runs(db, startup=True)
        check("重复恢复幂等，不重复审计/计数", second == [] and
              db.query(m.CiAuditLog).filter_by(ci_run_id=rid, action="ci.recover").count() == 1)
        # 新鲜心跳的其他实例不能被本实例误收口。
        live = m.CiRun(project_id=project.id, status="running", requested_by=f"service-token:{token.id}",
                       worker_owner="other-instance", heartbeat_at=datetime.now(), gate={})
        db.add(live); db.commit()
        live_id = live.id
        check("其他实例新鲜心跳保持 running", runner.recover_interrupted_runs(db, startup=True) == [] and
              db.get(m.CiRun, live_id).status == "running")
        db.delete(live)
        # 两个恢复者并发扫描同一 stale run：CAS 只允许一个成功者、一条审计。
        race_run = m.CiRun(project_id=project.id, status="running",
                           requested_by=f"service-token:{token.id}",
                           started_at=datetime.now() - timedelta(minutes=5), gate={})
        db.add(race_run); db.commit()
        race_id = race_run.id
    import threading
    barrier = threading.Barrier(2)
    results, errors = [], []

    def recover_race():
        session = SessionLocal()
        try:
            barrier.wait()
            results.append(runner.recover_interrupted_runs(session, startup=True))
        except Exception as exc:  # noqa: BLE001
            errors.append(type(exc).__name__ + ": " + str(exc)[:200])
        finally:
            session.close()

    threads = [threading.Thread(target=recover_race) for _ in range(2)]
    for t in threads: t.start()
    for t in threads: t.join()
    check("并发恢复不产生重复成功或异常",
          sum(race_id in x for x in results) == 1 and not errors,
          {"results": results, "errors": errors})
    with SessionLocal() as db:
        check("并发恢复审计唯一",
              db.query(m.CiAuditLog).filter_by(ci_run_id=race_id, action="ci.recover").count() == 1)
        # 真实 FastAPI startup：预置上一进程遗留记录，关闭 db 后重启 TestClient。
        startup_run = m.CiRun(project_id=project.id, status="queued",
                              requested_by=f"service-token:{token.id}", gate={},
                              created_at=datetime.now() - timedelta(minutes=5))
        db.add(startup_run); db.flush()
        startup_item = m.CiRunItem(ci_run_id=startup_run.id, project_id=project.id,
                                   target_type="api_case", target_id=999998,
                                   target_name="startup-interrupted", status="queued")
        db.add(startup_item); db.commit()
        startup_ids = (startup_run.id, startup_item.id)
    # 真实 execute_ci_run 旧 worker fencing：在最后一次 lease 检查后、item 提交前
    # 暂停，恢复完成再放行，验证 version fence 能关闭这个 TOCTOU 窗口。
    import threading
    entered, release = threading.Event(), threading.Event()
    original_execute_item = runner._execute_item
    original_counts = runner._response_counts

    def passed_item(*args, **kwargs):
        return {"status": "passed", "execution_status": "passed", "total": 1,
                "passed": 1, "failed": 0, "error_count": 0, "timeout": 0,
                "blocked": 0, "skipped": 0, "gate": {"passed": True, "exit_code": 0}}

    def blocked_counts(response):
        if threading.current_thread().name == "r16-stale-worker":
            entered.set()
            if not release.wait(20):
                raise TimeoutError("test worker release timeout")
        return original_counts(response)

    runner._execute_item = passed_item
    runner._response_counts = blocked_counts
    worker_errors = []
    stale_db = SessionLocal()
    stale_run = None
    try:
        stale_run = m.CiRun(project_id=project.id, status="running",
                            requested_by=f"service-token:{token.id}", gate={})
        stale_db.add(stale_run); stale_db.commit()
        stale_item = m.CiRunItem(ci_run_id=stale_run.id, project_id=project.id,
                                 target_type="api_case", target_id=999996,
                                 target_name="stale-worker", status="queued")
        stale_db.add(stale_item); stale_db.commit()
        stale_id = stale_run.id

        def run_worker():
            session = SessionLocal()
            try:
                import socket
                dead_owner = f"{socket.gethostname()}:999999:dead"
                runner.execute_ci_run(session, stale_id, owner=dead_owner)
            except Exception as exc:  # noqa: BLE001  LeaseLost 是预期路径
                worker_errors.append(type(exc).__name__)
            finally:
                session.close()

        worker = threading.Thread(target=run_worker, name="r16-stale-worker")
        worker.start()
        if not entered.wait(20):
            raise AssertionError("worker did not enter blocked target")
        with SessionLocal() as recovery_db:
            recovered = runner.recover_interrupted_runs(recovery_db, startup=True,
                                                        stale_after_seconds=0)
            check("执行中失联批次可被恢复者接管", stale_id in recovered, recovered)
        release.set()
        worker.join(30)
        check("旧 worker 失租后静默停止且未覆盖恢复终态",
              not worker.is_alive() and worker_errors == [], worker_errors)
        with SessionLocal() as db:
            final_run = db.get(m.CiRun, stale_id)
            finish = db.query(m.CiAuditLog).filter_by(
                ci_run_id=stale_id, action="ci.finish").all()
            check("旧 worker 无 passed 终态/审计，item/attempt 保持恢复 error",
                  final_run.status == "error" and
                  final_run.gate.get("reason_code") == "ci_worker_interrupted" and
                  not finish and
                  db.query(m.CiRunItem).filter_by(ci_run_id=stale_id).first().status == "error",
                  {"status": final_run.status, "finish": [(x.result, x.detail) for x in finish]})
    finally:
        release.set()
        runner._execute_item = original_execute_item
        runner._response_counts = original_counts
        stale_db.close()
    with TestClient(app):
        pass
    with SessionLocal() as db:
        startup_run = db.get(m.CiRun, startup_ids[0])
        startup_item = db.get(m.CiRunItem, startup_ids[1])
        check("真实应用 startup 自动回收 queued 遗留批次",
              startup_run.status == "error" and startup_run.finished_at is not None and
              startup_item.status == "error" and
              startup_run.gate.get("reason_code") == "ci_worker_interrupted")


def main():
    init_db()
    with TestClient(app) as c:
        verify_knowledge(c)
        verify_delete(c)
        verify_review_notify_authz(c)
    verify_ci_recovery()
    print(f"P2 REVIEW R14 PASS: {PASS} checks")
    print(f"DB: {os.environ['DATABASE_URL']}")


if __name__ == "__main__":
    main()
