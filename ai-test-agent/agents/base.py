"""Agent 基类：吃掉样板代码，让新 Agent 只写业务逻辑。

新 Agent 三步接入：
1. 继承 BaseTester；
2. 贴 @register_agent(...) 声明元信息（见 registry.py）；
3. 实现 run(self, task, plan, rag_context="") -> dict，返回至少含 results 列表。

基类已处理：
- 构造 (llm, artifacts)
- 把产物目录登记进 ArtifactManager（绕过硬编码白名单，新 Agent 不用改 artifacts.py）
- write() 便捷写产物
- pack() 打包标准返回 {summary, results, **extra}
"""
from __future__ import annotations

from typing import Any

from core.llm import BaseLLM
from harness.artifacts import AGENT_DIRS, ArtifactManager


class BaseTester:
    """所有可调度子 Agent 的基类。子类必须实现 run()。"""

    # 由 @register_agent 自动注入；也可类属性手写
    agent_name: str = ""

    def __init__(self, llm: BaseLLM, artifacts: ArtifactManager | None = None) -> None:
        self.llm = llm
        self.artifacts = artifacts
        # 运行期把新 Agent 的产物目录登记进白名单（不污染内置契约）
        if self.agent_name and self.agent_name not in AGENT_DIRS:
            AGENT_DIRS[self.agent_name] = self.agent_name

    # ---- 便捷工具 ----
    def write(self, name: str, data: Any, kind: str = "json") -> Any:
        """写产物。无 artifacts（自检/demo）时静默跳过。"""
        if self.artifacts and self.agent_name:
            return self.artifacts.write(self.agent_name, name, data, kind)
        return None

    def pack(self, results: list[dict], summary: str, **extra: Any) -> dict:
        """打包标准返回。results 每项至少 {name, status}。"""
        out = {"summary": summary, "results": list(results)}
        out.update(extra)
        return out

    # ---- 子类必须实现 ----
    def run(self, task, plan, rag_context: str = "") -> dict:  # noqa: D401
        raise NotImplementedError(
            f"{type(self).__name__} 必须实现 run(task, plan, rag_context='') -> dict"
        )
