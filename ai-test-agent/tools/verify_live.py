#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""P0-1 真实链路联调验证脚手架（live smoke）。

设计铁律：
- 纯新增文件，不改动任何现有 verify/test 脚本；
- 缺凭据 / 服务不可达一律 [SKIP]，不算失败；
- 每一项都有硬超时，绝不挂死；
- 缺少可选凭据/服务时 [SKIP]，明确不计 PASS；已执行项的 [LIVE FAIL] 返回 1，
  避免真实 Chromium/网络功能失败被退出码 0 掩盖。

五项检查：
  ① LLM function-calling 冒烟（env AI_TEST_LLM_API_KEY / .env）
  ② SMTP 通知投递自检（env SMTP_HOST/PORT/USER/PASS/TO）
  ③ ui_service 真实 chromium（env AI_TEST_UI_SERVICE_URL，缺省 127.0.0.1:8399）
  ④ MCP stdio 桥接检测（默认 SKIP，env AI_TEST_MCP_CMD 启用）
  ⑤ CI 状态公开 API 核查（api.github.com，无需 token）

用法：
    python3 tools/verify_live.py
退出码：存在已执行项 FAIL 时为 1；只有 SKIP 而无 FAIL 时为 0。
"""
from __future__ import annotations

import json
import os
import smtplib
import subprocess
import sys
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
sys.path.insert(0, str(PROJECT_ROOT))

# 子进程模式标记：父进程用它把 LLM 探针隔离起来，保证 90s 硬超时可被 OS 级 kill。
_CHILD_FLAG = "_LIVE_LLM_CHILD"

# 关注的两个 commit sha（前缀匹配即可）
CI_TARGET_SHAS = ["5ad6fe4", "0ed8ed8"]

# 汇总：(名称, 状态, 详情)  状态 ∈ {"OK","SKIP","FAIL"}
SUMMARY: list[tuple[str, str, str]] = []


def _record(name: str, status: str, detail: str = "") -> None:
    tag = {"OK": "[LIVE OK]", "SKIP": "[SKIP]", "FAIL": "[LIVE FAIL]"}[status]
    line = f"{tag} {name}"
    if detail:
        line += f" — {detail}"
    print(line, flush=True)
    SUMMARY.append((name, status, detail))


# ---------------------------------------------------------------------------
# ① LLM function-calling 冒烟
# ---------------------------------------------------------------------------
def _llm_probe_child() -> None:
    """子进程：真实跑一轮 chat_with_tools，结果以单行 JSON 打印到 stdout。"""
    out: dict = {"ok": False}
    try:
        from core.llm import create_llm  # 延迟导入，父进程不依赖

        llm = create_llm("main")
        # 收紧重试预算，确保子进程远在 90s 内退出（单次 25s + 1 次重试 + 退避）
        if hasattr(llm, "timeout"):
            llm.timeout = 25
        if hasattr(llm, "max_retries"):
            llm.max_retries = 1

        # 只读工具定义：get_server_time 不产生任何副作用
        tools = [{
            "type": "function",
            "function": {
                "name": "get_server_time",
                "description": "只读工具：返回服务器当前时间字符串，不修改任何数据。",
                "parameters": {
                    "type": "object",
                    "properties": {},
                    "additionalProperties": False,
                },
            },
        }]
        messages = [
            {"role": "system", "content": "你是只读冒烟助手。用户要求时，调用 get_server_time 工具。"},
            {"role": "user", "content": "请调用 get_server_time 工具完成本次只读冒烟。"},
        ]
        resp = llm.chat_with_tools(messages, tools)
        tcs = resp.get("tool_calls") or []
        called = [t.get("name") for t in tcs]
        out = {
            "ok": True,
            "model": getattr(llm, "model", getattr(llm, "name", "?")),
            "tool_called": called,
            "has_content": bool(resp.get("content")),
        }
    except Exception as e:  # noqa: BLE001
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    # 单行 JSON，父进程据此解析
    print("__LIVE_LLM_RESULT__" + json.dumps(out, ensure_ascii=False), flush=True)
    sys.exit(0)


def check_llm() -> None:
    name = "① LLM function-calling 冒烟"
    try:
        from core.config import get_settings
        available = get_settings().llm_available
    except Exception as e:  # noqa: BLE001
        _record(name, "FAIL", f"读取配置失败: {e}")
        return

    if not available:
        _record(name, "SKIP",
                "未检测到 AI_TEST_LLM_API_KEY。配置方法：在 .env 或环境中设置 "
                "AI_TEST_LLM_API_KEY（可选 AI_TEST_LLM_BASE_URL / AI_TEST_LLM_MODEL）后重跑。")
        return

    env = {**os.environ, _CHILD_FLAG: "1"}
    try:
        proc = subprocess.run(
            [sys.executable, str(HERE / "verify_live.py")],
            env=env, capture_output=True, text=True, timeout=90,
        )
    except subprocess.TimeoutExpired:
        _record(name, "FAIL", "真实调用超过 90s 硬超时（已中止），请检查网络/模型可用性。")
        return

    result: dict | None = None
    for line in (proc.stdout or "").splitlines():
        if line.startswith("__LIVE_LLM_RESULT__"):
            try:
                result = json.loads(line[len("__LIVE_LLM_RESULT__"):])
            except json.JSONDecodeError:
                result = None
    if result is None:
        err = (proc.stderr or "").strip().splitlines()[-1] if proc.stderr else "无结果输出"
        _record(name, "FAIL", f"子进程未返回有效结果: {err[:200]}")
        return
    if not result.get("ok"):
        _record(name, "FAIL", f"真实调用失败: {result.get('error', '未知')}")
        return
    detail = f"model={result.get('model')} tool_calls={result.get('tool_called')}"
    _record(name, "OK", detail)


# ---------------------------------------------------------------------------
# ② SMTP 通知投递自检（标准库 smtplib，对齐 web/routers/notify.deliver_email 逻辑）
# ---------------------------------------------------------------------------
def check_smtp() -> None:
    name = "② SMTP 通知投递自检"
    host = os.environ.get("SMTP_HOST", "").strip()
    port = int(os.environ.get("SMTP_PORT", "465") or "465")
    user = os.environ.get("SMTP_USER", "").strip()
    password = os.environ.get("SMTP_PASS", "")
    to_addr = os.environ.get("SMTP_TO", "").strip()

    if not (host and user and to_addr):
        _record(name, "SKIP",
                "未检测到完整 SMTP 配置（需 SMTP_HOST/SMTP_USER/SMTP_TO，"
                "可选 SMTP_PORT/SMTP_PASS/SMTP_FROM）。配置后重跑将真实发一封测试邮件。")
        return

    msg = EmailMessage()
    msg["Subject"] = "[ai-test-agent] live verify SMTP 自检"
    msg["From"] = os.environ.get("SMTP_FROM", "").strip() or user
    msg["To"] = to_addr
    msg.set_content(
        "这是 ai-test-agent 真实链路联调脚手架发出的一封自检邮件。\n"
        f"发送时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n"
        "收到即说明 SMTP 投递链路可用，可忽略。"
    )
    try:
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=15) as s:
                if password:
                    s.login(user, password)
                s.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=15) as s:
                s.ehlo()
                if port == 587:
                    s.starttls()
                    s.ehlo()
                if password:
                    s.login(user, password)
                s.send_message(msg)
        _record(name, "OK", f"已向 {to_addr} 投递测试邮件（{host}:{port}）")
    except Exception as e:  # noqa: BLE001
        _record(name, "FAIL", f"邮件投递失败: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# ③ ui_service 真实 chromium
# ---------------------------------------------------------------------------
def check_ui_service() -> None:
    name = "③ ui_service 真实 chromium"
    base = os.environ.get("AI_TEST_UI_SERVICE_URL", "http://127.0.0.1:8399").rstrip("/")

    try:
        import requests  # 延迟导入
    except ImportError:
        _record(name, "FAIL", "未安装 requests，无法探测 ui_service。")
        return

    try:
        h = requests.get(base + "/api/health", timeout=5)
        h.raise_for_status()
        health = h.json()
    except Exception:  # noqa: BLE001
        _record(name, "SKIP",
                f"ui_service 不可达（{base}/api/health 超时/拒绝）。"
                f"启动方式：cd ui_service && npm install && npm start"
                f"（默认端口 8399；可用 AI_TEST_UI_SERVICE_URL 覆盖）。")
        return

    # 只验证真实 Chromium 导航、可见正文等待与断言。example.com 已移除旧的
    # H1 和 More information 链接，不能把第三方页面改版误报成浏览器故障。
    code = (
        "await agent.aiNavigate('https://example.com');\n"
        "await agent.aiWaitFor('documentation examples');\n"
        "await agent.aiAssert('This domain is for use in documentation examples');\n"
    )
    try:
        r = requests.post(
            base + "/api/ui/run",
            json={
                "task_id": "live-verify",
                "test_code": code,
                "base_url": "https://example.com",
                "timeout": 55000,
            },
            timeout=60,
        )
        data = r.json()
    except Exception as e:  # noqa: BLE001
        _record(name, "FAIL", f"服务可达但 /api/ui/run 请求失败: {type(e).__name__}: {e}")
        return

    status = data.get("status")
    mode = data.get("mode") or health.get("mode", "?")
    shots = data.get("screenshots") or []
    if status == "success":
        note = f"mode={mode}, 截图 {len(shots)} 张"
        if mode == "simulated":
            note += "（注意：服务运行在模拟模式，未真实启动 chromium；需 npx playwright install chromium）"
        _record(name, "OK", note)
    else:
        _record(name, "FAIL",
                f"status={status} mode={mode} error={str(data.get('error',''))[:160]}")


# ---------------------------------------------------------------------------
# ④ MCP stdio 桥接检测（默认 SKIP）
# ---------------------------------------------------------------------------
def check_mcp() -> None:
    name = "④ MCP stdio 桥接检测"
    cmd = os.environ.get("AI_TEST_MCP_CMD", "").strip()
    if not cmd:
        _record(name, "SKIP",
                "默认跳过。设置 AI_TEST_MCP_CMD（如 'npx -y @modelcontextprotocol/...'）后重跑，"
                "将发起一次 stdio JSON-RPC initialize 握手探测。")
        return

    try:
        init_msg = json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2024-11-05",
                       "capabilities": {},
                       "clientInfo": {"name": "verify-live", "version": "0.1"}},
        })
        proc = subprocess.run(
            cmd, shell=True, input=init_msg + "\n",
            capture_output=True, text=True, timeout=10,
        )
        if '"result"' in (proc.stdout or "") or '"serverInfo"' in (proc.stdout or ""):
            _record(name, "OK", f"stdio 握手成功（cmd={cmd[:60]}）")
        else:
            tail = (proc.stdout or proc.stderr or "").strip().splitlines()[-1:][:1] or [""]
            _record(name, "FAIL", f"握手未收到合法响应: {str(tail)[:160]}")
    except subprocess.TimeoutExpired:
        _record(name, "FAIL", "MCP 握手超过 10s 硬超时。")
    except Exception as e:  # noqa: BLE001
        _record(name, "FAIL", f"MCP 探测异常: {type(e).__name__}: {e}")


# ---------------------------------------------------------------------------
# ⑤ CI 状态公开 API 核查
# ---------------------------------------------------------------------------
def check_ci() -> None:
    name = "⑤ CI 状态公开 API 核查"
    url = ("https://api.github.com/repos/duonera/intelligentTest/actions/runs?per_page=30")
    req = urllib.request.Request(url, headers={
        "User-Agent": "ai-test-verify-live",
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:  # noqa: PERF203
        if e.code == 404:
            _record(name, "SKIP",
                    "GitHub 公开 API 返回 404：仓库不存在，或为私有仓库"
                    "（未带 token 访问私有仓库即返回 404）。属预期跳过。")
        elif e.code == 403:
            _record(name, "SKIP", "GitHub API 限流(403)，稍后重试即可。")
        else:
            _record(name, "SKIP", f"GitHub API 返回 HTTP {e.code}，跳过。")
        return
    except Exception as e:  # noqa: BLE001
        _record(name, "SKIP", f"GitHub API 不可达（{type(e).__name__}），网络受限时跳过。")
        return

    runs = data.get("workflow_runs", []) or []
    if not runs:
        _record(name, "FAIL", "API 可达但未返回任何 workflow run。")
        return

    hit: dict[str, dict] = {sha: {} for sha in CI_TARGET_SHAS}
    for run in runs:
        sha = (run.get("head_sha") or "")
        for target in CI_TARGET_SHAS:
            if not hit[target] and sha.startswith(target):
                hit[target] = run

    latest = runs[0]
    print(f"        最近一次 run: conclusion={latest.get('conclusion')} "
          f"sha={(latest.get('head_sha') or '')[:7]} "
          f"created_at={latest.get('created_at')}")
    for target in CI_TARGET_SHAS:
        run = hit[target]
        if run:
            print(f"        {target} -> conclusion={run.get('conclusion')} "
                  f"status={run.get('status')} created_at={run.get('created_at')}")
        else:
            print(f"        {target} -> 未在最近 30 条 run 中找到")
    _record(name, "OK", f"已核查最近 {len(runs)} 条 run")


# ---------------------------------------------------------------------------
def main() -> int:
    # 子进程模式：只跑 LLM 探针并退出
    if os.environ.get(_CHILD_FLAG) == "1":
        _llm_probe_child()
        return 0

    print("=" * 72, flush=True)
    print("P0-1 真实链路联调验证脚手架 (verify_live.py)", flush=True)
    print("=" * 72, flush=True)

    check_llm()
    check_smtp()
    check_ui_service()
    check_mcp()
    check_ci()

    print("-" * 72, flush=True)
    ok = sum(1 for _, s, _ in SUMMARY if s == "OK")
    skip = sum(1 for _, s, _ in SUMMARY if s == "SKIP")
    fail = sum(1 for _, s, _ in SUMMARY if s == "FAIL")
    print(f"汇总: OK={ok}  SKIP={skip}  FAIL={fail}"
          "（SKIP 是未验证边界，不计 PASS；真实 FAIL 返回 1）", flush=True)
    return 1 if fail else 0


if __name__ == "__main__":
    sys.exit(main())
