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


def resolve_review(db: Session, review_id: int, decision: str, note: str = "") -> ReviewTask:
    """人工裁决：approve→status=reviewed（断言采纳）；reject→reviewed 并备注驳回原因。"""
    rt = db.get(ReviewTask, review_id)
    if rt is None or rt.kind != "assertion":
        raise ValueError("审核项不存在或类型不匹配")
    rt.status = "reviewed"
    rt.feedback = json.dumps({"decision": decision, "note": note,
                             "resolved_at": datetime.now().isoformat()}, ensure_ascii=False)
    rt.reviewed_at = datetime.now()
    db.commit()
    db.refresh(rt)
    return rt
