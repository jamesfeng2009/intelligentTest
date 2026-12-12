"""B3 字段级置信标注：低置信 / 无出处断言入人工审核队列（复用 ReviewTask）。

ReviewTask 既有字段：kind / task_id / sample_id / assignee / status / feedback。
这里 kind="assertion"，结构化负载（case_id/case_type/assertion_ref/confidence/source_ref）
以 JSON 编码进 feedback，避免改表结构（SQLite/PG 双兼容，零迁移）。
高置信断言直接 active（由血缘写入处处理），低置信才进队列。
"""
from __future__ import annotations

import json
from datetime import datetime

from sqlalchemy.orm import Session

from .models import ReviewTask
from agents.generation_guard import LOW_CONFIDENCE, needs_review


def enqueue_low_confidence(db: Session, project_id: int, items: list[dict]) -> list[ReviewTask]:
    """把低置信（<0.6）或无出处断言批量入人工审核队列。

    items = [{case_id, case_type, assertion_ref, confidence, source_ref}]
    返回新建的 ReviewTask 列表（高置信项不入队）。
    """
    created: list[ReviewTask] = []
    for it in items:
        conf = float(it.get("confidence", 1.0) or 1.0)
        src = str(it.get("source_ref", "") or "")
        if not needs_review(conf, src):
            continue
        payload = {
            "project_id": project_id,
            "case_id": int(it.get("case_id", 0) or 0),
            "case_type": str(it.get("case_type", "api")),
            "assertion_ref": str(it.get("assertion_ref", "")),
            "confidence": conf,
            "source_ref": src,
            "reason": "低置信断言（<0.6）" if conf < LOW_CONFIDENCE else "断言无知识出处",
        }
        rt = ReviewTask(
            task_id=None, sample_id=None, kind="assertion",
            assignee="qa", status="pending",
            feedback=json.dumps(payload, ensure_ascii=False),
        )
        db.add(rt)
        created.append(rt)
    db.commit()
    return created


def list_pending(db: Session, project_id: int | None = None) -> list[dict]:
    """靶向审核列表：只列 kind=assertion 且 pending 的待确认项。"""
    q = db.query(ReviewTask).filter_by(kind="assertion", status="pending").order_by(ReviewTask.id.desc())
    rows = q.all()
    out: list[dict] = []
    for r in rows:
        try:
            payload = json.loads(r.feedback or "{}")
        except Exception:  # noqa: BLE001
            payload = {"raw": r.feedback}
        if project_id and payload.get("project_id") != project_id:
            continue
        payload["id"] = r.id
        payload["created_at"] = r.created_at.isoformat() if r.created_at else ""
        out.append(payload)
    return out


def review_payload(rt: ReviewTask) -> dict:
    try:
        payload = json.loads(rt.feedback or "{}")
        return payload if isinstance(payload, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def review_project_id(db: Session, rt: ReviewTask) -> int:
    """返回可唯一证明的项目归属；历史多态 ID 有歧义时返回 0（仅管理员）。"""
    payload = review_payload(rt)
    try:
        claimed_pid = int(payload.get("project_id") or 0)
        case_id = int(payload.get("case_id") or 0)
    except (TypeError, ValueError):
        # 历史/污染 payload 不能让评审列表整体 500；无法证明归属时按 0（仅管理员）。
        return 0
    case_type = str(payload.get("case_type") or "api")
    derived_pid = 0
    if case_id:
        from . import models as m
        if case_type in ("api_case", "ui_case"):
            model = m.UiCase if case_type == "ui_case" else m.ApiCase
            case = db.get(model, case_id)
            if case is not None:
                derived_pid = int(case.project_id or 0)
        elif case_type in ("api", "ui", "functional", "unit", "test_case"):
            # 早期 assertion 记录曾用 api/ui 指向新 Api/UiCase。先查旧 TestCase；
            # 仅当旧表完全没有同 ID+类型候选时回退新表；两边都有则视为歧义。
            rows = db.query(m.TestCase.project_id).filter(
                m.TestCase.id == case_id, m.TestCase.case_type == case_type).distinct().limit(2).all()
            pids = {int(row[0] or 0) for row in rows if row[0]}
            if len(pids) == 1:
                derived_pid = pids.pop()
            elif not pids and case_type in ("api", "ui"):
                model = m.UiCase if case_type == "ui" else m.ApiCase
                case = db.get(model, case_id)
                if case is not None:
                    derived_pid = int(case.project_id or 0)
    if claimed_pid and derived_pid and claimed_pid != derived_pid:
        return 0
    if claimed_pid:
        return claimed_pid
    if derived_pid:
        return derived_pid
    if rt.task_id and not case_id:
        from . import models as m
        task = db.get(m.Task, rt.task_id)
        if task is not None:
            return int(task.project_id or 0)
    return 0


def get_review(db: Session, review_id: int) -> ReviewTask:
    rt = db.get(ReviewTask, review_id)
    if rt is None or rt.kind != "assertion":
        raise ValueError("审核项不存在或类型不匹配")
    return rt


def resolve_review(db: Session, review_id: int, decision: str, note: str = "") -> ReviewTask:
    """人工裁决：approve→status=reviewed（断言采纳）；reject→reviewed 并备注驳回原因。"""
    rt = db.get(ReviewTask, review_id)
    if rt is None or rt.kind != "assertion":
        raise ValueError("审核项不存在或类型不匹配")
    try:
        original = json.loads(rt.feedback or "{}")
        if not isinstance(original, dict):
            original = {}
    except Exception:  # noqa: BLE001
        original = {}
    original.update({"decision": decision, "note": note,
                     "resolved_at": datetime.now().isoformat()})
    rt.status = "reviewed"
    rt.feedback = json.dumps(original, ensure_ascii=False)
    rt.reviewed_at = datetime.now()
    db.commit()
    db.refresh(rt)
    return rt
