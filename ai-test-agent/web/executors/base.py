"""ExecutorDriver 抽象基类（P2-1 k8s 容器执行器框架版）。

设计目标：
- 对上层（用例编排 / 运行器 / 数据工厂）只暴露统一三件套：
    submit(script, run_cfg) -> run_id
    status(run_id)          -> 结构化状态
    logs(run_id)            -> stdout/stderr/证据
  不关心底层是「本机子进程」还是「K8s Job 容器」。
- 每个驱动自带 describe()：声明名称 / 类型 / 阶段（框架版·待接入）/ 待办，
  供 GET /api/executors 直接列出，前端据此显式标注「框架版/待接入」。

框架版约定（硬约束）：
  * K8s 驱动在未配置 / 未连通集群时一律返回 simulated，绝不真 apply；
  * 所有用户入参（镜像 / 命名空间 / 环境变量名 / 资源量）都在驱动内做白名单转义，
    杜绝 shell / 清单注入；
  * 运行记录当前落进程内注册表，TODO：接入 SQLite/PG 持久化。
"""
from __future__ import annotations

import abc
from typing import Any


class ExecutorError(RuntimeError):
    """执行器统一异常（入参非法 / 驱动内部错误）。

    status 用于上层区分：
      - invalid_input：入参未过白名单校验（调用方应修输入，不应重试）
      - simulated    ：框架版未接真集群（预期行为）
      - internal      ：驱动内部错误
    """

    def __init__(self, message: str, status: str = "internal"):
        super().__init__(message)
        self.status = status


class ExecutorDriver(abc.ABC):
    """脚本/用例执行驱动抽象。"""

    #: 机器名（唯一），如 "local" / "k8s"
    name: str = "base"
    #: 大类，如 "process" / "job"
    kind: str = "base"
    #: 人类可读标签
    label: str = "执行器基类"
    #: 框架版统一阶段标识，前端据此打「框架版/待接入」标
    phase: str = "framework"
    #: 是否需要真集群 / 外部依赖才能真实执行
    requires_cluster: bool = False

    @abc.abstractmethod
    def submit(self, script: str, run_cfg: dict[str, Any]) -> str:
        """提交一段脚本/用例，返回 run_id。"""

    @abc.abstractmethod
    def status(self, run_id: str) -> dict[str, Any]:
        """查询运行状态：{run_id, status, exit_code, ...}。"""

    @abc.abstractmethod
    def logs(self, run_id: str) -> dict[str, Any]:
        """取运行日志：{run_id, stdout, stderr, artifacts}。"""

    # ---- 自描述（供路由/前端列出可用执行器） ----
    def describe(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "label": self.label,
            "phase": self.phase,            # "framework" => 框架版/待接入
            "framework": True,              # 前端据此显式标注
            "requires_cluster": self.requires_cluster,
            "todo": self.todo_note(),
        }

    def todo_note(self) -> str:
        """框架版待接入说明，子类可覆盖。"""
        return "框架版/待接入：当前仅提供接口与渲染，未接真实执行后端。"
