"""测试用例库路由（③：CRUD + 从任务结果批量收编）。

- GET    /cases                 列表（按项目/类型/状态过滤）
- POST   /cases                新建（手工编写）
- PUT    /cases/{id}            编辑
- DELETE /cases/{id}            删除
- POST   /cases/batch           把某次任务生成的用例收编入库
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from ..api_assets import accessible_project_ids, get_owned, require_project
from ..models import Repository, Task, TestCase
from ..schemas import CaseBatchIn, TestCaseIn, TestCaseOut, TestCaseUpdateIn
from .auth import get_current_user, require_role

router = APIRouter()


def _map_raw(raw: dict) -> dict:
    """把任务/报告里的各种用例字典归一化成 TestCase 字段。"""
    title = str(raw.get("title") or raw.get("name") or "").strip()
    steps = raw.get("steps") or []
    if isinstance(steps, str):
        steps = [s for s in (x.strip() for x in steps.splitlines()) if s]
    steps = [str(s) for s in steps]

    expected = str(raw.get("expected") or raw.get("assert") or "").strip()
    if not expected and raw.get("status"):
        expected = f"执行结果：{raw['status']}"

    description = str(raw.get("description") or raw.get("feature") or "").strip()
    endpoints = raw.get("involved_endpoints") or []
    if isinstance(endpoints, list):
        ep_parts = []
        for e in endpoints:
            if isinstance(e, dict):
                ep_parts.append(f"{e.get('method','')} {e.get('path','')}".strip())
            elif isinstance(e, str) and e.strip():
                ep_parts.append(e.strip())
        if ep_parts:
            description = (description + f"（涉及接口：{'；'.join(ep_parts)}）").strip()
    if raw.get("method") and raw.get("path"):
        steps = [f"{raw['method']} {raw['path']}"] + steps

    tags = raw.get("tags") or []
    if isinstance(tags, str):
        tags = [t.strip() for t in tags.split(",") if t.strip()]
    return {
        "title": title,
        "description": description,
        "steps": steps,
        "expected": expected,
        "automation_ref": str(raw.get("automation_ref") or raw.get("script_ref") or ""),
        "tags": tags,
        "priority": str(raw.get("priority") or "P2"),
    }


@router.get("/cases", response_model=list[TestCaseOut])
def list_cases(project_id: int | None = None, case_type: str | None = None,
               status: str | None = None, q: str | None = None,
               db: Session = Depends(get_session), user: dict = Depends(require_role("task", "r"))):
    query = db.query(TestCase).order_by(TestCase.id.desc())
    if project_id is not None:
        require_project(db, project_id, user=user)
        query = query.filter_by(project_id=project_id)
    elif user.get("role") != "admin":
        allowed = accessible_project_ids(db, user)
        query = query.filter(TestCase.project_id.in_(allowed))
    if case_type:
        query = query.filter_by(case_type=case_type)
    if status:
        query = query.filter_by(status=status)
    if q:
        # 转义 LIKE 通配符，避免用户输入 % / _ 被当作模式匹配
        escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(TestCase.title.like(f"%{escaped}%", escape="\\"))
    return query.limit(200).all()


@router.post("/cases", response_model=TestCaseOut, status_code=201)
def create_case(body: TestCaseIn, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    require_project(db, body.project_id, write=True, user=user)
    if not body.title.strip():
        raise HTTPException(400, "用例标题必填")
    c = TestCase(**body.model_dump())
    c.created_by = user.get("username", "")
    db.add(c)
    db.commit()
    db.refresh(c)
    return c


@router.put("/cases/{case_id}", response_model=TestCaseOut)
def update_case(case_id: int, body: TestCaseUpdateIn, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    c = get_owned(db, TestCase, case_id, label="用例", write=True, user=user)
    changes = body.model_dump(exclude_unset=True, exclude_none=True)
    if changes.get("project_id") not in (None, c.project_id):
        require_project(db, changes["project_id"], write=True, user=user)
    # 仅更新显式提供的字段（Pydantic 已做类型校验）
    for k, v in changes.items():
        setattr(c, k, v)
    c.updated_at = datetime.now()
    db.commit()
    db.refresh(c)
    return c


@router.delete("/cases/{case_id}", status_code=204)
def delete_case(case_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    c = get_owned(db, TestCase, case_id, label="用例", write=True, user=user)
    db.delete(c)
    db.commit()


@router.post("/cases/batch", status_code=201)
def collect_cases(body: CaseBatchIn, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "w"))):
    """把任务生成的用例收编入库（source=generated）。project_id 可由 task_id 解析。"""
    project_id = body.project_id
    repo_id = body.repo_id
    if body.task_id:
        task_row = get_owned(db, Task, body.task_id, label="任务", user=user)
        project_id = project_id or task_row.project_id
        repo_id = repo_id if repo_id is not None else task_row.repo_id
    if not project_id:
        raise HTTPException(400, "缺少 project_id 或 task_id")
    require_project(db, project_id, write=True, user=user)
    if repo_id:
        get_owned(db, Repository, int(repo_id), int(project_id), label="仓库", write=True, user=user)

    created = 0
    for raw in body.cases:
        mapped = _map_raw(raw)
        if not mapped["title"]:
            continue
        c = TestCase(
            project_id=project_id, repo_id=repo_id, task_id=body.task_id,
            case_type=body.case_type, source="generated",
            created_by=user.get("username", ""), **mapped,
        )
        db.add(c)
        created += 1
    db.commit()
    return {"created": created}
