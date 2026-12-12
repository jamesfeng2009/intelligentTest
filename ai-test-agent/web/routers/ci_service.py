"""P1 CI Service API：token 管理、统一触发与批次查询。"""
from __future__ import annotations

import html
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse, HTMLResponse
from sqlalchemy.orm import Session

from ci import reports as ci_reports
from ci import runner as ci_runner
from ci import service_tokens
from web import artifacts as run_artifacts
from .. import api_assets
from .. import models as m
from ..db import get_session
from .auth import require_role

router = APIRouter()


def _id(value, field: str = "id") -> int:
    try:
        return ci_runner.strict_id(value, field)
    except ci_runner.CiProtocolError as exc:
        raise HTTPException(exc.status_code,
                            detail={"code": exc.reason_code, "message": exc.message})


@router.post("/ci/service-tokens", status_code=201)
def create_service_token(body: dict, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("project", "w"))):
    project_id = _id(body.get("project_id"), "project_id")
    # 仅项目 owner/admin 可签发 CI 凭证；普通 editor 不能长期持有 CI 写权限。
    project = api_assets.require_project(db, project_id, write=True, user=user)
    if user.get("role") != "admin":
        member = db.query(m.ProjectMember).filter_by(project_id=project.id,
                                                      username=user["username"]).first()
        if member is None or member.member_role != "owner":
            raise HTTPException(403, "仅项目 owner 或 admin 可创建 Service Token")
    expires_at = None
    if body.get("expires_at"):
        try:
            expires_at = datetime.fromisoformat(str(body["expires_at"]).replace("Z", "+00:00")).replace(tzinfo=None)
        except ValueError:
            raise HTTPException(400, "expires_at 必须是 ISO 8601 时间")
        if expires_at <= datetime.now():
            raise HTTPException(400, "expires_at 必须晚于当前时间")
    row, raw = service_tokens.create_token(db, project_id, str(body.get("name") or "CI"),
                                           body.get("scopes"), expires_at, user["username"])
    return {**service_tokens.token_dict(row), "token": raw,
            "message": "明文 token 仅本次返回，请立即保存"}


@router.get("/ci/service-tokens")
def list_service_tokens(project_id: str, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("project", "r"))):
    project_id = _id(project_id, "project_id")
    api_assets.require_project(db, project_id, user=user)
    rows = db.query(m.ServiceToken).filter_by(project_id=project_id).order_by(m.ServiceToken.id.desc()).all()
    return {"items": [service_tokens.token_dict(x) for x in rows], "total": len(rows)}


@router.post("/ci/service-tokens/{token_id}/revoke")
def revoke_service_token(token_id: str, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("project", "w"))):
    token_id = _id(token_id, "token_id")
    row = db.get(m.ServiceToken, token_id)
    if row is None:
        raise HTTPException(404, "Token 不存在")
    api_assets.require_project(db, row.project_id, write=True, user=user)
    if user.get("role") != "admin":
        member = db.query(m.ProjectMember).filter_by(project_id=row.project_id,
                                                      username=user["username"]).first()
        if member is None or member.member_role != "owner":
            raise HTTPException(403, "仅项目 owner 或 admin 可吊销 Service Token")
    row.revoked_at = datetime.now()
    db.commit()
    return service_tokens.token_dict(row)


@router.post("/ci/trigger", status_code=202)
def trigger_ci(body: dict, db: Session = Depends(get_session),
               token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:trigger"))):
    try:
        project_id = ci_runner.strict_id(body.get("project_id"), "project_id")
        service_tokens.enforce_project(token, project_id)
        service_tokens.enforce_scope(token, "ci:trigger")
        run, created = ci_runner.create_ci_run(db, project_id=project_id, payload=body, token=token)
    except ci_runner.CiProtocolError as exc:
        raise HTTPException(exc.status_code, {"code": exc.reason_code, "message": exc.message})
    items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).all()
    return {**ci_runner.ci_run_dict(run, items), "created": created,
            "replayed": not created}


@router.get("/ci/runs/{ci_run_id}")
def get_ci_run(ci_run_id: str,
               token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:read")),
               db: Session = Depends(get_session)):
    ci_run_id = _id(ci_run_id, "ci_run_id")
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
    service_tokens.enforce_project(token, run.project_id)
    service_tokens.enforce_scope(token, "ci:read")
    items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).order_by(m.CiRunItem.id).all()
    return ci_runner.ci_run_dict(run, items)


@router.get("/ci/runs/{ci_run_id}/attempts")
def list_ci_attempts(ci_run_id: str,
                     token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:read")),
                     db: Session = Depends(get_session)):
    ci_run_id = _id(ci_run_id, "ci_run_id")
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
    service_tokens.enforce_project(token, run.project_id)
    rows = db.query(m.CiRunAttempt).filter_by(ci_run_id=run.id).order_by(
        m.CiRunAttempt.ci_run_item_id, m.CiRunAttempt.attempt).all()
    return {"items": [{"id": x.id, "ci_run_item_id": x.ci_run_item_id,
                       "attempt": x.attempt, "run_id": x.run_id, "status": x.status,
                       "category": x.category, "retryable": x.retryable,
                       "reason": x.reason, "result": x.result or {},
                       "started_at": x.started_at.isoformat() if x.started_at else None,
                       "finished_at": x.finished_at.isoformat() if x.finished_at else None}
                      for x in rows], "total": len(rows)}


@router.get("/ci/runs/{ci_run_id}/junit")
def download_ci_junit(ci_run_id: str,
                      token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                      db: Session = Depends(get_session)):
    ci_run_id = _id(ci_run_id, "ci_run_id")
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
    service_tokens.enforce_project(token, run.project_id)
    service_tokens.enforce_scope(token, "ci:report")
    items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).order_by(m.CiRunItem.id).all()
    assets = {x.id: x for x in ci_reports.ci_asset_runs(db, run)}
    content = ci_reports.build_junit(run, items, assets)
    return Response(content=content, media_type="application/xml; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="ci-run-{run.id}.xml"'})


@router.get("/ci/runs/{ci_run_id}/report", response_class=HTMLResponse)
def download_ci_report(ci_run_id: str,
                       token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                       db: Session = Depends(get_session)):
    ci_run_id = _id(ci_run_id, "ci_run_id")
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
    service_tokens.enforce_project(token, run.project_id)
    service_tokens.enforce_scope(token, "ci:report")
    items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).order_by(m.CiRunItem.id).all()
    data = ci_runner.ci_run_dict(run, items)
    return HTMLResponse(ci_reports.report_html(run, data))


@router.get("/ci/asset-runs/{run_id}/report", response_class=HTMLResponse)
def download_ci_asset_run_report(run_id: str,
                                token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                                db: Session = Depends(get_session)):
    numeric_id = _id(run_id, "run_id")
    run = db.get(m.AssetRun, numeric_id)
    if run is None:
        raise HTTPException(404, {"code": "run_not_found", "message": "运行不存在"})
    service_tokens.enforce_project(token, run.project_id)
    service_tokens.enforce_scope(token, "ci:report")
    from .evidence import build_report_html
    return HTMLResponse(build_report_html(run), headers={
        "Content-Disposition": f'inline; filename="asset-run-{run.id}.html"'})


@router.get("/ci/tasks/{task_id}/report", response_class=HTMLResponse)
def download_ci_task_report(task_id: str,
                            token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                            db: Session = Depends(get_session)):
    """统一状态中的 task 报告链接；只返回该 Token 同项目的任务证据。"""
    numeric_id = _id(task_id, "task_id")
    task = db.get(m.Task, numeric_id)
    if task is None:
        raise HTTPException(404, {"code": "task_not_found", "message": "任务不存在"})
    service_tokens.enforce_project(token, task.project_id)
    service_tokens.enforce_scope(token, "ci:report")
    runs = db.query(m.AssetRun).filter_by(
        task_id=task.id, project_id=task.project_id).order_by(m.AssetRun.id).all()
    sections = []
    for run in runs:
        from .evidence import build_report_html
        document = build_report_html(run)
        # 每个 AssetRun 的报告均为完整 HTML；嵌入独立 section，避免多个 <html> 拼接。
        body = document.split("<body", 1)[-1]
        body = body.split(">", 1)[-1] if ">" in body else document
        body = body.rsplit("</body>", 1)[0]
        sections.append(f'<section class="asset-run"><h2>AssetRun #{run.id} · '
                        f'{html.escape(str(run.target_type))}#'
                        f'{int(run.target_id or 0)}</h2>{body}</section>')
    if not sections:
        sections.append("<p>该任务暂无 AssetRun 报告。</p>")
    return HTMLResponse("<!doctype html><html lang=\"zh-CN\"><meta charset=\"utf-8\">"
                        f"<title>Task {task.id} report</title><body><h1>Task #{task.id}</h1>"
                        f"<p>project={int(task.project_id or 0)} status={html.escape(str(task.status))}</p>"
                        + "".join(sections) + "</body></html>")


@router.get("/ci/runs/{ci_run_id}/artifacts")
def list_ci_artifacts(ci_run_id: str,
                      token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:read")),
                      db: Session = Depends(get_session)):
    ci_run_id = _id(ci_run_id, "ci_run_id")
    run = db.get(m.CiRun, ci_run_id)
    if run is None:
        raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
    service_tokens.enforce_project(token, run.project_id)
    service_tokens.enforce_scope(token, "ci:read")
    result = []
    for asset in ci_reports.ci_asset_runs(db, run):
        run_artifacts.register_run_artifacts(db, asset)
        result.extend(run_artifacts.list_for_run(db, asset.id))
    return {"items": result, "total": len(result)}


@router.get("/ci/artifacts/{artifact_id}/download")
def download_ci_artifact(artifact_id: str,
                         token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                         db: Session = Depends(get_session)):
    artifact_id = _id(artifact_id, "artifact_id")
    row, path = run_artifacts.get_artifact_for_project(db, artifact_id, token.project_id)
    service_tokens.enforce_scope(token, "ci:report")
    return FileResponse(path, media_type=row.content_type, filename=row.filename)


@router.post("/ci/feedback")
def post_ci_feedback(body: dict,
                     token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:report")),
                     db: Session = Depends(get_session)):
    from ci import feedback as ci_feedback
    from ci.github_feedback import (GithubFeedbackError, comment_body, upsert_pr_comment)
    ref_type = str(body.get("ref_type") or "ci")
    raw_ref_id = body.get("ref_id") or body.get("ci_run_id") or body.get("task_id") or 0
    ref_id = _id(raw_ref_id, "ref_id")
    if ref_type == "ci":
        obj = db.get(m.CiRun, ref_id)
        if obj is None:
            raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
        service_tokens.enforce_project(token, obj.project_id)
        pr_number = obj.pr_number
        repo = obj.repo
        commit = obj.target_commit or obj.commit
        base = str(body.get("base_url") or "").rstrip("/")
        report_url = f"{base}/api/ci/runs/{obj.id}/report" if base else f"/api/ci/runs/{obj.id}/report"
        markdown = ci_feedback.build_ci_run_comment(db, obj, report_url)
    elif ref_type == "task":
        obj = db.get(m.Task, ref_id)
        if obj is None:
            raise HTTPException(404, {"code": "task_not_found", "message": "任务不存在"})
        service_tokens.enforce_project(token, obj.project_id)
        meta = obj.meta or {}
        pr_number = meta.get("pr_number")
        repo = meta.get("repo") or (obj.repo.name if obj.repo else "")
        commit = meta.get("target_commit") or meta.get("commit") or ""
        report_url = str(body.get("report_url") or f"/api/ci/feedback/{obj.id}/pr-comment")
        markdown = ci_feedback.build_pr_comment(db, obj.id)
    else:
        raise HTTPException(400, {"code": "invalid_ref_type", "message": "ref_type 仅支持 ci/task"})
    if pr_number not in (None, ""):
        pr_number = _id(pr_number, "pr_number")
    service_tokens.enforce_scope(token, "ci:report")
    if not pr_number or not repo:
        raise HTTPException(422, {"code": "pr_metadata_missing",
                                  "message": "该运行没有可信的 repo/pr_number，不能回写 PR"})
    if body.get("repo") and str(body["repo"]) != repo:
        raise HTTPException(400, {"code": "repo_mismatch", "message": "repo 与运行快照不一致"})
    full_body = comment_body(markdown, repo=repo, pr_number=int(pr_number), task_id=ref_id,
                             report_url=report_url, target_commit=commit)
    if body.get("dry_run") is True:
        return {"dry_run": True, "repo": repo, "pr_number": pr_number, "content": full_body}
    try:
        # API base 仅来自服务端 GITHUB_API_URL，避免把 GitHub token 转发到调用方指定主机。
        result = upsert_pr_comment(repo, int(pr_number), full_body)
    except GithubFeedbackError as exc:
        raise HTTPException(exc.status_code, {"code": exc.reason_code, "message": str(exc)})
    return {"ok": True, **result}


@router.get("/ci/unified-status")
def unified_status(ref_type: str = Query(...), ref_id: str = Query(...),
                   token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:read")),
                   db: Session = Depends(get_session)):
    ref_id = _id(ref_id, "ref_id")
    if ref_type == "run":
        obj = db.get(m.AssetRun, ref_id)
        if obj is None:
            raise HTTPException(404, {"code": "run_not_found", "message": "运行不存在"})
        service_tokens.enforce_project(token, obj.project_id)
        service_tokens.enforce_scope(token, "ci:read")
        data = ci_reports.unified_asset_dict(db, obj)
    elif ref_type == "task":
        obj = db.get(m.Task, ref_id)
        if obj is None:
            raise HTTPException(404, {"code": "task_not_found", "message": "任务不存在"})
        service_tokens.enforce_project(token, obj.project_id)
        service_tokens.enforce_scope(token, "ci:read")
        data = ci_reports.unified_task_dict(obj)
    elif ref_type == "ci":
        run = db.get(m.CiRun, ref_id)
        if run is None:
            raise HTTPException(404, {"code": "ci_run_not_found", "message": "CI 批次不存在"})
        service_tokens.enforce_project(token, run.project_id)
        service_tokens.enforce_scope(token, "ci:read")
        items = db.query(m.CiRunItem).filter_by(ci_run_id=run.id).all()
        data = ci_runner.ci_run_dict(run, items)
    else:
        raise HTTPException(400, {"code": "invalid_ref_type", "message": "ref_type 仅支持 ci/run/task"})
    return data


@router.get("/ci/runs")
def list_ci_runs(project_id: str = Query(...), limit: int = Query(50, ge=1, le=200),
                 token: m.ServiceToken = Depends(service_tokens.require_ci_scope("ci:read")),
                 db: Session = Depends(get_session)):
    project_id = _id(project_id, "project_id")
    service_tokens.enforce_project(token, project_id)
    service_tokens.enforce_scope(token, "ci:read")
    rows = db.query(m.CiRun).filter_by(project_id=project_id).order_by(m.CiRun.id.desc()).limit(limit).all()
    return {"items": [ci_runner.ci_run_dict(x) for x in rows], "total": len(rows)}


@router.get("/ci/audit-logs")
def list_ci_audit(project_id: str, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("project", "r"))):
    project_id = _id(project_id, "project_id")
    api_assets.require_project(db, project_id, user=user)
    rows = db.query(m.CiAuditLog).filter_by(project_id=project_id).order_by(m.CiAuditLog.id.desc()).limit(200).all()
    return {"items": [{"id": x.id, "token_id": x.token_id, "action": x.action,
                       "result": x.result, "reason_code": x.reason_code,
                       "ci_run_id": x.ci_run_id, "detail": x.detail or {},
                       "created_at": x.created_at.isoformat() if x.created_at else None}
                      for x in rows]}
