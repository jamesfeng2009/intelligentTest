"""web.executors —— 脚本/用例执行器框架（P2-1，框架版/待接入）。

对外统一三件套：submit / status / logs，本地进程与 K8s Job 同构。
"""
from __future__ import annotations

from .base import ExecutorDriver, ExecutorError
from .k8s import K8sJobExecutor, cluster_ready, kubeconfig_path
from .local import BrowserReplayRunner, LocalProcessExecutor

__all__ = [
    "ExecutorDriver", "ExecutorError",
    "LocalProcessExecutor", "K8sJobExecutor",
    "BrowserReplayRunner",
    "cluster_ready", "kubeconfig_path",
    "build_executors",
]


def build_executors() -> dict[str, ExecutorDriver]:
    """构造当前可用执行器注册表（框架版：local 可真实跑脚本，k8s 为渲染桩）。"""
    local = LocalProcessExecutor()
    k8s = K8sJobExecutor()
    return {local.name: local, k8s.name: k8s}
