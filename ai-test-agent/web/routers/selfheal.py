"""4c-C2 用例自愈复核 API：draft 修订列表 / 审批通过 / 驳回。

自动挂载到 /api（web/app.py 按 router=APIRouter() 自动发现，本文件为唯一新增后端）。

闭环对应：
- 自愈建议由 agents.selfheal.SelfHealer 产出（纯函数），本模块负责落 CaseRevision：
  * 草稿永远 status=draft，绝不直接覆盖用例；
  * POST /api/selfheal/{id}/approve  → status=approved 并把 after 写回目标用例；
  * POST /api/selfheal/{id}/reject   → status=rejected，不改动用例。
- 真 Bug 由 SelfHealer 分流后调 knowledge.writeback.add_failure_entry 写回缺陷库
  （写回不可用静默降级，不阻断复核）。

DB 收敛在本层；agents 保持纯函数。LLM 输出只作文本，绝不执行。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import or_, update
from sqlalchemy.orm import Session

from .. import api_assets
from .. import models as m
from ..db import get_session
from ..api_assets import accessible_project_ids, can_access_project, require_project
from .auth import require_role

router = APIRouter()

# 缺陷库写回（knowledge/writeback.py 本期新建；缺失/报错一律静默降级）
try:  # pragma: no cover
    from knowledge.writeback import add_failure_entry  # type: ignore
except Exception:  # noqa: BLE001
    add_failure_entry = None  # type: ignore


# ======================================================================================
# 可离线复用的持久化纯函数（tools/verify_phase4_selfheal.py 直接 import 断言）
# ======================================================================================

def _revision_project(db: Session, rev: m.CaseRevision) -> int:
    # 只有首次迁移回填或运行时创建时写入的 project_id 可信；0 是永久无主，
    # 不得在后续启动/查询时按可能已被复用的 case_id 重新推断。
    return int(getattr(rev, "project_id", 0) or 0)


def _authorize_revision(db: Session, revision_id: int, user: dict, *, write: bool) -> m.CaseRevision:
    rev = db.get(m.CaseRevision, int(revision_id))
    if rev is None:
        raise HTTPException(404, "修订记录不存在")
    pid = _revision_project(db, rev)
    if not pid:
        # 无法归属的历史修订仅 admin 可审批，防止同 ID 跨项目应用。
        if user.get("role") != "admin":
            raise HTTPException(404, "修订记录不存在或无权访问")
        return rev
    require_project(db, pid, write=write, user=user)
    if write:
        targets = db.query(m.TestCase).filter(
            m.TestCase.id == int(rev.case_id or 0),
            m.TestCase.case_type == rev.case_type).all()
        if len(targets) != 1 or int(targets[0].project_id or 0) != pid:
            raise HTTPException(409, "修订目标用例不存在、类型不一致或项目归属有歧义")
    return rev


def _rev_dict(r: m.CaseRevision) -> dict:
    return {
        "id": r.id, "project_id": int(getattr(r, "project_id", 0) or 0),
        "case_id": r.case_id, "case_type": r.case_type,
        "kind": r.kind, "before": r.before or {}, "after": r.after or {},
        "reason": r.reason, "proposed_by": r.proposed_by, "status": r.status,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def create_revision_draft(db: Session, *, case_id: int, case_type: str, kind: str,
                          before: dict, after: dict, reason: str,
                          proposed_by: str = "llm", project_id: int = 0) -> m.CaseRevision:
    """落一条 draft 修订建议（绝不覆盖用例）。"""
    if not project_id:
        target = db.get(m.TestCase, int(case_id or 0))
        project_id = int(target.project_id or 0) if target else 0
    rev = m.CaseRevision(
        project_id=int(project_id or 0),
        case_id=int(case_id or 0), case_type=case_type or "api",
        kind=kind or "", before=before or {}, after=after or {},
        reason=reason or "", proposed_by=proposed_by or "llm", status="draft",
    )
    db.add(rev)
    db.flush()
    return rev


def _apply_after_to_case(db: Session, rev: m.CaseRevision) -> bool:
    """approve 后把 after 写回目标用例（目前落到 TestCase.expected；找不到用例则不强行建）。

    返回是否真的改到了用例行。SQLite/PG 双兼容，不写方言 SQL。
    """
    after = rev.after or {}
    new_expected = after.get("expected")
    if new_expected is None:
        return False
    if not rev.case_id:
        return False
    revision_pid = int(getattr(rev, "project_id", 0) or 0)
    if not revision_pid:
        raise HTTPException(409, "修订缺少可信项目归属，禁止自动写回；请人工处理")
    targets = db.query(m.TestCase).filter(
        m.TestCase.id == int(rev.case_id),
        m.TestCase.case_type == rev.case_type,
        m.TestCase.project_id == revision_pid).all()
    if len(targets) != 1:
        raise HTTPException(409, "目标用例不存在、项目不一致或同 ID/类型有歧义，禁止自动写回")
    target = targets[0]
    target.expected = str(new_expected)
    target.updated_at = datetime.now()
    return True


def approve_revision(db: Session, revision_id: int, reviewer: str = "human") -> dict:
    """人工确认 → status=approved 并写回用例。重复 approve 幂等。"""
    rev = db.get(m.CaseRevision, int(revision_id))
    if rev is None:
        raise HTTPException(404, "修订记录不存在")
    applied = False
    if rev.status != "approved":
        claimed = db.execute(update(m.CaseRevision).where(
            m.CaseRevision.id == rev.id,
            m.CaseRevision.status == "draft",
        ).values(status="approved"))
        if claimed.rowcount != 1:
            db.expire_all()
            current = db.get(m.CaseRevision, rev.id)
            raise HTTPException(409, f"修订已处于 {current.status if current else 'missing'} 终态，不能批准")
        db.flush()
        rev = db.get(m.CaseRevision, rev.id)
        applied = _apply_after_to_case(db, rev)
    db.flush()
    out = _rev_dict(rev)
    out["applied_to_case"] = applied
    out["reviewer"] = reviewer
    return out


def reject_revision(db: Session, revision_id: int, reviewer: str = "human") -> dict:
    """人工驳回 → status=rejected，绝不改动用例。重复 reject 幂等。"""
    rev = db.get(m.CaseRevision, int(revision_id))
    if rev is None:
        raise HTTPException(404, "修订记录不存在")
    if rev.status != "rejected":
        claimed = db.execute(update(m.CaseRevision).where(
            m.CaseRevision.id == rev.id,
            m.CaseRevision.status == "draft",
        ).values(status="rejected"))
        if claimed.rowcount != 1:
            db.expire_all()
            current = db.get(m.CaseRevision, rev.id)
            raise HTTPException(409, f"修订已处于 {current.status if current else 'missing'} 终态，不能驳回")
        db.flush()
        rev = db.get(m.CaseRevision, rev.id)
    out = _rev_dict(rev)
    out["applied_to_case"] = False
    out["reviewer"] = reviewer
    return out


def wire_selfheal(db: Session, *, project_id: int, kind: str,
                  failed_results: list[dict], cases: dict | None = None,
                  approvals: Any = None) -> dict:
    """跑一次自愈分流：自愈建议落 draft；真 Bug 写回缺陷库（静默降级）。

    返回 {revisions:[...], defects:[...], skipped:[...], writeback_ok:int}。
    供 web 运行链路与离线脚本复用。
    """
    from agents.selfheal import SelfHealer  # 延迟导入，避免 web 启动期强耦合

    healer = SelfHealer(_llm())
    result = healer.run(kind, failed_results, cases=cases, approvals=approvals)

    written = 0
    for proposal in result.get("revisions", []):
        create_revision_draft(
            db,
            case_id=proposal.get("case_id", 0),
            case_type=proposal.get("case_type", kind),
            kind=proposal.get("category", ""),
            before=proposal.get("before", {}),
            after=proposal.get("after", {}),
            reason=proposal.get("reason", ""),
            proposed_by="llm", project_id=project_id,
        )
    # 真 Bug → 写回缺陷库（不可用静默降级，不影响 draft 落库）
    for defect in result.get("defects", []):
        if add_failure_entry is not None:
            try:
                res = add_failure_entry(
                    db, project_id, 0, defect.get("classification", "真实Bug"),
                    defect.get("detail") or {},
                    name=defect.get("name") or None, source="selfheal",
                )
                if res.get("ok"):
                    written += 1
            except Exception:  # noqa: BLE001
                db.rollback()
    db.flush()
    return {
        "revisions": result.get("revisions", []),
        "defects": result.get("defects", []),
        "skipped": result.get("skipped", []),
        "writeback_ok": written,
    }


def _llm():
    from core.llm import create_llm
    try:
        return create_llm(role="main")
    except Exception:  # noqa: BLE001
        from core.llm import MockLLM
        return MockLLM()


# ======================================================================================
# 路由
# ======================================================================================

@router.get("/selfheal/revisions")
def list_revisions(status: str | None = None, project_id: int | None = None,
                   db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    q = db.query(m.CaseRevision).order_by(m.CaseRevision.id.desc())
    if project_id is not None:
        require_project(db, project_id, user=user)
        q = q.filter(m.CaseRevision.project_id == project_id)
    elif user.get("role") != "admin":
        allowed = accessible_project_ids(db, user)
        q = q.filter(or_(m.CaseRevision.project_id.in_(allowed),
                         m.CaseRevision.project_id == 0))
    if status:
        q = q.filter_by(status=status)
    rows = q.limit(300).all()
    if user.get("role") != "admin":
        visible = []
        for rev in rows:
            pid = _revision_project(db, rev)
            project = db.get(m.Project, pid) if pid else None
            if project is not None and can_access_project(db, project, user=user, write=False):
                visible.append(rev)
        rows = visible
    return [_rev_dict(r) for r in rows]


@router.post("/selfheal/{revision_id}/approve")
def approve(revision_id: int, db: Session = Depends(get_session),
            user: dict = Depends(require_role("task", "w"))):
    _authorize_revision(db, revision_id, user, write=True)
    out = approve_revision(db, revision_id, reviewer=user.get("username", ""))
    db.commit()
    return out


@router.post("/selfheal/{revision_id}/reject")
def reject(revision_id: int, db: Session = Depends(get_session),
           user: dict = Depends(require_role("task", "w"))):
    _authorize_revision(db, revision_id, user, write=True)
    out = reject_revision(db, revision_id, reviewer=user.get("username", ""))
    db.commit()
    return out


@router.post("/selfheal/run")
def run_selfheal(body: dict = Body(...), db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "w"))):
    """对一批失败结果跑自愈分流（演示/手动触发）。"""
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    kind = str(body.get("kind") or "api")
    failed = body.get("failed_results") or []
    if not isinstance(failed, list) or not failed:
        raise HTTPException(400, "failed_results 不能为空")
    out = wire_selfheal(db, project_id=project_id, kind=kind,
                        failed_results=failed, cases=body.get("cases"))
    db.commit()
    return out
