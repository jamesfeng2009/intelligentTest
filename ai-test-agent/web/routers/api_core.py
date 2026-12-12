"""API 自动化内核路由（接口库 / 环境 / 用例 / 变量池 / 导入 / 执行）。

自动挂载到 /api（见 web/app.py 的 router 自动发现）。
执行引擎在 agents/api_flow.py（纯函数，不直接碰 DB）。
"""
from __future__ import annotations

import copy
import hashlib
import json
import logging
import threading
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Response
import sqlalchemy as sa
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from .. import models as m
from ..db import get_session
from .auth import require_role
from agents import api_flow
from web import api_assets, api_specs, traceability
logger = logging.getLogger(__name__)

from web.execution import (CiWriteFenceLost, apply_gate, enforce_ci_asset_write,
                           ensure_strict_json_evidence, evaluate_gate,
                           parse_quality_options, parse_run_metadata,
                           sanitize_error, summarize)

import yaml  # 导出 YAML 用（requirements 已含 pyyaml）

router = APIRouter()
_IMPORT_LOCK = threading.Lock()


# ----------------------------- 序列化 -----------------------------

def _ep_dict(o: m.ApiEndpoint, *, for_execution: bool = False) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "folder": o.folder, "name": o.name,
        "method": o.method, "path": o.path, "protocol": getattr(o, "protocol", "http") or "http",
        "messages": getattr(o, "messages", None) or [],
        "base_url": o.base_url,
        "headers": (o.headers or {}) if for_execution else _mask_secrets(o.headers or {}),
        "params": (o.params or []) if for_execution else api_assets.redact_evidence(o.params or []),
        "body": (o.body or {}) if for_execution else api_assets.redact_evidence(o.body or {}),
        "pre_script": o.pre_script or "", "post_script": o.post_script or "",
        "assertions": o.assertions or [], "extractors": o.extractors or [],
        "description": o.description or "",
        "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _mask_secrets(values: dict | None) -> dict:
    return api_assets.sanitize_variables(values or {})


def _preserve_masked(old, new):
    """前端回传掩码时按步骤身份/结构恢复旧密钥，禁止按数组下标串位。"""
    return api_assets.restore_masked_secrets(old, new)


def _env_dict(o: m.ApiEnvironment) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "name": o.name, "base_url": o.base_url,
        "headers": _mask_secrets(o.headers or {}), "variables": _mask_secrets(o.variables or {}),
        "is_default": o.is_default,
        "environment_type": getattr(o, "environment_type", "test") or "test",
        "cleanup_allowed": bool(getattr(o, "cleanup_allowed", False)),
        "cleanup_methods": getattr(o, "cleanup_methods", None) or ["DELETE"],
        "cleanup_path_whitelist": getattr(o, "cleanup_path_whitelist", None) or [],
        "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _case_dict(o: m.ApiCase, *, for_execution: bool = False) -> dict:
    """API 输出默认脱敏；执行器必须取数据库原值，不能拿掩码当凭证。"""
    return {
        "id": o.id, "project_id": o.project_id, "name": o.name, "description": o.description or "",
        "endpoint_id": o.endpoint_id, "environment_id": o.environment_id,
        "steps": (o.steps or []) if for_execution else api_assets.redact_evidence(o.steps or []),
        "setup_steps": (getattr(o, "setup_steps", None) or []) if for_execution
        else api_assets.redact_evidence(getattr(o, "setup_steps", None) or []),
        "teardown_steps": (getattr(o, "teardown_steps", None) or []) if for_execution
        else api_assets.redact_evidence(getattr(o, "teardown_steps", None) or []),
        "cleanup_policy": getattr(o, "cleanup_policy", None) or {},
        "required_variables": getattr(o, "required_variables", None) or [],
        "resource_plan": getattr(o, "resource_plan", None) or {},
        "variables": (o.variables or {}) if for_execution
        else api_assets.sanitize_variables(o.variables or {}),
        "pre_script": o.pre_script or "", "post_script": o.post_script or "",
        "status": o.status, "tags": o.tags or [],
        "source": getattr(o, "source", None) or {}, "review": getattr(o, "review", None) or {},
        "version": getattr(o, "version", 1) or 1,
        "content_hash": getattr(o, "content_hash", "") or "",
        "created_by": o.created_by, "created_at": str(o.created_at), "updated_at": str(o.updated_at),
    }


def _suite_dict(o: m.ApiSuite, links: list[m.ApiSuiteCase] | None = None) -> dict:
    data = {
        "id": o.id, "project_id": o.project_id, "name": o.name,
        "description": o.description or "", "environment_id": o.environment_id,
        "variables": api_assets.sanitize_variables(o.variables or {}),
        "fail_strategy": o.fail_strategy, "execution_mode": o.execution_mode,
        "status": o.status, "tags": o.tags or [], "created_by": o.created_by,
        "created_at": str(o.created_at), "updated_at": str(o.updated_at),
        "case_count": len(links or []),
    }
    if links is not None:
        data["cases"] = [{
            "link_id": link.id, "case_id": link.case_id, "sort_order": link.sort_order,
            "enabled": link.enabled, "critical": link.critical,
            "variables": api_assets.sanitize_variables(link.variables or {}),
        } for link in links]
    return data


def _var_dict(o: m.ApiVariablePool) -> dict:
    return {
        "id": o.id, "project_id": o.project_id, "environment_id": o.environment_id,
        "key": o.key,
        "value": "********" if o.value not in (None, "") and api_assets.is_secret_key(o.key) else o.value,
        "source": o.source, "ref_from": o.ref_from or "",
        "updated_at": str(o.updated_at),
    }


# ----------------------------- 接口库 CRUD -----------------------------

@router.get("/api-endpoints")
def list_endpoints(project_id: int | None = None, folder: str | None = None,
                   q: str | None = None, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user, write=True)
        allowed = [project_id]
    query = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.project_id.in_(allowed or [-1])).order_by(m.ApiEndpoint.id.desc())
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
    allowed = api_assets.accessible_project_ids(db, user)
    query = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.project_id.in_(allowed + [0] if allowed else [0, -1]))
    if project_id:
        api_assets.get_project(db, project_id, user=user, write=True)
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
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    o = m.ApiEndpoint(
        project_id=project_id,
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
    o = api_assets.get_owned(db, m.ApiEndpoint, eid, label="接口", write=True, user=user)
    fields = ["folder", "name", "method", "path", "protocol", "messages", "base_url",
              "headers", "params", "body", "pre_script", "post_script", "assertions",
              "extractors", "description"]
    for k in fields:
        if k in body:
            setattr(o, k, _preserve_masked(getattr(o, k, None), body[k]))
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _ep_dict(o)


@router.delete("/api-endpoints/{eid}", status_code=204)
def delete_endpoint(eid: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiEndpoint, eid, label="接口", write=True, user=user)
    db.delete(o); db.commit()


# ----------------------------- 环境管理 -----------------------------

@router.get("/api-environments")
def list_environments(project_id: int | None = None, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user, write=True)
        allowed = [project_id]
    query = db.query(m.ApiEnvironment).filter(m.ApiEnvironment.project_id.in_(allowed or [-1])).order_by(m.ApiEnvironment.id.asc())
    if project_id:
        query = query.filter_by(project_id=project_id)
    return [_env_dict(o) for o in query.all()]


@router.post("/api-environments", status_code=201)
def create_environment(body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    if not body.get("name"):
        raise HTTPException(400, "环境名称必填")
    project_id = api_assets.parse_int(body.get("project_id") or 1, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    if body.get("is_default"):
        db.query(m.ApiEnvironment).filter_by(project_id=project_id).update({"is_default": False})
    for field in ("headers", "variables"):
        if field in body:
            if not isinstance(body[field], dict):
                raise HTTPException(400, f"{field} 必须是对象")
            api_assets.reject_unresolved_masks(body[field], field)
    for field in ("cleanup_methods", "cleanup_path_whitelist"):
        if field in body and not isinstance(body[field], list):
            raise HTTPException(400, f"{field} 必须是数组")
    o = m.ApiEnvironment(
        project_id=project_id, name=body["name"],
        base_url=body.get("base_url") or "", headers=body.get("headers") or {},
        variables=body.get("variables") or {}, is_default=bool(body.get("is_default")),
        environment_type=body.get("environment_type") or "test",
        cleanup_allowed=bool(body.get("cleanup_allowed", False)),
        cleanup_methods=body.get("cleanup_methods") or ["DELETE"],
        cleanup_path_whitelist=body.get("cleanup_path_whitelist") or [],
    )
    db.add(o); db.commit(); db.refresh(o)
    return _env_dict(o)


@router.put("/api-environments/{eid}")
def update_environment(eid: int, body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiEnvironment, eid, label="环境", write=True, user=user)
    for k in ["name", "base_url", "headers", "variables", "environment_type",
              "cleanup_methods", "cleanup_path_whitelist"]:
        if k in body:
            if k in ("headers", "variables") and not isinstance(body[k], dict):
                raise HTTPException(400, f"{k} 必须是对象")
            if k in ("cleanup_methods", "cleanup_path_whitelist") and not isinstance(body[k], list):
                raise HTTPException(400, f"{k} 必须是数组")
            value = _preserve_masked(getattr(o, k, None), body[k])
            if k in ("headers", "variables"):
                api_assets.reject_unresolved_masks(value, k)
            setattr(o, k, value)
    if "cleanup_allowed" in body:
        o.cleanup_allowed = bool(body["cleanup_allowed"])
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
    o = api_assets.get_owned(db, m.ApiEnvironment, eid, label="环境", write=True, user=user)
    db.query(m.ApiEnvironment).filter(m.ApiEnvironment.project_id == o.project_id,
                                       m.ApiEnvironment.id != eid).update({"is_default": False})
    o.is_default = True
    db.commit()
    return _env_dict(o)


@router.delete("/api-environments/{eid}", status_code=204)
def delete_environment(eid: int, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiEnvironment, eid, label="环境", write=True, user=user)
    db.delete(o); db.commit()


# ----------------------------- 变量池 -----------------------------

@router.get("/api-variables")
def list_variables(project_id: int | None = None, environment_id: int = 0,
                   db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user, write=True)
        allowed = [project_id]
    query = db.query(m.ApiVariablePool).filter(m.ApiVariablePool.project_id.in_(allowed or [-1])).order_by(m.ApiVariablePool.id.asc())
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
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    env_id = api_assets.parse_int(body.get("environment_id") or 0, "environment_id")
    if env_id:
        api_assets.get_owned(db, m.ApiEnvironment, env_id, project_id,
                             "环境", write=True, user=user)
    o = db.query(m.ApiVariablePool).filter_by(project_id=project_id, environment_id=env_id, key=key).first()
    if o is None:
        if body.get("value") == "********" and api_assets.is_secret_key(str(key)):
            raise HTTPException(400, "新建 Secret 变量不能使用脱敏占位符，请输入真实值")
        o = m.ApiVariablePool(project_id=project_id, environment_id=env_id, key=key,
                              value=str(body.get("value", "")), source=body.get("source") or "manual",
                              ref_from=body.get("ref_from") or "")
        db.add(o)
    else:
        new_value = str(body.get("value", ""))
        if new_value == "********" and api_assets.is_secret_key(key):
            new_value = o.value
        o.value = new_value
        o.source = body.get("source") or o.source
        o.ref_from = body.get("ref_from") or o.ref_from
    o.updated_at = datetime.now()
    db.commit(); db.refresh(o)
    return _var_dict(o)


@router.delete("/api-variables/{vid}", status_code=204)
def delete_variable(vid: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiVariablePool, vid, label="变量", write=True, user=user)
    db.delete(o); db.commit()


# ----------------------------- API 用例 CRUD -----------------------------

@router.get("/api-cases")
def list_cases(project_id: int | None = None, status: str | None = None,
               db: Session = Depends(get_session),
               user: dict = Depends(require_role("task", "r"))):
    allowed = api_assets.accessible_project_ids(db, user)
    if project_id:
        api_assets.get_project(db, project_id, user=user, write=True)
        allowed = [project_id]
    query = db.query(m.ApiCase).filter(m.ApiCase.project_id.in_(allowed or [-1])).order_by(m.ApiCase.id.desc())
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
    raw_project_id = body.get("project_id")
    project_id = api_assets.parse_int(1 if raw_project_id in (None, "") else raw_project_id,
                                      "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    raw_environment_id = body.get("environment_id")
    raw_endpoint_id = body.get("endpoint_id")
    environment_id = api_assets.parse_int(
        0 if raw_environment_id in (None, "") else raw_environment_id, "environment_id")
    endpoint_id = api_assets.parse_int(
        0 if raw_endpoint_id in (None, "") else raw_endpoint_id, "endpoint_id")
    api_assets.validate_environment(db, project_id, environment_id, user=user)
    api_assets.validate_endpoint(db, project_id, endpoint_id, user=user)
    _validate_case_payload_types(body)
    _validate_all_case_refs(db, project_id, body, endpoint_id=endpoint_id,
                            environment_id=environment_id)
    for field in ("variables", "steps", "setup_steps", "teardown_steps"):
        if field in body:
            api_assets.reject_unresolved_masks(body[field], field)
    status = body.get("status") or "draft"
    if status not in ("draft", "enabled", "disabled", "rejected"):
        raise HTTPException(400, "用例状态仅支持 draft/enabled/disabled/rejected")
    review = dict(body.get("review") or {})
    if status == "enabled":
        # 必须显式确认；审计人只能是当前认证主体，请求体不能冒充其他项目成员/管理员。
        confirmed = bool(body.get("confirm_review") is True
                         or review.get("reviewed_by") or body.get("reviewed_by"))
        reviewer = user.get("username") or ""
        if not confirmed or not reviewer:
            raise HTTPException(409, "启用前必须完成人工评审（reviewed_by/confirm_review）")
        review.update({"reviewed_by": reviewer, "reviewed_at": datetime.now().isoformat(),
                       "decision": "approved"})
    else:
        review.update({"reviewed_by": "", "reviewed_at": "", "decision": "pending"})
    o = m.ApiCase(
        project_id=project_id, name=body["name"],
        description=body.get("description") or "", endpoint_id=endpoint_id,
        environment_id=environment_id, steps=body.get("steps") or [],
        variables=body.get("variables") or {},
        setup_steps=body.get("setup_steps") or [], teardown_steps=body.get("teardown_steps") or [],
        cleanup_policy=body.get("cleanup_policy") or {},
        required_variables=body.get("required_variables") or [],
        resource_plan=body.get("resource_plan") or {},
        pre_script=body.get("pre_script") or "",
        post_script=body.get("post_script") or "", status=status,
        tags=body.get("tags") or [], created_by=user.get("username", ""),
        source=body.get("source") or {}, review=review, version=1,
    )
    o.content_hash = api_assets.content_hash(api_assets.case_content(o))
    if status == "enabled":
        review["content_hash"] = o.content_hash
        o.review = review
    if status == "enabled":
        from .scenarios import scenario_case_guard
        scenario_case_guard(db, o, enabling=True)
    db.add(o); db.flush()
    db.add(m.ApiCaseRevision(case_id=o.id, version=1, before={}, after=_case_snapshot(o),
                             diff="", change_note="initial version", changed_by=user["username"]))
    db.commit(); db.refresh(o)
    return _case_dict(o)


@router.get("/api-cases/{cid}")
def get_case(cid: int, db: Session = Depends(get_session),
             user: dict = Depends(require_role("task", "r"))):
    o = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    return _case_dict(o)


@router.put("/api-cases/{cid}")
def update_case(cid: int, body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    api_assets.assert_expected_version(o, body.get("version"))
    _validate_case_payload_types(body)
    raw_environment_id = body.get("environment_id", o.environment_id)
    raw_endpoint_id = body.get("endpoint_id", o.endpoint_id)
    environment_id = api_assets.parse_int(
        0 if raw_environment_id in (None, "") else raw_environment_id, "environment_id")
    endpoint_id = api_assets.parse_int(
        0 if raw_endpoint_id in (None, "") else raw_endpoint_id, "endpoint_id")
    api_assets.validate_environment(db, o.project_id, environment_id, user=user)
    api_assets.validate_endpoint(db, o.project_id, endpoint_id, user=user)
    prospective = {
        "steps": body.get("steps", o.steps),
        "setup_steps": body.get("setup_steps", o.setup_steps),
        "teardown_steps": body.get("teardown_steps", o.teardown_steps),
    }
    _validate_all_case_refs(db, o.project_id, prospective, endpoint_id=endpoint_id,
                            environment_id=environment_id)
    body = dict(body)
    for field in ("variables", "steps", "setup_steps", "teardown_steps"):
        if field in body:
            body[field] = _preserve_masked(getattr(o, field, None), body[field])
            api_assets.reject_unresolved_masks(body[field], field)
    new_status = body.get("status", o.status)
    if new_status not in ("draft", "enabled", "disabled", "rejected"):
        raise HTTPException(400, "非法用例状态")
    content_fields = ["name", "description", "endpoint_id", "environment_id", "steps", "variables",
                      "setup_steps", "teardown_steps", "cleanup_policy", "required_variables",
                      "resource_plan", "pre_script", "post_script", "tags"]
    changed_fields = {k for k in content_fields
                      if k in body and not api_assets.json_equal(body[k], getattr(o, k))}
    content_changed = bool(changed_fields)
    before = _case_snapshot(o)
    review = dict(o.review or {})
    if body.get("review"):
        # 非审批分支只允许备注；审批身份/时间/结论由服务端按状态流转写入。
        for key, value in body["review"].items():
            if key not in ("reviewed_by", "reviewed_at", "decision", "content_hash"):
                review[key] = value
    enabling = new_status == "enabled" and o.status != "enabled"
    re_review = new_status == "enabled" and o.status == "enabled" and content_changed
    if enabling or re_review:
        # 每次启用都必须在本次请求显式确认；旧 review 不能代替，审计身份取认证主体。
        confirmed = bool(body.get("confirm_review") is True or body.get("reviewed_by")
                         or (body.get("review") or {}).get("reviewed_by"))
        reviewer = user.get("username") or ""
        if not confirmed or not reviewer:
            raise HTTPException(409, "启用/变更已启用用例前必须由本次评审人确认 reviewed_by")
        review.update({"reviewed_by": reviewer, "reviewed_at": datetime.now().isoformat(),
                       "decision": "approved",
                       "note": body.get("review_note") or (body.get("review") or {}).get("note", ""),
                       "content_hash": api_assets.content_hash({
                           **api_assets.case_content(o),
                           **{k: body[k] for k in content_fields if k in body},
                       })})
        o.review = review
    elif body.get("review"):
        o.review = review
    from sqlalchemy.orm.attributes import flag_modified
    for k in content_fields + ["status"]:
        if k in body:
            setattr(o, k, body[k])
            if k in changed_fields:
                # JSON 列的 Python 相等判断可能把 1/True 视为相同，必须强制 UPDATE。
                flag_modified(o, k)
    if content_changed and o.status == "enabled" and not (enabling or re_review):
        raise HTTPException(409, "已启用用例内容变化后必须重新评审并保持 enabled，或先停用")
    if new_status == "enabled":
        from .scenarios import scenario_case_guard
        scenario_case_guard(db, o, enabling=True)
    after = _case_snapshot(o)
    o.version = int(o.version or 1) + 1
    o.updated_at = datetime.now()
    o.content_hash = api_assets.content_hash(api_assets.case_content(o))
    if new_status == "enabled":
        o.review = {**(o.review or {}), "content_hash": o.content_hash}
    after = _case_snapshot(o)
    _add_case_revision(db, o, before, after, user.get("username", ""),
                       body.get("change_note") or body.get("review_note") or "")
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例已被其他请求修改，请刷新后基于最新版本重试")
    db.refresh(o)
    return _case_dict(o)


def _case_snapshot(case: m.ApiCase) -> dict:
    return {k: getattr(case, k, None) for k in
            ("name", "description", "endpoint_id", "environment_id", "steps", "variables",
             "setup_steps", "teardown_steps", "cleanup_policy", "required_variables",
             "resource_plan", "pre_script", "post_script", "tags", "status", "review",
             "source", "content_hash")}


def _revision_dict(r: m.ApiCaseRevision) -> dict:
    """历史前后快照与 diff 均脱敏；旧原始 diff 不再直接回显。"""
    import difflib
    before = api_assets.redact_evidence(r.before or {})
    after = api_assets.redact_evidence(r.after or {})
    if r.before or r.after:
        before_text = json.dumps(before, ensure_ascii=False, sort_keys=True, indent=2)
        after_text = json.dumps(after, ensure_ascii=False, sort_keys=True, indent=2)
        diff = "\n".join(difflib.unified_diff(
            before_text.splitlines(), after_text.splitlines(),
            fromfile=f"v{r.version - 1}", tofile=f"v{r.version}", lineterm=""))
    else:
        diff = ""
    return {"id": r.id, "version": r.version, "changed_by": r.changed_by,
            "change_note": r.change_note, "diff": diff, "created_at": str(r.created_at),
            "before": before, "after": after}


def _add_case_revision(db: Session, case: m.ApiCase, before: dict, after: dict,
                       username: str, note: str = "") -> None:
    import difflib
    desired_version = int(case.version or 1)
    # 兼容 R26 前“有审批版本缺口 + 错位修订号”的历史数据：不覆盖旧修订，
    # 若目标版本已被占用，则跳到当前最大修订号之后，并同步用例版本。
    exists = db.query(m.ApiCaseRevision.id).filter_by(
        case_id=case.id, version=desired_version).first()
    if exists is not None:
        max_version = int(db.query(sa.func.max(m.ApiCaseRevision.version)).filter_by(
            case_id=case.id).scalar() or desired_version)
        desired_version = max(max_version + 1, desired_version + 1)
        case.version = desired_version
    before_text = json.dumps(before, ensure_ascii=False, sort_keys=True, indent=2)
    after_text = json.dumps(after, ensure_ascii=False, sort_keys=True, indent=2)
    diff = "\n".join(difflib.unified_diff(before_text.splitlines(), after_text.splitlines(),
                                          fromfile=f"v{max(1, int(case.version or 1) - 1)}",
                                          tofile=f"v{case.version or 1}",
                                          lineterm=""))
    db.add(m.ApiCaseRevision(case_id=case.id, version=desired_version,
                             before=before, after=after, diff=diff, change_note=note,
                             changed_by=username))


@router.get("/api-cases/{cid}/revisions")
def list_case_revisions(cid: int, db: Session = Depends(get_session),
                        user: dict = Depends(require_role("task", "r"))):
    case = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    rows = db.query(m.ApiCaseRevision).filter_by(case_id=case.id).order_by(
        m.ApiCaseRevision.id.desc()).limit(100).all()
    return [_revision_dict(r) for r in rows]


@router.post("/api-cases/{cid}/rollback")
def rollback_case(cid: int, body: dict, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "w"))):
    case = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    api_assets.assert_expected_version(case, body.get("version"))
    target_version = api_assets.parse_int(body.get("target_version") or 0, "target_version")
    revision = db.query(m.ApiCaseRevision).filter_by(case_id=case.id,
                                                     version=target_version).first()
    if revision is None or not revision.after:
        raise HTTPException(404, "目标版本不存在")
    review_confirmation = bool(
        body.get("confirm_review") is True or body.get("reviewed_by")
        or (body.get("review") or {}).get("reviewed_by"))
    will_be_enabled = revision.after.get("status") == "enabled"
    if will_be_enabled and not review_confirmation:
        raise HTTPException(409, "回滚到启用版本必须由本次操作人确认评审（confirm_review=true）")
    before = _case_snapshot(case)
    restore_fields = (
        "name", "description", "endpoint_id", "environment_id", "steps", "variables",
        "setup_steps", "teardown_steps", "cleanup_policy", "required_variables",
        "resource_plan", "pre_script", "post_script", "tags", "status")
    _validate_case_payload_types(revision.after)
    _validate_all_case_refs(db, case.project_id, revision.after,
                            endpoint_id=revision.after.get("endpoint_id") or 0,
                            environment_id=revision.after.get("environment_id") or 0)
    for key in restore_fields:
        if key in revision.after:
            setattr(case, key, revision.after[key])
    case.version = int(case.version or 1) + 1
    api_assets.reject_unresolved_masks(case.steps or [], "rollback.steps")
    api_assets.reject_unresolved_masks(case.setup_steps or [], "rollback.setup_steps")
    api_assets.reject_unresolved_masks(case.teardown_steps or [], "rollback.teardown_steps")
    case.content_hash = api_assets.content_hash(api_assets.case_content(case))
    if case.status == "enabled":
        from .scenarios import scenario_case_guard
        scenario_case_guard(db, case, enabling=True)
        case.review = {**(case.review or {}), "reviewed_by": user.get("username", ""),
                       "reviewed_at": datetime.now().isoformat(), "decision": "approved",
                       "content_hash": case.content_hash, "rollback_to": revision.version}
    else:
        case.review = {**(case.review or {}), "reviewed_by": "", "reviewed_at": "",
                       "decision": "pending"}
    case.updated_at = datetime.now()
    _add_case_revision(db, case, before, _case_snapshot(case), user["username"],
                       f"rollback to v{revision.version}")
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例已被其他请求修改，请刷新后重试回滚")
    db.refresh(case)
    return _case_dict(case)


@router.delete("/api-cases/{cid}", status_code=204)
def delete_case(cid: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    o = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    refs = db.query(m.ApiSuiteCase).filter_by(case_id=cid).all()
    if refs:
        suites = db.query(m.ApiSuite).filter(m.ApiSuite.id.in_([r.suite_id for r in refs])).all()
        names = "、".join(s.name for s in suites)
        raise HTTPException(409, f"用例仍被套件引用（{names}）；请先从套件移除，再删除")
    db.query(m.ApiCaseRevision).filter_by(case_id=cid).delete(synchronize_session=False)
    db.delete(o); db.commit()


# ----------------------------- P0：规格 / 鉴权 / AI 生成批次 -----------------------------

@router.post("/api-specs")
def create_api_spec(body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    source_type = str(body.get("source_type") or "upload")
    if source_type not in ("upload", "url", "endpoints", "demo"):
        raise HTTPException(400, "source_type 仅支持 upload/url/endpoints/demo")
    source_ref = str(body.get("source_ref") or "")[:1000]
    try:
        if source_type == "url":
            doc, source_ref = api_specs.fetch_spec(source_ref)
        elif source_type == "endpoints":
            ids = [int(x) for x in (body.get("endpoint_ids") or [])]
            if not ids:
                raise HTTPException(400, "请选择至少一个已导入接口")
            rows = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.id.in_(ids),
                                                    m.ApiEndpoint.project_id == project_id).all()
            if len(rows) != len(set(ids)):
                raise HTTPException(404, "部分接口不存在或不属于当前项目")
            doc = _endpoints_to_openapi(rows)
            doc["info"] = {"title": "selected endpoints", "version": "1"}
            # rows 已按数字 endpoint ID 完成选择；规范化阶段使用 METHOD /path 键，不能再传数字 ID。
            body = {**body, "endpoint_keys": [f"{row.method} {row.path}" for row in rows],
                    "endpoint_ids": None}
        elif source_type == "demo":
            from agents.api_tester import parse_openapi
            demo_path = __import__("pathlib").Path(__file__).resolve().parents[2] / "examples" / "openapi_demo.yaml"
            doc, _ = api_specs.parse_spec(demo_path.read_text(encoding="utf-8"))
        else:
            doc, warnings = api_specs.parse_spec(body.get("content") or "")
            body = {**body, "_warnings": warnings}
    except HTTPException:
        raise
    except Exception as exc:  # 解析/拉取错误转为可读 400，不暴露堆栈
        raise HTTPException(400, str(exc)[:800]) from exc

    endpoints = api_specs.normalize_endpoints(doc, body.get("endpoint_keys") or body.get("endpoint_ids"))
    if not endpoints:
        raise HTTPException(400, "所选范围内没有可生成的接口")
    digest = api_specs.content_hash(doc)
    existing = db.query(m.ApiSpec).filter_by(project_id=project_id, content_hash=digest).first()
    if existing and not body.get("name"):
        return _spec_dict(existing, endpoints)
    obj = m.ApiSpec(
        project_id=project_id, name=body.get("name") or f"OpenAPI {digest[:8]}",
        source_type=source_type, source_ref=source_ref,
        version=str((doc.get("info") or {}).get("version") or ""), content_hash=digest,
        content=doc, endpoint_count=len(endpoints),
        warnings=body.get("_warnings") or [], created_by=user.get("username", ""),
    )
    db.add(obj); db.commit(); db.refresh(obj)
    # 上传/URL 来源同步导入接口库，供 endpoint_id 绑定；同 method+path 更新而非无限重复。
    if body.get("import_endpoints", True):
        _upsert_spec_endpoints(db, project_id, endpoints, obj.id)
    return _spec_dict(obj, endpoints)


def _spec_dict(obj: m.ApiSpec, endpoints: list[dict] | None = None) -> dict:
    if endpoints is None:
        endpoints = api_specs.normalize_endpoints(obj.content or {})
    return {
        "id": obj.id, "project_id": obj.project_id, "name": obj.name,
        "source_type": obj.source_type, "source_ref": obj.source_ref,
        "version": obj.version, "content_hash": obj.content_hash,
        "endpoint_count": obj.endpoint_count or len(endpoints),
        "warnings": obj.warnings or [], "created_at": str(obj.created_at),
        "endpoints": endpoints[:1000],
    }


def _endpoints_to_openapi(rows: list[m.ApiEndpoint]) -> dict:
    paths: dict = {}
    for ep in rows:
        params = []
        for key, value in (ep.headers or {}).items():
            params.append({"name": key, "in": "header", "schema": {"type": "string"}, "example": value})
        for key, value in (ep.params or {}).items() if isinstance(ep.params, dict) else []:
            params.append({"name": key, "in": "query", "schema": {"type": "string"}, "example": value})
        operation: dict = {"summary": ep.name, "parameters": params}
        if ep.body:
            operation["requestBody"] = {"content": {"application/json": {"example": ep.body}}}
        paths.setdefault(ep.path, {})[ep.method.lower()] = operation
    return {"openapi": "3.0.3", "info": {"title": "selected", "version": "1"}, "paths": paths}


def _upsert_spec_endpoints(db: Session, project_id: int, endpoints: list[dict], spec_id: int) -> None:
    for ep in endpoints:
        row = db.query(m.ApiEndpoint).filter_by(project_id=project_id, method=ep["method"], path=ep["path"]).first()
        params = ep.get("params") or {}
        if row is None:
            row = m.ApiEndpoint(project_id=project_id, method=ep["method"], path=ep["path"])
            db.add(row)
        row.name = ep.get("summary") or ep["endpoint_id"]
        row.headers = params.get("header") or {}
        row.params = params.get("query") or {}
        row.body = ep.get("request_body") or {}
        row.description = f"OpenAPI spec#{spec_id}"
    db.commit()


@router.get("/api-specs/{spec_id}")
def get_api_spec(spec_id: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "r"))):
    obj = api_assets.get_owned(db, m.ApiSpec, spec_id, label="规格", user=user)
    return _spec_dict(obj)


@router.get("/api-specs")
def list_api_specs(project_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user, write=True)
    rows = db.query(m.ApiSpec).filter_by(project_id=project_id).order_by(m.ApiSpec.id.desc()).limit(100).all()
    return [{"id": x.id, "name": x.name, "source_type": x.source_type, "version": x.version,
             "content_hash": x.content_hash, "endpoint_count": x.endpoint_count,
             "warnings": x.warnings or [], "created_at": str(x.created_at)} for x in rows]


@router.post("/api-auth-credentials", status_code=201)
def create_auth(body: dict, db: Session = Depends(get_session),
                user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    obj = m.ApiAuthCredential(project_id=project_id, name=body.get("name") or "鉴权配置",
                              created_by=user.get("username", ""))
    api_assets.save_auth(db, obj, body)
    db.add(obj); db.commit(); db.refresh(obj)
    return api_assets.auth_dict(obj)


@router.get("/api-auth-credentials")
def list_auth(project_id: int, db: Session = Depends(get_session),
              user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user, write=True)
    rows = db.query(m.ApiAuthCredential).filter_by(project_id=project_id).all()
    return [api_assets.auth_dict(x) for x in rows]


@router.post("/api-generation-batches", status_code=201)
def generate_api_assets(body: dict, db: Session = Depends(get_session),
                        user: dict = Depends(require_role("task", "w"))):
    """同步生成并转换为草稿候选；不自动写 ApiCase、不执行真实请求。"""
    from core.llm import create_llm
    from core.models import TestPlan
    from agents.api_tester import APITester

    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    spec = api_assets.get_owned(db, m.ApiSpec, int(body.get("spec_id") or 0), project_id, "规格", user=user)
    environment_id = int(body.get("environment_id") or 0)
    api_assets.validate_environment(db, project_id, environment_id, user=user)
    auth_id = int(body.get("auth_id") or 0)
    api_assets.validate_auth(db, project_id, auth_id, user=user)
    requirement = str(body.get("requirement") or "").strip()
    if not requirement:
        raise HTTPException(400, "需求/测试目标必填")
    selected = body.get("endpoint_keys") or []
    endpoints = api_specs.normalize_endpoints(spec.content or {}, selected or None)
    if not endpoints:
        raise HTTPException(400, "所选接口不在规格中")
    if body.get("confirm_write_scope") is not True and any(ep["method"] in ("POST", "PUT", "PATCH", "DELETE") for ep in endpoints):
        raise HTTPException(409, "范围包含写接口，请确认仅在测试环境生成/执行（confirm_write_scope=true）")
    agent_endpoints = []
    for ep in endpoints:
        params = ep.get("params") or {}
        agent_endpoints.append({**ep, "params": {
            "path": [{"name": k, "required": True} for k in (params.get("path") or {})],
            "query": [{"name": k, "required": False} for k in (params.get("query") or {})],
            "body": ep.get("request_body") or {},
        }})
    llm = create_llm("main")
    tester = APITester(llm=llm)
    plan = TestPlan(scope=["api"], strategy="requirement_driven", risk_points=[],
                    scenarios=[], estimates={"endpoints": len(endpoints)}, summary=requirement)
    raw_cases = tester._generate_cases(agent_endpoints, plan, requirement,
                                       base_url=body.get("base_url") or "", max_cases=int(body.get("max_cases") or 0))
    converted = []
    for index, case in enumerate(raw_cases):
        key = f"{case.get('method')} {case.get('path')}"
        ep = next((x for x in endpoints if x["endpoint_id"] == key), None)
        if ep is None:
            converted.append({"index": index, "raw": case, "status": "needs_fix",
                              "errors": [f"无法匹配 endpoint: {key}"]})
            continue
        try:
            asset = api_specs.convert_ai_case(case, ep, environment_id=environment_id, auth_ref=auth_id)
            endpoint_row = db.query(m.ApiEndpoint).filter_by(project_id=project_id,
                                                              method=ep["method"], path=ep["path"]).first()
            asset["endpoint_id"] = endpoint_row.id if endpoint_row else 0
            asset["source"] = {
                "kind": "ai_requirement", "task_id": body.get("task_id"), "spec_id": spec.id,
                "spec_hash": spec.content_hash, "requirement": requirement,
                "model": getattr(llm, "model", type(llm).__name__),
                "confidence": case.get("confidence"), "source_ref": case.get("source_ref", ""),
                "raw_case": case,
            }
            converted.append({"index": index, "status": "draft", "asset": asset, "errors": []})
        except Exception as exc:  # noqa: BLE001 单项失败不丢整批
            converted.append({"index": index, "raw": case, "status": "needs_fix",
                              "errors": [sanitize_error(exc)]})
    batch = m.ApiGenerationBatch(
        project_id=project_id, task_id=body.get("task_id"), spec_id=spec.id,
        requirement=requirement, model=getattr(llm, "model", type(llm).__name__),
        prompt_hash=api_assets.content_hash({"requirement": requirement, "endpoints": endpoints}),
        status="pending_review", input_snapshot={
            "environment_id": environment_id, "base_url": body.get("base_url") or "",
            "auth_id": auth_id, "endpoint_keys": [x["endpoint_id"] for x in endpoints],
            "spec_hash": spec.content_hash,
        }, items=converted, created_by=user.get("username", ""),
    )
    db.add(batch); db.commit(); db.refresh(batch)
    return _batch_dict(batch)


def _batch_dict(obj: m.ApiGenerationBatch) -> dict:
    return {
        "id": obj.id, "project_id": obj.project_id, "task_id": obj.task_id,
        "spec_id": obj.spec_id, "requirement": obj.requirement, "model": obj.model,
        "status": obj.status, "input_snapshot": obj.input_snapshot or {},
        "items": obj.items or [], "created_at": str(obj.created_at),
    }


@router.get("/api-generation-batches")
def list_generation_batches(project_id: int, db: Session = Depends(get_session),
                            user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user, write=True)
    rows = db.query(m.ApiGenerationBatch).filter_by(project_id=project_id).order_by(m.ApiGenerationBatch.id.desc()).limit(50).all()
    return [{"id": x.id, "spec_id": x.spec_id, "requirement": x.requirement, "model": x.model,
             "status": x.status, "counts": {
                 "draft": sum(i.get("status") == "draft" for i in x.items or []),
                 "needs_fix": sum(i.get("status") == "needs_fix" for i in x.items or []),
                 "imported": sum(i.get("status") == "imported" for i in x.items or []),
             }, "created_at": str(x.created_at)} for x in rows]


@router.get("/api-generation-batches/{bid}")
def get_generation_batch(bid: int, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("task", "r"))):
    obj = api_assets.get_owned(db, m.ApiGenerationBatch, bid, label="生成批次", user=user)
    return _batch_dict(obj)


@router.post("/api-generation-batches/{bid}/import")
def import_generated_cases(bid: int, body: dict, db: Session = Depends(get_session),
                           user: dict = Depends(require_role("task", "w"))):
    """将选中的候选保存为 draft；同内容幂等，已存在时返回 existing，不覆盖人工修改。"""
    # 必须在该 Session 首次查询前获取锁，避免 SQLite 快照停留在等待前。
    # 同进程导入串行；跨实例数据库唯一约束/锁仍属 P1 生产化范围。
    with _IMPORT_LOCK:
        return _import_generated_cases_locked(bid, body, db, user)


def _import_generated_cases_locked(bid: int, body: dict, db: Session, user: dict):
    batch = api_assets.get_owned(db, m.ApiGenerationBatch, bid, label="生成批次",
                                 write=True, user=user)
    selected = set(body.get("indexes") or [])
    strategy = body.get("strategy") or "skip"  # skip/update
    if body.get("expected_versions") is not None and not isinstance(body.get("expected_versions"), dict):
        raise HTTPException(400, "expected_versions 必须是 {case_id: version} 对象")
    imported, existing, needs_review = [], [], []
    items = [dict(x) for x in (batch.items or [])]
    # 来源幂等在 Python 中判断，兼容 SQLite/PostgreSQL JSON 方言。
    prior_cases = db.query(m.ApiCase).filter_by(project_id=batch.project_id).all()
    for item in items:
        if item.get("index") not in selected:
            continue
        duplicate = None
        if item.get("status") == "imported" and item.get("case_id"):
            if strategy != "update":
                existing.append(int(item["case_id"]))
                continue
            duplicate = db.get(m.ApiCase, api_assets.parse_int(item["case_id"], "case_id"))
            if duplicate is not None and duplicate.project_id != batch.project_id:
                raise HTTPException(404, "导入项引用的用例不存在")
        if item.get("status") != "draft" and duplicate is None:
            continue
        asset = item.get("asset") or {}
        _validate_case_payload_types(asset)
        _validate_all_case_refs(
            db, batch.project_id, asset,
            endpoint_id=api_assets.parse_int(asset.get("endpoint_id") or 0, "endpoint_id"),
            environment_id=api_assets.parse_int(asset.get("environment_id") or 0, "environment_id"))
        source = asset.get("source") or {}
        raw_hash = api_assets.content_hash(source.get("raw_case") or asset)
        if duplicate is None:
            duplicate = next((x for x in prior_cases
                              if (x.source or {}).get("raw_hash") == raw_hash), None)
        if duplicate is None:
            duplicate = next((x for x in prior_cases
                              if (x.source or {}).get("batch_id") == batch.id
                              and (x.source or {}).get("item_index") == item["index"]), None)
        if duplicate is not None:
            if strategy == "update":
                expected_version = (body.get("expected_versions") or {}).get(
                    str(duplicate.id), body.get("expected_version"))
                if not body.get("confirm_diff") or not expected_version:
                    raise HTTPException(409, "更新已有用例必须传 confirm_diff=true 和 expected_version/expected_versions")
                if api_assets.parse_int(expected_version, "expected_version") != int(duplicate.version or 1):
                    raise HTTPException(409, "用例版本已变化，请重新查看差异后再更新")
                before = _case_snapshot(duplicate)
                for key in ("name", "description", "steps", "variables", "tags"):
                    if key in asset:
                        setattr(duplicate, key, asset[key])
                duplicate.source = {**(duplicate.source or {}), **source, "raw_hash": raw_hash,
                                    "batch_id": batch.id, "item_index": item["index"]}
                # 更新后必须重新评审，旧 enabled 审批失效并回到 draft。
                duplicate.status = "draft"
                duplicate.review = {"decision": "pending", "reviewed_by": "", "reviewed_at": ""}
                duplicate.version = int(duplicate.version or 1) + 1
                duplicate.content_hash = api_assets.content_hash(api_assets.case_content(duplicate))
                _add_case_revision(db, duplicate, before, _case_snapshot(duplicate),
                                   user["username"], f"AI batch #{batch.id} update")
                imported.append(duplicate.id)
            else:
                existing.append(duplicate.id)
            item["status"] = "imported"; item["case_id"] = duplicate.id
            continue
        imported_endpoint_id = api_assets.parse_int(asset.get("endpoint_id") or 0, "endpoint_id")
        imported_environment_id = api_assets.parse_int(
            asset.get("environment_id") or 0, "environment_id")
        case = m.ApiCase(
            project_id=batch.project_id, name=asset["name"], description=asset.get("description", ""),
            endpoint_id=imported_endpoint_id, environment_id=imported_environment_id,
            steps=asset.get("steps") or [], variables=asset.get("variables") or {},
            setup_steps=asset.get("setup_steps") or [],
            teardown_steps=asset.get("teardown_steps") or [],
            cleanup_policy=asset.get("cleanup_policy") or {},
            required_variables=asset.get("required_variables") or [],
            resource_plan=asset.get("resource_plan") or {},
            pre_script=asset.get("pre_script") or "", post_script=asset.get("post_script") or "",
            status="draft", tags=asset.get("tags") or ["ai-generated"],
            source={**source, "batch_id": batch.id, "item_index": item["index"], "raw_hash": raw_hash,
                     "prompt_hash": batch.prompt_hash, "imported_at": datetime.now().isoformat()},
            review={"decision": "pending", "reviewed_by": "", "reviewed_at": ""},
            created_by=user.get("username", ""), version=1,
        )
        case.content_hash = api_assets.content_hash(api_assets.case_content(case))
        db.add(case); db.flush()
        db.add(m.ApiCaseRevision(case_id=case.id, version=1, before={}, after=_case_snapshot(case),
                                 diff="", change_note=f"AI batch #{batch.id} import",
                                 changed_by=user["username"]))
        prior_cases.append(case)
        imported.append(case.id)
        item["status"] = "imported"; item["case_id"] = case.id
    batch.items = items
    from sqlalchemy.orm.attributes import flag_modified
    flag_modified(batch, "items")
    batch.status = "imported" if items and all(i.get("status") == "imported" for i in items) else "partially_imported"
    batch.updated_at = datetime.now()
    try:
        db.commit()
    except StaleDataError:
        db.rollback()
        raise HTTPException(409, "用例在 AI 导入期间被修改，请重新加载差异并确认后重试")
    return {"imported": imported, "existing": existing, "needs_review": needs_review,
            "status": batch.status}


# ----------------------------- P0：API 套件 -----------------------------

@router.get("/api-suites")
def list_api_suites(project_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user, write=True)
    rows = db.query(m.ApiSuite).filter_by(project_id=project_id).order_by(m.ApiSuite.id.desc()).all()
    out = []
    for row in rows:
        links = db.query(m.ApiSuiteCase).filter_by(suite_id=row.id).all()
        out.append(_suite_dict(row, links))
    return out


@router.post("/api-suites", status_code=201)
def create_api_suite(body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
    if not str(body.get("name") or "").strip():
        raise HTTPException(400, "套件名称必填")
    env_id = api_assets.parse_int(body.get("environment_id") or 0, "environment_id")
    api_assets.validate_environment(db, project_id, env_id, user=user)
    if not isinstance(body.get("variables") or {}, dict):
        raise HTTPException(400, "variables 必须是对象")
    api_assets.reject_unresolved_masks(body.get("variables") or {}, "variables")
    if not isinstance(body.get("cases") or body.get("case_ids") or [], list):
        raise HTTPException(400, "cases/case_ids 必须是数组")
    if body.get("fail_strategy", "continue") not in ("continue", "abort"):
        raise HTTPException(400, "fail_strategy 仅支持 continue/abort")
    suite = m.ApiSuite(
        project_id=project_id, name=body["name"].strip(), description=body.get("description") or "",
        environment_id=env_id, variables=body.get("variables") or {},
        fail_strategy=body.get("fail_strategy") or "continue", execution_mode="sequential",
        status=body.get("status") or "enabled", tags=body.get("tags") or [],
        created_by=user.get("username", ""),
    )
    db.add(suite); db.flush()
    _replace_suite_cases(db, suite, body.get("cases") or body.get("case_ids") or [], user=user,
                         creating=True)
    db.commit(); db.refresh(suite)
    links = db.query(m.ApiSuiteCase).filter_by(suite_id=suite.id).all()
    return _suite_dict(suite, links)


def _replace_suite_cases(db: Session, suite: m.ApiSuite, cases: list, user: dict | None = None,
                         *, creating: bool = False) -> None:
    old_links = db.query(m.ApiSuiteCase).filter_by(suite_id=suite.id).order_by(
        m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()
    old_by_id = {link.id: link for link in old_links}
    old_by_case: dict[int, list[m.ApiSuiteCase]] = {}
    for link in old_links:
        old_by_case.setdefault(link.case_id, []).append(link)

    # 先完成全部解析和身份匹配，再修改 ORM 对象；非法请求不会删空原套件。
    pending: list[dict] = []
    matched_ids: set[int] = set()
    input_counts: dict[int, int] = {}
    for raw_item in cases:
        item = {"case_id": raw_item} if isinstance(raw_item, int) else raw_item
        if not isinstance(item, dict):
            raise HTTPException(400, "cases 项必须是用例 ID 或对象")
        raw_case_id = item.get("case_id")
        case_id = api_assets.parse_int(0 if raw_case_id in (None, "") else raw_case_id,
                                       "case_id")
        link_id = None
        if item.get("link_id") not in (None, ""):
            link_id = api_assets.parse_int(item["link_id"], "link_id")
        old = old_by_id.get(link_id) if link_id is not None else None
        if link_id is not None and old is None:
            raise HTTPException(400, f"link_id={link_id} 不属于当前套件或已不存在")
        if old is not None and case_id and old.case_id != case_id:
            raise HTTPException(400, f"link_id={link_id} 与 case_id={case_id} 不匹配")
        if old is not None and old.id in matched_ids:
            raise HTTPException(400, f"link_id={link_id} 在 cases 中重复出现")
        if not case_id and old is not None:
            case_id = old.case_id
        case = api_assets.get_owned(db, m.ApiCase, case_id, suite.project_id, "用例", user=user)
        input_counts[case.id] = input_counts.get(case.id, 0) + 1

        if old is None:
            candidates = [x for x in old_by_case.get(case.id, []) if x.id not in matched_ids]
            # 同一 case_id 出现多次时，序号不能证明用户要保留哪一项；仅在唯一可判定时继承。
            if len(candidates) == 1 and input_counts[case.id] == 1:
                old = candidates[0]
            elif candidates and (len(candidates) > 1 or input_counts[case.id] > 1):
                raw_variables = item.get("variables")
                needs_old = not all(k in item for k in ("variables", "enabled", "critical"))
                if raw_variables is not None:
                    try:
                        api_assets.reject_unresolved_masks(raw_variables, "variables")
                    except HTTPException:
                        needs_old = True
                if old is None and link_id is None and needs_old:
                    raise HTTPException(
                        409,
                        f"用例 {case.id} 在套件中有多条关联；更新、重排或保留子集时必须回传各关联的 link_id，"
                        "不能按 case_id 猜测 variables/critical/enabled")
        if old is not None:
            matched_ids.add(old.id)

        if "variables" in item:
            variables = item["variables"]
            if not isinstance(variables, dict):
                raise HTTPException(400, "套件关联 variables 必须是对象")
            if old is not None:
                variables = _preserve_masked(old.variables or {}, variables)
        else:
            # 仅提交 case_ids/排序时，完整保留该关联项的变量和门禁标志。
            variables = dict(old.variables or {}) if old is not None else {}
        enabled = bool(item["enabled"]) if "enabled" in item else (old.enabled if old else True)
        critical = bool(item["critical"]) if "critical" in item else (old.critical if old else False)
        if "sort_order" in item and item["sort_order"] not in (None, ""):
            sort_order = api_assets.parse_int(item["sort_order"], "sort_order")
        else:
            sort_order = len(pending)
        pending.append({"old": old, "case": case, "variables": variables,
                        "enabled": enabled, "critical": critical, "sort_order": sort_order})

    # PUT 的数组顺序代表用户重排；若回传的旧 sort_order 与数组顺序冲突，以数组下标为准。
    if not creating and pending:
        raw_orders = [x["sort_order"] for x in pending]
        explicitly_ordered = all(
            isinstance(raw, dict) and raw.get("sort_order") not in (None, "") for raw in cases)
        if not explicitly_ordered or any(a > b for a, b in zip(raw_orders, raw_orders[1:])):
            for index, item in enumerate(pending):
                item["sort_order"] = index

    for old in old_links:
        if old.id not in matched_ids:
            db.delete(old)
    db.flush()
    for item in pending:
        old = item["old"]
        if old is None:
            old = m.ApiSuiteCase(suite_id=suite.id, case_id=item["case"].id)
            db.add(old)
        old.case_id = item["case"].id
        old.sort_order = item["sort_order"]
        old.enabled = item["enabled"]
        old.critical = item["critical"]
        old.variables = item["variables"]
    db.flush()


@router.get("/api-suites/{sid}")
def get_api_suite(sid: int, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "r"))):
    suite = api_assets.get_owned(db, m.ApiSuite, sid, label="套件", write=True, user=user)
    links = db.query(m.ApiSuiteCase).filter_by(suite_id=sid).order_by(m.ApiSuiteCase.sort_order).all()
    data = _suite_dict(suite, links)
    data["case_details"] = [{"id": c.id, "name": c.name, "status": c.status,
                             "method": (c.steps[0] or {}).get("method", "") if c.steps else "",
                             "path": (c.steps[0] or {}).get("path", "") if c.steps else ""}
                            for c in [db.get(m.ApiCase, x.case_id) for x in links]
                            if c and c.project_id == suite.project_id]
    return data


@router.put("/api-suites/{sid}")
def update_api_suite(sid: int, body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    suite = api_assets.get_owned(db, m.ApiSuite, sid, label="套件", write=True, user=user)
    if "environment_id" in body:
        env_id = api_assets.parse_int(body.get("environment_id") or 0, "environment_id")
        api_assets.validate_environment(db, suite.project_id, env_id, user=user)
    if "variables" in body:
        if not isinstance(body["variables"], dict):
            raise HTTPException(400, "variables 必须是对象")
        api_assets.reject_unresolved_masks(
            _preserve_masked(suite.variables or {}, body["variables"]), "variables")
    if "cases" in body and not isinstance(body["cases"], list):
        raise HTTPException(400, "cases 必须是数组")
    if body.get("fail_strategy") not in (None, "continue", "abort"):
        raise HTTPException(400, "fail_strategy 仅支持 continue/abort")
    for key in ("name", "description", "environment_id", "variables", "fail_strategy", "status", "tags"):
        if key in body:
            value = body[key]
            if key == "variables" and isinstance(value, dict):
                value = _preserve_masked(suite.variables or {}, value)
            setattr(suite, key, value)
    if "cases" in body or "case_ids" in body:
        _replace_suite_cases(db, suite, body.get("cases") or body.get("case_ids") or [], user=user)
    suite.updated_at = datetime.now()
    db.commit(); db.refresh(suite)
    links = db.query(m.ApiSuiteCase).filter_by(suite_id=sid).order_by(m.ApiSuiteCase.sort_order).all()
    return _suite_dict(suite, links)


@router.delete("/api-suites/{sid}", status_code=204)
def delete_api_suite(sid: int, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    suite = api_assets.get_owned(db, m.ApiSuite, sid, label="套件", write=True, user=user)
    db.query(m.ApiSuiteCase).filter_by(suite_id=sid).delete()
    db.delete(suite); db.commit()


@router.post("/api-suites/{sid}/duplicate", status_code=201)
def duplicate_api_suite(sid: int, body: dict | None = None, db: Session = Depends(get_session),
                        user: dict = Depends(require_role("task", "w"))):
    source = api_assets.get_owned(db, m.ApiSuite, sid, label="套件", write=True, user=user)
    links = db.query(m.ApiSuiteCase).filter_by(suite_id=sid).order_by(m.ApiSuiteCase.sort_order).all()
    suite = m.ApiSuite(project_id=source.project_id, name=(body or {}).get("name") or source.name + " 副本",
                       description=source.description, environment_id=source.environment_id,
                       variables=source.variables, fail_strategy=source.fail_strategy,
                       execution_mode=source.execution_mode, status="disabled", tags=source.tags,
                       created_by=user.get("username", ""))
    db.add(suite); db.flush()
    for link in links:
        db.add(m.ApiSuiteCase(suite_id=suite.id, case_id=link.case_id, sort_order=link.sort_order,
                              enabled=link.enabled, critical=link.critical, variables=link.variables))
    db.commit(); db.refresh(suite)
    new_links = db.query(m.ApiSuiteCase).filter_by(suite_id=suite.id).order_by(
        m.ApiSuiteCase.sort_order, m.ApiSuiteCase.id).all()
    return _suite_dict(suite, new_links)


@router.post("/api-suites/{sid}/run")
def run_api_suite(sid: int, body: dict | None = None, db: Session = Depends(get_session),
                  user: dict = Depends(require_role("task", "w"))):
    body = dict(body or {})
    try:
        metadata = parse_run_metadata(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    for key, value in metadata.items():
        if key != "ci_worker_owner" or body.get(key) is not None:
            body[key] = value
    if body.get("parallel") or body.get("execution_mode") == "parallel":
        raise HTTPException(400, "P0 套件仅支持顺序执行以保证变量/Token 传递；并发模式尚未实现")
    suite = api_assets.get_owned(db, m.ApiSuite, sid, label="套件", write=True, user=user)
    try:
        quality = parse_quality_options(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    api_assets.bind_task_context(db, suite.project_id, body, body.get("task_id"))
    if suite.status != "enabled" and not body.get("force"):
        raise HTTPException(409, "套件已停用；如确需试跑请显式传 force=true")
    # 进程内防重入；P1-06 再替换为跨实例租约。锁与当前 run_id 必须共享同一把锁。
    if not hasattr(run_api_suite, "_running_ids"):
        run_api_suite._running_ids = {}
    import threading
    if not hasattr(run_api_suite, "_lock"):
        run_api_suite._lock = threading.Lock()
    with run_api_suite._lock:
        if sid in run_api_suite._running_ids:
            current = run_api_suite._running_ids[sid]
            raise HTTPException(409, detail={"message": "套件正在运行，禁止重入",
                                             "code": "suite_already_running", **current})
        run_api_suite._running_ids[sid] = {"started_at": datetime.now().isoformat(), "run_id": None}

    def blocked_before_start(message: str, reason_code: str = "blocked"):
        evidence = {"status": "blocked", "total": 0, "passed": 0, "failed": 0, "error": 0,
                    "timeout": 0, "skipped": 0, "blocked": 1, "passed_rate": 0,
                    "steps": [{"name": "suite_validation", "type": "case", "status": "blocked",
                               "error": message}], "variables": {}}
        gate = evaluate_gate(evidence)
        if reason_code == "empty_suite":
            gate.update({"exit_code": 4, "reason_code": "empty_suite"})
        run = _save_asset_run(db, project_id=suite.project_id, target_type="api_suite",
                              target_id=suite.id, evidence=evidence, user=user.get("username", ""),
                              trigger_type=body.get("trigger_type") or "manual",
                              context={"suite_id": suite.id, "reason": reason_code,
                                       "schedule_id": body.get("schedule_id"),
                                       "ci_run_id": body.get("ci_run_id"),
                                       "ci_item_id": body.get("ci_item_id"),
                                       "ci_attempt": body.get("ci_attempt"),
                                       "_ci_worker_owner": (str(body.get("ci_worker_owner") or "")
                                                            if user.get("service_execution") else "")},
                              task_id=body.get("task_id"), gate=gate)
        db.commit()
        return {"run_id": run.id, "status": "blocked", "gate": gate, "cases": [],
                "message": message, "exit_code": gate["exit_code"]}

    parent_run = None
    try:
        try:
            links_cases = api_assets.validate_suite_items(db, suite)
        except HTTPException as exc:
            reason = "empty_suite" if "没有用例" in str(exc.detail) else "invalid_suite_items"
            result = blocked_before_start(str(exc.detail), reason)
            # HTTP 409 保留配置错误语义，同时通过 detail 返回真实 run_id/gate。
            raise HTTPException(409, detail=result)
        env_id = int(body.get("environment_id") or suite.environment_id or 0)
        run_vars = body.get("variables") or {}
        shared_runtime: dict = {}
        suite_secret_values: set[str] = set()
        case_results = []
        all_steps = []
        counts = {k: 0 for k in ("passed", "failed", "error", "timeout", "skipped", "blocked")}
        aborted = False
        started = datetime.now()
        try:
            suite_timeout = max(1.0, float(body.get("timeout_seconds")
                                           or getattr(suite, "timeout_seconds", 0)
                                           or __import__("os").environ.get("AI_TEST_SUITE_TIMEOUT", "900")))
        except (TypeError, ValueError):
            raise HTTPException(400, "timeout_seconds 必须是数字")
        deadline = __import__("time").monotonic() + suite_timeout
        trigger_context = {"schedule_id": body.get("schedule_id"),
                            "schedule_run_id": body.get("schedule_run_id"),
                            "trigger_type": body.get("trigger_type") or "manual",
                            "task_id": body.get("task_id"),
                            "ci_run_id": body.get("ci_run_id"),
                            "ci_item_id": body.get("ci_item_id"),
                            "ci_attempt": body.get("ci_attempt"),
                            "_ci_worker_owner": (str(body.get("ci_worker_owner") or "")
                                                 if user.get("service_execution") else "")}
        ensure_strict_json_evidence(trigger_context)
        # 先让调度/CI 轮询拿到真实 run_id；结束时由 _save_asset_run 更新同一行。
        enforce_ci_asset_write(db, trigger_context, user)
        parent_run = m.AssetRun(
            project_id=suite.project_id, target_type="api_suite", target_id=suite.id,
            task_id=body.get("task_id"), engine="api_flow", status="running",
            trigger_type=body.get("trigger_type") or "manual",
            trigger_by=user.get("username", ""),
            context={k: v for k, v in trigger_context.items() if not k.startswith("_")},
            started_at=datetime.now())
        db.add(parent_run); db.flush(); db.commit()
        execution_completed = False
        for link, case in links_cases:
            if aborted:
                counts["blocked"] += 1
                blocked_ev = {"status": "blocked", "steps": [{
                    "name": case.name, "type": "case", "status": "blocked",
                    "error": "前序用例失败/超时，按 abort 策略未执行"}],
                    "passed": 0, "failed": 0, "error": 0, "timeout": 0,
                    "skipped": 0, "blocked": 1, "total": 0, "passed_rate": 0}
                child_run = _save_asset_run(
                    db, project_id=suite.project_id, target_type="api_case", target_id=case.id,
                    evidence=blocked_ev, user=user.get("username", ""),
                    trigger_type=body.get("trigger_type") or "manual",
                    context={**trigger_context, "suite_id": suite.id, "reason": "aborted_before_execution"},
                    task_id=body.get("task_id"))
                case_results.append({"case_id": case.id, "name": case.name, "status": "blocked",
                                      "error": "前序用例失败，abort 策略中止", "run_id": child_run.id,
                                      "suite_item_id": link.id, "critical": bool(link.critical)})
                continue
            if __import__("time").monotonic() >= deadline:
                aborted = True
                counts["timeout"] += 1
                timeout_ev = {"status": "timeout", "steps": [{
                    "name": case.name, "type": "case", "status": "timeout",
                    "error": "套件总时限已到，当前用例未启动"}],
                    "passed": 0, "failed": 0, "error": 0, "timeout": 1,
                    "skipped": 0, "blocked": 0, "total": 1, "passed_rate": 0}
                child_run = _save_asset_run(
                    db, project_id=suite.project_id, target_type="api_case", target_id=case.id,
                    evidence=timeout_ev, user=user.get("username", ""),
                    trigger_type=body.get("trigger_type") or "manual",
                    context={**trigger_context, "suite_id": suite.id, "reason": "suite_deadline"},
                    task_id=body.get("task_id"))
                case_results.append({"case_id": case.id, "name": case.name, "status": "timeout",
                                      "error": "套件总时限已到", "run_id": child_run.id,
                                      "suite_item_id": link.id, "critical": bool(link.critical)})
                continue
            case_vars = api_flow.merge_variables(case.variables or {}, link.variables or {})
            case_auth_id = int(body.get("auth_id") or 0)
            if not case_auth_id and case.steps:
                case_auth_id = int((case.steps[0] or {}).get("auth_ref") or 0)
            env, variables, resolved_env, snapshot = _resolve_api_runtime(
                db, suite.project_id, env_id, body.get("base_url") or "",
                case_auth_id, run_vars, suite_variables=suite.variables or {},
                case=case, user=user, case_variables=case_vars)
            # 前序实际提取值最高；仅覆盖同名变量，不跨用例泄漏环境中的其他值。
            variables = api_flow.merge_variables(variables, shared_runtime)
            initial_variables = copy.deepcopy(variables)
            from web import test_data_policy as tdp
            env_row = db.get(m.ApiEnvironment, int(resolved_env or 0))
            project = api_assets.get_project(db, suite.project_id, user=user)
            environment_type = tdp.environment_kind(env_row, body.get("base_url") or "")
            confirmed_write = bool(body.get("confirm_write_scope") or body.get("allow_cleanup"))
            case_dict = _case_dict(case, for_execution=True)
            lifecycle_case = bool(case.setup_steps or case.teardown_steps or
                                  case.cleanup_policy or case.resource_plan)
            missing = tdp.find_missing_variables(case_dict, variables)
            if missing:
                evidence = tdp.blocked_evidence(missing)
                child_run = _save_asset_run(
                    db, project_id=suite.project_id, target_type="api_case", target_id=case.id,
                    evidence=evidence, user=user.get("username", ""),
                    trigger_type=body.get("trigger_type") or "manual",
                    context={**snapshot, **trigger_context, "suite_id": suite.id,
                             "reason_code": "missing_variable", "case_version": case.version,
                             "case_content_hash": case.content_hash,
                             "spec_hash": (case.source or {}).get("spec_hash") or "",
                             "requirement_id": (case.source or {}).get("requirement_db_id") or 0},
                    task_id=body.get("task_id"), initial_variables=initial_variables)
                counts["blocked"] += 1
                case_results.append({"case_id": case.id, "name": case.name, "status": "blocked",
                                     "error": missing[0]["reason"], "run_id": child_run.id,
                                     "suite_item_id": link.id, "critical": bool(link.critical)})
                blocked_steps = []
                for step in evidence.get("steps") or []:
                    if isinstance(step, dict):
                        step = {**step, "case_id": case.id, "case_name": case.name,
                                "ref_type": "api_case", "suite_item_id": link.id}
                    blocked_steps.append(step)
                all_steps.extend(blocked_steps)
                if suite.fail_strategy == "abort" or body.get("fail_fast"):
                    aborted = True
                continue
            suite_secret_values.update(api_assets.collect_secret_values(variables))
            suite_secret_values.update(api_assets.collect_secret_values(env.get("headers") or {}))
            endpoints_by_id = _load_case_endpoints(db, case)
            _apply_endpoint_runtime(env, case, endpoints_by_id)
            remaining = max(0.05, deadline - __import__("time").monotonic())
            cleanup_audit: list[dict] = []
            cookie_sender = tdp.make_cookie_sender(api_flow.default_sender)
            policy_sender = tdp.make_sender(
                cookie_sender, phase="main", db=db, project=project, env_row=env_row,
                environment_type=environment_type, confirmed_write=confirmed_write,
                case_id=case.id, actor=user.get("username", ""), audit=cleanup_audit,
                lifecycle_case=lifecycle_case)
            setup_sender = tdp.make_sender(
                cookie_sender, phase="setup", db=db, project=project, env_row=env_row,
                environment_type=environment_type, confirmed_write=confirmed_write,
                case_id=case.id, actor=user.get("username", ""), audit=cleanup_audit,
                lifecycle_case=lifecycle_case)
            cleanup_sender = tdp.make_sender(
                cookie_sender, phase="teardown", db=db, project=project, env_row=env_row,
                environment_type=environment_type,
                confirmed_write=confirmed_write and bool((case.cleanup_policy or {}).get("enabled", True)),
                case_id=case.id, actor=user.get("username", ""), audit=cleanup_audit,
                lifecycle_case=lifecycle_case)
            evidence = api_flow.run_case(case_dict, endpoints_by_id=endpoints_by_id,
                                         env=env, variable_pool=variables,
                                         timeout_seconds=remaining, variables_resolved=True,
                                         sender=policy_sender, setup_sender=setup_sender,
                                         cleanup_sender=cleanup_sender)
            evidence["cleanup_audit"] = tdp.complete_audit_results(cleanup_audit, evidence)
            # 只共享本用例实际提取出的变量，避免把环境/上一用例局部变量泄漏到后续用例。
            for step in evidence.get("steps") or []:
                for extracted in step.get("extracted") or []:
                    if extracted.get("name"):
                        shared_runtime[extracted["name"]] = extracted.get("value")
            status = evidence.get("status", "error")
            for key in ("passed", "failed", "error", "timeout", "skipped", "blocked"):
                counts[key] += int(evidence.get(key, 0) or 0)
            # 本用例脚本/提取器新生成的值必须继续作为后续用例与父套件的已知秘密。
            suite_secret_values.update(api_assets.collect_execution_secrets(
                evidence, initial_variables))
            child_run = _save_asset_run(
                db, project_id=suite.project_id, target_type="api_case", target_id=case.id,
                evidence=evidence, user=user.get("username", ""),
                trigger_type=body.get("trigger_type") or "manual",
                context={**snapshot, **trigger_context, "suite_id": suite.id, "suite_item_id": link.id,
                          "case_version": case.version, "case_content_hash": case.content_hash,
                          "spec_hash": (case.source or {}).get("spec_hash") or "",
                          "requirement_id": (case.source or {}).get("requirement_db_id") or 0},
                secret_values=suite_secret_values, initial_variables=initial_variables,
                task_id=body.get("task_id"))
            # _save_asset_run 已将 evidence.steps 替换为安全副本；父汇总
            # 只能使用该副本，不能再次拼接执行器返回的原始 steps。
            for step in evidence.get("steps") or []:
                if isinstance(step, dict):
                    step.update({"case_id": case.id, "case_name": case.name,
                                 "ref_type": "api_case", "suite_item_id": link.id})
            all_steps.extend(evidence.get("steps") or [])
            case_results.append({
                "case_id": case.id, "name": case.name, "status": status,
                "total": evidence.get("total", 0), "passed": evidence.get("passed", 0),
                "failed": evidence.get("failed", 0), "error": evidence.get("error", 0),
                "timeout": evidence.get("timeout", 0), "blocked": evidence.get("blocked", 0),
                "run_id": child_run.id, "version": case.version,
                "steps": evidence.get("steps") or [],
                "suite_item_id": link.id, "critical": bool(link.critical),
            })
            if status in ("failed", "error", "timeout", "blocked") and suite.fail_strategy == "abort":
                aborted = True
            if body.get("fail_fast"):
                aborted = True

        total = sum(counts[k] for k in ("passed", "failed", "error", "timeout"))
        stats = {**counts, "total": total,
                 "passed_rate": round(counts["passed"] / total * 100, 2) if total else 0.0}
        # critical 属于“这一次套件关联”，不是 case_id；重复编排同一用例时逐项判定。
        gate_cases = [
            {"id": str(c["case_id"]), "case_id": c["case_id"], "name": c["name"],
             "status": c["status"], "ref_type": "api_case", "run_id": c.get("run_id"),
             "suite_item_id": c.get("suite_item_id"),
             "target_ref": {"target_type": "api_suite", "target_id": sid},
             "critical": bool(c.get("critical"))} for c in case_results]
        policy = body.get("gate_policy") or {}
        gate_input = {**stats, "results": gate_cases, "case_results": gate_cases}
        gate = evaluate_gate(gate_input, min_pass_rate=quality["min_pass_rate"],
                             max_failed=quality["max_failed"],
                             allow_skipped=quality["allow_skipped"],
                             critical_names=[],
                             expected_cases=body.get("expected_cases"),
                             required_cases=body.get("required_cases"),
                             policy_version=policy.get("version", "gate-v2"),
                             policy_fingerprint=policy.get("fingerprint", ""),
                             policy_revision=quality["policy_revision"],
                             threshold_source=policy.get("source", "request"),
                             defer_quality_thresholds=bool(body.get("defer_quality_gate")))
        stats["gate"] = gate
        evidence = {"status": gate["decision"], **stats, "steps": all_steps,
                    "cases": case_results, "started_at": str(started), "finished_at": str(datetime.now())}
        run_row = _save_asset_run(
            db, project_id=suite.project_id, target_type="api_suite", target_id=suite.id,
            evidence=evidence, user=user.get("username", ""),
            trigger_type=body.get("trigger_type") or "manual",
            context={**trigger_context, "ci_run_id": body.get("ci_run_id"),
                     "ci_item_id": body.get("ci_item_id"), "ci_attempt": body.get("ci_attempt"),
                     "environment_id": env_id, "base_url": body.get("base_url") or "",
                     "variables": api_assets.sanitize_variables(run_vars),
                     "fail_strategy": suite.fail_strategy, "case_ids": [c.id for _, c in links_cases],
                     "case_summaries": [{
                         "case_id": c.get("case_id"), "name": c.get("name"),
                         "status": c.get("status"), "run_id": c.get("run_id"),
                         "error": c.get("error") or c.get("error_message") or "",
                         "ref_type": "api_case", "version": c.get("version"),
                         "suite_item_id": c.get("suite_item_id"),
                         "target_ref": c.get("target_ref"),
                         "step_count": len(c.get("steps") or []),
                         "executed": bool(c.get("run_id")) and c.get("status") not in ("blocked", "missing"),
                     } for c in case_results],
                     "gate_policy": policy},
            task_id=body.get("task_id"), gate=gate, secret_values=suite_secret_values,
            existing=parent_run)
        evidence["run_id"] = run_row.id
        execution_completed = True
        with run_api_suite._lock:
            run_api_suite._running_ids[sid] = {"started_at": run_api_suite._running_ids.get(sid, {}).get("started_at"),
                                               "run_id": run_row.id}
        return evidence
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:
        if parent_run is not None and not locals().get("execution_completed", False):
            run_id = parent_run.id
            db.rollback()
            parent_run = db.get(m.AssetRun, run_id)
            if parent_run is not None and parent_run.status == "running":
                parent_run.status = "error"
                parent_run.error = int(parent_run.error or 0) + 1
                parent_run.total = int(parent_run.total or 0) + 1
                parent_run.finished_at = datetime.now()
                parent_run.summary = _safe_run_exception_reason(exc, "套件执行异常")
                parent_run.gate = {"passed": False, "decision": "blocked", "exit_code": 2,
                                   "reason_code": "executor_error",
                                   "reasons": [parent_run.summary]}
                enforce_ci_asset_write(db, trigger_context, user)
                db.commit()
                raise HTTPException(500, {
                    "code": "api_suite_execution_error", "message": parent_run.summary,
                    "run_id": run_id}) from exc
        raise
    finally:
        with run_api_suite._lock:
            run_api_suite._running_ids.pop(sid, None)


@router.get("/cleanup-audits")
def list_cleanup_audits(project_id: int, case_id: int = 0, run_id: int = 0,
                        limit: int = 100, db: Session = Depends(get_session),
                        user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    query = db.query(m.CleanupAudit).filter_by(project_id=project_id)
    if case_id:
        query = query.filter_by(case_id=case_id)
    if run_id:
        query = query.filter_by(run_id=run_id)
    rows = query.order_by(m.CleanupAudit.id.desc()).limit(min(max(limit, 1), 500)).all()
    return [{"id": x.id, "case_id": x.case_id, "run_id": x.run_id, "actor": x.actor,
             "environment_id": x.environment_id, "resource_kind": x.resource_kind,
             "resource_ref": x.resource_ref, "method": x.method,
             "path_template": x.path_template,
             "rendered_path": getattr(x, "rendered_path", "") or "",
             "decision": x.decision,
             "reason_code": x.reason_code, "result": x.result, "detail": x.detail,
             "created_at": str(x.created_at)} for x in rows]


@router.get("/test-data-resources")
def list_test_data_resources(project_id: int, expired: bool = False, state: str = "",
                             limit: int = 100, db: Session = Depends(get_session),
                             user: dict = Depends(require_role("task", "r"))):
    api_assets.get_project(db, project_id, user=user)
    query = db.query(m.TestDataResource).filter_by(project_id=project_id)
    if state:
        query = query.filter_by(state=state)
    if expired:
        query = query.filter(m.TestDataResource.state != "cleaned",
                             m.TestDataResource.expires_at.isnot(None),
                             m.TestDataResource.expires_at <= datetime.now())
    rows = query.order_by(m.TestDataResource.id.desc()).limit(min(max(limit, 1), 500)).all()
    now = datetime.now()
    return [{"id": x.id, "case_id": x.case_id, "run_id": x.run_id,
             "environment_id": x.environment_id, "kind": x.kind,
             "resource_ref": x.resource_ref, "state": x.state,
             "cleanup_result": x.cleanup_result, "expires_at": str(x.expires_at) if x.expires_at else None,
             "expired": bool(x.state != "cleaned" and x.expires_at and x.expires_at <= now),
             "cleaned_at": str(x.cleaned_at) if x.cleaned_at else None} for x in rows]


# ----------------------------- 多格式导入 -----------------------------

@router.post("/api-import")
def import_endpoints(body: dict, db: Session = Depends(get_session),
                     user: dict = Depends(require_role("task", "w"))):
    """导入 Postman v2.1 / cURL / HAR / Fiddler SAZ，批量建 api_endpoints。

    SAZ 为 zip 二进制，content 传 base64 文本（防 zip-slip）。
    """
    kind = body.get("kind") or body.get("type") or ""
    text = body.get("content") or body.get("text") or ""
    project_id = api_assets.parse_int(body.get("project_id") or 0, "project_id")
    api_assets.get_project(db, project_id, user=user, write=True)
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

def _validate_case_payload_types(payload: dict) -> None:
    list_fields = ("steps", "setup_steps", "teardown_steps", "required_variables", "tags")
    dict_fields = ("variables", "cleanup_policy", "resource_plan")
    for field in list_fields:
        if field in payload and payload[field] is not None and not isinstance(payload[field], list):
            raise HTTPException(400, f"{field} 必须是数组")
    for field in dict_fields:
        if field in payload and payload[field] is not None and not isinstance(payload[field], dict):
            raise HTTPException(400, f"{field} 必须是对象")

    def walk(nodes):
        if nodes is None:
            return
        if not isinstance(nodes, list):
            raise HTTPException(400, "步骤必须是节点对象数组")
        for node in nodes:
            if not isinstance(node, dict):
                raise HTTPException(400, "每个步骤必须是对象")
            for key in ("then", "else"):
                if key in node and node[key] is not None:
                    walk(node[key])

    for field in ("steps", "setup_steps", "teardown_steps"):
        if field in payload:
            walk(payload[field])


def _validate_all_case_refs(db: Session, project_id: int, payload: dict, *,
                            endpoint_id: int = 0, environment_id: int = 0) -> None:
    api_assets.validate_environment(db, project_id, environment_id)
    api_assets.validate_endpoint(db, project_id, endpoint_id)
    for field in ("steps", "setup_steps", "teardown_steps"):
        _validate_case_step_refs(db, project_id, payload.get(field) or [],
                                 endpoint_id if field == "steps" else 0)


def _collect_auth_refs(nodes: list, acc: set) -> None:
    for node in nodes or []:
        if not isinstance(node, dict):
            continue
        if node.get("auth_ref"):
            try:
                acc.add(int(node["auth_ref"]))
            except (TypeError, ValueError):
                raise HTTPException(400, "步骤 auth_ref 必须是整数")
        for key in ("then", "else"):
            if isinstance(node.get(key), list):
                _collect_auth_refs(node[key], acc)


def _validate_case_step_refs(db: Session, project_id: int, steps: list,
                             endpoint_id: int = 0) -> None:
    """创建/编辑时即拒绝跨项目 endpoint/凭据，避免执行期才发现或绕过专用入口。"""
    endpoint_ids: set[int] = set()
    _collect_endpoint_ids(steps or [], endpoint_ids)
    if endpoint_id:
        try:
            endpoint_ids.add(int(endpoint_id))
        except (TypeError, ValueError):
            raise HTTPException(400, "endpoint_id 必须是整数")
    if endpoint_ids:
        rows = db.query(m.ApiEndpoint.id).filter(
            m.ApiEndpoint.project_id == project_id,
            m.ApiEndpoint.id.in_(endpoint_ids)).all()
        if {r[0] for r in rows} != endpoint_ids:
            raise HTTPException(409, "步骤引用的接口不存在或不属于当前项目")
    auth_ids: set[int] = set()
    _collect_auth_refs(steps or [], auth_ids)
    if auth_ids:
        rows = db.query(m.ApiAuthCredential.id).filter(
            m.ApiAuthCredential.project_id == project_id,
            m.ApiAuthCredential.id.in_(auth_ids)).all()
        if {r[0] for r in rows} != auth_ids:
            raise HTTPException(409, "步骤引用的鉴权配置不存在或不属于当前项目")


def _collect_endpoint_ids(nodes: list, acc: set) -> None:
    for n in nodes or []:
        if not isinstance(n, dict):
            continue
        if n.get("type") == "request" and n.get("endpoint_id"):
            try:
                acc.add(int(n["endpoint_id"]))
            except (TypeError, ValueError):
                raise HTTPException(400, "步骤 endpoint_id 必须是整数")
        for child_key in ("then", "else"):
            if isinstance(n.get(child_key), list):
                _collect_endpoint_ids(n[child_key], acc)


def _resolve_api_runtime(db: Session, project_id: int, environment_id: int = 0,
                         base_url_override: str = "", auth_id: int = 0,
                         run_variables: dict | None = None, suite_variables: dict | None = None,
                         case: m.ApiCase | None = None, user: dict | None = None,
                         case_variables: dict | None = None) -> tuple[dict, dict, int, dict]:
    """按全局契约解析环境、鉴权和变量，返回 env/变量/环境 ID/快照。"""
    env_row = api_assets.validate_environment(db, project_id, environment_id, user=user) if environment_id else None
    if env_row is None and case is not None and case.environment_id:
        env_row = api_assets.validate_environment(db, project_id, case.environment_id, user=user)
    explicit_env = env_row is not None
    if env_row is None and not case:
        env_row = db.query(m.ApiEnvironment).filter_by(project_id=project_id, is_default=True).first()
    if env_row is None and case is not None and not case.environment_id and not environment_id:
        env_row = db.query(m.ApiEnvironment).filter_by(project_id=project_id, is_default=True).first()
    env = {"base_url": "", "headers": {}, "variables": {}, "request_timeout": 15,
           "_explicit_env": explicit_env or bool(environment_id or (case and case.environment_id))}
    env_id = 0
    if env_row:
        env_id = env_row.id
        env = {"base_url": env_row.base_url or "", "headers": env_row.headers or {},
               "variables": env_row.variables or {}, "request_timeout": 15,
               "_explicit_env": explicit_env or bool(environment_id or (case and case.environment_id))}
    if base_url_override:
        env["base_url"] = base_url_override.rstrip("/")
    pool_rows = db.query(m.ApiVariablePool).filter(
        m.ApiVariablePool.project_id == project_id,
        (m.ApiVariablePool.environment_id == 0) | (m.ApiVariablePool.environment_id == env_id),
    ).all()
    project_variables = {r.key: r.value for r in pool_rows if not r.environment_id}
    variables = api_flow.merge_variables(
        project_variables,
        (env_row.variables if env_row else {}),
        suite_variables or {},
        (case.variables if case and case_variables is None else (case_variables or {})) or {},
        run_variables or {},
    )
    try:
        variables = api_assets.resolve_variable_refs(db, project_id, variables)
    except ValueError as exc:
        raise HTTPException(409, {"code": "secret_ref_unresolved", "message": str(exc)})
    try:
        # 运行变量会进入 initial context、请求渲染和证据。1e400 被 JSON
        # 解析为 inf，若在 run 创建后才落库会导致详情/报告永久无法严格
        # JSON 序列化；因此在任何 run/外部请求前拒绝整个非法输入。
        ensure_strict_json_evidence(variables)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(400, f"variables 必须是严格 JSON，且不能包含 NaN/Inf: {exc}") from exc
    if auth_id:
        auth = api_assets.validate_auth(db, project_id, auth_id, user=user)
        resolved_auth = api_assets.resolve_auth_headers(auth, env.get("base_url", ""), variables)
        if resolved_auth.get("error"):
            raise HTTPException(409, resolved_auth["error"])
        auth_headers = resolved_auth.get("headers") or {}
        if resolved_auth.get("variables"):
            variables.update(resolved_auth["variables"])
        if auth_headers:
            env["headers"] = {**(env.get("headers") or {}), **auth_headers}
    snapshot = {
        "environment_id": env_id,
        "base_url": env.get("base_url", ""),
        "auth_id": auth_id,
        "variables": api_assets.sanitize_variables(variables),
    }
    return env, variables, env_id, snapshot


def _load_case_endpoints(db: Session, case: m.ApiCase) -> dict[int, dict]:
    used_ids: set[int] = set()
    _collect_endpoint_ids(case.steps or [], used_ids)
    if case.endpoint_id:
        used_ids.add(int(case.endpoint_id))
    eps = db.query(m.ApiEndpoint).filter(m.ApiEndpoint.id.in_(used_ids)).all() if used_ids else []
    if any(e.project_id != case.project_id for e in eps):
        raise HTTPException(409, "用例引用了其他项目的接口，请修复后再执行")
    return {e.id: _ep_dict(e, for_execution=True) for e in eps}


def _apply_endpoint_runtime(env: dict, case: m.ApiCase, endpoints_by_id: dict[int, dict]) -> None:
    """补齐 endpoint 级 headers；base_url 仅在环境/运行未显式指定时作为回退。

    节点自身 headers/base_url 由 api_flow 最后合并，因此保持最高优先级。
    多节点用例的 endpoint base_url 不写入全局 env，避免第一个接口污染后续节点。
    """
    endpoint = endpoints_by_id.get(int(case.endpoint_id or 0))
    if endpoint:
        if endpoint.get("base_url") and not env.get("base_url") and not env.get("_explicit_env"):
            env["base_url"] = endpoint["base_url"].rstrip("/")
        if endpoint.get("headers"):
            env["headers"] = {**(env.get("headers") or {}), **endpoint["headers"]}


def _safe_run_exception_reason(exc: Exception, prefix: str) -> str:
    """避免 DBAPI SQL/绑定参数/连接信息进入 run 证据、详情和 JUnit。"""
    from sqlalchemy.exc import SQLAlchemyError
    if isinstance(exc, SQLAlchemyError):
        logger.exception("API run database error: %s", exc.__class__.__name__)
        return f"{prefix}：数据库写入/读取失败（{exc.__class__.__name__}）"
    return sanitize_error(f"{prefix}：{type(exc).__name__}: {exc}")


def _save_asset_run(db: Session, *, project_id: int, target_type: str, target_id: int,
                    evidence: dict, user: str, trigger_type: str,
                    context: dict | None = None, task_id: int | None = None,
                    gate: dict | None = None, secret_values: set[str] | None = None,
                    initial_variables: dict | None = None,
                    existing: m.AssetRun | None = None) -> m.AssetRun:
    enforce_ci_asset_write(db, context, user={"username": user,
                           "service_execution": bool(context and context.get("_ci_worker_owner"))})
    context = api_assets.bind_task_context(db, project_id, context, task_id)
    stats = summarize(evidence.get("steps") or [])
    # run_case 的 request 记录即步骤；嵌套流程的 error 已包含在父记录中，避免重复计数。
    if not evidence.get("steps") and not any(key in evidence for key in
                                             ("passed", "failed", "error", "timeout", "blocked")):
        stats = summarize([{"name": target_type, "status": evidence.get("status", "error"),
                            "error": evidence.get("error") or "执行器没有返回步骤"}])
    else:
        for key in ("passed", "failed", "error", "timeout", "skipped", "blocked", "total", "passed_rate"):
            if key in evidence:
                stats[key] = evidence[key]
    gate = gate or evidence.get("gate") or evaluate_gate(stats, allow_skipped=False)
    known_secrets = set(secret_values or ())
    known_secrets.update(api_assets.collect_execution_secrets(evidence, initial_variables))
    evidence.pop("_runtime_touched", None)
    safe_steps = api_assets.redact_evidence(evidence.get("steps") or [], secrets=known_secrets)
    # summarize() 的 results 是原始 step 的浅拷贝；必须同步替换，否则
    # evidence.counts.results 会绕过 safe_steps 把 URL/请求体带回响应。
    if isinstance(stats.get("results"), list):
        stats["results"] = safe_steps
    safe_context = api_assets.redact_evidence(context or {}, secrets=known_secrets)
    safe_context.pop("_ci_worker_owner", None)
    gate = api_assets.redact_evidence(gate or {}, secrets=known_secrets)
    # 执行器顶层日志/error/message 也可能回显 URL、脚本变量或断言实际值。
    for text_key in ("error", "message"):
        if isinstance(evidence.get(text_key), str):
            evidence[text_key] = api_assets._scrub_text(evidence[text_key], known_secrets)
    if "logs" in evidence:
        # 自由日志可打印任意改名变量；结构化 steps 已足够定位，执行响应/持久化
        # 不回显日志正文，避免无法穷举秘密而造成绕过。
        evidence["logs"] = []
    run_row = existing or m.AssetRun(
        project_id=project_id, target_type=target_type, target_id=target_id)
    run_row.project_id = project_id
    run_row.target_type = target_type
    run_row.target_id = target_id
    run_row.task_id = task_id
    run_row.engine = "api_flow"
    run_row.status = gate["decision"]
    run_row.total = stats["total"]
    run_row.passed = stats["passed"]
    run_row.failed = stats["failed"]
    run_row.error = stats["error"]
    run_row.timeout = stats["timeout"]
    run_row.skipped = stats["skipped"]
    run_row.blocked = stats["blocked"]
    run_row.passed_rate = stats["passed_rate"]
    run_row.gate = gate
    run_row.context = safe_context
    run_row.steps = safe_steps
    run_row.summary = f"{stats['passed']}/{stats['total']} 通过；{'; '.join(gate.get('reasons', [])[:3])}"
    run_row.trigger_type = trigger_type
    run_row.trigger_by = user
    run_row.started_at = run_row.started_at or datetime.now()
    run_row.finished_at = datetime.now()
    db.add(run_row); db.flush()
    audit_rows = evidence.pop("cleanup_audit", []) or []
    project_row = db.get(m.Project, project_id)
    ttl_hours = int(((project_row.test_data_policy or {}).get("resource_ttl_hours") or 0)
                    if project_row is not None else 0)
    plan = evidence.get("resource_plan") if isinstance(evidence.get("resource_plan"), dict) else {}
    id_var = str(plan.get("id_variable") or "")
    resource_value = (evidence.get("variables") or {}).get(id_var) if id_var else None
    if ttl_hours and resource_value not in (None, "", "********"):
        ref = "sha256:" + hashlib.sha256(str(resource_value).encode()).hexdigest()[:16]
        resource = db.query(m.TestDataResource).filter_by(run_id=run_row.id, resource_ref=ref).first()
        if resource is None:
            db.add(m.TestDataResource(
                project_id=project_id,
                case_id=target_id if target_type == "api_case" else 0,
                run_id=run_row.id, environment_id=int((context or {}).get("environment_id") or 0),
                kind=str(plan.get("kind") or ""), resource_ref=ref, state="active",
                cleanup_result=str((evidence.get("cleanup") or {}).get("status") or "pending"),
                expires_at=datetime.now() + timedelta(hours=ttl_hours)))
    for audit in audit_rows:
        db.add(m.CleanupAudit(**{**audit, "run_id": run_row.id}))
        # Session 可能关闭 autoflush；先 flush 预登记资源，避免查询看不到
        # 未写入对象而对同一 run+ref 再次插入。
        db.flush()
        if audit.get("decision") != "allowed" or not audit.get("resource_ref"):
            continue
        resource = db.query(m.TestDataResource).filter_by(
            run_id=run_row.id, resource_ref=audit["resource_ref"]).first()
        if resource is None:
            resource = m.TestDataResource(
                project_id=project_id, case_id=target_id if target_type == "api_case" else 0,
                run_id=run_row.id, environment_id=audit.get("environment_id") or 0,
                kind=audit.get("resource_kind") or "", resource_ref=audit["resource_ref"],
                expires_at=(datetime.now() + timedelta(hours=ttl_hours)) if ttl_hours else None)
            db.add(resource)
        resource.cleanup_result = str(audit.get("result") or "pending")[:24]
        if resource.cleanup_result == "passed":
            resource.state = "cleaned"
            resource.cleaned_at = datetime.now()
    # run、清理审计与 traceability 必须同一事务：先 flush 取得 run_id，
    # 链接写完后统一 commit，避免 passed 已提交而后续链接失败造成 500+passed。
    db.flush()
    # 执行器原始 evidence 还包含 setup/cleanup 子树。落库只保存主 steps，
    # 但 HTTP 响应/套件聚合会继续持有整个对象，必须用同一组运行期秘密清洗，
    # 不能只替换主 steps，否则 setup extracted.value 会直接回显 token。
    safe_evidence = api_assets.redact_evidence(evidence, secrets=known_secrets)
    evidence.clear()
    evidence.update(safe_evidence)
    if target_type == "api_case":
        case_row = db.get(m.ApiCase, target_id)
        traceability.record_run_links(db, run_row, case=case_row,
                                      suite_id=int((context or {}).get("suite_id") or 0))
    elif target_type == "api_suite":
        suite_id = int((context or {}).get("suite_id") or target_id)
        traceability._upsert_link(
            db, project_id, "suite_run", {"run_id": run_row.id, "suite": suite_id},
            suite_id=suite_id, run_id=run_row.id, is_current=False,
            metadata_json={"status": run_row.status})
    # 所有响应/聚合可能用到的脱敏必须在最终 commit 前完成；commit 后不再
    # 调用可失败的 evidence 处理器，避免 500 与已提交 passed 相互矛盾。
    safe_cases = api_assets.redact_evidence(evidence.get("cases") or [],
                                            secrets=known_secrets)
    safe_variables = api_assets.redact_evidence(evidence.get("variables") or {},
                                                secrets=known_secrets)
    extractions = api_assets.extraction_summary(safe_steps)
    response_evidence = {"run_id": run_row.id, "gate": gate, "counts": stats,
                          "steps": safe_steps, "cases": safe_cases,
                          "variables": safe_variables, "extractions": extractions}
    evidence.update(response_evidence)
    # FastAPI 的 JSONResponse 使用 allow_nan=False。必须在 commit 前按同一
    # 严格规则验证完整响应（含 setup/teardown/cleanup 等额外顶层子树）及
    # 落库 JSON，否则 1e400->inf 会导致 HTTP 500 而 DB 已提交 passed/gate0。
    ensure_strict_json_evidence(evidence)
    ensure_strict_json_evidence({"gate": gate, "context": safe_context,
                                 "steps": safe_steps})
    enforce_ci_asset_write(db, context or {}, user)
    # SessionLocal expire_on_commit=False；run_row.id 已由 flush 取得。
    # 最终 commit 后不再 refresh/更新 evidence，避免“提交成功、后处理失败”
    # 留下 passed+500。
    db.commit()
    return run_row


@router.post("/api-cases/{cid}/run")
def run_api_case(cid: int, body: dict | None = None, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("task", "w"))):
    body = dict(body or {})
    try:
        metadata = parse_run_metadata(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    for key, value in metadata.items():
        if key != "ci_worker_owner" or body.get(key) is not None:
            body[key] = value
    o = api_assets.get_owned(db, m.ApiCase, cid, label="用例", write=True, user=user)
    _validate_case_payload_types({
        "steps": o.steps, "setup_steps": o.setup_steps, "teardown_steps": o.teardown_steps,
        "variables": o.variables, "cleanup_policy": o.cleanup_policy,
        "resource_plan": o.resource_plan})
    _validate_all_case_refs(db, o.project_id, {
        "steps": o.steps, "setup_steps": o.setup_steps, "teardown_steps": o.teardown_steps},
        endpoint_id=o.endpoint_id or 0, environment_id=o.environment_id or 0)
    api_assets.bind_task_context(db, o.project_id, body, body.get("task_id"))
    raw_run_env = body.get("environment_id")
    raw_run_auth = body.get("auth_id")
    run_env_id = api_assets.parse_int(0 if raw_run_env in (None, "") else raw_run_env,
                                     "environment_id")
    run_auth_id = api_assets.parse_int(0 if raw_run_auth in (None, "") else raw_run_auth,
                                      "auth_id")
    if body.get("variables") is not None and not isinstance(body.get("variables"), dict):
        raise HTTPException(400, "variables 必须是对象")
    try:
        quality = parse_quality_options(body)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    env, variables, env_id, snapshot = _resolve_api_runtime(
        db, o.project_id, run_env_id,
        body.get("base_url") or "", run_auth_id,
        body.get("variables") or {}, case=o, user=user)
    initial_variables = copy.deepcopy(variables)
    from web import test_data_policy as tdp
    env_row = db.get(m.ApiEnvironment, env_id) if env_id else None
    project = api_assets.get_project(db, o.project_id, user=user)
    environment_type = tdp.environment_kind(env_row, body.get("base_url") or "")
    confirmed_write = bool(body.get("confirm_write_scope") or body.get("allow_cleanup"))
    lifecycle_case = bool(o.setup_steps or o.teardown_steps or o.cleanup_policy or o.resource_plan)
    if not body.get("auth_id") and o.steps:
        step_auth = int((o.steps[0] or {}).get("auth_ref") or 0)
        if step_auth:
            env, variables, env_id, snapshot = _resolve_api_runtime(
                db, o.project_id, run_env_id,
                body.get("base_url") or "", step_auth,
                body.get("variables") or {}, case=o, user=user)
            initial_variables = copy.deepcopy(variables)
    missing = tdp.find_missing_variables(_case_dict(o, for_execution=True), variables)
    if missing:
        evidence = tdp.blocked_evidence(missing)
        gate = evaluate_gate(evidence)
        run_row = _save_asset_run(
            db, project_id=o.project_id, target_type="api_case", target_id=o.id,
            evidence=evidence, user=user.get("username", ""),
            trigger_type=body.get("trigger_type") or "manual",
            context={**snapshot, "case_version": o.version,
                     "case_content_hash": o.content_hash,
                     "spec_hash": (o.source or {}).get("spec_hash") or "",
                     "requirement_id": (o.source or {}).get("requirement_db_id") or 0,
                     "reason_code": "missing_variable",
                     "schedule_id": body.get("schedule_id"), "ci_run_id": body.get("ci_run_id"),
                     "ci_item_id": body.get("ci_item_id"), "ci_attempt": body.get("ci_attempt"),
                     "_ci_worker_owner": (str(body.get("ci_worker_owner") or "")
                                          if user.get("service_execution") else "")},
            task_id=body.get("task_id"), gate=gate, initial_variables=initial_variables)
        evidence["execution_status"] = "blocked"
        evidence["main_status"] = "blocked"
        return evidence
    endpoints_by_id = _load_case_endpoints(db, o)
    _apply_endpoint_runtime(env, o, endpoints_by_id)
    if not env.get("base_url") and not any((n or {}).get("path", "").startswith("http") for n in o.steps or []):
        raise HTTPException(409, "未配置环境或 endpoint Base URL，已阻断；不会请求默认 demo 地址")
    run_context = {**snapshot, "schedule_id": body.get("schedule_id"),
                   "schedule_run_id": body.get("schedule_run_id"),
                   "task_id": body.get("task_id"), "ci_run_id": body.get("ci_run_id"),
                   "ci_item_id": body.get("ci_item_id"), "ci_attempt": body.get("ci_attempt"),
                   "_ci_worker_owner": (str(body.get("ci_worker_owner") or "")
                                        if user.get("service_execution") else ""),
                   "case_version": o.version, "case_content_hash": o.content_hash,
                   "spec_hash": (o.source or {}).get("spec_hash") or "",
                   "requirement_id": (o.source or {}).get("requirement_db_id") or 0}
    try:
        ensure_strict_json_evidence(run_context)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(400, f"运行上下文不是严格 JSON: {exc}") from exc
    parent_run = m.AssetRun(
        project_id=o.project_id, target_type="api_case", target_id=o.id,
        task_id=body.get("task_id"), engine="api_flow", status="running",
        trigger_type=body.get("trigger_type") or "manual",
        trigger_by=user.get("username", ""),
        context={k: v for k, v in run_context.items() if not k.startswith("_")},
        started_at=datetime.now())
    enforce_ci_asset_write(db, run_context, user)
    db.add(parent_run); db.flush(); db.commit()
    cleanup_audit: list[dict] = []
    cookie_sender = tdp.make_cookie_sender(api_flow.default_sender)
    policy_sender = tdp.make_sender(
        cookie_sender, phase="main", db=db, project=project, env_row=env_row,
        environment_type=environment_type, confirmed_write=confirmed_write,
        case_id=o.id, actor=user.get("username", ""), audit=cleanup_audit,
        lifecycle_case=lifecycle_case)
    setup_sender = tdp.make_sender(
        cookie_sender, phase="setup", db=db, project=project, env_row=env_row,
        environment_type=environment_type, confirmed_write=confirmed_write,
        case_id=o.id, actor=user.get("username", ""), audit=cleanup_audit,
        lifecycle_case=lifecycle_case)
    cleanup_sender = tdp.make_sender(
        cookie_sender, phase="teardown", db=db, project=project, env_row=env_row,
        environment_type=environment_type, confirmed_write=confirmed_write and
        bool((o.cleanup_policy or {}).get("enabled", True)),
        case_id=o.id, actor=user.get("username", ""), audit=cleanup_audit,
        lifecycle_case=lifecycle_case)
    try:
        evidence = api_flow.run_case(_case_dict(o, for_execution=True), endpoints_by_id=endpoints_by_id, env=env,
                                     variable_pool=variables, variables_resolved=True,
                                     sender=policy_sender, setup_sender=setup_sender,
                                     cleanup_sender=cleanup_sender)
        evidence["cleanup_audit"] = tdp.complete_audit_results(cleanup_audit, evidence)
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001  不能留下永久 running；保留原异常语义。
        reason = _safe_run_exception_reason(exc, "用例执行异常")
        run_id = parent_run.id
        db.rollback()
        parent_run = db.get(m.AssetRun, run_id)
        if parent_run is None:
            raise
        parent_run.status = "error"
        parent_run.error = 1
        parent_run.total = 1
        parent_run.finished_at = datetime.now()
        parent_run.summary = reason
        parent_run.gate = {"passed": False, "decision": "blocked", "exit_code": 2,
                           "reason_code": "executor_error", "reasons": [reason]}
        try:
            enforce_ci_asset_write(db, run_context, user)
            db.commit()
        except CiWriteFenceLost:
            db.rollback()
            raise
        except Exception:
            db.rollback()
            raise
        raise HTTPException(500, {"code": "api_execution_error",
                                  "message": reason, "run_id": run_id}) from exc
    try:
        evidence["execution_status"] = evidence.get("status")
        policy = body.get("gate_policy") or {}
        case_result = {"case_id": o.id, "name": o.name, "status": evidence["execution_status"],
                       "ref_type": "api_case", "target_ref": {"target_type": "api_case", "target_id": o.id},
                       **{key: evidence.get(key, 0) for key in
                          ("passed", "failed", "error", "timeout", "blocked", "skipped")}}
        gate = evaluate_gate({**evidence, "case_results": [case_result]},
                             min_pass_rate=quality["min_pass_rate"],
                             max_failed=quality["max_failed"],
                             allow_skipped=quality["allow_skipped"],
                             critical_names=[str(x) for x in body.get("critical_names") or []],
                             expected_cases=body.get("expected_cases"),
                             required_cases=body.get("required_cases"),
                             policy_version=policy.get("version", "gate-v2"),
                             policy_fingerprint=policy.get("fingerprint", ""),
                             policy_revision=quality["policy_revision"],
                             threshold_source=policy.get("source", "request"),
                             defer_quality_thresholds=bool(body.get("defer_quality_gate")))
        evidence["gate"] = gate
        evidence["status"] = gate["decision"]
        runtime_secrets = api_assets.collect_secret_values(variables)
        runtime_secrets.update(api_assets.collect_secret_values(env.get("headers") or {}))
        _save_asset_run(db, project_id=o.project_id, target_type="api_case", target_id=o.id,
                        evidence=evidence, user=user.get("username", ""),
                        trigger_type=body.get("trigger_type") or "manual",
                        context={**run_context, "gate_policy": policy,
                         "ci_item_id": body.get("ci_item_id"), "ci_attempt": body.get("ci_attempt")},
                        task_id=body.get("task_id"), gate=gate, secret_values=runtime_secrets,
                        initial_variables=initial_variables, existing=parent_run)
    except CiWriteFenceLost:
        db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001 gate/证据/保存异常也必须收口
        db.rollback()
        reason = _safe_run_exception_reason(exc, "用例结果处理异常")
        run_id = parent_run.id
        parent_run = db.get(m.AssetRun, run_id)
        if parent_run is not None:
            parent_run.status = "error"
            parent_run.error = 1
            parent_run.finished_at = datetime.now()
            parent_run.summary = reason[:1000]
            parent_run.gate = {"passed": False, "decision": "blocked", "exit_code": 2,
                               "reason_code": "result_processing_error", "reasons": [reason]}
            try:
                enforce_ci_asset_write(db, run_context, user)
                db.commit()
            except CiWriteFenceLost:
                db.rollback()
                raise
            except Exception:
                db.rollback()
                raise
        raise HTTPException(500, {"code": "api_result_processing_error",
                                  "message": reason, "run_id": parent_run.id}) from exc
    return evidence
