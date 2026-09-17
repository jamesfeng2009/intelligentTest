"""APP 设备池抽象（P2-1 框架桩）。

DB 表 app_devices 已就绪；本模块提供「注册 / 心跳 / 占用 / 释放」的领域封装，
路由只调这些函数，不直接拼 SQL。无真机时设备也可以由页面手工注册为 simulated。
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy.orm import Session

from web.models import AppDevice

# 心跳超过该时长未上报即判 offline（秒）
HEARTBEAT_TIMEOUT_SEC = 90


def list_devices(db: Session) -> list[dict[str, Any]]:
    rows = db.query(AppDevice).order_by(AppDevice.id.asc()).all()
    return [_to_dict(r) for r in rows]


def register_device(db: Session, serial: str, name: str = "",
                    platform: str = "Android", capabilities: dict | None = None) -> dict[str, Any]:
    """按 serial upsert：重复注册只刷新名称/平台/能力，不重置心跳。"""
    serial = (serial or "").strip()
    if not serial:
        raise ValueError("serial 不能为空")
    row = db.query(AppDevice).filter_by(serial=serial).one_or_none()
    if row is None:
        row = AppDevice(serial=serial, status="idle")
        db.add(row)
    row.name = name or row.name or serial
    row.platform = platform or row.platform or "Android"
    row.capabilities = capabilities or row.capabilities or {}
    db.commit()
    db.refresh(row)
    return _to_dict(row)


def heartbeat(db: Session, serial: str, status: str = "idle") -> dict[str, Any]:
    """设备端 agent 周期上报；不存在则 404 语义（由路由转 HTTPException）。"""
    row = db.query(AppDevice).filter_by(serial=serial).one_or_none()
    if row is None:
        raise LookupError(f"设备未注册: {serial}")
    row.last_heartbeat_at = datetime.now()
    if status in {"idle", "busy", "offline"}:
        row.status = status
    db.commit()
    db.refresh(row)
    return _to_dict(row)


def acquire(db: Session, serial: str) -> AppDevice:
    """占用一台 idle 设备跑用例；无可用设备抛 LookupError。"""
    row = db.query(AppDevice).filter_by(serial=serial).one_or_none() if serial else \
        db.query(AppDevice).filter_by(status="idle").order_by(AppDevice.id.asc()).first()
    if row is None:
        raise LookupError("设备池无可用设备")
    row.status = "busy"
    db.commit()
    return row


def release(db: Session, serial: str) -> None:
    row = db.query(AppDevice).filter_by(serial=serial).one_or_none()
    if row is not None:
        row.status = "idle"
        db.commit()


def _is_offline(row: AppDevice) -> bool:
    if row.last_heartbeat_at is None:
        return False  # 手工注册、从未心跳的设备不算 offline，保持 idle
    return datetime.now() - row.last_heartbeat_at > timedelta(seconds=HEARTBEAT_TIMEOUT_SEC)


def _to_dict(row: AppDevice) -> dict[str, Any]:
    return {
        "id": row.id,
        "serial": row.serial,
        "name": row.name,
        "platform": row.platform,
        "status": "offline" if _is_offline(row) else row.status,
        "capabilities": row.capabilities or {},
        "last_heartbeat_at": row.last_heartbeat_at.isoformat() if row.last_heartbeat_at else "",
        "created_at": row.created_at.isoformat() if row.created_at else "",
    }
