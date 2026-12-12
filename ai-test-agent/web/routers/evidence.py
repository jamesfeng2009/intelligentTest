"""标准化运行报告（Shard C · 证据）。

只读 asset_runs（证据由 B/D 写入 steps 字段），提供：
- GET /api/asset-runs           列表（按 project/status/target_type 过滤，倒序）
- GET /api/asset-runs/{id}      详情（含 steps 证据数组）
- GET /api/asset-runs/{id}/report  单文件离线报告（自包含 HTML，截图内联 base64）

步骤证据约定（B/D 写入 steps）：
    steps = [{name, status(passed/failed), logs:[], screenshot, video?, gif?,
              duration_ms, error}]
"""
from __future__ import annotations

import base64
import html
from datetime import datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import FileResponse
from sqlalchemy.orm import Session

from ..db import get_session
from .. import models as m
from ..storage import create_storage
from .auth import require_role

router = APIRouter()

# run 结束态（成功 / 失败 / 跳过等终态）；通知层据此判定任务成败
SUCCESS_STATUSES = {"success", "passed", "done", "ok", "completed"}
FAILURE_STATUSES = {"failed", "error", "failure", "timeout", "aborted"}
FINAL_STATUSES = SUCCESS_STATUSES | FAILURE_STATUSES

_storage = create_storage()

# 离线报告内嵌二进制大小上限（截图通常很小；视频/GIF 超过此值回退为 /storage 链接）
_INLINE_MAX_BYTES = 3 * 1024 * 1024


def _run_dict(r: m.AssetRun) -> dict:
    return {
        "id": r.id,
        "project_id": r.project_id,
        "target_type": r.target_type,
        "target_id": r.target_id,
        "engine": r.engine,
        "browser": r.browser,
        "status": r.status,
        "total": r.total,
        "passed": r.passed,
        "failed": r.failed,
        "error": getattr(r, "error", 0) or 0,
        "timeout": getattr(r, "timeout", 0) or 0,
        "skipped": getattr(r, "skipped", 0) or 0,
        "blocked": getattr(r, "blocked", 0) or 0,
        "passed_rate": getattr(r, "passed_rate", 0.0) or 0.0,
        "gate": getattr(r, "gate", None) or {},
        "context": getattr(r, "context", None) or {},
        "task_id": getattr(r, "task_id", None),
        "duration_ms": getattr(r, "duration_ms", 0) or 0,
        "steps": r.steps or [],
        "summary": r.summary or "",
        "trigger_type": r.trigger_type,
        "trigger_by": r.trigger_by,
        "started_at": r.started_at.isoformat() if r.started_at else None,
        "finished_at": r.finished_at.isoformat() if r.finished_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _normalize_key(path: str) -> str:
    """/storage/xxx 或 xxx 统一归一化为存储 key（去掉前导 /storage/）。"""
    if not path:
        return ""
    if path.startswith("/storage/"):
        return path[len("/storage/"):]
    return path.lstrip("/")


def _inline_media(path: str, mime: str, run_id: int | None = None) -> str:
    """把存储里的图片/视频转成自包含 HTML（base64 data URI）。

    文件不存在或超过体积上限时，回退为按 run 授权的下载链接。
    """
    key = _normalize_key(path)
    if not key:
        return ""
    fallback = (f"/api/asset-runs/{run_id}/media?key={html.escape(key, quote=True)}"
                if run_id is not None else "")
    try:
        data = _storage.get(key)
    except Exception:  # noqa: BLE001
        data = None
    if data is None:
        return f'<a class="ext" href="{fallback}">文件缺失，点击尝试打开</a>' if fallback else ""
    if len(data) > _INLINE_MAX_BYTES:
        return f'<a class="ext" href="{fallback}">文件较大，点此在线查看</a>' if fallback else ""
    b64 = base64.b64encode(data).decode("ascii")
    return f'data:{mime};base64,{b64}'


def _fmt_dt(s: str | None) -> str:
    return s or "—"


def build_report_html(run: m.AssetRun) -> str:
    """生成单文件、自包含的离线运行报告 HTML（内联样式 + 截图 base64）。"""
    steps = run.steps or []
    task_event = "success" if run.status in SUCCESS_STATUSES else (
        "failure" if run.status in FAILURE_STATUSES else run.status)
    event_label = {"success": "成功", "failure": "失败"}.get(task_event, task_event)
    banner_color = "#065f46" if task_event == "success" else "#991b1b"
    banner_bg = "#d1fae5" if task_event == "success" else "#fee2e2"

    started = run.started_at.isoformat() if run.started_at else ""
    finished = run.finished_at.isoformat() if run.finished_at else ""
    duration = "—"
    if run.started_at and run.finished_at:
        secs = (run.finished_at - run.started_at).total_seconds()
        duration = f"{secs:.1f}s"

    rows_html = []
    for i, st in enumerate(steps, 1):
        name = html.escape(str(st.get("name") or f"步骤 {i}"))
        st_status = str(st.get("status") or "")
        ok = st_status == "passed"
        cls = "step pass" if ok else "step fail"
        badge = "✓ 通过" if ok else "✗ 失败"
        badge_cls = "spass" if ok else "sfail"
        dur = st.get("duration_ms")
        dur_txt = f"{float(dur)/1000:.1f}s" if dur not in (None, "") else "—"
        error = html.escape(str(st.get("error") or ""))
        logs = st.get("logs") or []
        logs_txt = html.escape("\n".join(str(x) for x in logs)) if logs else ""

        shots = []
        shot = st.get("screenshot")
        if shot:
            uri = _inline_media(shot, "image/png", run.id)
            shots.append(f'<img class="shot" src="{uri}" alt="截图">')
        gif = st.get("gif")
        if gif:
            uri = _inline_media(gif, "image/gif", run.id)
            shots.append(f'<img class="shot" src="{uri}" alt="GIF">')
        video = st.get("video")
        if video:
            uri = _inline_media(video, "video/mp4", run.id)
            if uri.startswith("data:"):
                shots.append(f'<video class="shot" src="{uri}" controls></video>')
            else:
                shots.append(uri)

        error_html = f'<div class="err">{error}</div>' if error else ""
        logs_html = (f'<details class="logs"><summary>日志（{len(logs)} 行）</summary>'
                     f'<pre>{logs_txt}</pre></details>') if logs_txt else ""

        rows_html.append(f"""
        <div class="{cls}">
          <div class="step-head">
            <span class="idx">#{i}</span>
            <span class="sname">{name}</span>
            <span class="badge {badge_cls}">{badge}</span>
            <span class="dur">{dur_txt}</span>
          </div>
          {error_html}
          {logs_html}
          {''.join(shots)}
        </div>""")

    steps_block = "".join(rows_html) or '<p class="muted">本运行暂无步骤证据。</p>'

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>运行报告 #{run.id}</title>
<style>
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,"PingFang SC","Microsoft YaHei",Segoe UI,sans-serif; margin:0; background:#f8fafc; color:#1f2937; }}
  .wrap {{ max-width:900px; margin:0 auto; padding:24px; }}
  h1 {{ font-size:20px; margin:0 0 4px; }}
  .meta {{ color:#64748b; font-size:13px; margin-bottom:16px; }}
  .banner {{ background:{banner_bg}; color:{banner_color}; padding:14px 18px; border-radius:10px; font-weight:600; margin-bottom:18px; }}
  .kv {{ display:flex; flex-wrap:wrap; gap:8px 24px; background:#fff; border:1px solid #e5e7eb; border-radius:10px; padding:14px 18px; margin-bottom:18px; font-size:13px; }}
  .kv b {{ color:#0f766e; }}
  .step {{ background:#fff; border:1px solid #e5e7eb; border-left:4px solid #10b981; border-radius:10px; padding:12px 16px; margin-bottom:12px; }}
  .step.fail {{ border-left-color:#dc2626; }}
  .step-head {{ display:flex; align-items:center; gap:10px; font-size:14px; }}
  .idx {{ color:#94a3b8; font-family:ui-monospace,Menlo,monospace; }}
  .sname {{ font-weight:600; flex:1; }}
  .badge {{ font-size:12px; padding:2px 10px; border-radius:999px; }}
  .spass {{ background:#d1fae5; color:#065f46; }}
  .sfail {{ background:#fee2e2; color:#991b1b; }}
  .dur {{ color:#64748b; font-size:12px; }}
  .err {{ color:#991b1b; background:#fff1f2; padding:8px 10px; border-radius:6px; font-size:12px; margin-top:8px; white-space:pre-wrap; word-break:break-all; }}
  .logs {{ margin-top:8px; font-size:12px; }}
  .logs pre {{ background:#0f172a; color:#e2e8f0; padding:10px; border-radius:6px; overflow:auto; max-height:260px; white-space:pre-wrap; word-break:break-all; }}
  .shot {{ max-width:100%; border:1px solid #e5e7eb; border-radius:8px; margin-top:10px; display:block; }}
  .ext {{ display:inline-block; margin-top:10px; color:#0f766e; font-size:13px; }}
  .muted {{ color:#94a3b8; }}
  .summary {{ background:#fff; border:1px solid #e5e7eb; border-radius:10px; padding:14px 18px; font-size:13px; white-space:pre-wrap; margin-bottom:18px; }}
</style></head>
<body><div class="wrap">
  <h1>运行报告 #{run.id}</h1>
  <div class="meta">生成时间：{datetime.now().strftime("%Y-%m-%d %H:%M:%S")} · 引擎 {html.escape(run.engine or '—')} · 浏览器 {html.escape(run.browser or '—')}</div>
  <div class="banner">本次运行{event_label} · 通过 {run.passed}/{run.total} · 失败 {run.failed}</div>
  <div class="kv">
    <span>目标：<b>{html.escape(run.target_type)} #{run.target_id}</b></span>
    <span>触发：<b>{html.escape(run.trigger_type or 'manual')}</b></span>
    <span>开始：<b>{html.escape(started)}</b></span>
    <span>结束：<b>{html.escape(finished)}</b></span>
    <span>耗时：<b>{duration}</b></span>
  </div>
  {f'<div class="summary">{html.escape(run.summary or "")}</div>' if run.summary else ''}
  <h3 style="font-size:15px;margin:18px 0 10px">步骤证据时间线（{len(steps)} 步）</h3>
  {steps_block}
  <p class="muted" style="margin-top:24px">— 本报告为离线自包含文件，截图已内嵌 · AI 测试智能体平台 —</p>
</div></body></html>"""


@router.get("/asset-runs")
def list_runs(project_id: int | None = None, status: str | None = None,
              target_type: str | None = None, target_id: int | None = None,
              task_id: int | None = None, limit: int = 200,
              db: Session = Depends(get_session),
              user: dict = Depends(require_role("report", "r"))):
    from .. import api_assets
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        allowed = [project_id]
    query = db.query(m.AssetRun).filter(m.AssetRun.project_id.in_(allowed or [-1])).order_by(m.AssetRun.id.desc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    if status:
        query = query.filter_by(status=status)
    if target_type:
        query = query.filter_by(target_type=target_type)
    if target_id:
        query = query.filter_by(target_id=target_id)
    if task_id:
        query = query.filter_by(task_id=task_id)
    return [_run_dict(r) for r in query.limit(min(int(limit), 1000)).all()]


@router.get("/asset-runs/{run_id}")
def get_run(run_id: int, db: Session = Depends(get_session),
            user: dict = Depends(require_role("report", "r"))):
    r = db.get(m.AssetRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    from .. import api_assets
    api_assets.get_project(db, r.project_id, user=user)
    return _run_dict(r)


@router.get("/asset-runs/{run_id}/media")
def download_run_media(run_id: int, key: str, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("report", "r"))):
    from .. import api_assets, artifacts as run_artifacts
    r = db.get(m.AssetRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    api_assets.get_project(db, r.project_id, user=user)
    normalized = _normalize_key(key)
    if not normalized or normalized.startswith("/") or "\x00" in normalized or ".." in Path(normalized).parts:
        raise HTTPException(404, {"code": "media_not_found", "message": "证据不存在"})
    allowed = set()
    for step in r.steps or []:
        if isinstance(step, dict):
            for field in ("screenshot", "video", "gif", "trace"):
                if step.get(field):
                    allowed.add(_normalize_key(str(step[field])))
    run_artifacts.register_run_artifacts(db, r)
    rows = db.query(m.RunArtifact).filter_by(run_id=run_id).all()
    allowed.update(_normalize_key(x.storage_path or "") for x in rows)
    if normalized not in allowed:
        raise HTTPException(404, {"code": "media_not_found", "message": "证据不属于该运行"})
    row = next((x for x in rows if _normalize_key(x.storage_path or "") == normalized), None)
    if row is None:
        raise HTTPException(404, {"code": "artifact_missing", "message": "产物未登记"})
    _, path = run_artifacts.get_artifact_for_project(db, row.id, r.project_id)
    return FileResponse(path, media_type=row.content_type or "application/octet-stream",
                        filename=row.filename)


@router.get("/asset-runs/{run_id}/artifacts")
def list_run_artifacts(run_id: int, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("report", "r"))):
    from .. import api_assets, artifacts as run_artifacts
    r = db.get(m.AssetRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    api_assets.get_project(db, r.project_id, user=user)
    run_artifacts.register_run_artifacts(db, r)
    return {"run_id": run_id, "items": run_artifacts.list_for_run(db, run_id),
            "total": len(run_artifacts.list_for_run(db, run_id))}


@router.get("/asset-artifacts/{artifact_id}/download")
def download_run_artifact(artifact_id: int, db: Session = Depends(get_session),
                           user: dict = Depends(require_role("report", "r"))):
    from .. import api_assets, artifacts as run_artifacts
    row = db.get(m.RunArtifact, artifact_id)
    if row is None:
        raise HTTPException(404, {"code": "artifact_not_found", "message": "产物不存在"})
    api_assets.get_project(db, row.project_id, user=user)
    row, path = run_artifacts.get_artifact_for_project(db, artifact_id, row.project_id)
    return FileResponse(path, media_type=row.content_type, filename=row.filename)


@router.get("/asset-runs/{run_id}/report")
def download_report(run_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("report", "r"))):
    r = db.get(m.AssetRun, run_id)
    if r is None:
        raise HTTPException(404, "运行记录不存在")
    from .. import api_assets
    api_assets.get_project(db, r.project_id, user=user)
    html_body = build_report_html(r)
    return Response(
        content=html_body,
        media_type="text/html; charset=utf-8",
        headers={"Content-Disposition": f'inline; filename="asset-run-{run_id}.html"'},
    )
