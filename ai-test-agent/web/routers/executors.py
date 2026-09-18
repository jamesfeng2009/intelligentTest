"""脚本/容器执行器路由（P2-1 框架版/待接入）。

  GET  /api/executors                 列出可用执行器（local / k8s，均标 framework）
  POST /api/executors/k8s/render-job  渲染 K8s Job 清单预览（只渲染，绝不 apply）

框架版：页面/接口显式返回 framework=true 与 todo，前端据此打「框架版/待接入」标。
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException

from ..executors import build_executors
from ..executors.base import ExecutorError

router = APIRouter()

_EXECUTORS = build_executors()


@router.get("/executors")
def list_executors():
    """列出当前可用执行器及其阶段/待办（框架版，仅预览）。"""
    return {
        "framework": True,
        "note": "框架版/待接入：K8s 驱动当前仅渲染清单，不真 apply。",
        "executors": [drv.describe() for drv in _EXECUTORS.values()],
    }


@router.post("/executors/k8s/render-job")
def render_k8s_job(body: dict):
    """渲染 K8s Job YAML 预览（不提交集群）。

    body: {"script": "...", "run_cfg": {image, namespace, cpu, memory,
          activeDeadlineSeconds, env, job_name}}
    返回 manifest(dict) + yaml(text) + framework 标记；入参非法 → 400。
    """
    k8s = _EXECUTORS.get("k8s")
    if k8s is None:  # pragma: no cover - 注册表恒含 k8s
        raise HTTPException(500, "k8s executor 未注册")
    script = str(body.get("script", "") or "")
    run_cfg = body.get("run_cfg") or {}
    if not isinstance(run_cfg, dict):
        raise HTTPException(400, "run_cfg 必须是对象")
    try:
        manifest = k8s.render_job(script, run_cfg)
        yaml_text = k8s.render_yaml(script, run_cfg)
    except ExecutorError as e:
        raise HTTPException(400, str(e)) from e
    return {
        "framework": True,
        "applied": False,            # 硬约束：永远不 apply
        "note": "框架版预览：仅渲染，未提交集群。",
        "manifest": manifest,
        "yaml": yaml_text,
    }
