"""新 Agent 接入模板 —— 复制本文件改业务逻辑即可。

复制后三步：
1. 改 @register_agent 上的 name/kind/state/requires/harness_default；
2. 把类名改成你的 Tester（如 PerfTester）；
3. 在 run() 里写业务，用 self.llm 调模型、self.write() 落产物、self.pack() 返回。

跑通自检：python3 tools/check_agent.py smoke
"""
from __future__ import annotations

from agents.base import BaseTester
from agents.registry import register_agent
from core.models import TestPlan, TestTask
from harness.state_machine import State


@register_agent(
    name="smoke",                       # ← 改成你的 Agent 名（英文小写，唯一）
    kind="smoke",                       # ← 类型，可自定义
    state=State.VERIFY,                 # ← 新状态需先在 harness/state_machine.py 的 State 枚举里加
    role="main",
    requires=(),                       # ← 前置条件：() / ("repo_path",) / ("ui_base_url",) / ("openapi",)
    mainline=False,                    # ← True 才进主线调度（会追加到 scope 末尾）
    description="冒烟测试（模板示例，可删）",
    harness_default={"max_cases": 3, "guards": ["示例守卫"]},
)
class ExampleSmokeTester(BaseTester):
    """模板示例：演示新 Agent 的最小可运行骨架。"""

    def run(self, task: TestTask, plan: TestPlan, rag_context: str = "") -> dict:
        # 1) 调 LLM（mock 模式下返回确定性文本）
        note = self.llm.chat_text(
            "你是测试助手",
            f"用一句话概括本次测试需求：{task.requirement}",
        )

        # 2) 构造用例结果（每项必须有 name 和 status：passed/failed/error/skipped）
        results = [
            {"name": "冒烟：环境连通", "status": "passed", "duration_ms": 1},
            {"name": "冒烟：需求可解析", "status": "passed", "duration_ms": 1,
             "evidence": {"note": note[:200]}},
        ]

        # 3) 落产物（自动写到 artifacts/runs/<task_id>/smoke/）
        self.write("smoke_report", {"results": results, "note": note[:500]}, "json")

        # 4) 返回标准结构：必须含 summary 和 results
        return self.pack(results, f"冒烟测试完成：{len(results)} 项", note=note[:200])
