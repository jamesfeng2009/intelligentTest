"""K8sJobExecutor（P2-1 框架版）：K8s Job 清单渲染 + 执行桩。

只做两件事：
  1. 把 run_cfg 渲染成一份**结构化** K8s batch/v1 Job 清单（Python dict），
     再用 yaml.safe_dump 序列化——绝不把用户字符串插值进 YAML 文本，
     从根上杜绝清单注入；
  2. 对每一个自由文本字段做白名单正则校验（镜像 / 命名空间 / env 名 /
     资源量 / 名称），命中 shell / YAML 元字符直接拒绝。

执行策略（硬约束：框架版不真 apply）：
  * 仅当「KUBECONFIG 指向存在的文件 或 ~/.kube/config 存在」**且** k8s 客户端
    能短超时连通集群时，才认为可真实执行；
  * 即便如此，本框架版仍不真正 create（在 create 分支标注 TODO 并返回
    simulated），保证仓库分支零副作用；
  * 其余情况一律返回 {"status": "simulated", "todo": "..."}。

脚本如何进容器：通过 env JOB_SCRIPT 注入（结构化标量，safe_dump 安全转义），
由占位镜像的 ENTRYPOINT 负责写到 /work/script.py 再执行；本驱动**不**生成任何
shell 命令串，因此脚本内容里的引号 / 分号 / 换行都无法逃逸成命令。
"""
from __future__ import annotations

import os
import re
import time
import uuid
from typing import Any

import yaml

from .base import ExecutorDriver, ExecutorError


# ---------------------------------------------------------------------------
# 入参白名单 / 转义（防注入核心）
# ---------------------------------------------------------------------------
# DNS-1123 label：小写字母数字与连字符，首尾必须是字母数字，<=63
_RE_LABEL = re.compile(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?")
# DNS-1123 subdomain：label 用点连接，<=253
_RE_SUBDOMAIN = re.compile(r"[a-z0-9]([-a-z0-9.]*[a-z0-9])?")
# 镜像引用：允许 registry/repo:tag@digest 的安全子集，禁空格与所有 shell/YAML 元字符
_RE_IMAGE = re.compile(r"^[a-z0-9]+([._/-][a-z0-9]+)*(:[A-Za-z0-9._-]{1,128})?$")
# 环境变量名：POSIX 风格
_RE_ENVNAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# k8s quantity：如 100m / 500m / 128Mi / 1Gi / 2
_RE_QUANTITY = re.compile(r"^[0-9]+(\.[0-9]+)?(m|n|u|Ki|Mi|Gi|Ti|Pi|Ei|k|M|G|T|P|E)?$")
# 禁止出现在任何自由文本字段里的危险字符（shell 元字符 / YAML 块注入符）
_BAD_CHARS = set('"\'`$;|&<>(){}[]#\n\r\t\\')


def _check(name: str, value: str, regex: re.Pattern[str], maxlen: int) -> str:
    """白名单校验：整串必须完全匹配 regex，且不含危险字符，且不超长。"""
    s = "" if value is None else str(value)
    if not s:
        raise ExecutorError(f"{name} 不能为空", status="invalid_input")
    if len(s) > maxlen:
        raise ExecutorError(f"{name} 超长（>{maxlen}）: {s!r}", status="invalid_input")
    if any(ch in _BAD_CHARS for ch in s):
        raise ExecutorError(f"{name} 含非法字符（疑似注入）: {s!r}", status="invalid_input")
    if regex.fullmatch(s) is None:
        raise ExecutorError(f"{name} 不合法: {s!r}", status="invalid_input")
    return s


def _check_env(name: str, value: str) -> tuple[str, str]:
    """env 只校验 key（白名单）；value 作为结构化标量注入，不进 shell，无需正则。"""
    k = _CHECK_ENV_KEY(name)
    return k, ("" if value is None else str(value))


def _CHECK_ENV_KEY(key: str) -> str:
    if not key:
        raise ExecutorError("env 名不能为空", status="invalid_input")
    if len(key) > 253 or _RE_ENVNAME.fullmatch(key) is None:
        raise ExecutorError(f"env 名不合法（仅允许 [A-Za-z_][A-Za-z0-9_]*）: {key!r}",
                            status="invalid_input")
    return key


def _check_quantity(name: str, value: str) -> str:
    s = str(value or "")
    if _RE_QUANTITY.fullmatch(s) is None:
        raise ExecutorError(f"资源量 {name} 不合法（k8s quantity）: {s!r}",
                            status="invalid_input")
    return s


# ---------------------------------------------------------------------------
# 集群可达性探测
# ---------------------------------------------------------------------------
def kubeconfig_path() -> str | None:
    """返回存在的 kubeconfig 路径；都没有则 None。"""
    for p in (os.environ.get("KUBECONFIG"), os.path.expanduser("~/.kube/config")):
        if p and os.path.isfile(p):
            return p
    return None


def cluster_ready(timeout: float = 2.0) -> bool:
    """探测 KUBECONFIG 是否存在且集群可达。任何一步失败都视为不可达（→ simulated）。"""
    kp = kubeconfig_path()
    if not kp:
        return False
    try:
        import kubernetes  # 延迟导入，框架版无 k8s 依赖也能 import 本模块
    except Exception:  # noqa: BLE001
        return False
    try:
        cfg = kubernetes.config
        try:
            cfg.load_kube_config(config_file=kp)
        except Exception:  # noqa: BLE001
            try:
                cfg.load_incluster_config()
            except Exception:  # noqa: BLE001
                return False
        client = kubernetes.client
        try:
            cfg.load_kube_config(config_file=kp)
        except Exception:  # noqa: BLE001
            try:
                cfg.load_incluster_config()
            except Exception:  # noqa: BLE001
                return False
        v1 = client.CoreV1Api()
        # 轻量探活：只列 1 个 namespace，短超时
        v1.list_namespace(limit=1, _request_timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# K8sJobExecutor
# ---------------------------------------------------------------------------
class K8sJobExecutor(ExecutorDriver):
    """K8s Job 执行器（框架版）：渲染清单 + simulated 桩，绝不真 apply。"""

    name = "k8s"
    kind = "job"
    label = "K8s Job 容器执行器（框架版/待接入）"
    phase = "framework"
    requires_cluster = True

    #: 占位镜像默认值（可被 run_cfg 覆盖）
    DEFAULT_IMAGE = "REGISTRY_PLACEHOLDER/ai-test/ui-runner:TAG_PLACEHOLDER"

    def __init__(self) -> None:
        self._runs: dict[str, dict[str, Any]] = {}

    # ---- 纯函数：渲染结构化清单（路由预览 / submit 共用） ----
    def render_job(self, script: str, run_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
        """把 run_cfg 渲染成结构化 batch/v1 Job dict。任何非法字段立即拒绝。"""
        run_cfg = dict(run_cfg or {})

        image = _check("image", str(run_cfg.get("image", self.DEFAULT_IMAGE)),
                       _RE_IMAGE, 256)
        namespace = _check("namespace", str(run_cfg.get("namespace", "default")),
                            _RE_LABEL, 63)
        job_name = _check("job_name",
                          str(run_cfg.get("job_name", f"aitest-{uuid.uuid4().hex[:8]}")),
                          _RE_SUBDOMAIN, 63)
        active_deadline = int(run_cfg.get("activeDeadlineSeconds", 600))
        if active_deadline <= 0 or active_deadline > 86400:
            raise ExecutorError("activeDeadlineSeconds 须在 (0, 86400]",
                                status="invalid_input")

        cpu = _check_quantity("cpu", str(run_cfg.get("cpu", "500m")))
        mem = _check_quantity("memory", str(run_cfg.get("memory", "512Mi")))

        # env：JOB_SCRIPT 由本驱动注入；其余 env 来自 run_cfg["env"]，key 过白名单
        env: list[dict[str, str]] = [
            {"name": "JOB_SCRIPT", "value": "" if script is None else str(script)},
            {"name": "JOB_TIMEOUT", "value": str(active_deadline)},
        ]
        for k, v in (run_cfg.get("env") or {}).items():
            env.append({"name": _CHECK_ENV_KEY(str(k)), "value": "" if v is None else str(v)})

        manifest: dict[str, Any] = {
            "apiVersion": "batch/v1",
            "kind": "Job",
            "metadata": {
                "name": job_name,
                "namespace": namespace,
                "labels": {
                    "app": "ai-test-executor",
                    "executor": "k8s",
                    "framework": "true",   # 框架版标记，便于审计/清理
                },
            },
            "spec": {
                "backoffLimit": 0,
                "ttlSecondsAfterFinished": 3600,
                "activeDeadlineSeconds": active_deadline,
                "template": {
                    "metadata": {"labels": {"app": "ai-test-executor", "executor": "k8s"}},
                    "spec": {
                        "restartPolicy": "Never",
                        "automountServiceAccountToken": False,   # 安全边界：默认不挂 SA
                        "securityContext": {
                            "runAsNonRoot": True,
                            "seccompProfile": {"type": "RuntimeDefault"},
                        },
                        "containers": [
                            {
                                "name": "runner",
                                "image": image,
                                "imagePullPolicy": "IfNotPresent",
                                "workingDir": "/work",
                                "resources": {
                                    "requests": {"cpu": cpu, "memory": mem},
                                    "limits": {"cpu": cpu, "memory": mem},
                                },
                                # 注意：不设置 command/args，依赖占位镜像 ENTRYPOINT 执行
                                # （ENTRYPOINT 约定：把 $JOB_SCRIPT 写到 /work/script.py 再运行）。
                                # 因此脚本内容永远不会被拼进 shell 命令串。
                                "env": env,
                                "volumeMounts": [{"name": "work", "mountPath": "/work"}],
                                "securityContext": {
                                    "allowPrivilegeEscalation": False,
                                    "capabilities": {"drop": ["ALL"]},
                                    "readOnlyRootFilesystem": False,
                                },
                            }
                        ],
                        "volumes": [{"name": "work", "emptyDir": {}}],
                    },
                },
            },
        }
        return manifest

    def render_yaml(self, script: str, run_cfg: dict[str, Any] | None = None) -> str:
        """渲染并序列化为 YAML 文本（safe_dump，禁止任意标签）。"""
        return yaml.safe_dump(self.render_job(script, run_cfg),
                             sort_keys=False, allow_unicode=True)

    # ---- ExecutorDriver 接口 ----
    def submit(self, script: str, run_cfg: dict[str, Any] | None = None) -> str:
        run_id = f"k8s-{uuid.uuid4().hex[:12]}"
        manifest = self.render_job(script or "", run_cfg or {})  # 入参不合法在此抛错

        ready = cluster_ready()
        if ready:
            # 框架版：即便集群可达也不真 apply（硬约束）。真实 create 在此 TODO。
            # TODO(接入): 用 kubernetes.client.BatchV1Api().create_namespaced_job() 提交，
            # 并把 job uid 写回记录、watch 完成态。当前直接降级 simulated。
            status = "simulated"
            note = "框架版：检测到集群可达，但本版本不真 apply（待接入）。"
        else:
            status = "simulated"
            note = "未检测到可用 KUBECONFIG / 集群不可达，按框架版模拟渲染，不提交。"

        self._runs[run_id] = {
            "run_id": run_id, "driver": self.name,
            "status": status,
            "job_name": manifest["metadata"]["name"],
            "namespace": manifest["metadata"]["namespace"],
            "manifest": manifest,
            "todo": "接入真实 K8s 提交（create_namespaced_job）+ watch 状态 + 日志拉取",
            "note": note,
            "submitted_at": time.time(),
        }
        return run_id

    def status(self, run_id: str) -> dict[str, Any]:
        rec = self._runs.get(run_id)
        if rec is None:
            raise ExecutorError(f"未知 run_id: {run_id}", status="invalid_input")
        return {
            "run_id": run_id, "driver": self.name, "status": rec["status"],
            "job_name": rec["job_name"], "namespace": rec["namespace"],
            "todo": rec["todo"], "note": rec["note"],
        }

    def logs(self, run_id: str) -> dict[str, Any]:
        rec = self._runs.get(run_id)
        if rec is None:
            raise ExecutorError(f"未知 run_id: {run_id}", status="invalid_input")
        # 框架版没有真实 pod 日志，返回模拟骨架
        return {
            "run_id": run_id,
            "stdout": "",
            "stderr": "",
            "pod_logs": "simulated：框架版未接真实 Pod 日志拉取（待接入）",
            "note": rec["note"],
        }

    def todo_note(self) -> str:
        return (
            "框架版：仅渲染/预览 Job 清单并做参数转义；未配置集群或未接入时一律 simulated，"
            "不真 apply。接入步骤见 docs/脚本容器执行器接入.md。"
        )
