"""Agent 注册表（P3）：Agent 管理串联测试流程的单一事实源。

三层关系：
- 注册表（build_registry）：平台 Agent 的声明式目录（name → AgentSpec）
- 配置面（agent_configs 表）：enabled 启停 / model 标注 / harness 参数，作为运行期覆盖层
- 路由面（orchestrator._dispatch）：查表 + enabled 过滤 + 前置条件检查 + 状态机节点 → 执行

新 Agent 接入（3 分钟）：
1. 在 agents/ 下新建一个 .py 文件，写一个类，实现 run(task, plan, rag_context="") -> dict
   （建议继承 agents.base.BaseTester，构造签名自动满足 (llm, artifacts)）
2. 在类上贴 @register_agent(...) 声明元信息（name/kind/state/requires/harness_default）
3. 跑 tools/check_agent.py <name> 自检通过后提 PR；seed 由启动流程自动完成

装饰器在模块 import 时把 AgentSpec 登记进 _AGENTS；build_registry() 自动扫描
agents/ 顶层所有 .py 并 import 触发登记，无需手改本文件。

评审角色（functional_reviewer）是横切质量门：state=CASE_REVIEW、role=review（B 模型），
不占主线调度顺序，由 functional 主线在生成后调用。
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Type

if TYPE_CHECKING:  # 避免运行时循环依赖（harness 不依赖 agents）
    from harness.state_machine import State

logger = logging.getLogger("ai_test.agents.registry")

# 运行期注册表：name -> AgentSpec。由 @register_agent 在 import 时填充。
_AGENTS: dict[str, AgentSpec] = {}
_LOADED: bool = False


@dataclass(frozen=True)
class AgentSpec:
    name: str
    entry: Type                 # 子 Agent 类，构造签名 (llm, artifacts)；编排者为 None
    kind: str                   # orchestrator/api/ui/whitebox/functional/review/verify/自定义
    state: "State | None" = None   # 状态机节点；None=横切 Gate（不占主线节点）
    role: str = "main"          # main=生成（A 模型） / review=评审（B 模型）
    requires: tuple[str, ...] = ()   # 前置条件：repo_path / ui_base_url / openapi（task 字段或 meta）
    description: str = ""
    harness_default: dict = field(default_factory=dict)   # 默认 harness 参数（seed 用）
    mainline: bool = False      # True=参与主线调度顺序；False=编排者/横切 Gate
    config: dict | None = None  # UI 配置型 Agent 的规则配置（None=代码内置）


def register_agent(name: str, kind: str, state: "State | None" = None,
                   role: str = "main", requires: tuple[str, ...] = (),
                   description: str = "", harness_default: dict | None = None,
                   mainline: bool = False):
    """类装饰器：把一个 Tester 类登记为可调度 Agent。

    用法：
        @register_agent(name="perf", kind="perf", state=State.PERF_TEST,
                         requires=("base_url",), mainline=True,
                         harness_default={"max_cases": 5})
        class PerfTester(BaseTester):
            def run(self, task, plan, rag_context=""): ...
    """
    def deco(cls: Type) -> Type:
        if name in _AGENTS:
            logger.warning("Agent 名重复注册（覆盖）: %s", name)
        _AGENTS[name] = AgentSpec(
            name=name, entry=cls, kind=kind, state=state, role=role,
            requires=tuple(requires), description=description,
            harness_default=dict(harness_default or {}), mainline=mainline,
        )
        # 让子类自报家门，BaseTester 据此把产物目录登记进 ArtifactManager
        setattr(cls, "agent_name", name)
        return cls
    return deco


# 预置非 runner 元信息条目（编排者 / 失败校验门）——它们不是可调度 Tester，不贴装饰器
def _preset_meta_agents() -> None:
    from harness.state_machine import State

    _AGENTS["orchestrator"] = AgentSpec(
        "orchestrator", None, "orchestrator", State.ANALYZE, role="main",
        description="编排者：需求解析 → 测试计划 → 审批 → 四线调度 → 报告",
        harness_default={"max_steps": 8, "approvals": ["计划审批", "发布审批"], "guards": ["越权防护", "重试上限"]},
    )
    _AGENTS["verifier"] = AgentSpec(
        "verifier", None, "verify", State.VERIFY, role="main",
        description="失败分类校验（结果交叉校验 + 失败分类复核）——横切质量门",
        harness_default={"guards": ["结果交叉校验", "失败分类复核"]},
    )


# 现有主线 Tester 的 import 顺序（决定 dict 顺序 = 主线调度顺序，勿乱序）
_BUILTIN_ORDER = (
    "api_tester", "ui_tester", "whitebox_tester",
    "functional_tester", "functional_reviewer", "security_tester",
)

# 自动扫描时跳过的模块（自身 / 基类 / 模板目录）
_SKIP_SCAN = {"__init__", "base", "registry", "orchestrator",
              "_template", "scaffold"}


def _ensure_loaded() -> None:
    """触发所有 Agent 模块 import，让装饰器完成登记。幂等。"""
    global _LOADED
    if _LOADED:
        return
    _preset_meta_agents()
    # 1) 按固定主线顺序 import 内置 runner（保证 dict 顺序与历史一致）
    from importlib import import_module
    for mod in _BUILTIN_ORDER:
        import_module(f"agents.{mod}")
    # 2) 自动发现：扫描 agents/ 顶层其余 .py（用户新增 Agent 放进来即自动注册）
    import pkgutil
    import sys
    pkg_path = sys.modules[__package__].__path__
    for mod in pkgutil.iter_modules(pkg_path):
        if mod.name in _SKIP_SCAN or mod.name in _BUILTIN_ORDER:
            continue
        if mod.name.startswith("_"):
            continue
        try:
            import_module(f"agents.{mod.name}")
        except Exception as e:  # noqa: BLE001 单个新模块 import 失败不阻断平台
            logger.warning("自动注册 agents.%s 失败: %s", mod.name, e)
    _LOADED = True


def build_registry() -> dict[str, AgentSpec]:
    """Agent 目录。返回 name → AgentSpec 的副本（主线顺序即 mainline 调度顺序）。

    内置代码 Agent 之外，再从 agent_configs 表加载 UI 配置型 Agent
    （runner_kind="rule"），追加到主线末尾。DB 不可用时静默跳过。"""
    _ensure_loaded()
    out = dict(_AGENTS)
    try:
        from web.db import SessionLocal
        from web.models import AgentConfig
        from .rule_tester import RuleBasedTester

        with SessionLocal() as db:
            rows = db.query(AgentConfig).filter(AgentConfig.runner_kind == "rule").all()
            for r in rows:
                out[r.name] = AgentSpec(
                    name=r.name, entry=RuleBasedTester, kind="rule", state=None,
                    role="main", requires=(),
                    description=(r.rule_config or {}).get("description", "UI 配置型规则 Agent"),
                    harness_default=dict(r.harness or {}),
                    mainline=True,
                    config=dict(r.rule_config or {}),
                )
    except Exception as e:  # noqa: BLE001 无 DB 环境不阻断
        logger.debug("加载配置型 Agent 失败（可忽略）: %s", e)
    return out


def load_agent_configs() -> dict[str, dict]:
    """从 agent_configs 表读运行期配置（enabled/model/harness）。

    DB 不可用（CLI/demo/纯测试环境）时返回空 dict = 全部使用默认（enabled）。"""
    try:
        from web.db import SessionLocal
        from web.models import AgentConfig

        with SessionLocal() as db:
            return {
                r.name: {"enabled": bool(r.enabled), "model": r.model or "", "harness": r.harness or {}}
                for r in db.query(AgentConfig).all()
            }
    except Exception as e:  # noqa: BLE001 无 DB 环境不阻断调度
        logger.debug("agent_configs 不可用（CLI/demo 模式），使用默认配置: %s", e)
        return {}


def check_requires(task, req: str) -> bool:
    """前置条件检查：req ∈ repo_path / ui_base_url / openapi（task 字段或 meta）。"""
    meta = getattr(task, "meta", None) or {}
    if req == "repo_path":
        return bool(getattr(task, "repo_path", None))
    if req == "ui_base_url":
        return bool(meta.get("ui_base_url"))
    if req == "openapi":
        return bool(meta.get("openapi_path") or meta.get("base_url"))
    return True  # 未知条件默认放行
