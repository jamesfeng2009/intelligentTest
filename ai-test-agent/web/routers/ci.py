"""CI/CD 路由：Webhook 接收、触发规则、结果回流。"""
from __future__ import annotations

import json

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import Repository, TriggerRule
from .auth import require_role

router = APIRouter()


@router.post("/ci/webhook")
async def webhook(request: Request, db: Session = Depends(get_session)):
    from ci.webhook import (MAX_PAYLOAD_BYTES, WebhookError, dispatch_webhook,
                            normalize_event, require_webhook_security)

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            if int(content_length) > MAX_PAYLOAD_BYTES:
                raise HTTPException(413, {"code": "payload_too_large",
                                          "message": f"payload 超过 {MAX_PAYLOAD_BYTES} bytes"})
        except ValueError:
            raise HTTPException(400, "非法 Content-Length")
    raw = await request.body()
    if len(raw) > MAX_PAYLOAD_BYTES:
        raise HTTPException(413, {"code": "payload_too_large",
                                  "message": f"payload 超过 {MAX_PAYLOAD_BYTES} bytes"})
    try:
        require_webhook_security(request.headers, raw)
        try:
            body = json.loads(raw or b"{}")
        except (json.JSONDecodeError, UnicodeDecodeError):
            raise WebhookError("请求体不是合法 UTF-8 JSON", "invalid_json", 400)
        if not isinstance(body, dict):
            raise WebhookError("JSON 顶层必须是对象", "invalid_json", 400)
        event = request.headers.get("x-github-event") or str(body.get("event") or "")
        query = dict(request.query_params)
        normalized = normalize_event(event, body, query)
        return dispatch_webhook(db, event, str(body.get("repo") or ""),
                                str(body.get("branch") or ""), body,
                                raw_body=raw, headers=request.headers, query=query)
    except WebhookError as exc:
        raise HTTPException(exc.status_code, {"code": exc.code, "message": str(exc)})


def _rule_dict(r: TriggerRule, repo_name: str = "") -> dict:
    return {"id": r.id, "repo_id": r.repo_id, "repo": repo_name,
            "trigger_type": r.trigger_type, "pattern": r.pattern,
            "actions": r.actions, "pr_actions": r.pr_actions or [],
            "paths": r.paths or [], "repo_pattern": r.repo_pattern or "*",
            "enabled": r.enabled}


def _owned_repo(db: Session, repo_id: int, user: dict, *, write: bool = False) -> Repository:
    from .. import api_assets
    repo = db.get(Repository, int(repo_id or 0))
    if repo is None:
        raise HTTPException(404, "仓库不存在")
    api_assets.require_project(db, repo.project_id, write=write, user=user)
    return repo


@router.get("/ci/rules")
def list_rules(project_id: int | None = None, db: Session = Depends(get_session),
               user: dict = Depends(require_role("ci", "r"))):
    query = db.query(TriggerRule)
    if project_id is not None:
        from .. import api_assets
        api_assets.require_project(db, project_id, user=user)
        repo_ids = [r.id for r in db.query(Repository).filter_by(project_id=project_id).all()]
        query = query.filter(TriggerRule.repo_id.in_(repo_ids or [-1]))
    elif user.get("role") != "admin":
        # 非管理员未指定项目时只返回其有读权限的项目，避免跨项目规则泄漏。
        from .. import api_assets
        allowed = api_assets.accessible_project_ids(db, user)
        repo_ids = [r.id for r in db.query(Repository).filter(Repository.project_id.in_(allowed or [-1])).all()]
        query = query.filter(TriggerRule.repo_id.in_(repo_ids or [-1]))
    rows = query.order_by(TriggerRule.id).all()
    repos = {r.id: r.name for r in db.query(Repository).all()}
    return [_rule_dict(r, repos.get(r.repo_id, "")) for r in rows]


@router.post("/ci/rules", status_code=201)
def create_rule(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("ci", "w"))):
    repo = _owned_repo(db, body.get("repo_id"), user, write=True)
    trigger_type = str(body.get("trigger_type", "pr"))
    if trigger_type not in ("pr", "merge", "cron"):
        raise HTTPException(400, "trigger_type 仅支持 pr/merge/cron")
    actions = body.get("actions", ["whitebox"])
    if not isinstance(actions, list) or not actions or not all(isinstance(x, str) and x for x in actions):
        raise HTTPException(400, "actions 必须是非空字符串数组")
    pr_actions = body.get("pr_actions") or []
    paths = body.get("paths") or []
    if not isinstance(pr_actions, list) or not isinstance(paths, list):
        raise HTTPException(400, "pr_actions/paths 必须是数组")
    rule = TriggerRule(repo_id=repo.id, trigger_type=trigger_type,
                       pattern=str(body.get("pattern", "*"))[:256], actions=actions,
                       pr_actions=pr_actions, paths=paths,
                       repo_pattern=str(body.get("repo_pattern", "*"))[:256],
                       enabled=bool(body.get("enabled", True)))
    db.add(rule)
    db.commit()
    db.refresh(rule)
    return _rule_dict(rule, repo.name)


@router.put("/ci/rules/{rule_id}")
def update_rule(rule_id: int, body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("ci", "w"))):
    rule = db.get(TriggerRule, rule_id)
    if rule is None:
        raise HTTPException(404, "规则不存在")
    _owned_repo(db, rule.repo_id, user, write=True)
    for field in ("trigger_type", "pattern", "actions", "enabled", "pr_actions",
                  "paths", "repo_pattern"):
        if field in body:
            setattr(rule, field, body[field])
    db.commit(); db.refresh(rule)
    return _rule_dict(rule)


@router.delete("/ci/rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("ci", "w"))):
    rule = db.get(TriggerRule, rule_id)
    if rule is None:
        raise HTTPException(404, "规则不存在")
    _owned_repo(db, rule.repo_id, user, write=True)
    db.delete(rule)
    db.commit()


@router.get("/ci/feedback/{task_id}")
def feedback(task_id: int, db: Session = Depends(get_session),
             user: dict = Depends(require_role("ci", "r"))):
    from ci.feedback import feedback_message
    from .. import api_assets
    task = db.get(__import__("web.models", fromlist=["Task"]).Task, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    api_assets.require_project(db, task.project_id, user=user)
    return feedback_message(db, task_id)


@router.get("/ci/feedback/{task_id}/pr-comment")
def pr_comment(task_id: int, db: Session = Depends(get_session),
               user: dict = Depends(require_role("ci", "r"))):
    from ci.feedback import build_pr_comment
    from .. import api_assets
    from ..models import Task
    task = db.get(Task, task_id)
    if task is None:
        raise HTTPException(404, "任务不存在")
    api_assets.require_project(db, task.project_id, user=user)
    return {"content": build_pr_comment(db, task_id)}
