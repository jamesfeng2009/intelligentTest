"""APP 自动化路由（P2-1 框架桩，Airtest 路线）。

- GET  /app/devices              设备池列表
- POST /app/devices              注册 / upsert 设备
- POST /app/devices/{serial}/heartbeat   设备端 agent 心跳
- GET  /app/cases                App 用例列表
- POST /app/cases                新建 App 用例
- POST /app/cases/{case_id}/run  执行用例（桩：驱动不可用时返回 simulated）

注意：当前为「框架版 · 待接入真机」。未装 airtest/pocoui 或设备未上线时，
run 接口照常跑完用例骨架并返回完整步骤证据，但 status 显式标为 "simulated"。
"""
from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import api_assets
from ..api_assets import accessible_project_ids, get_owned, require_project
from ..models import AppCase, AppRun
import appauto
from .auth import require_role

router = APIRouter(prefix="/app")


# ---------------- 设备池 ----------------
@router.get("/devices")
def list_devices(db: Session = Depends(get_session),
                 user: dict = Depends(require_role("project", "r"))):
    return appauto.pool.list_devices(db)


@router.post("/devices", status_code=201)
def register_device(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("project", "w"))):
    try:
        return appauto.pool.register_device(
            db,
            serial=str(body.get("serial", "")),
            name=str(body.get("name", "")),
            platform=str(body.get("platform", "Android")),
            capabilities=body.get("capabilities") or {},
        )
    except ValueError as e:
        raise HTTPException(400, str(e))


@router.post("/devices/{serial}/heartbeat")
def device_heartbeat(serial: str, body: dict | None = None,
                     db: Session = Depends(get_session),
                     user: dict = Depends(require_role("project", "w"))):
    try:
        return appauto.pool.heartbeat(db, serial, str((body or {}).get("status", "idle")))
    except LookupError as e:
        raise HTTPException(404, str(e))


# ---------------- App 用例 ----------------
def _case_to_dict(c: AppCase) -> dict:
    return {
        "id": c.id, "project_id": c.project_id, "name": c.name, "steps": c.steps or [],
        "created_at": c.created_at.isoformat() if c.created_at else "",
        "updated_at": c.updated_at.isoformat() if c.updated_at else "",
    }


@router.get("/cases")
def list_cases(project_id: int | None = None, db: Session = Depends(get_session),
               user: dict = Depends(require_role("project", "r"))):
    if project_id is not None:
        require_project(db, project_id, user=user)
        q = db.query(AppCase).filter_by(project_id=project_id)
    else:
        allowed = accessible_project_ids(db, user)
        q = db.query(AppCase).filter(AppCase.project_id.in_(allowed or [-1]))
    q = q.order_by(AppCase.id.desc())
    return [_case_to_dict(c) for c in q.limit(200).all()]


@router.post("/cases", status_code=201)
def create_case(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("project", "w"))):
    project_id = api_assets.body_int(body, "project_id")
    require_project(db, project_id, write=True, user=user)
    name = str(body.get("name", "")).strip()
    if not name:
        raise HTTPException(400, "用例名称必填")
    steps = body.get("steps") or []
    if not isinstance(steps, list):
        raise HTTPException(400, "steps 必须是数组")
    c = AppCase(project_id=project_id, name=name, steps=steps)
    db.add(c)
    db.commit()
    db.refresh(c)
    return _case_to_dict(c)


@router.post("/cases/{case_id}/run")
def run_case(case_id: int, body: dict | None = None, db: Session = Depends(get_session),
             user: dict = Depends(require_role("project", "w"))):
    c = get_owned(db, AppCase, case_id, label="App 用例", write=True, user=user)

    # 1) 选设备：页面可指定 serial，否则尝试从池子占一台 idle；占不到也不报错（桩）
    serial = str((body or {}).get("serial", "")).strip()
    leased: str | None = None
    try:
        dev = appauto.pool.acquire(db, serial)
        serial = dev.serial
        leased = serial
    except LookupError:
        pass  # 无设备也能跑桩

    # 2) 驱动：airtest 不可用 / 设备离线 → 自动降级 simulated
    driver = appauto.create_driver(serial)
    try:
        result = appauto.run_steps(driver, c.steps or [])
    finally:
        if leased:
            appauto.pool.release(db, leased)

    is_sim = driver.mode != "real"
    run_row = AppRun(
        app_case_id=c.id,
        status="simulated" if is_sim else result.get("status", "done"),
        result=result,
    )
    db.add(run_row)
    db.commit()
    db.refresh(run_row)

    return {
        "run_id": run_row.id,
        "case_id": c.id,
        "driver_mode": driver.mode,
        # 框架版桩：驱动不可用时显式声明 simulated，前端据此打标
        "status": "simulated" if is_sim else result.get("status", "done"),
        "total_steps": result.get("total_steps", 0),
        "passed": result.get("passed", 0),
        "failed": result.get("failed", 0),
        "duration_ms": result.get("duration_ms", 0),
        "steps": result.get("steps", []),
        "evidence": {
            "driver_mode": driver.mode,
            "serial": driver.serial,
            "steps": result.get("steps", []),
        },
        "executed_at": datetime.now().isoformat(),
    }
