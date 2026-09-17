"""定时任务调度（Shard C · 调度）。

- CRUD /api/schedules：target_type ∈ {ui_suite, ui_case, api_case, api_suite, script}，
  cron 为标准 5 字段（分 时 日 月 周）。
- 模块 import 时自启 daemon 线程（60s tick）：到点则通过 HTTP 回调本机 FastAPI 的 run
  接口触发目标运行；该 daemon 同时负责"刚结束且未通知"运行的通知派发轮询
  （见 notify.evaluate_and_dispatch）。
- 自实现最小 cron 解析（5 字段，支持 * , - /），避免引入 croniter 重依赖。

禁止改动 app.py / queue.py；本模块用模块级 _SCHEDULER_STARTED 开关防重复启动。
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import datetime, timedelta

import requests
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import SessionLocal, get_session
from .. import models as m
from .auth import require_role

router = APIRouter()
log = logging.getLogger("uvicorn.error")

VALID_TARGET_TYPES = {"ui_suite", "ui_case", "api_case", "api_suite", "script"}

# target_type → 本机 run 接口路径模板（由 B/D 提供；404 时降级不崩）
_RUN_PATH = {
    "ui_suite": "/api/ui-suites/{id}/run",
    "ui_case": "/api/ui-cases/{id}/run",
    "api_case": "/api/api-cases/{id}/run",
    "api_suite": "/api/api-suites/{id}/run",
    "script": "/api/scripts/{id}/run",
}


# --------------------------- 最小 cron 解析（5 字段） ---------------------------
def _parse_field(expr: str, lo: int, hi: int) -> tuple[set[int], bool]:
    """把单个 cron 字段解析为允许值集合。返回 (集合, 是否为'非*'受限)。"""
    expr = (expr or "*").strip()
    restricted = expr != "*"
    out: set[int] = set()
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        base = part
        if "/" in part:
            base, step_s = part.split("/", 1)
            step = max(1, int(step_s))
        if base == "*":
            start, end = lo, hi
        elif "-" in base:
            a, b = base.split("-", 1)
            start, end = int(a), int(b)
        else:
            start = end = int(base)
        for v in range(start, end + 1, step):
            if lo <= v <= hi:
                out.add(v)
    return out, restricted


def compute_next_run(cron_expr: str, after: datetime) -> datetime | None:
    """计算 after 之后（不含 after 本身）下一次命中 cron 的时间，按分钟取整。

    标准语义：日(日/月) 与 周 均为受限值时，二者满足其一即命中（OR）；
    否则需同时满足（AND）。
    """
    parts = (cron_expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron 需 5 个字段，实际 {len(parts)} 个")
    m_set, _ = _parse_field(parts[0], 0, 59)
    h_set, _ = _parse_field(parts[1], 0, 23)
    dom_set, dom_restricted = _parse_field(parts[2], 1, 31)
    mo_set, _ = _parse_field(parts[3], 1, 12)
    dow_set, dow_restricted = _parse_field(parts[4], 0, 6)  # 0=周日..6=周六

    cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # 最多向前扫约 2 年，防止非法 cron 死循环
    for _ in range(366 * 1440 * 2):
        if cur.month in mo_set:
            # Python weekday: Mon=0..Sun=6；cron dow: Sun=0..Sat=6
            cron_dow = (cur.weekday() + 1) % 7
            if dom_restricted and dow_restricted:
                day_ok = (cur.day in dom_set) or (cron_dow in dow_set)
            else:
                day_ok = (cur.day in dom_set) and (cron_dow in dow_set)
            if day_ok and cur.hour in h_set and cur.minute in m_set:
                return cur
        cur += timedelta(minutes=1)
    return None


def preview_next_runs(cron_expr: str, count: int = 5) -> list[str]:
    """解析 cron，返回 after=now 之后 count 次执行时间（ISO 字符串）。"""
    out: list[str] = []
    cur = datetime.now()
    for _ in range(count):
        nxt = compute_next_run(cron_expr, cur)
        if nxt is None:
            break
        out.append(nxt.isoformat())
        cur = nxt
    return out


def _validate_cron(cron_expr: str) -> None:
    try:
        parts = cron_expr.split()
        if len(parts) != 5:
            raise ValueError("需 5 字段")
        compute_next_run(cron_expr, datetime.now())
    except Exception as e:  # noqa: BLE001
        raise HTTPException(400, f"cron 表达式无效：{e}")


# --------------------------- 触发目标运行（HTTP 回调本机） ---------------------------
def _self_url() -> str:
    return os.environ.get("AI_TEST_SELF_URL", "http://127.0.0.1:8000").rstrip("/")


def trigger_schedule(sched: m.Schedule) -> dict:
    """到点触发一次目标运行：HTTP POST 本机 run 接口。失败/404 仅记录，不抛异常。"""
    path_tpl = _RUN_PATH.get(sched.target_type)
    if path_tpl is None:
        log.warning("schedule #%s 未知 target_type=%s", sched.id, sched.target_type)
        return {"ok": False, "reason": "unknown_target_type"}
    url = _self_url() + path_tpl.format(id=sched.target_id)
    # 内部管理员 token：run 接口鉴权由 B/D 决定，admin 角色满足全部 require_role
    from .auth import issue_token
    try:
        token = issue_token("admin")
    except Exception:  # noqa: BLE001  # 演示账号缺失时不带 token，仍尝试触发
        token = None
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = requests.post(
            url, json={"trigger_type": "schedule", "schedule_id": sched.id},
            headers=headers, timeout=15,
        )
        if resp.status_code == 404:
            log.warning("schedule #%s 目标暂未就绪（404）: %s", sched.id, url)
            return {"ok": False, "reason": "target_not_ready", "url": url}
        if resp.status_code >= 400:
            log.warning("schedule #%s 触发失败 HTTP %s: %s", sched.id, resp.status_code, resp.text[:200])
            return {"ok": False, "reason": f"http_{resp.status_code}", "url": url}
        return {"ok": True, "url": url}
    except Exception as e:  # noqa: BLE001
        log.warning("schedule #%s 触发异常: %s", sched.id, e)
        return {"ok": False, "reason": f"request_error:{e}", "url": url}


# --------------------------- CRUD ---------------------------
def _dict(s: m.Schedule) -> dict:
    return {
        "id": s.id,
        "project_id": s.project_id,
        "name": s.name,
        "target_type": s.target_type,
        "target_id": s.target_id,
        "cron": s.cron,
        "enabled": s.enabled,
        "last_run_at": s.last_run_at.isoformat() if s.last_run_at else None,
        "next_run_at": s.next_run_at.isoformat() if s.next_run_at else None,
        "created_at": s.created_at.isoformat() if s.created_at else None,
    }


@router.get("/schedules")
def list_schedules(project_id: int | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "r"))):
    q = db.query(m.Schedule).order_by(m.Schedule.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    return [_dict(s) for s in q.all()]


@router.post("/schedules", status_code=201)
def create_schedule(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    project_id = int(body.get("project_id") or 0)
    if db.get(m.Project, project_id) is None:
        raise HTTPException(404, "项目不存在")
    name = str(body.get("name") or "").strip()
    target_type = str(body.get("target_type") or "")
    target_id = int(body.get("target_id") or 0)
    cron_expr = str(body.get("cron") or "").strip()
    if not name:
        raise HTTPException(400, "名称必填")
    if target_type not in VALID_TARGET_TYPES:
        raise HTTPException(400, f"target_type 必须是 {sorted(VALID_TARGET_TYPES)} 之一")
    if target_id <= 0:
        raise HTTPException(400, "target_id 必须 > 0")
    _validate_cron(cron_expr)
    s = m.Schedule(
        project_id=project_id, name=name, target_type=target_type, target_id=target_id,
        cron=cron_expr, enabled=bool(body.get("enabled", True)),
        next_run_at=compute_next_run(cron_expr, datetime.now()),
    )
    db.add(s)
    db.commit()
    db.refresh(s)
    return _dict(s)


@router.put("/schedules/{sched_id}")
def update_schedule(sched_id: int, body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    if "name" in body:
        s.name = str(body["name"]).strip() or s.name
    if "target_type" in body:
        if body["target_type"] not in VALID_TARGET_TYPES:
            raise HTTPException(400, "target_type 非法")
        s.target_type = body["target_type"]
    if "target_id" in body:
        s.target_id = int(body["target_id"] or 0)
    if "cron" in body:
        cron_expr = str(body["cron"] or "").strip()
        _validate_cron(cron_expr)
        s.cron = cron_expr
    if "enabled" in body:
        s.enabled = bool(body["enabled"])
    # cron 或启停变化后重算 next_run_at
    s.next_run_at = compute_next_run(s.cron, datetime.now())
    db.commit()
    db.refresh(s)
    return _dict(s)


@router.delete("/schedules/{sched_id}", status_code=204)
def delete_schedule(sched_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    db.delete(s)
    db.commit()


@router.post("/schedules/{sched_id}/run")
def run_now(sched_id: int, db: Session = Depends(get_session),
            user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    res = trigger_schedule(s)
    s.last_run_at = datetime.now()
    s.next_run_at = compute_next_run(s.cron, datetime.now())
    db.commit()
    return res


@router.get("/schedules/cron-preview")
def cron_preview(cron: str, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    _validate_cron(cron)
    return {"cron": cron, "next": preview_next_runs(cron, 5)}


# --------------------------- daemon 线程（cron tick + 通知轮询） ---------------------------
_SCHEDULER_STARTED = False
_SCHEDULER_LOCK = threading.Lock()
TICK_INTERVAL = int(os.environ.get("AI_TEST_SCHEDULER_TICK", "60"))


def tick_once() -> None:
    """单轮调度：1) 触发到期 schedule；2) 轮询刚结束未通知的 run。"""
    db = SessionLocal()
    try:
        now = datetime.now()
        # 1) 到期 schedule
        for sched in db.query(m.Schedule).filter_by(enabled=True).all():
            if sched.next_run_at is None:
                sched.next_run_at = compute_next_run(sched.cron, now)
                continue
            if sched.next_run_at <= now:
                trigger_schedule(sched)
                sched.last_run_at = now
                sched.next_run_at = compute_next_run(sched.cron, now)
        db.commit()
        # 2) 通知派发轮询（B/D 写完 run 后无需改动，靠这里兜底）
        try:
            from .notify import poll_pending_notifications
            poll_pending_notifications(db)
        except Exception as e:  # noqa: BLE001
            log.warning("notify poll failed: %s", e)
    finally:
        db.close()


def _daemon() -> None:
    while True:
        try:
            tick_once()
        except Exception as e:  # noqa: BLE001
            log.warning("scheduler tick failed: %s", e)
        time.sleep(TICK_INTERVAL)


def start_scheduler() -> bool:
    """幂等启动后台 daemon（模块 import 时调用）。返回是否本次新启动。"""
    global _SCHEDULER_STARTED
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        if os.environ.get("AI_TEST_DISABLE_SCHEDULER") == "1":
            _SCHEDULER_STARTED = True  # 标记已处理，不真正起线程
            return False
        t = threading.Thread(target=_daemon, name="scheduler-daemon", daemon=True)
        t.start()
        _SCHEDULER_STARTED = True
        return True


# 模块 import 时自启（离线验证脚本可设 AI_TEST_DISABLE_SCHEDULER=1 关闭）
start_scheduler()
