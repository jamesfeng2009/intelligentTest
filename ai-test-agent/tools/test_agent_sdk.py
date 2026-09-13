"""Agent SDK（BaseTester + 装饰器注册）验证。

A. 注册表回归：build_registry() 仍为内置 8 项、主线顺序不变
B. 装饰器机制：动态登记一个测试 Agent，确认进入注册表
C. BaseTester 契约：构造 / write / pack / 产物目录自动登记
D. 模板可运行：加载 templates/example_smoke.py 并跑通

用法：python3 tools/test_agent_sdk.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))
_TMP = tempfile.mkdtemp(prefix="test_sdk_")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/sdk.db"


def main() -> None:
    from agents.registry import _AGENTS, build_registry, register_agent
    from agents.base import BaseTester
    from agents.orchestrator import Orchestrator  # noqa: F401  确保包完整可 import

    # ---- A. 注册表回归 ----
    reg = build_registry()
    expected = {"orchestrator", "api", "ui", "whitebox", "functional", "security",
                "functional_reviewer", "verifier"}
    assert expected.issubset(set(reg)), f"内置 Agent 丢失: {expected - set(reg)}"
    mainline = [s.name for s in reg.values() if s.mainline]
    assert mainline == ["api", "ui", "whitebox", "functional", "security"], f"主线顺序错误: {mainline}"
    print(f"[A] 注册表回归 OK：{len(reg)} 项，主线 {mainline}")

    # ---- B. 装饰器动态注册 ----
    from core.llm import MockLLM
    from core.models import TestPlan, TestTask
    from harness.artifacts import AGENT_DIRS

    @register_agent(name="_sdk_probe", kind="probe", role="main",
                    description="SDK 自检探针（不应进入生产）")
    class ProbeTester(BaseTester):
        def run(self, task, plan, rag_context=""):
            return self.pack([{"name": "probe", "status": "passed"}], "probe ok")

    assert "_sdk_probe" in build_registry(), "装饰器登记未生效"
    assert getattr(ProbeTester, "agent_name") == "_sdk_probe", "agent_name 未注入"
    print("[B] 装饰器注册 OK：_sdk_probe 已登记，agent_name 已注入")

    # ---- C. BaseTester 契约 ----
    from harness.artifacts import ArtifactManager
    am = ArtifactManager("sdk_task", base_dir=Path(_TMP))
    probe = ProbeTester(MockLLM(), am)
    out = probe.run(TestTask(requirement="x"), TestPlan(scope=[], strategy="", risk_points=[], scenarios=[], estimates={}))
    assert out["summary"] == "probe ok" and out["results"][0]["status"] == "passed"
    # 新 Agent 名应自动登记进产物目录白名单
    assert "_sdk_probe" in AGENT_DIRS, "产物目录未自动登记"
    p = probe.write("probe_art", {"k": 1}, "json")
    assert p and p.exists(), "write 未落盘"
    print("[C] BaseTester 契约 OK：构造/pack/write/目录登记 全部通过")

    # ---- D. 模板可加载并跑通 ----
    import importlib.util
    tpl = _ROOT / "agents" / "templates" / "example_smoke.py"
    spec = importlib.util.spec_from_file_location("example_smoke", tpl)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert hasattr(mod, "ExampleSmokeTester"), "模板未定义 ExampleSmokeTester"
    reg2 = build_registry()
    assert "smoke" in reg2, "模板 Agent 未注册（@register_agent 未执行）"
    runner = reg2["smoke"].entry(MockLLM(), ArtifactManager("tpl_task", base_dir=Path(_TMP)))
    r = runner.run(TestTask(requirement="模板自检：登录后创建商品"),
                   TestPlan(scope=["smoke"], strategy="", risk_points=[], scenarios=[], estimates={}))
    assert "results" in r and len(r["results"]) >= 1
    assert all(i["status"] in {"passed", "failed", "error", "skipped"} for i in r["results"])
    print(f"[D] 模板可运行 OK：smoke 返回 {len(r['results'])} 项，契约合法")

    print("\n=== ALL AGENT SDK TESTS PASSED ===")


if __name__ == "__main__":
    main()
