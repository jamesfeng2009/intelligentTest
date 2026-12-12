"""通知中心（Shard C · 通知）。

双层成功标志（绝不复用一个 success）：
- task_event = success / failure  —— 任务本身（asset_run）执行成败
- delivered  = true / false       —— 该渠道是否投递成功
一条 run 结束后按规则匹配，对每个通道各落一条 NotifyRecord，二者分别记录。

- 通道   /api/notify-channels  CRUD：email(SMTP) / feishu / wecom / dingtalk(webhook)
- 规则   /api/notify-rules     CRUD：on_success / on_failure 两个独立开关，channels 多选
- 投递   /api/notify-records   只读列表
- 派发   evaluate_and_dispatch(db, run_id) 暴露给调度轮询调用（B/D 无需改动）
"""
from __future__ import annotations

import json
import logging
import smtplib
from email.message import EmailMessage
from typing import Any

import requests
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..db import get_session
from .. import models as m
from .. import api_assets
from ..api_assets import accessible_project_ids
from .auth import require_role
from .evidence import FAILURE_STATUSES, SUCCESS_STATUSES

router = APIRouter()
log = logging.getLogger("uvicorn.error")

VALID_CHANNEL_TYPES = {"email", "feishu", "wecom", "dingtalk"}
MASK = "********"  # 回显脱敏哨兵；提交原样等于此值则视为"未修改"
SECRET_KEYS = {"password", "webhook", "secret", "token", "access_token"}


# --------------------------- 序列化 / 脱敏 ---------------------------
def _mask_config(cfg: dict) -> dict:
    out = dict(cfg or {})
    for k in list(out.keys()):
        if k in SECRET_KEYS and out[k]:
            out[k] = MASK
    return out


def _clean_incoming(cfg: dict, existing: dict | None) -> dict:
    """提交配置：丢弃空值；若敏感字段等于脱敏哨兵则沿用旧值。"""
    out = dict(existing or {})
    for k, v in (cfg or {}).items():
        if v is None:
            continue
        v = str(v) if not isinstance(v, (dict, list)) else v
        if k in SECRET_KEYS and v == MASK:
            continue  # 未修改
        if v == "":
            continue
        out[k] = v
    return out


def _require_project(db: Session, project_id: int, user: dict, *, write: bool = False):
    from ..api_assets import require_project
    return require_project(db, int(project_id or 0), write=write, user=user)


def _can_read_project(db: Session, project_id: int, user: dict) -> bool:
    if int(project_id or 0) == 0:
        return True
    from ..api_assets import can_access_project
    project = db.get(m.Project, int(project_id))
    return project is not None and can_access_project(db, project, user=user, write=False)


def _channel(db: Session, ch_id: int, user: dict, *, write: bool = False) -> m.NotifyChannel:
    ch = db.get(m.NotifyChannel, int(ch_id or 0))
    if ch is None:
        raise HTTPException(404, "通道不存在")
    if ch.project_id:
        _require_project(db, ch.project_id, user, write=write)
    elif write and user.get("role") != "admin":
        raise HTTPException(403, "仅管理员可修改全局通知通道")
    return ch


def _rule(db: Session, rule_id: int, user: dict, *, write: bool = False) -> m.NotifyRule:
    rule = db.get(m.NotifyRule, int(rule_id or 0))
    if rule is None:
        raise HTTPException(404, "规则不存在")
    if rule.project_id:
        _require_project(db, rule.project_id, user, write=write)
    elif write and user.get("role") != "admin":
        raise HTTPException(403, "仅管理员可修改全局通知规则")
    return rule


def _check_channels(db: Session, project_id: int, channel_ids: list[int], user: dict) -> None:
    for cid in channel_ids:
        ch = db.get(m.NotifyChannel, int(cid))
        if ch is None or not ch.enabled:
            raise HTTPException(422, f"通知通道 {cid} 不存在或未启用")
        if ch.project_id and int(ch.project_id) != int(project_id or 0):
            raise HTTPException(422, f"通道 {cid} 不属于当前项目")
        elif not ch.project_id and project_id:
            # 项目规则可以使用管理员创建的全局通道。
            continue


def _channel_dict(c: m.NotifyChannel) -> dict:
    return {
        "id": c.id, "project_id": c.project_id, "name": c.name,
        "channel_type": c.channel_type, "config": _mask_config(c.config or {}),
        "enabled": c.enabled, "created_at": c.created_at.isoformat() if c.created_at else None,
    }


def _rule_dict(r: m.NotifyRule) -> dict:
    return {
        "id": r.id, "project_id": r.project_id, "name": r.name,
        "channel_ids": r.channel_ids or [],
        "on_success": r.on_success, "on_failure": r.on_failure,
        "target_type": r.target_type, "target_id": r.target_id,
        "enabled": r.enabled, "created_at": r.created_at.isoformat() if r.created_at else None,
    }


def _record_dict(rec: m.NotifyRecord) -> dict:
    return {
        "id": rec.id, "rule_id": rec.rule_id, "channel_id": rec.channel_id,
        "project_id": rec.project_id, "run_type": rec.run_type,
        "run_id": rec.run_id, "task_event": rec.task_event,
        "delivered": rec.delivered, "detail": rec.detail or "",
        "created_at": rec.created_at.isoformat() if rec.created_at else None,
    }


# --------------------------- 通道 CRUD ---------------------------
@router.get("/notify-channels")
def list_channels(project_id: int | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("system", "r"))):
    if project_id is not None:
        if project_id:
            _require_project(db, project_id, user)
        q = db.query(m.NotifyChannel).filter(
            (m.NotifyChannel.project_id == project_id) | (m.NotifyChannel.project_id == 0))
    else:
        q = db.query(m.NotifyChannel)
        if user.get("role") != "admin":
            allowed = [pid for pid in accessible_project_ids(db, user) if pid]
            q = q.filter(m.NotifyChannel.project_id.in_(allowed + [0]))
    return [_channel_dict(c) for c in q.order_by(m.NotifyChannel.id.desc()).all()]


@router.post("/notify-channels", status_code=201)
def create_channel(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("system", "w"))):
    name = str(body.get("name") or "").strip()
    ctype = str(body.get("channel_type") or "")
    raw_project_id = body.get("project_id")
    project_id = api_assets.parse_int(0 if raw_project_id in (None, "") else raw_project_id,
                                      "project_id")
    if project_id:
        _require_project(db, project_id, user, write=True)
    elif user.get("role") != "admin":
        raise HTTPException(403, "仅管理员可创建全局通知通道")
    if not name:
        raise HTTPException(400, "通道名称必填")
    if ctype not in VALID_CHANNEL_TYPES:
        raise HTTPException(400, f"channel_type 必须是 {sorted(VALID_CHANNEL_TYPES)} 之一")
    ch = m.NotifyChannel(
        project_id=project_id, name=name, channel_type=ctype,
        config=_clean_incoming(body.get("config") or {}, {}),
        enabled=bool(body.get("enabled", True)),
    )
    db.add(ch)
    db.commit()
    db.refresh(ch)
    return _channel_dict(ch)


@router.put("/notify-channels/{ch_id}")
def update_channel(ch_id: int, body: dict, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("system", "w"))):
    ch = _channel(db, ch_id, user, write=True)
    if "name" in body:
        ch.name = str(body["name"]).strip() or ch.name
    if "channel_type" in body:
        if body["channel_type"] not in VALID_CHANNEL_TYPES:
            raise HTTPException(400, "channel_type 非法")
        ch.channel_type = body["channel_type"]
    if "config" in body:
        ch.config = _clean_incoming(body["config"] or {}, ch.config or {})
    if "enabled" in body:
        ch.enabled = bool(body["enabled"])
    db.commit()
    db.refresh(ch)
    return _channel_dict(ch)


@router.delete("/notify-channels/{ch_id}", status_code=204)
def delete_channel(ch_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("system", "w"))):
    ch = _channel(db, ch_id, user, write=True)
    db.delete(ch)
    db.commit()


# --------------------------- 规则 CRUD ---------------------------
@router.get("/notify-rules")
def list_rules(project_id: int | None = None, db: Session = Depends(get_session),
               user: dict = Depends(require_role("system", "r"))):
    if project_id is not None:
        if project_id:
            _require_project(db, project_id, user)
        q = db.query(m.NotifyRule).filter(
            (m.NotifyRule.project_id == project_id) | (m.NotifyRule.project_id == 0))
    else:
        q = db.query(m.NotifyRule)
        if user.get("role") != "admin":
            allowed = [pid for pid in accessible_project_ids(db, user) if pid]
            q = q.filter(m.NotifyRule.project_id.in_(allowed + [0]))
    return [_rule_dict(r) for r in q.order_by(m.NotifyRule.id.desc()).all()]


@router.post("/notify-rules", status_code=201)
def create_rule(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("system", "w"))):
    name = str(body.get("name") or "").strip()
    project_id = api_assets.body_int(body, "project_id")
    if project_id:
        _require_project(db, project_id, user, write=True)
    elif user.get("role") != "admin":
        raise HTTPException(403, "仅管理员可创建全局通知规则")
    if not name:
        raise HTTPException(400, "规则名称必填")
    chs = body.get("channel_ids") or []
    if not isinstance(chs, list) or not chs:
        raise HTTPException(400, "至少选择一个通知通道")
    _check_channels(db, project_id, [int(x) for x in chs], user)
    r = m.NotifyRule(
        project_id=project_id, name=name,
        channel_ids=[int(x) for x in chs],
        on_success=bool(body.get("on_success", True)),
        on_failure=bool(body.get("on_failure", True)),
        target_type=str(body.get("target_type") or ""),
        target_id=api_assets.body_int(body, "target_id"),
        enabled=bool(body.get("enabled", True)),
    )
    db.add(r)
    db.commit()
    db.refresh(r)
    return _rule_dict(r)


@router.put("/notify-rules/{rule_id}")
def update_rule(rule_id: int, body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("system", "w"))):
    r = _rule(db, rule_id, user, write=True)
    if "channel_ids" in body:
        _check_channels(db, r.project_id, [int(x) for x in (body["channel_ids"] or [])], user)
    if "name" in body:
        r.name = str(body["name"]).strip() or r.name
    if "channel_ids" in body:
        r.channel_ids = [int(x) for x in (body["channel_ids"] or [])]
    if "on_success" in body:
        r.on_success = bool(body["on_success"])
    if "on_failure" in body:
        r.on_failure = bool(body["on_failure"])
    if "target_type" in body:
        r.target_type = str(body["target_type"] or "")
    if "target_id" in body:
        r.target_id = api_assets.body_int(body, "target_id")
    if "enabled" in body:
        r.enabled = bool(body["enabled"])
    db.commit()
    db.refresh(r)
    return _rule_dict(r)


@router.delete("/notify-rules/{rule_id}", status_code=204)
def delete_rule(rule_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("system", "w"))):
    r = _rule(db, rule_id, user, write=True)
    db.delete(r)
    db.commit()


# --------------------------- 投递记录（只读） ---------------------------
@router.get("/notify-records")
def list_records(run_id: int | None = None, run_type: str | None = None,
                 project_id: int | None = None, limit: int = 200,
                 db: Session = Depends(get_session),
                 user: dict = Depends(require_role("system", "r"))):
    q = db.query(m.NotifyRecord)
    if run_id is not None:
        q = q.filter(m.NotifyRecord.run_id == run_id)
    if run_type:
        q = q.filter(m.NotifyRecord.run_type == run_type)
    if project_id is not None:
        if project_id:
            _require_project(db, project_id, user)
        elif user.get("role") != "admin":
            raise HTTPException(404, "全局历史通知仅管理员可查看")
        q = q.filter(m.NotifyRecord.project_id == project_id)
    elif user.get("role") != "admin":
        allowed = [pid for pid in accessible_project_ids(db, user) if pid]
        # 新记录有 project_id；旧记录通过所属规则推断，不能默认全部可见。
        visible_rule_ids = [x[0] for x in db.query(m.NotifyRule.id).filter(
            m.NotifyRule.project_id.in_(allowed)).all()]
        q = q.filter(or_(m.NotifyRecord.project_id.in_(allowed),
                         m.NotifyRecord.rule_id.in_(visible_rule_ids)))
    rows = q.order_by(m.NotifyRecord.id.desc()).limit(min(max(limit, 1), 1000)).all()
    if user.get("role") != "admin" and project_id is None:
        rows = [x for x in rows if x.project_id and _can_read_project(db, x.project_id, user)]
    elif run_id is not None and rows:
        # 即使调用方未给 project_id，也不能凭全局角色读取其他项目 run 的记录。
        for row in rows:
            pid = row.project_id
            if not pid:
                rule = db.get(m.NotifyRule, row.rule_id)
                pid = rule.project_id if rule else 0
            if not pid or not _can_read_project(db, pid, user):
                raise HTTPException(404, "运行不存在或无权访问")
    return [_record_dict(x) for x in rows]


# --------------------------- 消息组装与投递 ---------------------------
def _build_message(run: m.AssetRun, task_event: str) -> str:
    title = "✅ 测试执行成功" if task_event == "success" else "❌ 测试执行失败"
    started = run.started_at.strftime("%Y-%m-%d %H:%M:%S") if run.started_at else "—"
    finished = run.finished_at.strftime("%Y-%m-%d %H:%M:%S") if run.finished_at else "—"
    lines = [
        f"{title}（运行 #{run.id}）",
        f"目标：{run.target_type} #{run.target_id}",
        f"引擎/浏览器：{run.engine or '—'} / {run.browser or '—'}",
        f"通过/总数/失败：{run.passed}/{run.total}/{run.failed}",
        f"触发方式：{run.trigger_type or 'manual'}（{run.trigger_by or ''}）",
        f"开始：{started}  结束：{finished}",
    ]
    if run.summary:
        lines.append(f"摘要：{run.summary}")
    return "\n".join(lines)


def deliver_email(cfg: dict, text: str) -> tuple[bool, str]:
    host = cfg.get("host")
    port = int(cfg.get("port") or 465)
    user = cfg.get("user")
    password = cfg.get("password")
    sender = cfg.get("from") or user
    to_addr = cfg.get("to")
    if not host or not user or not to_addr:
        return False, "email 配置缺少 host/user/to"
    if isinstance(to_addr, str):
        to_list = [a.strip() for a in to_addr.split(",") if a.strip()]
    else:
        to_list = [str(a) for a in to_addr]
    msg = EmailMessage()
    msg["Subject"] = text.splitlines()[0] if text else "测试通知"
    msg["From"] = sender
    msg["To"] = ", ".join(to_list)
    msg.set_content(text)
    use_ssl = port in (465, 587) or str(cfg.get("ssl", "")).lower() in ("1", "true", "yes")
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=15) as s:
            if password:
                s.login(user, password)
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=15) as s:
            s.ehlo()
            if port == 587:
                s.starttls()
                s.ehlo()
            if password:
                s.login(user, password)
            s.send_message(msg)
    return True, f"email -> {','.join(to_list)}"


def deliver_webhook(channel_type: str, cfg: dict, text: str) -> tuple[bool, str]:
    url = cfg.get("webhook")
    if not url:
        return False, "webhook 未配置"
    if channel_type == "feishu":
        payload = {"msg_type": "text", "content": {"text": text}}
    elif channel_type == "wecom":
        payload = {"msgtype": "text", "text": {"content": text}}
    elif channel_type == "dingtalk":
        payload = {"msgtype": "text", "text": {"content": text}}
    else:
        return False, f"未知 webhook 类型 {channel_type}"
    resp = requests.post(url, data=json.dumps(payload), timeout=10,
                         headers={"Content-Type": "application/json"})
    # 飞书/企微/钉钉均以非 2xx 表示失败；钉钉 errcode=0 成功
    if resp.status_code >= 400:
        return False, f"HTTP {resp.status_code}: {resp.text[:200]}"
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return True, "accepted"
    errcode = body.get("errcode")
    if errcode not in (0, None):
        return False, f"errcode={errcode} {body.get('errmsg', '')}"
    return True, "accepted"


def deliver(channel: m.NotifyChannel, text: str) -> tuple[bool, str]:
    cfg = channel.config or {}
    try:
        if channel.channel_type == "email":
            return deliver_email(cfg, text)
        return deliver_webhook(channel.channel_type, cfg, text)
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


# --------------------------- 规则匹配与派发 ---------------------------
def _task_event_of(run: m.AssetRun) -> str | None:
    if run.status in SUCCESS_STATUSES:
        return "success"
    if run.status in FAILURE_STATUSES:
        return "failure"
    return None  # 运行中 / 其他态，不通知


def _rule_matches(rule: m.NotifyRule, run: m.AssetRun, task_event: str) -> bool:
    if not rule.enabled:
        return False
    # 任务级开关：成功才通知 / 失败才通知，二者独立
    if task_event == "success" and not rule.on_success:
        return False
    if task_event == "failure" and not rule.on_failure:
        return False
    # 项目过滤：rule.project_id=0 为全局；否则需与 run 同项目
    if rule.project_id and rule.project_id != run.project_id:
        return False
    # 目标过滤：target_type 空=全部；否则需匹配；target_id=0 全部
    if rule.target_type and run.target_type != rule.target_type:
        return False
    if rule.target_id and rule.target_id != run.target_id:
        return False
    return True


def evaluate_and_dispatch(db: Session, run_id: int) -> int:
    """对一次结束的 run 做规则匹配并向各通道投递，落 NotifyRecord。

    返回本次新增的记录条数。幂等：该 run 已有记录则直接返回 0。
    双层标志：task_event 记任务成败；delivered 记单渠道投递成败，互不混用。
    """
    run = db.get(m.AssetRun, run_id)
    if run is None:
        return 0
    task_event = _task_event_of(run)
    if task_event is None:
        return 0
    # 幂等：该 run 已派发过则跳过
    already = db.query(m.NotifyRecord).filter(
        m.NotifyRecord.run_id == run_id,
        or_((m.NotifyRecord.run_type == "asset") &
            (m.NotifyRecord.project_id == run.project_id),
            (m.NotifyRecord.run_type == "") &
            m.NotifyRecord.project_id.in_([0, run.project_id]))).first()
    if already is not None:
        return 0

    text = _build_message(run, task_event)
    added = 0
    rules = db.query(m.NotifyRule).filter_by(enabled=True).all()
    for rule in rules:
        if not _rule_matches(rule, run, task_event):
            continue
        for cid in (rule.channel_ids or []):
            ch = db.get(m.NotifyChannel, int(cid))
            if ch is None or not ch.enabled:
                continue
            delivered, detail = deliver(ch, text)
            rec = m.NotifyRecord(
                rule_id=rule.id, channel_id=ch.id, project_id=run.project_id,
                run_type="asset", run_id=run_id,
                task_event=task_event, delivered=bool(delivered), detail=detail,
            )
            db.add(rec)
            added += 1
    db.commit()
    return added


def poll_pending_notifications(db: Session) -> int:
    """扫描最近已结束但尚无 NotifyRecord 的 run，逐个派发。由调度 daemon 调用。"""
    runs = (db.query(m.AssetRun)
            .filter(m.AssetRun.status.in_(list(SUCCESS_STATUSES | FAILURE_STATUSES)))
            .order_by(m.AssetRun.id.desc()).limit(100).all())
    dispatched = 0
    for run in runs:
        already = db.query(m.NotifyRecord).filter(
            m.NotifyRecord.run_id == run.id,
            or_((m.NotifyRecord.run_type == "asset") &
                (m.NotifyRecord.project_id == run.project_id),
                (m.NotifyRecord.run_type == "") &
                m.NotifyRecord.project_id.in_([0, run.project_id]))).first()
        if already is not None:
            continue
        try:
            dispatched += evaluate_and_dispatch(db, run.id)
        except Exception as e:  # noqa: BLE001
            log.warning("dispatch run #%s failed: %s", run.id, e)
    return dispatched
