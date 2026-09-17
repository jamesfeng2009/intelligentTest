"""API 自动化内核路由（接口库 / 环境 / 用例 / 变量池 / 导入 / 执行）。

自动挂载到 /api（见 web/app.py 的 router 自动发现）。
执行引擎在 agents/api_flow.py（纯函数，不直接碰 DB）。
"""
from __future__ import annotations

import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy.orm import Session

from .. import models as m
from ..db import get_session
from .auth import require_role
from agents import api_flow

import yaml  # 导出 YAML 用（requirements 已含 pyyaml）

router = APIRouter()


# ----------------------------- 序列化 -----------------------------

def _ep_dict(o: m.ApiEndpoint) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "folder": o.folder, "name": o.name,
        "method": o.method, "path": o.path, "protocol": getattr(o, "protocol", "http") or "http",
        "messages": getattr(o, "messages", None) or [],
        "base_url": o.base_url,
        "headers": o.headers or {}, "params": o.params or [], "body": o.body or {},
        "pre_script": o.pre_script or "", "post_script": o.post_script or "",
        "assertions": o.assertions or [], "extractors": o.extractors or [],
        "description": o.description or "",
        "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _env_dict(o: m.ApiEnvironment) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "name": o.name, "base_url": o.base_url,
        "headers": o.headers or {}, "variables": o.variables or {},
        "is_default": o.is_default, "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _case_dict(o: m.ApiCase) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "name": o.name, "description": o.description or "",
        "endpoint_id": o.endpoint_id, "environment_id": o.environment_id,
        "steps": o.steps or [], "variables": o.variables or {},
        "pre_script": o.pre_script or "", "post_script": o.post_script or "",
        "status": o.status, "tags": o.tags or [],
        "created_by": o.created_by, "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _var_dict(o: m.ApiVariablePool) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "environment_id": o.environment_id,
        "key": o.key, "value": o.value, "source": o.source, "ref_from": o.ref_from or "",
        "updated_at": str(o.updated_at),
    }


# ----------------------------- 接口库 CRUD -----------------------------

@router.get("/api-endpoints")
def list_endpoints(project_id: int | None = None, folder: str | None = None,
                   q: str | None = None, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    query = db.query(m.ApiEndpoint).order_by(m.ApiEndpoint.id.desc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    if folder:
        query = query.filter_by(folder=folder)
    if q:
        query = query.filter(m.ApiEndpoint.name.like(f"%{q}%"))
    return [_ep_dict(o) for o in query.limit(500).all()]


@router.get("/api-endpoints/export")
def export_endpoints(project_id: int = 0, format: str = "openapi3_json",
                     db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "r"))):
    """导出项目接口为 OpenAPI3(JSON/YAML) / Swagger2 / Postman v2.1，直接下载文件。"""
    query = db.query(m.ApiEndpoint)
    if project_id:
        query = query.filter_by(project_id=project_id)
    eps = [_ep_dict(o) for o in query.limit(2000).all()]
    try:
        serializer, spec, media_type = api_flow.export_endpoints(eps, format, title="API 接口库")
    except ValueError as e:
        raise HTTPException(400, str(e))
    if serializer == "yaml":
        body = yaml.safe_dump(spec, allow_unicode=True, sort_keys=False)
        filename = "openapi3.yaml"
    else:
        body = json.dumps(spec, ensure_ascii=False, indent=2)
        filename = {
            "swagger2": "swagger2.json",
            "postman21": "postman_collection.json",
        }.get((format or "").lower(), "openapi3.json")
    headers = {"Content-Disposition": f'attachment; filename="{filename}"'}
    return Response(content=body, media_type=media_type, headers=headers)


@router.post("/api-endpoints", status_code=201)
def create_endpoint(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    if not body.get("name") or not str(body["name"]).strip():
        raise HTTPException(400, "接口名称必填")
    if not body.get("path"):
        raise HTTPException(400, "接口路径 path 必填")
    o = m.ApiEndpoint(
        project_id=body.get("project_id") or 1,
        folder=body.get("folder") or "", name=str(body["name"]).strip(),
        method=str(body.get("method") or "GET").upper(), path=body["path"],
        protocol=(body.get("protocol") or "http").lower(),
        messages=body.get("messages") or [],
        base_url=body.get("base_url") or "", headers=body.get("headers") or {},
        params=body.get("params") or [], body=body.get("body") or {},
        pre_script=body.get("pre_script") or "", post_script=body.get("post_script") or "",
        assertions=body.get("assertions") or [], extractors=body.get("extractors") or [],
        description=body.get("description") or "",
    )
    db.add(o); db.commit(); db.refresh(o)
    return _ep_dict(o)


@router.put("/api-endpoints/{eid}")
def update_endpoint(eid: int, body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiEndpoint, eid)
    if o is None:
        raise HTTPException(404, "接口不存在")
    fields = ["folder", "name", "method", "path", "protocol", "messages", "base_url",
              "headers", "params", "body", "pre_script", "post_script", "assertions",
              "extractors", "description"]
    for k in fields:
        if k in body:
            setattr(o, k, body[k])
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _ep_dict(o)


@router.delete("/api-endpoints/{eid}", status_code=204)
def delete_endpoint(eid: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiEndpoint, eid)
    if o is None:
        raise HTTPException(404, "接口不存在")
    db.delete(o); db.commit()


# ----------------------------- 环境管理 -----------------------------

@router.get("/api-environments")
def list_environments(project_id: int | None = None, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "r"))):
    query = db.query(m.ApiEnvironment).order_by(m.ApiEnvironment.id.asc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    return [_env_dict(o) for o in query.all()]


@router.post("/api-environments", status_code=201)
def create_environment(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    if not body.get("name"):
        raise HTTPException(400, "环境名称必填")
    if body.get("is_default"):
        db.query(m.ApiEnvironment).filter_by(project_id=body.get("project_id") or 1).update({"is_default": False})
    o = m.ApiEnvironment(
        project_id=body.get("project_id") or 1, name=body["name"],
        base_url=body.get("base_url") or "", headers=body.get("headers") or {},
        variables=body.get("variables") or {}, is_default=bool(body.get("is_default")),
    )
    db.add(o); db.commit(); db.refresh(o)
    return _env_dict(o)


@router.put("/api-environments/{eid}")
def update_environment(eid: int, body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiEnvironment, eid)
    if o is None:
        raise HTTPException(404, "环境不存在")
    for k in ["name", "base_url", "headers", "variables"]:
        if k in body:
            setattr(o, k, body[k])
    if body.get("is_default"):
        db.query(m.ApiEnvironment).filter(m.ApiEnvironment.project_id == o.project_id,
                                           m.ApiEnvironment.id != eid).update({"is_default": False})
        o.is_default = True
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _env_dict(o)


@router.post("/api-environments/{eid}/set-default")
def set_default_environment(eid: int, db: Session = Depends(get_session),
                            user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiEnvironment, eid)
    if o is None:
        raise HTTPException(404, "环境不存在")
    db.query(m.ApiEnvironment).filter(m.ApiEnvironment.project_id == o.project_id,
                                       m.ApiEnvironment.id != eid).update({"is_default": False})
    o.is_default = True
    db.commit()
    return _env_dict(o)


@router.delete("/api-environments/{eid}", status_code=204)
def delete_environment(eid: int, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiEnvironment, eid)
    if o is None:
        raise HTTPException(404, "环境不存在")
    db.delete(o); db.commit()


# ----------------------------- 变量池 -----------------------------

@router.get("/api-variables")
def list_variables(project_id: int | None = None, environment_id: int = 0,
                   db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    query = db.query(m.ApiVariablePool).order_by(m.ApiVariablePool.id.asc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    if environment_id is not None:
        # 全局(0) + 指定环境
        query = query.filter((m.ApiVariablePool.environment_id == 0) |
                             (m.ApiVariablePool.environment_id == environment_id))
    return [_var_dict(o) for o in query.all()]


@router.post("/api-variables", status_code=201)
def upsert_variable(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    key = body.get("key")
    if not key:
        raise HTTPException(400, "变量 key 必填")
    project_id = body.get("project_id") or 1
    env_id = body.get("environment_id") or 0
    o = db.query(m.ApiVariablePool).filter_by(project_id=project_id, environment_id=env_id, key=key).first()
    if o is None:
        o = m.ApiVariablePool(project_id=project_id, environment_id=env_id, key=key,
                              value=str(body.get("value", "")), source=body.get("source") or "manual",
                              ref_from=body.get("ref_from") or "")
        db.add(o)
    else:
        o.value = str(body.get("value", ""))
        o.source = body.get("source") or o.source
        o.ref_from = body.get("ref_from") or o.ref_from
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _var_dict(o)


@router.delete("/api-variables/{vid}", status_code=204)
def delete_variable(vid: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiVariablePool, vid)
    if o is None:
        raise HTTPException(404, "变量不存在")
    db.delete(o); db.commit()


# ----------------------------- API 用例 CRUD -----------------------------

@router.get("/api-cases")
def list_cases(project_id: int | None = None, status: str | None = None,
               db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "r"))):
    query = db.query(m.ApiCase).order_by(m.ApiCase.id.desc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    if status:
        query = query.filter_by(status=status)
    return [_case_dict(o) for o in query.limit(300).all()]


@router.post("/api-cases", status_code=201)
def create_case(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    if not body.get("name"):
        raise HTTPException(400, "用例名称必填")
    o = m.ApiCase(
        project_id=body.get("project_id") or 1, name=body["name"],
        description=body.get("description") or "", endpoint_id=body.get("endpoint_id") or 0,
        environment_id=body.get("environment_id") or 0, steps=body.get("steps") or [],
        variables=body.get("variables") or {}, pre_script=body.get("pre_script") or "",
        post_script=body.get("post_script") or "", status=body.get("status") or "draft",
        tags=body.get("tags") or [], created_by=user.get("username", ""),
    )
    db.add(o); db.commit(); db.refresh(o)
    return _case_dict(o)


@router.put("/api-cases/{cid}")
def update_case(cid: int, body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiCase, cid)
    if o is None:
        raise HTTPException(404, "用例不存在")
    for k in ["name", "description", "endpoint_id", "environment_id", "steps", "variables",
              "pre_script", "post_script", "status", "tags"]:
        if k in body:
            setattr(o, k, body[k])
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _case_dict(o)


@router.delete("/api-cases/{cid}", status_code=204)
def delete_case(cid: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiCase, cid)
    if o is None:
        raise HTTPException(404, "用例不存在")
    db.delete(o); db.commit()


# ----------------------------- 多格式导入 -----------------------------

@router.post("/api-import")
def import_endpoints(body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    """导入 Postman v2.1 / cURL / HAR / Fiddler SAZ，批量建 api_endpoints。

    SAZ 为 zip 二进制，content 传 base64 文本（防 zip-slip）。
    """
    kind = body.get("kind") or body.get("type") or ""
    text = body.get("content") or body.get("text") or ""
    project_id = body.get("project_id") or 1
    folder = body.get("folder") or "导入"
    if not text:
        raise HTTPException(400, "缺少导入内容 content")
    try:
        parsed = api_flow.parse_import(kind, text)
    except ValueError as e:
        raise HTTPException(400, f"解析失败: {e}")
    created = []
    for p in parsed:
        o = m.ApiEndpoint(
            project_id=project_id, folder=folder, name=p.get("name") or "imported",
            method=p.get("method") or "GET", path=p.get("path") or "/",
            base_url=p.get("base_url") or "", headers=p.get("headers") or {},
            params=p.get("params") or [], body=p.get("body") or {},
            description=p.get("description") or "",
        )
        db.add(o)
        created.append(o)
    db.commit()
    return {"imported": len(created), "ids": [o.id for o in created]}


# ----------------------------- 执行 -----------------------------

def _collect_endpoint_ids(nodes: list, acc: set) -> None:
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        if n.get("type") == "request" and n.get("endpoint_id"):
            acc.add(int(n["endpoint_id"]))
        for child_key in ("then", "else", "body"):
            if isinstance(n.get(child_key), list):
                _collect_endpoint_ids(n[child_key], acc)


@router.post("/api-cases/{cid}/run")
def run_api_case(cid: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "w"))):
    o = db.get(m.ApiCase, cid)
    if o is None:
        raise HTTPException(404, "用例不存在")

    # 环境
    env = {"base_url": "", "headers": {}, "variables": {}}
    env_row = db.get(m.ApiEnvironment, o.environment_id) if o.environment_id else None
    if env_row is None:
        env_row = db.query(m.ApiEnvironment).filter_by(project_id=o.project_id, is_default=True).first()
    if env_row:
        env = {"base_url": env_row.base_url or "", "headers": env_row.headers or {},
               "variables": env_row.variables or {}}
        env_id = env_row.id
    else:
        env_id = 0

    # 变量池（全局 + 当前环境）
    pool_rows = db.query(m.ApiVariablePool).filter(
        m.ApiVariablePool.project_id == o.project_id,
        (m.ApiVariablePool.environment_id == 0) | (m.ApiVariablePool.environment_id == env_id),
    ).all()
    pool = {r.key: r.value for r in pool_rows}

    # 加载步骤引用到的所有 endpoint
    used_ids: set[int] = set()
    _collect_endpoint_ids(o.steps or [], used_ids)
    if o.endpoint_id:
        used_ids.add(int(o.endpoint_id))
    eps = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.id.in_(used_ids)).all() if used_ids else []
    endpoints_by_id = {e.id: _ep_dict(e) for e in eps}

    case_dict = _case_dict(o)
    evidence = api_flow.run_case(case_dict, endpoints_by_id=endpoints_by_id, env=env, variable_pool=pool)

    # 写 asset_runs 证据
    run_row = m.AssetRun(
        project_id=o.project_id, target_type="api_case", target_id=o.id,
        engine="api_flow", status=evidence["status"],
        total=evidence["total"], passed=evidence["passed"], failed=evidence["failed"],
        steps=evidence["steps"], summary=f"{evidence['passed']}/{evidence['total']} 通过",
        trigger_by=user.get("username", ""), started_at=datetime.now(), finished_at=datetime.now(),
    )
    db.add(run_row); db.commit(); db.refresh(run_row)
    evidence["run_id"] = run_row.id
    return evidence
