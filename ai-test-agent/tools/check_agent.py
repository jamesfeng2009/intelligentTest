"""新 Agent 自检：给定 Agent 名，用 MockLLM + 临时目录跑一遍，校验接入契约。

用法：
    python3 tools/check_agent.py smoke
    python3 tools/check_agent.py api        # 也可校验内置 Agent

通过标准：
1. 注册表能查到该 Agent；
2. entry 类可实例化 (llm, artifacts)；
3. run(task, plan) 能跑通不抛异常；
4. 返回 dict 含 results 列表，每项至少有 name 和合法 status。
"""
from __future__ import annotations

import inspect
import sys
import tempfile
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))


def main() -> None:
    if len(sys.argv) < 2:
        print("用法: python3 tools/check_agent.py <agent_name>")
        sys.exit(2)
    name = sys.argv[1]

    from agents.registry import build_registry
    from core.llm import MockLLM
    from core.models import TestPlan, TestTask
    from harness.artifacts import ArtifactManager

    reg = build_registry()
    if name not in reg:
        print(f"[FAIL] 注册表中没有 Agent: {name}")
        print(f"       现有: {sorted(reg)}")
        sys.exit(1)
    spec = reg[name]
    if spec.entry is None:
        print(f"[OK] {name} 是元信息条目（无 entry），无需运行自检")
        return

    # 临时产物目录，跑完即弃
    tmp = Path(tempfile.mkdtemp(prefix="agent_check_"))
    artifacts = ArtifactManager(f"check_{name}", base_dir=tmp)

    task = TestTask(requirement="自检：需求可解析示例", repo_path=str(_ROOT / "examples" / "whitebox_demo"),
                    meta={"base_url": "http://127.0.0.1:8100",
                          "openapi_path": str(_ROOT / "examples" / "openapi_demo.yaml"),
                          "ui_base_url": "http://127.0.0.1:8080"})
    plan = TestPlan(scope=[name], strategy="自检", risk_points=[], scenarios=[], estimates={})

    runner = spec.entry(MockLLM(), artifacts)

    # 按 run 签名决定是否传 rag_context
    kwargs = {}
    if "rag_context" in inspect.signature(runner.run).parameters:
        kwargs["rag_context"] = ""

    try:
        out = runner.run(task, plan, **kwargs)
    except Exception as e:  # noqa: BLE001
        import traceback
        print(f"[FAIL] {name}.run() 抛异常: {e}")
        traceback.print_exc()
        sys.exit(1)

    if not isinstance(out, dict) or "results" not in out:
        print(f"[FAIL] run() 返回值必须是 dict 且含 results 字段，实际: {type(out)}")
        sys.exit(1)
    results = out["results"]
    if not isinstance(results, list):
        print(f"[FAIL] results 必须是 list，实际: {type(results)}")
        sys.exit(1)
    bad = [r for r in results if not isinstance(r, dict) or "name" not in r or "status" not in r]
    if bad:
        print(f"[FAIL] results 项必须含 name/status，异常项: {bad[:2]}")
        sys.exit(1)

    passed = sum(1 for r in results if r.get("status") == "passed")
    print(f"[PASS] {name}: 跑通 ✅  results={len(results)} (passed={passed})")
    print(f"       summary: {str(out.get('summary', ''))[:120]}")
    print(f"       产物目录: {artifacts.run_dir}")


if __name__ == "__main__":
    main()
