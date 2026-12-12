"""定时任务调度：cron、项目权限、ScheduleRun 历史、租约与防重入。

设计边界：
- PostgreSQL：到期行锁 + 目标级事务 advisory lock + ``(schedule_id, dedupe_key)``
  唯一约束，允许多个调度实例。
- SQLite：只支持一个后台调度实例；启动时用文件锁拒绝第二个实例。显式调用
  ``tick_once`` 仍可用于隔离验收，但不声称支持 SQLite 多进程并发 tick。
- HTTP 只负责触发/关联真实运行；执行中通过 AssetRun 轮询，触发超时不等于测试失败。
- 调度策略保存在 ``Schedule.params``，历史保存在已有 ``ScheduleRun``，不重复建表。
"""
from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import math
import os
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Iterator

import requests
from fastapi import APIRouter, Body, Depends, HTTPException, Response
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import api_assets
from .. import models as m
from ..db import SessionLocal, engine, get_session
from ..execution import evaluate_gate, parse_quality_options, sanitize_error
from .auth import issue_token, require_role

_TRANSPORT = None  # 仅验收注入；生产为 None，走 requests 真实 HTTP。

router = APIRouter()
log = logging.getLogger("uvicorn.error")

VALID_TARGET_TYPES = {"ui_suite", "ui_case", "api_case", "api_suite", "script"}
ACTIVE_STATUSES = {"triggered", "running"}
WAITING_STATUSES = {"scheduled"}
FINAL_STATUSES = {"success", "failed", "error", "timeout", "skipped", "blocked",
                  "missed", "cancelled"}

# target_type → 本机 run 接口路径模板（由各资产路由提供）。
_RUN_PATH = {
    "ui_suite": "/api/ui-suites/{id}/run",
    "ui_case": "/api/ui-cases/{id}/run",
    "api_case": "/api/api-cases/{id}/run",
    "api_suite": "/api/api-suites/{id}/run",
    "script": "/api/scripts/{id}/run",
}
_EXECUTION_BODY_KEYS = (
    "environment_id", "base_url", "auth_id", "variables", "timeout_seconds",
    "min_pass_rate", "max_failed", "allow_skipped", "fail_fast", "force",
    "critical_names", "critical_case_ids", "critical_tags", "required_case_ids",
    "required_cases", "expected_cases", "gate_policy", "confirm_write_scope",
    "browser", "trace", "api_setup_case_ids",
)
_WORKERS: dict[int, threading.Thread] = {}
_WORKERS_LOCK = threading.Lock()
_WORKER_CLAIM = threading.local()
_SQLITE_TARGET_LOCK = threading.RLock()


class SchedulerSingleInstanceError(RuntimeError):
    """SQLite 上第二个后台调度器明确拒绝启动。"""

    code = "sqlite_single_scheduler"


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
    """计算 after 之后（不含 after 本身）下一次命中 cron 的时间，按分钟取整。"""
    parts = (cron_expr or "").split()
    if len(parts) != 5:
        raise ValueError(f"cron 需 5 个字段，实际 {len(parts)} 个")
    m_set, _ = _parse_field(parts[0], 0, 59)
    h_set, _ = _parse_field(parts[1], 0, 23)
    dom_set, dom_restricted = _parse_field(parts[2], 1, 31)
    mo_set, _ = _parse_field(parts[3], 1, 12)
    dow_set, dow_restricted = _parse_field(parts[4], 0, 6)  # 0=周日..6=周六

    cur = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
    # 最多向前扫约 2 年，防止非法 cron 死循环。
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


# --------------------------- 策略与通用工具 ---------------------------
def _now() -> datetime:
    return datetime.now()


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _params(sched: m.Schedule) -> dict:
    return dict(sched.params or {})


def _reentry_policy(sched: m.Schedule) -> str:
    p = _params(sched)
    value = str(p.get("reentry_policy") or p.get("trigger_policy") or "skip").lower()
    return "queue" if value == "queue" else "skip"


def _int_param(p: dict, key: str, default: int, minimum: int = 0) -> int:
    try:
        return max(minimum, int(p.get(key, default)))
    except (TypeError, ValueError):
        return default


def _float_param(p: dict, key: str, default: float, minimum: float = 0.0) -> float:
    try:
        return max(minimum, float(p.get(key, default)))
    except (TypeError, ValueError):
        return default


def _retry_policy(sched: m.Schedule) -> tuple[int, float, float]:
    p = _params(sched)
    nested = p.get("retry") if isinstance(p.get("retry"), dict) else {}
    try:
        default_attempts = int(nested.get("max_attempts", 3))
    except (TypeError, ValueError):
        default_attempts = 3
    attempts = _int_param(p, "max_attempts", default_attempts, 1)
    try:
        default_base = float(nested.get("backoff_seconds", 2))
    except (TypeError, ValueError):
        default_base = 2.0
    base = _float_param(p, "retry_backoff_seconds", default_base, 0.0)
    maximum = _float_param(p, "retry_max_backoff_seconds", 60.0, 0.0)
    return min(attempts, 10), base, maximum


def _trigger_timeout(sched: m.Schedule) -> float:
    return _float_param(_params(sched), "trigger_timeout_seconds",
                        float(os.environ.get("AI_TEST_SCHEDULE_TRIGGER_TIMEOUT", "30")), 0.1)


def _poll_interval(sched: m.Schedule) -> float:
    return _float_param(_params(sched), "poll_interval_seconds",
                        float(os.environ.get("AI_TEST_SCHEDULE_POLL_INTERVAL", "2")), 0.02)


def _lease_seconds(sched: m.Schedule) -> int:
    return _int_param(_params(sched), "lease_seconds",
                      int(os.environ.get("AI_TEST_SCHEDULE_LEASE_SECONDS", "120")), 5)


def _target_key(sched: m.Schedule) -> str:
    return f"schedule-target:{sched.project_id}:{sched.target_type}:{sched.target_id}"


def _due_key(schedule_id: int) -> str:
    return f"schedule-due:{schedule_id}"


def _is_pg() -> bool:
    return engine.dialect.name == "postgresql"


@contextlib.contextmanager
def _advisory_lock(db: Session, key: str) -> Iterator[None]:
    """PG 事务级锁；SQLite 由进程锁串行化（多进程由启动文件锁明确拒绝）。"""
    if _is_pg():
        db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
                   {"key": key})
        yield
    else:
        with _SQLITE_TARGET_LOCK:
            yield


def _safe_detail(value: object, limit: int = 500) -> str:
    return sanitize_error(value, limit=limit)


def _response(sr: m.ScheduleRun) -> dict:
    data = dict(sr.response or {})
    data.pop("secret", None)
    return data


def _set_response(sr: m.ScheduleRun, **updates) -> dict:
    data = _response(sr)
    data.update(updates)
    # JSON 字段未启用 MutableDict；必须重新赋值才能被 SQLAlchemy 持久化。
    sr.response = data
    return data


def _schedule_result(sr: m.ScheduleRun) -> dict:
    data = _response(sr)
    gate = data.get("gate") or {}
    accepted = bool(sr.run_id) or data.get("accepted") is True
    if sr.status in ("success", "failed", "timeout", "blocked", "skipped", "error"):
        ok = bool(sr.run_id) and sr.status not in ("error",)
        if sr.status == "skipped" and data.get("reason_code") == "reentry_skipped":
            ok = False
    elif sr.status == "missed":
        ok = False
    else:
        ok = accepted
    return {
        **data,
        "ok": data.get("ok", ok),
        "triggered": accepted,
        "schedule_run_id": sr.id,
        "run_id": sr.run_id,
        "task_id": sr.task_id,
        "status": data.get("execution_status") or data.get("target_status") or sr.status,
        "schedule_status": sr.status,
        "gate": gate,
        "attempts": sr.attempts,
        "http_status": sr.http_status,
        "error": sr.error or data.get("error") or "",
        "reason_code": data.get("reason_code") or ("" if sr.status == "success" else sr.status),
        "status_url": f"/api/schedules/{sr.schedule_id}/runs/{sr.id}",
        "report_url": f"/api/asset-runs/{sr.run_id}/report" if sr.run_id else None,
    }


def run_dict(sr: m.ScheduleRun) -> dict:
    # 保留目标状态 status 与调度状态 schedule_status 的区别；响应字段只在这里统一组装。
    data = _schedule_result(sr)
    return {
        **data,
        "id": sr.id,
        "schedule_run_id": sr.id,
        "schedule_id": sr.schedule_id,
        "project_id": sr.project_id,
        "dedupe_key": sr.dedupe_key,
        "status": sr.status,
        "schedule_status": sr.status,
        "attempts": sr.attempts or 0,
        "run_id": sr.run_id,
        "task_id": sr.task_id,
        "http_status": sr.http_status,
        "error": sr.error or "",
        "reason_code": data.get("reason_code") or "",
        "gate": data.get("gate") or {},
        "ok": data.get("ok"),
        "next_attempt_at": data.get("next_attempt_at"),
        "attempt_history": data.get("attempt_history") or [],
        "catch_up": bool(data.get("catch_up")),
        "queued": bool(data.get("queued")),
        "scheduled_for": _iso(sr.scheduled_for),
        "started_at": _iso(sr.started_at),
        "finished_at": _iso(sr.finished_at),
        "created_at": _iso(sr.created_at),
        "lease_expires_at": _iso(sr.lease_expires_at),
        "duration_ms": data.get("duration_ms"),
        "status_url": data["status_url"],
        "report_url": data.get("report_url"),
        "url": data.get("url"),
        "message": data.get("message") or sr.error or "",
        "detail": data.get("last_error") or sr.error or "",
        "target_status": data.get("target_status"),
        "execution_status": data.get("execution_status"),
    }


def _sync_schedule(db: Session, sr: m.ScheduleRun) -> None:
    sched = db.get(m.Schedule, sr.schedule_id)
    if sched is not None:
        sched.last_result = _schedule_result(sr)
        if sr.run_id or sr.status in ACTIVE_STATUSES:
            sched.last_run_at = sr.started_at or _now()


def _terminal(sr: m.ScheduleRun, status: str, *, reason_code: str = "",
              error: str = "", gate: dict | None = None,
              target_status: str | None = None) -> None:
    now = _now()
    started = sr.started_at or sr.created_at or now
    sr.status = status
    sr.finished_at = now
    sr.lease_expires_at = None
    sr.error = _safe_detail(error) if error else ""
    updates = {
        "reason_code": reason_code or status,
        "duration_ms": max(0, int((now - started).total_seconds() * 1000)),
        "queued": False,
        "retry_wait": False,
    }
    if gate is not None:
        updates["gate"] = gate
    if target_status:
        updates["target_status"] = target_status
    if status == "success":
        updates["ok"] = True
    elif status in ("failed", "timeout", "blocked", "error", "missed"):
        # 断言失败时 HTTP 触发本身成功；error 才表示调度/平台失败。
        updates["ok"] = bool(sr.run_id) and status != "error"
    else:
        # skipped/cancelled 从未或不应被描述为成功触发。
        updates["ok"] = False
    _set_response(sr, **updates)


# --------------------------- SQLite 单实例文件锁 ---------------------------
_SQLITE_LOCK_FD = None
_SQLITE_LOCK_OWNER = ""
_SCHEDULER_STARTED = False
_SCHEDULER_THREAD: threading.Thread | None = None
_SCHEDULER_STOP = threading.Event()
_SCHEDULER_LOCK = threading.Lock()
_SCHEDULER_ERROR = ""
_INSTANCE_ID = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"


def _sqlite_lock_path() -> Path:
    database = engine.url.database or "scheduler"
    if database == ":memory:":
        raise SchedulerSingleInstanceError("SQLite :memory: 不支持后台调度实例锁")
    return Path(database + ".scheduler.lock")


def acquire_sqlite_scheduler_lock(owner: str = "") -> bool:
    """获取 SQLite 调度器排他锁；同进程第二个 owner 也会被明确拒绝。"""
    global _SQLITE_LOCK_FD, _SQLITE_LOCK_OWNER
    if not _is_pg() and _SQLITE_LOCK_FD is not None and owner and owner != _SQLITE_LOCK_OWNER:
        raise SchedulerSingleInstanceError(
            "SQLite 仅允许一个调度实例；当前进程已有调度器持有锁")
    path = _sqlite_lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as exc:
        os.close(fd)
        raise SchedulerSingleInstanceError(
            f"SQLite 仅允许一个调度实例，锁已被其他进程持有：{path}") from exc
    os.ftruncate(fd, 0)
    os.write(fd, f"{owner or _INSTANCE_ID} pid={os.getpid()} at={_now().isoformat()}".encode())
    _SQLITE_LOCK_FD = fd
    _SQLITE_LOCK_OWNER = owner or _INSTANCE_ID
    return True


def release_sqlite_scheduler_lock() -> None:
    global _SQLITE_LOCK_FD, _SQLITE_LOCK_OWNER
    if _SQLITE_LOCK_FD is not None:
        try:
            fcntl.flock(_SQLITE_LOCK_FD, fcntl.LOCK_UN)
        finally:
            os.close(_SQLITE_LOCK_FD)
            _SQLITE_LOCK_FD = None
            _SQLITE_LOCK_OWNER = ""


# --------------------------- 目标只读推断 / 错过策略 ---------------------------
def _target_case_rows(db: Session, sched: m.Schedule) -> list[m.ApiCase]:
    if sched.target_type == "api_case":
        row = db.get(m.ApiCase, sched.target_id)
        return [row] if row is not None else []
    if sched.target_type == "api_suite":
        links = db.query(m.ApiSuiteCase).filter_by(suite_id=sched.target_id).all()
        return [x for x in (db.get(m.ApiCase, link.case_id) for link in links) if x is not None]
    return []


def target_is_read_only(db: Session, sched: m.Schedule) -> bool:
    """无法证明只读时按写任务处理（UI/script 可能提交数据，绝不擅自补跑）。"""
    p = _params(sched)
    if p.get("read_only") is False:
        return False
    cases = _target_case_rows(db, sched)
    if not cases:
        return False
    for case in cases:
        steps = case.steps or []
        if not steps:
            return False
        for step in steps:
            if not isinstance(step, dict):
                return False
            method = str(step.get("method") or "GET").upper()
            if method not in ("GET", "HEAD", "OPTIONS"):
                return False
    return True


def _missed_grace(sched: m.Schedule) -> int:
    p = _params(sched)
    return _int_param(p, "missed_grace_seconds",
                      int(os.environ.get("AI_TEST_SCHEDULE_MISSED_GRACE", "300")), 0)


# --------------------------- 创建历史与重入策略 ---------------------------
def _get_target_schedule_ids(db: Session, sched: m.Schedule) -> list[int]:
    return [row[0] for row in db.query(m.Schedule.id).filter_by(
        project_id=sched.project_id, target_type=sched.target_type,
        target_id=sched.target_id).all()]


def _target_runs(db: Session, sched: m.Schedule, *, include_queued: bool = True) -> list[m.ScheduleRun]:
    ids = _get_target_schedule_ids(db, sched)
    if not ids:
        return []
    rows = db.query(m.ScheduleRun).filter(m.ScheduleRun.schedule_id.in_(ids)).order_by(
        m.ScheduleRun.id.asc()).all()
    result = []
    for row in rows:
        data = _response(row)
        if row.status in ACTIVE_STATUSES:
            result.append(row)
        elif row.status == "scheduled" and data.get("retry_wait"):
            result.append(row)
        elif include_queued and row.status == "scheduled" and data.get("queued"):
            result.append(row)
    return result


def _target_version(db: Session, sched: m.Schedule) -> dict:
    model = {"ui_case": m.UiCase, "ui_suite": m.UiSuite,
             "api_case": m.ApiCase, "api_suite": m.ApiSuite}.get(sched.target_type)
    row = db.get(model, sched.target_id) if model is not None else None
    if row is None or int(getattr(row, "project_id", 0) or 0) != sched.project_id:
        return {"target_missing": True}
    return {"asset_version": int(getattr(row, "version", 1) or 1),
            "content_hash": getattr(row, "content_hash", "") or "",
            "name": getattr(row, "name", "")}


def _execution_snapshot(db: Session | None, sched: m.Schedule | None = None) -> dict:
    # 兼容旧内部调用 _execution_snapshot(sched)；新调用传入 (db, sched) 以冻结资产版本。
    if sched is None and isinstance(db, m.Schedule):
        sched, db = db, None
    assert sched is not None
    from ..api_assets import redact_evidence
    params = redact_evidence(_params(sched))
    if isinstance(params.get("variables"), dict):
        from ..api_assets import sanitize_variables
        params["variables"] = sanitize_variables(params["variables"])
    return {
        "target_type": sched.target_type, "target_id": sched.target_id,
        "asset": _target_version(db, sched) if db is not None else {}, "params": params,
        "trigger_timeout_seconds": _trigger_timeout(sched),
        "max_attempts": _retry_policy(sched)[0],
        "retry_backoff_seconds": _retry_policy(sched)[1:],
        "lease_seconds": _lease_seconds(sched),
        "poll_interval_seconds": _poll_interval(sched),
        "max_wait_seconds": _float_param(_params(sched), "max_wait_seconds",
                                         float(os.environ.get("AI_TEST_SCHEDULE_MAX_WAIT", "3600")), 1),
    }


def _insert_run(db: Session, sched: m.Schedule, *, dedupe_key: str,
                status: str, scheduled_for: datetime | None,
                queued: bool = False, trigger: str = "schedule",
                catch_up: bool = False) -> tuple[m.ScheduleRun | None, bool]:
    snapshot = _execution_snapshot(db, sched)
    sr = m.ScheduleRun(
        schedule_id=sched.id, project_id=sched.project_id, dedupe_key=dedupe_key[:128],
        status=status, attempts=0, scheduled_for=scheduled_for,
        execution_snapshot=snapshot,
        started_at=_now() if status in ACTIVE_STATUSES else None,
        lease_expires_at=(_now() + timedelta(seconds=_trigger_timeout(sched) + 30))
        if status in ACTIVE_STATUSES else None,
        lease_owner=_INSTANCE_ID if status in ACTIVE_STATUSES else "",
        response={"queued": queued, "trigger": trigger, "catch_up": catch_up,
                  "attempt_history": []},
    )
    try:
        # 保存点只回滚本次插入；不能回滚外层的 cron 推进和 PG 事务级咨询锁。
        with db.begin_nested():
            db.add(sr)
            db.flush()
        return sr, True
    except IntegrityError:
        existing = db.query(m.ScheduleRun).filter_by(
            schedule_id=sched.id, dedupe_key=dedupe_key[:128]).first()
        return existing, False


def _skip_or_queue(db: Session, sched: m.Schedule, *, dedupe_key: str,
                   scheduled_for: datetime | None, trigger: str,
                   active: list[m.ScheduleRun]) -> tuple[m.ScheduleRun | None, str]:
    policy = _reentry_policy(sched)
    queued_rows = [x for x in active if _response(x).get("queued")]
    if policy == "queue":
        if queued_rows:  # 全局契约：同一目标最多一个等待项。
            sr, created = _insert_run(db, sched, dedupe_key=dedupe_key, status="skipped",
                                      scheduled_for=scheduled_for, trigger=trigger)
            if sr is None:
                return None, "duplicate"
            if created:
                _terminal(sr, "skipped", reason_code="queue_full",
                          error="同一目标已有一个排队项，本次跳过")
                _sync_schedule(db, sr)
            return sr, "skipped"
        sr, created = _insert_run(db, sched, dedupe_key=dedupe_key, status="scheduled",
                                  scheduled_for=scheduled_for, queued=True, trigger=trigger)
        if sr is None:
            return None, "duplicate"
        if created:
            _set_response(sr, queued=True, reason_code="queued_reentry", ok=True)
            sched.last_result = _schedule_result(sr)
        return sr, "queued"

    sr, created = _insert_run(db, sched, dedupe_key=dedupe_key, status="skipped",
                              scheduled_for=scheduled_for, trigger=trigger)
    if sr is None:
        return None, "duplicate"
    if created:
        _terminal(sr, "skipped", reason_code="reentry_skipped",
                  error="同一目标正在运行，skip 策略不重入")
        _sync_schedule(db, sr)
    return sr, "skipped"


# --------------------------- HTTP 触发与响应解析 ---------------------------
def _self_url() -> str:
    return os.environ.get("AI_TEST_SELF_URL", "http://127.0.0.1:8000").rstrip("/")


def _headers() -> dict:
    try:
        token = issue_token("admin")
    except Exception:  # noqa: BLE001  演示账号缺失时不带 token，由目标路由返回明确 401。
        token = None
    return {"Authorization": f"Bearer {token}"} if token else {}


def _snapshot(sched: m.Schedule | None, sr: m.ScheduleRun | None) -> dict:
    data = dict((sr.execution_snapshot if sr is not None else None) or {})
    if not data and sched is not None:
        data = {"target_type": sched.target_type, "target_id": sched.target_id,
                "params": _params(sched)}
    return data


def _snap_params(sched: m.Schedule | None, sr: m.ScheduleRun | None) -> dict:
    return dict(_snapshot(sched, sr).get("params") or (_params(sched) if sched else {}))


def _payload(sched: m.Schedule, sr: m.ScheduleRun) -> dict:
    p = _snap_params(sched, sr)
    payload = {key: p[key] for key in _EXECUTION_BODY_KEYS if key in p}
    payload.update({
        "trigger_type": "schedule",
        "schedule_id": sched.id,
        "schedule_run_id": sr.id,
    })
    return payload


def _extract_error_detail(resp) -> tuple[str, dict]:
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        body = {}
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, dict):
        return _safe_detail(detail.get("message") or detail.get("reason") or detail.get("code")
                            or detail), detail
    if detail:
        return _safe_detail(detail), {}
    if isinstance(body, dict) and (body.get("error") or body.get("message")):
        return _safe_detail(body.get("error") or body.get("message")), body
    return _safe_detail(getattr(resp, "text", "")[:300] or f"HTTP {getattr(resp, 'status_code', '?')}"), body if isinstance(body, dict) else {}


def _extract_run_id(data: dict) -> int | None:
    detail = data.get("detail") if isinstance(data.get("detail"), dict) else {}
    value = data.get("run_id") or data.get("id") or detail.get("run_id")
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def trigger_schedule(sched: m.Schedule, transport=None,
                     schedule_run_id: int | None = None) -> dict:
    """保留旧函数入口：触发一次目标并返回脱敏后的结构化结果。"""
    path_tpl = _RUN_PATH.get(sched.target_type)
    if path_tpl is None:
        return {"ok": False, "reason": "unknown_target_type"}
    url = _self_url() + path_tpl.format(id=sched.target_id)
    sr = type("ScheduleRunView", (), {"id": schedule_run_id or 0})()
    try:
        resp = (transport or _TRANSPORT or requests.post)(
            url, json=_payload(sched, sr), headers=_headers(),
            timeout=_trigger_timeout(sched))
        data = {}
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            data = {}
        run_id = _extract_run_id(data)
        if resp.status_code >= 400 and not run_id:
            message, detail = _extract_error_detail(resp)
            return {"ok": False, "triggered": False, "run_id": None,
                    "http_status": resp.status_code, "status_code": resp.status_code,
                    "reason": f"http_{resp.status_code}", "detail": message,
                    "error": message, "url": url,
                    "reason_code": (detail.get("code") if isinstance(detail, dict) else "")
                    or f"http_{resp.status_code}"}
        result = {
            "ok": True, "triggered": True, "url": url, "run_id": run_id,
            "http_status": resp.status_code,
            "status": data.get("status") or (data.get("detail") or {}).get("status")
            if isinstance(data.get("detail"), dict) else data.get("status"),
            "gate": data.get("gate") or (data.get("detail") or {}).get("gate")
            if isinstance(data.get("detail"), dict) else data.get("gate"),
            "task_id": data.get("task_id"),
        }
        if data.get("detail") and isinstance(data["detail"], dict):
            result["message"] = data["detail"].get("message")
        return result
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "triggered": False, "reason": "request_error",
                "error": _safe_detail(f"{type(exc).__name__}: {exc}"), "url": url}


def _adopt_run_id(db: Session, sr: m.ScheduleRun, sched: m.Schedule,
                  grace_seconds: float = 0.0) -> int | None:
    """用独立会话确认目标是否已创建运行，避免旧事务快照漏读。"""
    deadline = time.monotonic() + max(0.0, grace_seconds)
    while True:
        check_db = SessionLocal()
        try:
            rows = check_db.query(m.AssetRun).filter_by(
                project_id=sched.project_id, target_type=sched.target_type,
                target_id=sched.target_id).order_by(m.AssetRun.id.desc()).limit(50).all()
            for row in rows:
                context = row.context or {}
                if context.get("schedule_run_id") == sr.id:
                    return row.id
        finally:
            check_db.close()
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.05)


# --------------------------- 状态轮询 / 终态 ---------------------------
def _claim_worker(db: Session, sr_id: int, *, recover: bool = False) -> tuple[m.ScheduleRun | None, str, int]:
    """原子接管一个非终态运行并递增 fence；旧 worker 的写回随之失效。"""
    owner = f"{_INSTANCE_ID}:{os.getpid()}:{threading.get_ident()}:{time.time_ns()}"
    db.expire_all()
    current = db.get(m.ScheduleRun, sr_id)
    if current is None or current.status in FINAL_STATUSES:
        return None, "", 0
    old_owner = current.lease_owner or ""
    old_fence = int(current.fence or 0)
    same_instance = old_owner == _INSTANCE_ID or old_owner.startswith(_INSTANCE_ID + ":")
    if not recover and old_owner and current.lease_expires_at and current.lease_expires_at > _now() \
            and not same_instance:
        return None, old_owner, old_fence
    claimed = db.query(m.ScheduleRun).filter(
        m.ScheduleRun.id == sr_id,
        m.ScheduleRun.status == current.status,
        m.ScheduleRun.fence == old_fence,
        m.ScheduleRun.lease_owner == old_owner).update(
        {m.ScheduleRun.lease_owner: owner,
         m.ScheduleRun.fence: old_fence + 1,
         m.ScheduleRun.lease_expires_at: _now() + timedelta(seconds=120)},
        synchronize_session=False)
    db.commit()
    if claimed != 1:
        db.rollback(); return None, old_owner, old_fence
    _WORKER_CLAIM.value = (sr_id, owner, old_fence + 1)
    db.expire_all()
    sr = db.get(m.ScheduleRun, sr_id)
    return sr, owner, int(sr.fence or 0)


def _owns(db: Session, sr: m.ScheduleRun | None, owner: str, fence: int) -> bool:
    if sr is None:
        return False
    db.expire(sr)
    return (sr.lease_owner == owner and int(sr.fence or 0) == fence and
            sr.status not in FINAL_STATUSES)


def _commit_owned(db: Session, sr: m.ScheduleRun, owner: str, fence: int) -> bool:
    """在 flush ORM 变更前用 owner+fence 条件 UPDATE 占住行并验证所有权。

    条件更新若影响 0 行，说明租约已被恢复实例接管或运行已终态；整个事务回滚，
    旧 worker 的终态、响应和计数都不能落库。PG 上该行锁持续到 commit，恢复 CAS
    无法在检查与写入之间插入。
    """
    with db.no_autoflush:
        claimed = db.query(m.ScheduleRun).filter(
            m.ScheduleRun.id == sr.id,
            m.ScheduleRun.lease_owner == owner,
            m.ScheduleRun.fence == fence,
            ~m.ScheduleRun.status.in_(FINAL_STATUSES)).update(
            {m.ScheduleRun.fence: fence}, synchronize_session=False)
    if claimed != 1:
        db.rollback()
        return False
    db.commit()
    return True


def _apply_lease(sr: m.ScheduleRun, sched: m.Schedule, sr_row: m.ScheduleRun | None = None) -> None:
    snap = _snapshot(sched, sr_row or sr)
    seconds = snap.get("lease_seconds") or _lease_seconds(sched)
    sr.lease_expires_at = _now() + timedelta(seconds=float(seconds))


def _asset_gate(asset: m.AssetRun) -> dict:
    if asset.gate:
        return dict(asset.gate)
    stats = {key: int(getattr(asset, key, 0) or 0) for key in
             ("passed", "failed", "error", "timeout", "skipped", "blocked")}
    total = asset.total if asset.total is not None else sum(
        stats[k] for k in ("passed", "failed", "error", "timeout"))
    stats.update({"total": int(total or 0), "passed_rate": float(asset.passed_rate or 0)})
    return evaluate_gate(stats)


def _map_asset_status(asset_status: str, gate: dict) -> tuple[str, str]:
    raw = str(asset_status or "error").lower()
    if raw in ("passed", "success", "done"):
        if gate.get("passed") is False:
            return "failed", "gate_failed"
        return "success", "passed"
    if raw in ("failed", "fail", "failure"):
        return "failed", "assertion_failed"
    if raw in ("timeout", "timed_out", "cancelled", "canceled"):
        return "timeout", "execution_timeout"
    if raw in ("blocked", "empty", "invalid"):
        return "blocked", "execution_blocked"
    if raw in ("skipped", "skip"):
        return "skipped", "execution_skipped"
    # AssetRun.error 是执行基础设施错误；ScheduleRun 对外归入 failed，详情保留原状态。
    return "failed", "execution_error"


def _finish_from_asset(db: Session, sr: m.ScheduleRun, sched: m.Schedule,
                       asset: m.AssetRun, owner: str = "", fence: int = 0) -> str | None:
    gate = _asset_gate(asset)
    status, reason = _map_asset_status(str(asset.status or "error"), gate)
    error = asset.summary if status != "success" else ""
    _set_response(sr, gate=gate, target_status=asset.status,
                  execution_status=asset.status,
                  counts={key: int(getattr(asset, key, 0) or 0) for key in
                          ("passed", "failed", "error", "timeout", "skipped", "blocked", "total")},
                  report_url=f"/api/asset-runs/{asset.id}/report")
    _terminal(sr, status, reason_code=reason, error=error, gate=gate,
              target_status=asset.status)
    sr.run_id = asset.id
    sr.task_id = asset.task_id
    if asset.finished_at:
        sr.finished_at = asset.finished_at
    _sync_schedule(db, sr)
    if owner and not _commit_owned(db, sr, owner, fence):
        return None
    db.commit()
    _spawn_drain(sched.id)
    return status


def _expire_asset(db: Session, run_id: int, reason: str) -> None:
    asset = db.get(m.AssetRun, run_id)
    if asset is None or str(asset.status or "") in {
            "passed", "success", "done", "failed", "error", "timeout", "blocked", "skipped"}:
        return
    now = _now()
    asset.status = "timeout"
    asset.timeout = int(asset.timeout or 0) + 1
    asset.error = int(asset.error or 0)
    asset.blocked = int(asset.blocked or 0)
    asset.total = int(asset.total or 0) + 1
    asset.passed_rate = round(100.0 * int(asset.passed or 0) / max(1, asset.total), 2)
    gate = evaluate_gate({
        "passed": asset.passed or 0, "failed": asset.failed or 0,
        "error": asset.error or 0, "timeout": asset.timeout or 0,
        "blocked": asset.blocked or 0, "skipped": asset.skipped or 0,
        "total": asset.total, "passed_rate": asset.passed_rate,
    })
    gate.update({"passed": False, "exit_code": 3, "reason_code": "scheduler_lease_expired",
                 "reasons": [reason]})
    asset.gate = gate
    asset.summary = _safe_detail(reason)
    asset.finished_at = now


def _notify_schedule_failure(sr_id: int) -> None:
    """仅调度基础设施失败发额外通知；断言失败复用 AssetRun 通知，避免重复。"""
    db = SessionLocal()
    try:
        sr = db.get(m.ScheduleRun, sr_id)
        if sr is None or sr.status not in ("error", "timeout"):
            return
        marker_run_id = -sr.id  # 负数命名空间，避免与真实 AssetRun ID 冲突。
        existing = db.query(m.NotifyRecord).filter_by(
            run_type="schedule", run_id=marker_run_id, project_id=sr.project_id).first()
        if existing is not None:
            return
        sched = db.get(m.Schedule, sr.schedule_id)
        if sched is None:
            return
        # 原子通知占位：即使两个恢复实例同时到达，也只有一个能发送。
        claimed = db.query(m.ScheduleRun).filter(
            m.ScheduleRun.id == sr_id,
            m.ScheduleRun.failure_notified_at.is_(None)).update(
            {m.ScheduleRun.failure_notified_at: _now()}, synchronize_session=False)
        db.commit()
        if claimed != 1:
            return
        from . import notify as notify_router
        rules = db.query(m.NotifyRule).filter_by(enabled=True, on_failure=True).all()
        text = (f"定时调度失败：{sched.name} (#{sched.id})\n"
                f"项目：{sched.project_id}；目标：{sched.target_type}#{sched.target_id}\n"
                f"ScheduleRun：{sr.id}；原因：{sr.error or sr.status}\n"
                f"尝试次数：{sr.attempts}；HTTP：{sr.http_status or '—'}")
        added = 0
        for rule in rules:
            if rule.project_id and rule.project_id != sr.project_id:
                continue
            if rule.target_type and rule.target_type != sched.target_type:
                continue
            if rule.target_id and rule.target_id != sched.target_id:
                continue
            for cid in rule.channel_ids or []:
                ch = db.get(m.NotifyChannel, int(cid))
                if ch is None or not ch.enabled:
                    continue
                if ch.project_id and ch.project_id != sr.project_id:
                    continue
                delivered, detail = notify_router.deliver(ch, text)
                db.add(m.NotifyRecord(rule_id=rule.id, channel_id=ch.id,
                                      project_id=sr.project_id, run_type="schedule",
                                      run_id=marker_run_id, task_event="schedule_failure",
                                      delivered=bool(delivered), detail=_safe_detail(detail, 800)))
                added += 1
        if added:
            db.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        log.warning("schedule failure notify failed sr=%s: %s", sr_id, exc)
    finally:
        db.close()


def _finish_infra_error(db: Session, sr: m.ScheduleRun, sched: m.Schedule,
                        reason_code: str, message: str, status: str = "error",
                        owner: str = "", fence: int = 0) -> bool:
    _terminal(sr, status, reason_code=reason_code, error=message)
    sr.lease_owner = ""
    _sync_schedule(db, sr)
    if owner and not _commit_owned(db, sr, owner, fence):
        return False
    db.commit()
    _spawn_drain(sched.id)
    threading.Thread(target=_notify_schedule_failure, args=(sr.id,),
                     name=f"schedule-notify-{sr.id}", daemon=True).start()
    return True


def _poll_until_terminal(sr_id: int) -> None:
    interval = 0.05
    started = _now()
    db = SessionLocal()
    try:
        sr, owner, fence = _claim_worker(db, sr_id, recover=True)
        if sr is None:
            return
    finally:
        db.close()
    while True:
        db = SessionLocal()
        try:
            if not _owns(db, db.get(m.ScheduleRun, sr_id), owner, fence):
                return
            sr = db.get(m.ScheduleRun, sr_id)
            if sr is None or sr.status in FINAL_STATUSES:
                return
            sched = db.get(m.Schedule, sr.schedule_id)
            if sched is None:
                if _owns(db, sr, owner, fence):
                    _terminal(sr, "error", reason_code="schedule_deleted", error="调度不存在")
                    db.commit()
                return
            snap = _snapshot(sched, sr)
            interval = float(snap.get("poll_interval_seconds") or 0.05)
            max_wait = float(snap.get("max_wait_seconds") or 3600)
            _apply_lease(sr, sched, sr)
            asset = db.get(m.AssetRun, sr.run_id) if sr.run_id else None
            if asset is not None and str(asset.status or "") not in (
                    "running", "pending", "queued"):
                if _owns(db, sr, owner, fence):
                    _finish_from_asset(db, sr, sched, asset, owner, fence)
                return
            if (datetime.now() - (sr.started_at or sr.created_at or started)).total_seconds() > max_wait:
                # 没有可靠的目标取消/进程终止确认前，不得伪造 timeout 并释放队列。
                # 保持 running + cancel_pending，继续轮询；真实目标结束后才终态化。
                _set_response(sr, wait_timeout=True, cancel_pending=True,
                              reason_code="wait_timeout_target_still_running",
                              last_error=f"等待超过 {max_wait:g}s，但目标仍在运行；继续占用重入槽直至确认终止")
                sr.error = f"等待超过 {max_wait:g}s，目标仍未确认终止"
            if not _commit_owned(db, sr, owner, fence):
                return
        finally:
            db.close()
        time.sleep(interval)


def _perform_attempt(sr_id: int) -> None:
    """执行一次触发；可重试错误落 retry_wait，由后续 tick 按 next_attempt_at 认领。"""
    db = SessionLocal()
    try:
        sr, owner, fence = _claim_worker(db, sr_id)
        if sr is None:
            return
        sched = db.get(m.Schedule, sr.schedule_id)
        if sched is None:
            if _owns(db, sr, owner, fence):
                _terminal(sr, "error", reason_code="schedule_deleted", error="调度不存在")
                db.commit()
            return
        if not sr.execution_snapshot:
            sr.execution_snapshot = _execution_snapshot(db, sched)
        snap = _snapshot(sched, sr)
        max_attempts = int(snap.get("max_attempts") or _retry_policy(sched)[0])
        backoffs = snap.get("retry_backoff_seconds") or _retry_policy(sched)[1:]
        base_backoff, max_backoff = float(backoffs[0]), float(backoffs[-1])
        timeout = float(snap.get("trigger_timeout_seconds") or _trigger_timeout(sched))
        sr.attempts = int(sr.attempts or 0) + 1
        sr.status = "triggered"
        sr.started_at = sr.started_at or _now()
        sr.finished_at = None
        sr.error = ""
        _apply_lease(sr, sched)
        _set_response(sr, retry_wait=False, queued=False,
                      next_attempt_at=None, trigger_started_at=_now().isoformat())
        if not _commit_owned(db, sr, owner, fence):
            return

        target_type = snap.get("target_type") or sched.target_type
        target_id = int(snap.get("target_id") or sched.target_id)
        path_tpl = _RUN_PATH.get(target_type, "")
        url = _self_url() + (path_tpl.format(id=target_id) if path_tpl else "")
        started = time.monotonic()
        http_status = None
        run_id = None
        task_id = None
        data: dict = {}
        error_text = ""
        reason_code = ""
        retryable = False
        accepted = False
        history_recorded = False

        def record_history() -> None:
            nonlocal history_recorded
            if history_recorded:
                return
            history_recorded = True
            history = list(_response(sr).get("attempt_history") or [])
            history.append({"attempt": sr.attempts, "at": _now().isoformat(),
                            "http_status": http_status, "run_id": run_id,
                            "error": error_text, "reason_code": reason_code,
                            "elapsed_ms": int((time.monotonic() - started) * 1000)})
            _set_response(sr, attempt_history=history)

        try:
            if not _RUN_PATH.get(target_type):
                raise ValueError("unknown_target_type")
            resp = (_TRANSPORT or requests.post)(
                url, json=_payload(sched, sr), headers=_headers(), timeout=timeout)
            http_status = int(resp.status_code)
            try:
                raw_body = resp.json()
            except Exception:  # noqa: BLE001
                raw_body = {}
            data = raw_body if isinstance(raw_body, dict) else {}
            run_id = _extract_run_id(data)
            if not run_id:
                # 目标可能已落 running 后才返回 4xx；先认领，避免重复执行。
                run_id = _adopt_run_id(db, sr, sched)
            task_id = int(data.get("task_id") or 0) or None
            if resp.status_code == 429 or resp.status_code >= 500:
                retryable = True
                error_text, detail = _extract_error_detail(resp)
                reason_code = f"http_{resp.status_code}"
                if isinstance(detail, dict):
                    reason_code = detail.get("code") or reason_code
            elif resp.status_code >= 400:
                error_text, detail = _extract_error_detail(resp)
                reason_code = (detail.get("code") if isinstance(detail, dict) else "") or f"http_{resp.status_code}"
                if resp.status_code == 409 and reason_code == "suite_already_running" and not run_id:  # noqa: SIM102
                    record_history()
                    _terminal(sr, "skipped", reason_code="target_busy",
                              error=error_text or "目标已在运行")
                    sr.http_status = http_status
                    _sync_schedule(db, sr)
                    if _commit_owned(db, sr, owner, fence):
                        _spawn_drain(sched.id)
                    return
                if not run_id:
                    record_history()
                    _terminal(sr, "blocked", reason_code=reason_code or "target_rejected",
                              error=error_text or f"目标返回 HTTP {http_status}")
                    sr.http_status = http_status
                    _sync_schedule(db, sr)
                    if _commit_owned(db, sr, owner, fence):
                        _spawn_drain(sched.id)
                    return
            else:
                accepted = True
                if not run_id:
                    error_text = "触发响应缺少 run_id/task_id，不能确认执行状态"
                    reason_code = "invalid_trigger_response"
        except requests.Timeout as exc:
            retryable = True
            error_text = _safe_detail(f"触发等待超时（{timeout:g}s）：{type(exc).__name__}")
            reason_code = "trigger_timeout_unconfirmed"
        except requests.RequestException as exc:
            retryable = True
            error_text = _safe_detail(f"网络错误：{type(exc).__name__}: {exc}")
            reason_code = "network_error"
        except Exception as exc:  # noqa: BLE001
            error_text = _safe_detail(f"触发异常：{type(exc).__name__}: {exc}")
            reason_code = "trigger_exception"

        # 超时/5xx 也可能已创建运行；先确认，绝不盲目重试造成重复执行。
        db.rollback() if False else None
        sr = db.get(m.ScheduleRun, sr_id)
        if sr is None or not _owns(db, sr, owner, fence):
            db.rollback(); return
        sched = db.get(m.Schedule, sr.schedule_id)
        if sched is None:
            return
        if not run_id:
            run_id = _adopt_run_id(db, sr, sched)
        if run_id:
            sr.run_id = run_id
            sr.task_id = task_id
            accepted = True
            retryable = False
            reason_code = "run_adopted" if not data else reason_code
        sr.http_status = http_status
        record_history()
        gate = data.get("gate")
        detail_data = data.get("detail") if isinstance(data.get("detail"), dict) else {}
        gate = gate or detail_data.get("gate")
        target_status = data.get("status") or detail_data.get("status")
        _set_response(sr, url=url, accepted=accepted or bool(run_id),
                      last_error=error_text, reason_code=reason_code,
                      gate=gate or {}, target_status=target_status)

        if run_id:
            sr.status = "running"
            sr.error = ""
            _apply_lease(sr, sched)
            _set_response(sr, ok=True, accepted=True, reason_code=reason_code or "triggered")
            _sync_schedule(db, sr)
            if not _commit_owned(db, sr, owner, fence):
                return
            # 快速 API/UI 套件通常在 HTTP 返回时已经终态；轮询一次即可结束。
            _poll_until_terminal(sr_id)
            return

        if retryable and sr.attempts < max_attempts:
            delay = min(max_backoff, base_backoff * (2 ** max(0, sr.attempts - 1)))
            if http_status == 429:
                retry_after = 0.0
                try:
                    retry_after = float(resp.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    retry_after = 0.0
                delay = max(delay, min(retry_after, max_backoff))
            next_at = _now() + timedelta(seconds=delay)
            sr.status = "scheduled"
            sr.lease_expires_at = None
            sr.error = error_text
            _set_response(sr, retry_wait=True, queued=False, next_attempt_at=next_at.isoformat(),
                          next_attempt_in_seconds=delay, reason_code=reason_code)
            _sync_schedule(db, sr)
            _commit_owned(db, sr, owner, fence)
            return

        if retryable:
            _finish_infra_error(db, sr, sched, reason_code or "trigger_failed",
                                error_text or "触发失败且重试次数已耗尽", owner=owner, fence=fence)
            return

        if accepted:
            _finish_infra_error(db, sr, sched, reason_code or "missing_run_id",
                                error_text, "error", owner=owner, fence=fence)
            return
        _finish_infra_error(db, sr, sched, reason_code or "trigger_failed",
                            error_text or "触发失败", owner=owner, fence=fence)
    finally:
        db.close()


def _spawn(sr_id: int) -> None:
    with _WORKERS_LOCK:
        old = _WORKERS.get(sr_id)
        if old is not None and old.is_alive():
            return
        thread = threading.Thread(target=_worker_guard, args=(sr_id,),
                                  name=f"schedule-run-{sr_id}", daemon=True)
        _WORKERS[sr_id] = thread
    thread.start()


def _worker_guard(sr_id: int) -> None:
    try:
        db = SessionLocal()
        try:
            current = db.get(m.ScheduleRun, sr_id)
            resume_poll = bool(current and current.status == "running" and current.run_id)
        finally:
            db.close()
        if resume_poll:
            _poll_until_terminal(sr_id)
        else:
            _perform_attempt(sr_id)
    except Exception as exc:  # noqa: BLE001  后台异常必须落历史，不能永久 triggered/running。
        log.warning("schedule worker failed sr=%s: %s", sr_id, exc)
        db = SessionLocal()
        try:
            sr = db.get(m.ScheduleRun, sr_id)
            claim = getattr(_WORKER_CLAIM, "value", None)
            owned = bool(claim and claim[0] == sr_id and
                         _owns(db, sr, claim[1], claim[2]))
            if sr is not None and owned:
                sched = db.get(m.Schedule, sr.schedule_id)
                if sr.run_id:
                    _expire_asset(db, sr.run_id, f"调度 worker 异常：{type(exc).__name__}")
                    db.commit()
                _finish_infra_error(db, sr, sched, "worker_exception",
                                    f"{type(exc).__name__}: {exc}", "error",
                                    owner=claim[1], fence=claim[2])
        except Exception:  # noqa: BLE001
            db.rollback()
        finally:
            db.close()
    finally:
        with _WORKERS_LOCK:
            _WORKERS.pop(sr_id, None)


def _spawn_drain(schedule_id: int) -> None:
    threading.Thread(target=drain_queued_for_schedule, args=(schedule_id,),
                     name=f"schedule-drain-{schedule_id}", daemon=True).start()


# --------------------------- 到期认领 / 队列 / 恢复 ---------------------------
def _claim_due_schedule(schedule_id: int, now: datetime | None = None) -> dict:
    """返回 {sr_id, action}；PG 行锁保证同一到期时间只创建一条历史。"""
    now = now or _now()
    db = SessionLocal()
    try:
        sched = db.get(m.Schedule, schedule_id)
        if sched is None or not sched.enabled:
            return {"sr_id": None, "action": "disabled"}
        with contextlib.ExitStack() as locks:
            locks.enter_context(_advisory_lock(db, _due_key(schedule_id)))
            locks.enter_context(_advisory_lock(db, _target_key(sched)))
            if _is_pg():
                sched = db.query(m.Schedule).filter_by(id=schedule_id).with_for_update().one()
            else:
                sched = db.get(m.Schedule, schedule_id)
            if sched is None or not sched.enabled or sched.next_run_at is None \
                    or sched.next_run_at > now:
                return {"sr_id": None, "action": "not_due"}
            scheduled_for = sched.next_run_at
            dedupe_key = "due:" + scheduled_for.isoformat(timespec="seconds")
            overdue = (now - scheduled_for).total_seconds()
            missed = overdue > _missed_grace(sched)
            read_only = target_is_read_only(db, sched) if missed else False
            catch_up = bool(_params(sched).get("catch_up_once")) and read_only

            # 先推进 cron，避免任何异常导致同一到期时间反复扫描。
            sched.next_run_at = compute_next_run(sched.cron, now)
            if missed and not catch_up:
                sr, created = _insert_run(db, sched, dedupe_key=dedupe_key, status="missed",
                                          scheduled_for=scheduled_for)
                if sr is None:
                    return {"sr_id": None, "action": "duplicate"}
                if created:
                    reason = "missed_write" if not read_only else "missed_no_catch_up"
                    _terminal(sr, "missed", reason_code=reason,
                              error="停机/调度中断错过执行窗口；按策略不自动补跑")
                    _sync_schedule(db, sr)
                db.commit()
                return {"sr_id": sr.id, "action": "missed", "spawn": False}

            active = _target_runs(db, sched)
            actual = [x for x in active if x.status in ACTIVE_STATUSES or
                      _response(x).get("retry_wait")]
            if actual or any(_response(x).get("queued") for x in active):
                sr, action = _skip_or_queue(db, sched, dedupe_key=dedupe_key,
                                           scheduled_for=scheduled_for,
                                           trigger="schedule", active=active)
                db.commit()
                return {"sr_id": sr.id if sr else None, "action": action, "spawn": False}

            sr, created = _insert_run(db, sched, dedupe_key=dedupe_key, status="triggered",
                                      scheduled_for=scheduled_for, trigger="schedule",
                                      catch_up=missed and catch_up)
            if sr is None or not created:
                db.rollback()
                return {"sr_id": None, "action": "duplicate"}
            sr.started_at = now
            _apply_lease(sr, sched)
            _set_response(sr, accepted=True, catch_up=missed and catch_up,
                          reason_code="catch_up_once" if missed else "due")
            sched.last_run_at = now
            sched.last_result = _schedule_result(sr)
            db.commit()
            return {"sr_id": sr.id, "action": "triggered", "spawn": True}
    except IntegrityError:
        db.rollback()
        return {"sr_id": None, "action": "duplicate"}
    finally:
        db.close()


def _claim_retry(sr_id: int) -> bool:
    db = SessionLocal()
    try:
        sr = db.get(m.ScheduleRun, sr_id)
        if sr is None or sr.status != "scheduled":
            return False
        data = _response(sr)
        if not data.get("retry_wait"):
            return False
        next_at = data.get("next_attempt_at")
        if next_at:
            try:
                if datetime.fromisoformat(next_at) > _now():
                    return False
            except ValueError:
                pass
        # 条件更新避免两个实例同时拉起同一重试。
        claimed = db.query(m.ScheduleRun).filter(
            m.ScheduleRun.id == sr_id, m.ScheduleRun.status == "scheduled").update(
            {m.ScheduleRun.status: "triggered",
             m.ScheduleRun.lease_owner: _INSTANCE_ID,
             m.ScheduleRun.lease_expires_at: _now() + timedelta(seconds=120)},
            synchronize_session=False)
        db.commit()
        return claimed == 1
    finally:
        db.close()


def drain_queued_for_schedule(schedule_id: int) -> int:
    """目标结束后，将全局最多一个 queued 项按顺序启动。"""
    started = 0
    db = SessionLocal()
    try:
        sched = db.get(m.Schedule, schedule_id)
        if sched is None:
            return 0
        with _advisory_lock(db, _target_key(sched)):
            active = _target_runs(db, sched)
            actual = [x for x in active if x.status in ACTIVE_STATUSES or
                      _response(x).get("retry_wait")]
            if actual:
                return 0
            queued = [x for x in active if _response(x).get("queued")]
            if not queued:
                return 0
            sr = queued[0]
            owner_sched = db.get(m.Schedule, sr.schedule_id)
            if owner_sched is None or not owner_sched.enabled:
                _terminal(sr, "skipped", reason_code="schedule_paused",
                          error="调度已暂停，排队项不再执行")
                db.commit()
                return 0
            sr.status = "triggered"
            sr.started_at = sr.started_at or _now()
            _apply_lease(sr, owner_sched)
            _set_response(sr, queued=False, reason_code="dequeued")
            _sync_schedule(db, sr)
            db.commit()
            started = sr.id
    finally:
        db.close()
    if started:
        _spawn(started)
        return 1
    return 0


def recover_expired_leases(now: datetime | None = None) -> int:
    """崩溃/重启后回收过期租约；未确认是否受理的触发不自动重发，避免重复。"""
    now = now or _now()
    recovered = 0
    db = SessionLocal()
    try:
        rows = db.query(m.ScheduleRun).filter(
            m.ScheduleRun.status.in_(list(ACTIVE_STATUSES)),
            m.ScheduleRun.lease_expires_at.isnot(None),
            m.ScheduleRun.lease_expires_at < now).all()
        for stale in rows:
            # 条件 CAS：两个实例只有一个能接管成功；旧 worker 的 fence 随之失效。
            old_owner, old_fence = stale.lease_owner or "", int(stale.fence or 0)
            claimed = db.query(m.ScheduleRun).filter(
                m.ScheduleRun.id == stale.id,
                m.ScheduleRun.status.in_(list(ACTIVE_STATUSES)),
                m.ScheduleRun.fence == old_fence,
                m.ScheduleRun.lease_owner == old_owner,
                m.ScheduleRun.lease_expires_at < now).update(
                {m.ScheduleRun.fence: old_fence + 1,
                 m.ScheduleRun.lease_owner: f"recovery:{_INSTANCE_ID}:{time.time_ns()}",
                 m.ScheduleRun.lease_expires_at: _now() + timedelta(seconds=120)},
                synchronize_session=False)
            db.commit()
            if claimed != 1:
                continue
            db.expire_all()
            sr = db.get(m.ScheduleRun, stale.id)
            recovery_owner, recovery_fence = sr.lease_owner, int(sr.fence or 0)
            sched = db.get(m.Schedule, sr.schedule_id)
            reason = "schedule_lease_expired"
            message = "调度 worker 租约过期；未自动重复触发，避免重复执行"
            if sr.run_id:
                existing_asset = db.get(m.AssetRun, sr.run_id)
                if existing_asset is not None and str(existing_asset.status or "") not in (
                        "running", "pending", "queued"):
                    gate = _asset_gate(existing_asset)
                    status, reason = _map_asset_status(str(existing_asset.status), gate)
                    _set_response(sr, gate=gate, target_status=existing_asset.status,
                                  execution_status=existing_asset.status)
                    _terminal(sr, status, reason_code=reason,
                              error=existing_asset.summary if status != "success" else "",
                              gate=gate, target_status=existing_asset.status)
                    sr.finished_at = existing_asset.finished_at or _now()
                    _sync_schedule(db, sr)
                    recovered += 1
                    db.commit()
                    continue
                # 目标仍在运行：恢复轮询而不是伪造 timeout/释放重入槽。
                _set_response(sr, lease_recovered=True,
                              reason_code="lease_recovered_polling",
                              last_error="worker 租约过期，已由新实例接管轮询；目标未被判定终止")
                _apply_lease(sr, sched, sr)
                _sync_schedule(db, sr)
                db.commit()
                _spawn(sr.id)
                recovered += 1
                continue
            else:
                _terminal(sr, "error", reason_code="trigger_unconfirmed_lease_expired",
                          error=message)
            sr.lease_owner = ""
            _sync_schedule(db, sr)
            recovered += 1
            db.commit()
            threading.Thread(target=_notify_schedule_failure, args=(sr.id,),
                             name=f"schedule-notify-{sr.id}", daemon=True).start()
    finally:
        db.close()
    return recovered


def tick_once(now: datetime | None = None, *, settle_seconds: float | None = None) -> dict:
    """单轮：恢复租约、扫描重试/到期/队列，然后执行通知轮询。

    最多等待短暂的 settle 时间让快速套件写完 last_result；长任务由后台 worker 继续。
    """
    now = now or _now()
    summary = {"recovered": 0, "due": 0, "triggered": 0, "skipped": 0,
               "missed": 0, "retries": 0, "queued_started": 0}
    summary["recovered"] = recover_expired_leases(now)

    # 到期调度列表本身不做长事务；每个 schedule 独立加锁、提交和启动。
    db = SessionLocal()
    try:
        ids = [x[0] for x in db.query(m.Schedule.id).filter_by(enabled=True).all()]
        retry_ids = [x[0] for x in db.query(m.ScheduleRun.id).filter_by(status="scheduled").all()]
        queued_schedule_ids = [x[0] for x in db.query(m.Schedule.id).filter_by(enabled=True).all()]
    finally:
        db.close()

    spawned: list[int] = []
    for sr_id in retry_ids:
        db = SessionLocal()
        try:
            sr = db.get(m.ScheduleRun, sr_id)
            if sr is None or not _response(sr).get("retry_wait"):
                continue
            next_at = _response(sr).get("next_attempt_at")
            if next_at:
                try:
                    if datetime.fromisoformat(next_at) > now:
                        continue
                except ValueError:
                    pass
        finally:
            db.close()
        if _claim_retry(sr_id):
            spawned.append(sr_id)
            summary["retries"] += 1

    for schedule_id in ids:
        try:
            outcome = _claim_due_schedule(schedule_id, now)
        except Exception as exc:  # noqa: BLE001  单条调度故障不阻塞其他目标。
            log.warning("claim schedule %s failed: %s", schedule_id, exc)
            continue
        action = outcome.get("action")
        if outcome.get("sr_id") and action != "not_due":
            summary["due"] += 1
        if action == "triggered":
            summary["triggered"] += 1
            spawned.append(outcome["sr_id"])
        elif action == "skipped":
            summary["skipped"] += 1
        elif action == "missed":
            summary["missed"] += 1

    for schedule_id in queued_schedule_ids:
        try:
            before = summary["queued_started"]
            # drain 返回 1 时已 spawn；这里不重复放入 spawned。
            summary["queued_started"] += drain_queued_for_schedule(schedule_id) - before
        except Exception:  # noqa: BLE001
            pass

    for sr_id in spawned:
        _spawn(sr_id)

    if spawned:
        settle = (float(os.environ.get("AI_TEST_SCHEDULE_TICK_SETTLE", "5"))
                  if settle_seconds is None else settle_seconds)
        deadline = time.monotonic() + max(0.0, settle)
        while time.monotonic() < deadline:
            with _WORKERS_LOCK:
                alive = any((t := _WORKERS.get(x)) is not None and t.is_alive() for x in spawned)
            if not alive:
                break
            time.sleep(0.05)

    db = SessionLocal()
    try:
        from .notify import poll_pending_notifications
        poll_pending_notifications(db)
    except Exception as exc:  # noqa: BLE001
        log.warning("notify poll failed: %s", exc)
    finally:
        db.close()
    return summary


# --------------------------- CRUD / 历史 API ---------------------------
def _dict(s: m.Schedule) -> dict:
    p = s.params or {}
    return {
        "id": s.id,
        "project_id": s.project_id,
        "name": s.name,
        "target_type": s.target_type,
        "target_id": s.target_id,
        "cron": s.cron,
        "enabled": s.enabled,
        "params": p,
        "reentry_policy": _reentry_policy(s),
        "catch_up_once": bool(p.get("catch_up_once")),
        "last_result": s.last_result or {},
        "last_run_at": _iso(s.last_run_at),
        "next_run_at": _iso(s.next_run_at),
        "created_at": _iso(s.created_at),
    }


def _validate_target(db: Session, project_id: int, target_type: str, target_id: int,
                     user: dict) -> None:
    """创建/修改调度时阻断不存在、跨项目或未授权的目标。"""
    model = {"api_suite": m.ApiSuite, "api_case": m.ApiCase}.get(target_type)
    if model is not None:
        api_assets.get_owned(db, model, target_id, project_id, "调度目标", write=True, user=user)
        return
    model = {"ui_suite": getattr(m, "UiSuite", None),
             "ui_case": getattr(m, "UiCase", None)}.get(target_type)
    if model is not None and hasattr(model, "project_id"):
        api_assets.get_owned(db, model, target_id, project_id, "调度目标", write=True, user=user)
        return
    if target_type == "script":
        raise HTTPException(400, "当前版本未提供 script 执行资产，不能创建无效调度")
    raise HTTPException(404, "调度目标不存在或当前版本不支持")


def _validate_policy(params: dict) -> dict:
    if not isinstance(params, dict):
        raise HTTPException(400, "params 必须是 JSON 对象")
    out = dict(params)
    if str(out.get("reentry_policy") or out.get("trigger_policy") or "skip") not in ("skip", "queue"):
        raise HTTPException(400, "reentry_policy 仅支持 skip/queue")
    if "queue_max" in out:
        raw_queue = out.get("queue_max")
        if isinstance(raw_queue, bool):
            raise HTTPException(400, "queue_max 仅支持整数 1")
        try:
            queue_number = float(raw_queue)
            if not math.isfinite(queue_number) or not queue_number.is_integer() or \
                    int(queue_number) != 1:
                raise ValueError
        except (TypeError, ValueError, OverflowError):
            raise HTTPException(400, "queue 最多允许 1 个等待项")
    out["queue_max"] = 1
    for key in ("max_attempts", "lease_seconds"):
        if key in out:
            raw = out[key]
            if isinstance(raw, bool):
                raise HTTPException(400, f"{key} 必须是 1..10 的整数，不能是布尔值")
            try:
                numeric = float(raw)
                if not math.isfinite(numeric) or not numeric.is_integer():
                    raise ValueError
                value = int(numeric)
                if value < 1 or value > 10:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(400, f"{key} 必须是 1..10 的整数")
            out[key] = value
    for key in ("trigger_timeout_seconds", "poll_interval_seconds", "retry_backoff_seconds",
                "retry_max_backoff_seconds", "max_wait_seconds"):
        if key in out:
            if isinstance(out[key], bool):
                raise HTTPException(400, f"{key} 必须是有限正数，不能是布尔值")
            try:
                numeric = float(out[key])
                if not math.isfinite(numeric) or numeric <= 0:
                    raise ValueError
            except (TypeError, ValueError, OverflowError):
                raise HTTPException(400, f"{key} 必须是有限正数")
    if any(key in out for key in ("min_pass_rate", "max_failed", "allow_skipped",
                                  "gate_policy", "expected_cases", "required_cases")):
        try:
            quality = parse_quality_options(out)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        out["min_pass_rate"] = quality["min_pass_rate"]
        out["max_failed"] = quality["max_failed"]
        out["allow_skipped"] = quality["allow_skipped"]
        if isinstance(out.get("gate_policy"), dict):
            out["gate_policy"] = {**out["gate_policy"],
                                  "revision": quality["policy_revision"]}
    return out


@router.get("/schedules")
def list_schedules(project_id: int | None = None, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user)
        allowed = [project_id]
    q = db.query(m.Schedule).filter(m.Schedule.project_id.in_(allowed or [-1])).order_by(m.Schedule.id.desc())
    if project_id:
        q = q.filter_by(project_id=project_id)
    return [_dict(s) for s in q.all()]


@router.post("/schedules", status_code=201)
def create_schedule(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    name = str(body.get("name") or "").strip()
    target_type = str(body.get("target_type") or "")
    target_id = api_assets.parse_int(body.get("target_id") or 0, "target_id")
    cron_expr = str(body.get("cron") or "").strip()
    if not name:
        raise HTTPException(400, "名称必填")
    if target_type not in VALID_TARGET_TYPES:
        raise HTTPException(400, f"target_type 必须是 {sorted(VALID_TARGET_TYPES)} 之一")
    if target_id <= 0:
        raise HTTPException(400, "target_id 必须 > 0")
    _validate_cron(cron_expr)
    _validate_target(db, project_id, target_type, target_id, user)
    params = _validate_policy(body.get("params") or {})
    s = m.Schedule(
        project_id=project_id, name=name, target_type=target_type, target_id=target_id,
        cron=cron_expr, enabled=bool(body.get("enabled", True)), params=params,
        next_run_at=compute_next_run(cron_expr, _now()),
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
    api_assets.get_project(db, s.project_id, write=True, user=user)
    if "name" in body:
        s.name = str(body["name"]).strip() or s.name
    if "target_type" in body:
        if body["target_type"] not in VALID_TARGET_TYPES:
            raise HTTPException(400, "target_type 非法")
        s.target_type = body["target_type"]
    if "target_id" in body:
        s.target_id = api_assets.parse_int(body["target_id"], "target_id")
    if "params" in body:
        s.params = _validate_policy(body["params"] or {})
    if "target_type" in body or "target_id" in body:
        _validate_target(db, s.project_id, s.target_type, s.target_id, user)
    if "cron" in body:
        cron_expr = str(body["cron"] or "").strip()
        _validate_cron(cron_expr)
        s.cron = cron_expr
    if "enabled" in body:
        s.enabled = bool(body["enabled"])
        if not s.enabled:
            # 暂停后不再启动尚未开始的排队项；正在执行的目标不被强行中断。
            queued = _target_runs(db, s, include_queued=True)
            # 只处理属于本 schedule 的 queued，避免误暂停其他调度。
            own_queued = db.query(m.ScheduleRun).filter_by(
                schedule_id=s.id, status="scheduled").all()
            for sr in own_queued:
                if _response(sr).get("queued"):
                    _terminal(sr, "skipped", reason_code="schedule_paused",
                              error="调度已暂停，排队项取消")
        else:
            s.next_run_at = compute_next_run(s.cron, _now())
    # cron 变化后重算 next_run_at；普通参数修改保留原下次时间。
    if "cron" in body:
        s.next_run_at = compute_next_run(s.cron, _now())
    db.commit()
    db.refresh(s)
    return _dict(s)


@router.post("/schedules/{sched_id}/pause")
def pause_schedule(sched_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "w"))):
    return update_schedule(sched_id, {"enabled": False}, db=db, user=user)


@router.post("/schedules/{sched_id}/resume")
def resume_schedule(sched_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    return update_schedule(sched_id, {"enabled": True}, db=db, user=user)


@router.delete("/schedules/{sched_id}", status_code=204)
def delete_schedule(sched_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    api_assets.get_project(db, s.project_id, write=True, user=user)
    db.delete(s)
    db.commit()


@router.post("/schedules/{sched_id}/run")
def run_now(sched_id: int, response: Response,
            body: dict | None = Body(default=None),
            db: Session = Depends(get_session),
            user: dict = Depends(require_role("task", "w"))):
    """手动立即运行；与 cron 共用 skip/queue 和历史状态机。"""
    body = body or {}
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    api_assets.get_project(db, s.project_id, user=user, write=True)
    if isinstance(body.get("params"), dict):
        s.params = _validate_policy({**_params(s), **body["params"]})
    trigger_key = "manual:" + uuid.uuid4().hex
    now = _now()
    with _advisory_lock(db, _target_key(s)):
        active = _target_runs(db, s)
        actual = [x for x in active if x.status in ACTIVE_STATUSES or
                  _response(x).get("retry_wait")]
        if actual or any(_response(x).get("queued") for x in active):
            sr, action = _skip_or_queue(db, s, dedupe_key=trigger_key,
                                        scheduled_for=now, trigger="manual", active=active)
            if sr is None:
                raise HTTPException(409, "重复的手动触发请求")
            # 保留旧接口行为：手动请求后从当前时间重算 cron。
            s.next_run_at = compute_next_run(s.cron, now)
            db.commit()
            if action == "queued":
                response.status_code = 202
            elif sr.status == "skipped":
                response.status_code = 200
            return run_dict(sr)

        sr, created = _insert_run(db, s, dedupe_key=trigger_key, status="triggered",
                                  scheduled_for=now, trigger="manual")
        if sr is None or not created:
            raise HTTPException(409, "手动触发幂等冲突，请查询历史")
        # 顶层执行覆盖只对本次手动运行生效；confirm_write_scope 不写回调度，
        # 因而不会把一次人工确认变成后续 cron 的永久写授权。
        overrides = {key: body[key] for key in _EXECUTION_BODY_KEYS if key in body}
        if overrides:
            snapshot = dict(sr.execution_snapshot or {})
            snapshot["params"] = _validate_policy({**_params(s), **(snapshot.get("params") or {}),
                                                   **overrides})
            sr.execution_snapshot = snapshot
        sr.started_at = now
        _apply_lease(sr, s)
        _set_response(sr, accepted=True, reason_code="manual")
        s.last_run_at = now
        s.next_run_at = compute_next_run(s.cron, now)
        s.last_result = _schedule_result(sr)
        db.commit()
        sr_id = sr.id

    _spawn(sr_id)
    wait_seconds = _float_param(_params(s), "manual_wait_seconds",
                                float(os.environ.get("AI_TEST_SCHEDULE_MANUAL_WAIT", "10")), 0)
    if "wait_seconds" in body:
        wait_seconds = _float_param(body, "wait_seconds", wait_seconds, 0)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        db.expire_all()
        current = db.get(m.ScheduleRun, sr_id)
        if current is not None and current.status in FINAL_STATUSES:
            return run_dict(current)
        time.sleep(0.05)
    db.expire_all()
    current = db.get(m.ScheduleRun, sr_id)
    response.status_code = 202
    return run_dict(current)


@router.get("/schedules/{sched_id}/runs")
def list_schedule_runs(sched_id: int, status: str | None = None,
                       limit: int = 100, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "r"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    api_assets.get_project(db, s.project_id, user=user)
    q = db.query(m.ScheduleRun).filter_by(schedule_id=sched_id)
    if status:
        q = q.filter_by(status=status)
    rows = q.order_by(m.ScheduleRun.id.desc()).limit(min(max(limit, 1), 500)).all()
    return {"items": [run_dict(x) for x in rows], "total": len(rows),
            "schedule": _dict(s)}


@router.get("/schedules/{sched_id}/runs/{sr_id}")
def get_schedule_run(sched_id: int, sr_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "r"))):
    s = db.get(m.Schedule, sched_id)
    if s is None:
        raise HTTPException(404, "定时任务不存在")
    api_assets.get_project(db, s.project_id, user=user)
    sr = db.get(m.ScheduleRun, sr_id)
    if sr is None or sr.schedule_id != sched_id:
        raise HTTPException(404, "调度执行历史不存在")
    return run_dict(sr)


@router.get("/schedule-runs/{sr_id}")
def get_schedule_run_by_id(sr_id: int, db: Session = Depends(get_session),
                           user: dict = Depends(require_role("task", "r"))):
    sr = db.get(m.ScheduleRun, sr_id)
    if sr is None:
        raise HTTPException(404, "调度执行历史不存在")
    api_assets.get_project(db, sr.project_id, user=user)
    return run_dict(sr)


@router.get("/scheduler/status")
def scheduler_status(user: dict = Depends(require_role("system", "r"))):
    return {"instance_id": _INSTANCE_ID, "dialect": engine.dialect.name,
            "single_instance_enforced": engine.dialect.name == "sqlite",
            "started": _SCHEDULER_STARTED, "error": _SCHEDULER_ERROR,
            "active_workers": len([x for x in _WORKERS.values() if x.is_alive()]),
            "tick_interval_seconds": TICK_INTERVAL}


@router.get("/schedules/cron-preview")
def cron_preview(cron: str, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    _validate_cron(cron)
    return {"cron": cron, "next": preview_next_runs(cron, 5)}


# --------------------------- daemon 线程 ---------------------------
TICK_INTERVAL = int(os.environ.get("AI_TEST_SCHEDULER_TICK", "60"))


def _daemon() -> None:
    try:
        recover_expired_leases()
    except Exception as exc:  # noqa: BLE001
        log.warning("scheduler startup recovery failed: %s", exc)
    while not _SCHEDULER_STOP.is_set():
        try:
            tick_once()
        except Exception as exc:  # noqa: BLE001
            log.warning("scheduler tick failed: %s", exc)
        _SCHEDULER_STOP.wait(TICK_INTERVAL)


def start_scheduler(*, strict: bool | None = None) -> bool:
    """幂等启动后台 daemon；SQLite 第二实例不启动并给出机器可读错误。"""
    global _SCHEDULER_STARTED, _SCHEDULER_THREAD, _SCHEDULER_ERROR
    with _SCHEDULER_LOCK:
        if _SCHEDULER_STARTED:
            return False
        if os.environ.get("AI_TEST_DISABLE_SCHEDULER") == "1":
            _SCHEDULER_STARTED = True  # 标记已处理，不真正起线程。
            return False
        if not _is_pg():
            try:
                acquire_sqlite_scheduler_lock()
            except SchedulerSingleInstanceError as exc:
                _SCHEDULER_ERROR = str(exc)
                strict_mode = (os.environ.get("AI_TEST_SCHEDULER_STRICT") == "1"
                               if strict is None else strict)
                if strict_mode:
                    raise
                log.error("scheduler disabled: %s", exc)
                return False
        _SCHEDULER_ERROR = ""
        _SCHEDULER_STOP.clear()
        thread = threading.Thread(target=_daemon, name="scheduler-daemon", daemon=True)
        thread.start()
        _SCHEDULER_THREAD = thread
        _SCHEDULER_STARTED = True
        return True


def stop_scheduler(timeout: float = 5.0) -> None:
    """主要供隔离验收重启注入；停止 tick 并释放 SQLite 文件锁。"""
    global _SCHEDULER_STARTED, _SCHEDULER_THREAD
    _SCHEDULER_STOP.set()
    thread = _SCHEDULER_THREAD
    if thread is not None and thread.is_alive():
        thread.join(timeout)
    _SCHEDULER_THREAD = None
    _SCHEDULER_STARTED = False
    release_sqlite_scheduler_lock()


# 模块 import 时自启（离线验证脚本可设 AI_TEST_DISABLE_SCHEDULER=1 关闭）。
start_scheduler()
