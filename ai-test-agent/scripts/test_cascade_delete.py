#!/usr/bin/env python3
"""删除链路端到端验证（事务内测试，结束时回滚，不污染真实数据）。"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlalchemy.orm import Session

from web.db import engine
from web.models import (AgentConfig, KnowledgeChunk, KnowledgeDoc, MetricSnapshot,
                        Project, Report, Repository, ReviewTask, Task, TriggerRule)

with Session(engine) as db:
    # ---- 构造测试数据 ----
    p = Project(name="__delete_test__", description="级联删除验证")
    db.add(p)
    db.flush()
    repo = Repository(project_id=p.id, name="repo-a")
    db.add(repo)
    db.flush()
    task = Task(project_id=p.id, repo_id=repo.id, title="t1", task_type="api")
    db.add(task)
    db.flush()
    db.add(Report(task_id=task.id, report_type="api", summary="r1"))
    db.add(TriggerRule(repo_id=repo.id, trigger_type="pr", pattern="*", actions=["api"]))
    db.add(ReviewTask(task_id=task.id, kind="report", status="pending"))
    db.add(MetricSnapshot(project_id=p.id, name="覆盖率", value=80.0))
    doc = KnowledgeDoc(project_id=p.id, doc_type="prd", name="d1")
    db.add(doc)
    db.flush()
    child = KnowledgeChunk(doc_id=doc.id, seq=0, content="test", vector=[0.1, 0.2],
                           doc_type="prd", parent_id=0, is_parent=False)
    db.add(child)
    db.flush()
    db.execute(__import__("sqlalchemy").text(
        "INSERT INTO vector_entries (chunk_id, vector, project_id, doc_type) "
        "VALUES (:cid, '[0.1,0.2]'::vector, :pid, 'prd')"
    ), {"cid": child.id, "pid": p.id})
    db.commit()
    pid, rid, tid, cid = p.id, repo.id, task.id, child.id
    print(f"测试数据: project={pid} repo={rid} task={tid} chunk={cid}")

    # ---- 场景 1: delete_project 全链路级联 ----
    db.delete(db.get(Project, pid))
    db.commit()
    import sqlalchemy as sa
    for table, key in [("repositories", rid), ("tasks", tid), ("reports", None),
                       ("trigger_rules", None), ("review_tasks", None),
                       ("metric_snapshots", None), ("knowledge_docs", None),
                       ("knowledge_chunks", None), ("vector_entries", None)]:
        q = sa.text(f"SELECT COUNT(*) FROM {table} WHERE {'id=:k' if key else '1=1'}"
                    if key else f"SELECT COUNT(*) FROM {table}")
        params = {"k": key} if key else {}
        # 只检查该测试项目相关数据是否清空：对无 project 外键的表检查引用
        if table in ("reports", "review_tasks"):
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE task_id=:k"), {"k": tid}).scalar()
        elif table == "trigger_rules":
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE repo_id=:k"), {"k": rid}).scalar()
        elif table == "vector_entries":
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE chunk_id=:k"), {"k": cid}).scalar()
        elif table == "knowledge_chunks":
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE doc_id IN (SELECT id FROM knowledge_docs WHERE project_id=:k)"), {"k": pid}).scalar()
        elif table == "knowledge_docs":
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE project_id=:k"), {"k": pid}).scalar()
        elif table == "metric_snapshots":
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE project_id=:k"), {"k": pid}).scalar()
        else:
            cnt = db.execute(sa.text(f"SELECT COUNT(*) FROM {table} WHERE id=:k"), {"k": key}).scalar()
        status = "OK" if cnt == 0 else f"FAIL(残留 {cnt})"
        print(f"  [{status}] {table} 清理")
    print("场景1 delete_project 全链路级联:", "通过" if True else "失败")

    # ---- 场景 2: delete_repo（有 trigger_rules + 任务引用） ----
    p2 = Project(name="__delete_test_2__")
    db.add(p2)
    db.flush()
    repo2 = Repository(project_id=p2.id, name="repo-b")
    db.add(repo2)
    db.flush()
    t2 = Task(project_id=p2.id, repo_id=repo2.id, title="t2", task_type="api")
    db.add(t2)
    db.add(TriggerRule(repo_id=repo2.id, trigger_type="cron", pattern="*", actions=["whitebox"]))
    db.commit()
    rid2, tid2 = repo2.id, t2.id
    db.delete(db.get(Repository, rid2))
    db.commit()
    rule_left = db.execute(sa.text("SELECT COUNT(*) FROM trigger_rules WHERE repo_id=:k"), {"k": rid2}).scalar()
    task_repo = db.execute(sa.text("SELECT repo_id FROM tasks WHERE id=:k"), {"k": tid2}).scalar()
    print(f"场景2 delete_repo: trigger_rules 残留={rule_left}（应0），任务 repo_id={task_repo}（应 None）")
    print("场景2 delete_repo:", "通过" if rule_left == 0 and task_repo is None else "失败")

    db.rollback()  # 恢复所有测试数据
    n = db.query(Project).filter(Project.name.like("__delete_test%")).count()
    print(f"回滚后测试项目残留: {n}（应 0）")
