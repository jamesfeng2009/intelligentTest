"""项目 / 仓库 / Agent 配置 / 系统路由（T32/T35/T36）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from ..models import AgentConfig, Project, Repository
from ..schemas import ProjectIn, ProjectOut, RepositoryIn, RepositoryOut
from .auth import get_current_user, require_role, role_matrix

router = APIRouter()


# ---------------- 项目 ----------------
@router.get("/projects", response_model=list[ProjectOut])
def list_projects(db: Session = Depends(get_session), user: dict = Depends(require_role("project", "r"))):
    return db.query(Project).order_by(Project.id.desc()).all()


@router.post("/projects", response_model=ProjectOut, status_code=201)
def create_project(body: ProjectIn, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("project", "w"))):
    p = Project(name=body.name, description=body.description)
    db.add(p)
    db.commit()
    db.refresh(p)
    return p


@router.get("/projects/{project_id}", response_model=ProjectOut)
def get_project(project_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("project", "r"))):
    p = db.get(Project, project_id)
    if p is None:
        raise HTTPException(404, "项目不存在")
    return p


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("project", "w"))):
    p = db.get(Project, project_id)
    if p is None:
        raise HTTPException(404, "项目不存在")
    db.delete(p)
    db.commit()


# ---------------- 仓库 ----------------
@router.get("/repos", response_model=list[RepositoryOut])
def list_repos(db: Session = Depends(get_session), user: dict = Depends(require_role("repo", "r"))):
    return db.query(Repository).order_by(Repository.id.desc()).all()


@router.post("/repos", response_model=RepositoryOut, status_code=201)
def create_repo(body: RepositoryIn, db: Session = Depends(get_session),
                user: dict = Depends(require_role("repo", "w"))):
    if db.get(Project, body.project_id) is None:
        raise HTTPException(404, "项目不存在")
    r = Repository(**body.model_dump())
    db.add(r)
    db.commit()
    db.refresh(r)
    # ① 校验/克隆：远程 URL 落地为裸仓镜像，本地路径校验是 git 仓库；失败则回滚并报错
    from ..git_service import GitRepoError, ensure_repo_on_disk

    try:
        root, _bare = ensure_repo_on_disk(r)
        r.status = "active"
        db.commit()
        db.refresh(r)
    except GitRepoError as e:
        db.delete(r)
        db.commit()
        raise HTTPException(400, f"仓库校验/克隆失败：{e}")
    return r


@router.delete("/repos/{repo_id}", status_code=204)
def delete_repo(repo_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("repo", "w"))):
    r = db.get(Repository, repo_id)
    if r is None:
        raise HTTPException(404, "仓库不存在")
    db.delete(r)
    db.commit()


# ---------------- Agent 配置 ----------------
@router.get("/agents")
def list_agents(db: Session = Depends(get_session), user: dict = Depends(require_role("agent", "r"))):
    """Agent 目录 = 注册表（元信息） ∪ agent_configs（运行期配置）。"""
    from agents.registry import build_registry

    registry = build_registry()
    rows = {r.name: r for r in db.query(AgentConfig).order_by(AgentConfig.id).all()}
    out = []
    for name, spec in registry.items():
        row = rows.get(name)
        out.append({
            "id": row.id if row else None,
            "name": name, "kind": spec.kind, "role": spec.role, "mainline": spec.mainline,
            "description": spec.description, "requires": list(spec.requires),
            "enabled": row.enabled if row else True,
            "model": row.model if row else "mock",
            "harness": row.harness if row else spec.harness_default,
            "runner_kind": (row.runner_kind if row else "builtin"),
            "rule_config": (row.rule_config if row and row.runner_kind == "rule" else None),
        })
    return out


@router.post("/agents")
def create_agent(body: dict, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("agent", "w"))):
    """UI 配置型 Agent：只允许创建 rule 型（HTTP 检查规则），不开放凭空造代码能力。"""
    name = (body.get("name") or "").strip()
    if not name or len(name) > 64:
        raise HTTPException(400, "Agent 名称必填且不超过 64 字符")
    from agents.registry import build_registry
    if name in build_registry():
        raise HTTPException(409, f"Agent 名 {name!r} 已存在（内置或已配置），请换一个名字")
    if db.query(AgentConfig).filter_by(name=name).first():
        raise HTTPException(409, f"Agent 名 {name!r} 已存在")

    rules = body.get("rules") or []
    blockers = body.get("blockers") or []
    if not isinstance(rules, list) or not rules:
        raise HTTPException(400, "至少配置一条检查规则")
    # 简易校验：每条 rule 必须有 url
    for i, r in enumerate(rules):
        if not r.get("url"):
            raise HTTPException(400, f"第 {i+1} 条规则缺少 URL")

    rule_config = {
        "description": (body.get("description") or "")[:200],
        "rule_type": body.get("rule_type") or "http",
        "rules": rules,
        "blockers": blockers,
    }
    a = AgentConfig(
        name=name,
        enabled=bool(body.get("enabled", True)),
        model=body.get("model") or "mock",
        harness=body.get("harness") or {},
        runner_kind="rule",
        rule_config=rule_config,
    )
    db.add(a)
    db.commit()
    return {"id": a.id, "name": a.name, "runner_kind": "rule", "rule_config": rule_config, "enabled": a.enabled}


@router.delete("/agents/{agent_id}")
def delete_agent(agent_id: int, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("agent", "w"))):
    """删除 UI 配置型 Agent；内置代码 Agent 不可删。"""
    a = db.get(AgentConfig, agent_id)
    if a is None:
        raise HTTPException(404, "Agent 不存在")
    if a.runner_kind != "rule":
        raise HTTPException(400, f"{a.name} 是内置 Agent，不可删除；如需停用请关闭开关")
    db.delete(a)
    db.commit()
    return {"deleted": a.name}


@router.put("/agents/{agent_id}")
def update_agent(agent_id: int, body: dict, db: Session = Depends(get_session),
                 user: dict = Depends(require_role("agent", "w"))):
    a = db.get(AgentConfig, agent_id)
    if a is None:
        raise HTTPException(404, "Agent 不存在")
    if "enabled" in body:
        a.enabled = bool(body["enabled"])
    if "model" in body:
        a.model = str(body["model"])
    if "harness" in body and isinstance(body["harness"], dict):
        a.harness = body["harness"]
    db.commit()
    return {"id": a.id, "name": a.name, "enabled": a.enabled, "model": a.model, "harness": a.harness}


@router.post("/agents/seed")
def seed_agents(db: Session = Depends(get_session), user: dict = Depends(require_role("agent", "w"))):
    """从 Agent 注册表生成默认配置（单一事实源：agents/registry.py）。"""
    from agents.registry import build_registry

    created = 0
    for name, spec in build_registry().items():
        if not db.query(AgentConfig).filter_by(name=name).first():
            db.add(AgentConfig(name=name, enabled=True, model="mock", harness=spec.harness_default))
            created += 1
    db.commit()
    return {"created": created}


# ---------------- 系统 / 权限矩阵 ----------------
@router.get("/system/roles")
def get_roles(user: dict = Depends(require_role("system", "r"))):
    return role_matrix()


@router.get("/system/info")
def system_info(user: dict = Depends(get_current_user)):
    from ..db import engine

    url = str(engine.url).split("@")[-1]
    return {"database": url, "mode": "sqlite" if url.startswith("sqlite") else "postgresql",
            "storage": "minio" if __import__("os").environ.get("MINIO_ENDPOINT") else "local"}
