"""项目 / 仓库 / Agent 配置 / 系统路由（T32/T35/T36）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..db import get_session
from .. import models as m
from ..models import AgentConfig, Project, ProjectMember, Repository, User
from ..schemas import ProjectIn, ProjectOut, RepositoryIn, RepositoryOut
from .auth import get_current_user, require_role, role_matrix

router = APIRouter()


# ---------------- 项目 ----------------
@router.get("/projects", response_model=list[ProjectOut])
def list_projects(db: Session = Depends(get_session), user: dict = Depends(require_role("project", "r"))):
    from ..api_assets import can_access_project
    rows = db.query(Project).order_by(Project.id.desc()).all()
    return [p for p in rows if can_access_project(db, p, user)]


@router.post("/projects", response_model=ProjectOut, status_code=201)
def create_project(body: ProjectIn, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("project", "w"))):
    owner = db.query(User).filter_by(username=user["username"]).first()
    if owner is None:
        owner = User(username=user["username"], role=user["role"])
        db.add(owner); db.flush()
    p = Project(name=body.name, description=body.description, owner_id=owner.id)
    db.add(p)
    db.flush()
    db.add(ProjectMember(project_id=p.id, username=user["username"], member_role="owner"))
    db.commit()
    db.refresh(p)
    return p


@router.get("/projects/{project_id}", response_model=ProjectOut)
def get_project(project_id: int, db: Session = Depends(get_session),
                user: dict = Depends(require_role("project", "r"))):
    from ..api_assets import require_project
    return require_project(db, project_id, user=user)


@router.get("/projects/{project_id}/gate-policy")
def get_gate_policy(project_id: int, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("project", "r"))):
    from ..api_assets import require_project
    from ci.policy import fingerprint, normalize_policy
    project = require_project(db, project_id, user=user)
    policy = normalize_policy(project.gate_policy or {})
    return {"project_id": project.id, "policy": policy,
            "revision": int(project.gate_policy_revision or 0),
            "fingerprint": fingerprint(policy) if project.gate_policy else "",
            "version": "ci-gate-v2"}


@router.put("/projects/{project_id}/gate-policy")
def put_gate_policy(project_id: int, body: dict, db: Session = Depends(get_session),
                    user: dict = Depends(require_role("project", "w"))):
    from ..api_assets import require_project
    from ci.policy import PolicyError, fingerprint, normalize_policy
    project = require_project(db, project_id, write=True, user=user)
    try:
        policy = normalize_policy(body.get("policy", body))
    except PolicyError as exc:
        raise HTTPException(400, str(exc))
    if (project.gate_policy or {}) != policy:
        project.gate_policy = policy
        project.gate_policy_revision = int(project.gate_policy_revision or 0) + 1
        db.commit()
        db.refresh(project)
    return {"project_id": project.id, "policy": project.gate_policy or policy,
            "revision": int(project.gate_policy_revision or 0),
            "fingerprint": fingerprint(policy), "version": "ci-gate-v2"}


@router.delete("/projects/{project_id}", status_code=204)
def delete_project(project_id: int, db: Session = Depends(get_session),
                   user: dict = Depends(require_role("project", "w"))):
    from ..api_assets import require_project
    p = require_project(db, project_id, write=True, user=user)
    if user.get("role") != "admin":
        member = db.query(ProjectMember).filter_by(project_id=p.id,
                                                  username=user["username"]).first()
        if member is None or member.member_role != "owner":
            raise HTTPException(403, "仅项目 owner 或 admin 可删除项目")
    from .. import models as m
    active_schedules = db.query(m.Schedule).filter_by(project_id=p.id, enabled=True).count()
    running_tasks = db.query(m.Task).filter(m.Task.project_id == p.id,
                                           m.Task.status.in_(["pending", "running"])).count()
    running_assets = db.query(m.AssetRun).filter(
        m.AssetRun.project_id == p.id, m.AssetRun.status.in_(["pending", "queued", "running"])).count()
    running_ci = db.query(m.CiRun).filter(
        m.CiRun.project_id == p.id, m.CiRun.status.in_(["queued", "running"])).count()
    if active_schedules or running_tasks or running_assets or running_ci:
        raise HTTPException(409, "项目仍有 "
                                f"{active_schedules} 个启用调度、{running_tasks} 个运行中任务、"
                                f"{running_assets} 个执行记录、{running_ci} 个未结束 CI 批次；"
                                "请先停用/等待结束")

    _delete_project_tree(db, p.id)
    db.commit()


def _delete_project_tree(db: Session, project_id: int) -> None:
    """删除项目全部私有数据，包括无 project_id 的历史子表/多态记录。

    不依赖 SQLite 的外键级联；先收集父 ID，再删子记录，最后遍历 ORM 元数据
    删除所有带 project_id 的表，避免新增业务表后再次漏删。只按已收集 ID 清理
    全局表，绝不按 case_id/run_id 单独删除其他项目可能同号的记录。
    """
    from sqlalchemy import delete, or_

    from ..db import Base

    def ids(model, *criteria) -> list[int]:
        q = db.query(model.id)
        for criterion in criteria:
            q = q.filter(criterion)
        return [int(x[0]) for x in q.all()]

    def delete_where(model, criterion) -> None:
        db.execute(delete(model).where(criterion))

    case_ids = ids(m.ApiCase, m.ApiCase.project_id == project_id)
    suite_ids = ids(m.ApiSuite, m.ApiSuite.project_id == project_id)
    ui_case_ids = ids(m.UiCase, m.UiCase.project_id == project_id)
    ui_script_ids = ids(m.UiScript, m.UiScript.project_id == project_id)
    app_case_ids = ids(m.AppCase, m.AppCase.project_id == project_id)
    knowledge_doc_ids = ids(m.KnowledgeDoc, m.KnowledgeDoc.project_id == project_id)
    ci_run_ids = ids(m.CiRun, m.CiRun.project_id == project_id)
    task_ids = ids(m.Task, m.Task.project_id == project_id)
    repo_ids = ids(m.Repository, m.Repository.project_id == project_id)
    rule_ids = ids(m.NotifyRule, m.NotifyRule.project_id == project_id)
    channel_ids = ids(m.NotifyChannel, m.NotifyChannel.project_id == project_id)
    trace_ids = [x[0] for x in db.query(m.Task.trace_id).filter(
        m.Task.project_id == project_id, m.Task.trace_id != "").all()]

    if knowledge_doc_ids:
        chunk_ids = ids(m.KnowledgeChunk, m.KnowledgeChunk.doc_id.in_(knowledge_doc_ids))
        if chunk_ids:
            delete_where(m.KnowledgeFeedback, m.KnowledgeFeedback.chunk_id.in_(chunk_ids))
        delete_where(m.KnowledgeChunk, m.KnowledgeChunk.doc_id.in_(knowledge_doc_ids))
    if ui_case_ids:
        delete_where(m.UiCaseRevision, m.UiCaseRevision.case_id.in_(ui_case_ids))
    if case_ids:
        delete_where(m.ApiCaseRevision, m.ApiCaseRevision.case_id.in_(case_ids))
    if case_ids or suite_ids:
        criteria = []
        if case_ids:
            criteria.append(m.ApiSuiteCase.case_id.in_(case_ids))
        if suite_ids:
            criteria.append(m.ApiSuiteCase.suite_id.in_(suite_ids))
        delete_where(m.ApiSuiteCase, or_(*criteria))
    if ci_run_ids:
        delete_where(m.CiRunAttempt, m.CiRunAttempt.ci_run_id.in_(ci_run_ids))
    if task_ids:
        delete_where(m.Report, m.Report.task_id.in_(task_ids))
        delete_where(m.ReviewTask, m.ReviewTask.task_id.in_(task_ids))
    if repo_ids:
        delete_where(m.TriggerRule, m.TriggerRule.repo_id.in_(repo_ids))
    if ui_script_ids:
        delete_where(m.UiScriptRun, m.UiScriptRun.script_id.in_(ui_script_ids))
    if app_case_ids:
        delete_where(m.AppRun, m.AppRun.app_case_id.in_(app_case_ids))
    asset_run_ids = ids(m.AssetRun, m.AssetRun.project_id == project_id)
    schedule_run_ids = ids(m.ScheduleRun, m.ScheduleRun.project_id == project_id)
    if rule_ids or channel_ids or ci_run_ids or asset_run_ids or schedule_run_ids:
        legacy_scope = or_(m.NotifyRecord.project_id == 0, m.NotifyRecord.project_id.is_(None))
        criteria = [m.NotifyRecord.project_id == project_id]
        legacy = []
        if rule_ids:
            legacy.append(m.NotifyRecord.rule_id.in_(rule_ids))
        if channel_ids:
            # 有 rule 的历史记录由 rule_id 精确归属；只清理无 rule 的 channel 记录，
            # 避免另一项目的规则引用了本项目 channel 时误删其通知历史。
            legacy.append((m.NotifyRecord.rule_id == 0) &
                          m.NotifyRecord.channel_id.in_(channel_ids))
        if ci_run_ids:
            # CI marker 全局唯一，可跨历史 schema 精确匹配。
            legacy.append(m.NotifyRecord.run_id.in_([-1000000 - rid for rid in ci_run_ids]) &
                          m.NotifyRecord.task_event.like("ci_%"))
        # 新 schema 有明确 run_type，正 run_id 可与 asset/schedule 命名空间组合精确删除；
        # 旧空 run_type 的正 ID 可能在历史 SQLite 中跨项目复用，不能凭 ID 批量删除。
        if asset_run_ids:
            criteria.append((m.NotifyRecord.run_type == "asset") &
                            m.NotifyRecord.run_id.in_(asset_run_ids))
            # 全局规则不携带项目归属，旧空 run_type 记录不能凭可能复用的 run_id
            # 推断并删除；项目规则产生的记录已由上方 rule_id 精确清理。
        if schedule_run_ids:
            criteria.append((m.NotifyRecord.run_type == "schedule") &
                            m.NotifyRecord.run_id.in_([-rid for rid in schedule_run_ids]))
        if legacy:
            criteria.append(legacy_scope & or_(*legacy))
        delete_where(m.NotifyRecord, or_(*criteria))
    # 多态记录严格区分新 ApiCase/UiCase 与旧 TestCase 命名空间；即使两表 ID 相同，
    # 也不能用一个宽 case_type 集合删除另一项目的评论/修订。
    for canonical, legacy_types, owned_ids in (
            ("api_case", ("api_case",), case_ids),
            ("ui_case", ("ui_case",), ui_case_ids)):
        if owned_ids:
            # 新表 ID 虽全局唯一，但历史多态记录可能显式属于其他项目；删除项目时
            # 只能删本项目记录，不能仅凭 case_type+相同 ID 清空全表。
            # 新资产的 NULL/0 历史修订无法证明归属，保留为隔离数据；真实新修订
            # 均写 project_id，会由上方条件精确删除。
            delete_where(m.CaseRevision,
                         m.CaseRevision.case_type.in_(legacy_types) &
                         m.CaseRevision.case_id.in_(owned_ids) &
                         (m.CaseRevision.project_id == project_id))
            delete_where(m.ReviewComment,
                         m.ReviewComment.case_id.in_(owned_ids) &
                         or_((m.ReviewComment.asset_type == canonical) &
                             (m.ReviewComment.project_id == project_id),
                             (m.ReviewComment.asset_type == "") &
                             m.ReviewComment.case_type.in_(legacy_types) &
                             (m.ReviewComment.project_id == project_id)))
    legacy_rows = db.query(m.TestCase.id, m.TestCase.case_type).filter_by(project_id=project_id).all()
    by_type: dict[str, list[int]] = {}
    for cid, ctype in legacy_rows:
        by_type.setdefault(str(ctype or "functional"), []).append(cid)
    for ctype, owned_ids in by_type.items():
        aliases = {ctype}
        if ctype == "functional":
            aliases.add("test_case")
        # 本项目内这些旧 case_type+ID 是确定的；显式 project_id 可防止跨项目同 ID。
        # project_id=NULL 的历史行只有在“该 ID 在所有项目中属于当前项目这一类型”
        # 唯一时才可安全删除，否则保留为无法归属的隔离数据。
        globally_same_ids = set()
        if owned_ids:
            rows = db.query(m.TestCase.id).filter(
                m.TestCase.id.in_(owned_ids), m.TestCase.case_type.in_(aliases),
                m.TestCase.project_id != project_id).all()
            globally_same_ids = {x[0] for x in rows}
        unambiguous_ids = [x for x in owned_ids if x not in globally_same_ids]
        delete_where(m.CaseRevision, m.CaseRevision.case_type.in_(aliases) &
                     m.CaseRevision.case_id.in_(owned_ids) &
                     (m.CaseRevision.project_id == project_id))
        if unambiguous_ids:
            delete_where(m.CaseRevision, m.CaseRevision.case_type.in_(aliases) &
                         m.CaseRevision.case_id.in_(unambiguous_ids) &
                         or_(m.CaseRevision.project_id == 0,
                             m.CaseRevision.project_id.is_(None)))
        delete_where(m.ReviewComment,
                     or_((m.ReviewComment.asset_type == "test_case") &
                         m.ReviewComment.case_id.in_(owned_ids) &
                         (m.ReviewComment.project_id == project_id),
                         (m.ReviewComment.asset_type == "test_case") &
                         m.ReviewComment.case_id.in_(unambiguous_ids) &
                         m.ReviewComment.project_id.is_(None),
                         (m.ReviewComment.asset_type == "") &
                         m.ReviewComment.case_type.in_(aliases) &
                         m.ReviewComment.case_id.in_(owned_ids) &
                         (m.ReviewComment.project_id == project_id),
                         (m.ReviewComment.asset_type == "") &
                         m.ReviewComment.case_type.in_(aliases) &
                         m.ReviewComment.case_id.in_(unambiguous_ids) &
                         m.ReviewComment.project_id.is_(None)))
    # 显式 project_id 的评论即使历史类型无法归类，也属于本项目，必须删除。
    delete_where(m.ReviewComment, m.ReviewComment.project_id == project_id)
    if trace_ids:
        delete_where(m.TraceEntry, m.TraceEntry.trace_id.in_(trace_ids))

    # 事件去重是跨项目全局表：只剔除本项目 task 引用，不能删掉其他项目的重放保护。
    for dedup in db.query(m.WebhookEventDedup).all():
        old = [int(x) for x in (dedup.task_ids or []) if str(x).isdigit()]
        new = [x for x in old if x not in set(task_ids)]
        if len(new) != len(old):
            if new:
                dedup.task_ids = new
            else:
                db.delete(dedup)

    # 先删以 project_id 为外键的子表；反向元数据顺序可处理自关联 asset_runs。
    tables = [t for t in Base.metadata.sorted_tables if "project_id" in t.c and t.name != "projects"]
    for table in reversed(tables):
        db.execute(delete(table).where(table.c.project_id == project_id))
    db.execute(delete(m.Project).where(m.Project.id == project_id))


@router.put("/projects/{project_id}/test-data-policy")
def put_test_data_policy(project_id: int, body: dict, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("project", "w"))):
    from ..api_assets import require_project
    project = require_project(db, project_id, write=True, user=user)
    if set(body) - {"cleanup_enabled", "default_ttl_hours", "resource_ttl_hours"}:
        raise HTTPException(400, "不支持的测试数据策略字段")
    if "cleanup_enabled" in body and not isinstance(body["cleanup_enabled"], bool):
        raise HTTPException(400, "cleanup_enabled 必须是布尔值")
    policy = dict(project.test_data_policy or {})
    if "cleanup_enabled" in body:
        policy["cleanup_enabled"] = body["cleanup_enabled"]
    for key in ("default_ttl_hours", "resource_ttl_hours"):
        if key in body:
            value = body[key]
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 24 * 365:
                raise HTTPException(400, f"{key} 必须是 1～8760 的整数小时")
            policy[key] = value
    project.test_data_policy = policy
    db.commit()
    return {"project_id": project.id, "policy": policy}


@router.get("/projects/{project_id}/test-data-policy")
def get_test_data_policy(project_id: int, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("project", "r"))):
    from ..api_assets import require_project
    project = require_project(db, project_id, user=user)
    return {"project_id": project.id, "policy": project.test_data_policy or {}}


@router.get("/projects/{project_id}/members")
def list_project_members(project_id: int, db: Session = Depends(get_session),
                         user: dict = Depends(require_role("project", "r"))):
    from ..api_assets import require_project
    require_project(db, project_id, user=user)
    rows = db.query(ProjectMember).filter_by(project_id=project_id).order_by(ProjectMember.id).all()
    return [{"username": r.username, "member_role": r.member_role, "created_at": str(r.created_at)} for r in rows]


@router.post("/projects/{project_id}/members", status_code=201)
def add_project_member(project_id: int, body: dict, db: Session = Depends(get_session),
                       user: dict = Depends(require_role("project", "w"))):
    from ..api_assets import require_project
    project = require_project(db, project_id, write=True, user=user)
    if user.get("role") != "admin":
        me = db.query(ProjectMember).filter_by(project_id=project.id, username=user["username"]).first()
        if me is None or me.member_role != "owner":
            raise HTTPException(403, "仅项目 owner/admin 可管理成员")
    username = str(body.get("username") or "").strip()
    role = str(body.get("member_role") or "viewer")
    if not username or role not in ("owner", "editor", "viewer"):
        raise HTTPException(400, "username 必填，member_role 仅支持 owner/editor/viewer")
    row = db.query(ProjectMember).filter_by(project_id=project_id, username=username).first()
    if row is None:
        row = ProjectMember(project_id=project_id, username=username, member_role=role)
        db.add(row)
    else:
        row.member_role = role
    db.commit()
    return {"username": row.username, "member_role": row.member_role}


@router.delete("/projects/{project_id}/members/{username}", status_code=204)
def remove_project_member(project_id: int, username: str, db: Session = Depends(get_session),
                          user: dict = Depends(require_role("project", "w"))):
    from ..api_assets import require_project
    project = require_project(db, project_id, write=True, user=user)
    if user.get("role") != "admin":
        me = db.query(ProjectMember).filter_by(project_id=project.id, username=user["username"]).first()
        if me is None or me.member_role != "owner":
            raise HTTPException(403, "仅项目 owner/admin 可管理成员")
    row = db.query(ProjectMember).filter_by(project_id=project_id, username=username).first()
    if row is None:
        raise HTTPException(404, "成员不存在")
    if row.member_role == "owner" and username == user.get("username"):
        raise HTTPException(409, "不能移除当前项目 owner；请先转移 owner")
    db.delete(row); db.commit()


# ---------------- 仓库 ----------------
@router.get("/repos", response_model=list[RepositoryOut])
def list_repos(project_id: int | None = None, db: Session = Depends(get_session),
               user: dict = Depends(require_role("repo", "r"))):
    from ..api_assets import accessible_project_ids, require_project
    query = db.query(Repository)
    if project_id is not None:
        require_project(db, project_id, user=user)
        query = query.filter(Repository.project_id == project_id)
    elif user.get("role") != "admin":
        allowed = accessible_project_ids(db, user)
        query = query.filter(Repository.project_id.in_(allowed or [-1]))
    return query.order_by(Repository.id.desc()).all()


@router.post("/repos", response_model=RepositoryOut, status_code=201)
def create_repo(body: RepositoryIn, db: Session = Depends(get_session),
                user: dict = Depends(require_role("repo", "w"))):
    from ..api_assets import require_project
    require_project(db, body.project_id, write=True, user=user)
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
    from ..api_assets import get_owned
    r = get_owned(db, Repository, repo_id, label="仓库", write=True, user=user)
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
