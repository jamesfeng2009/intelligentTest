"""API 测试 Agent（APITester）。

流程：
1. 解析 OpenAPI/Swagger 接口文档（程序）
2. 根据测试计划生成接口用例（LLM 生成语义、程序校验 schema）
3. 生成 pytest 风格用例代码（产物契约）
4. 执行接口调用并断言（subprocess + pytest --junitxml 解析）
5. 返回结构化结果

设计原则（对齐项目计划 §10.3/10.4）：
- 稳定断言优先：状态码必须断言、业务关键字段断言、动态字段不断言
- 程序兜底：method/path/状态码合法性由程序校验，LLM 输出超约束丢弃
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

import yaml

from core.llm import BaseLLM
from core.logging_setup import get_logger, log_event, set_agent_context
from core.models import TestPlan, TestTask
from harness.artifacts import ArtifactManager
from harness.state_machine import State
from .generation_guard import (
    clamp_confidence,
    format_feedback,
    verify_api_case,
)
from .registry import register_agent

logger = get_logger("api_tester")

DEFAULT_BASE_URL = "http://127.0.0.1:8100"

# 动态字段黑名单：这些字段不允许断言（必然误报）
_DYNAMIC_FIELDS = {"id", "token", "created_at", "updated_at", "timestamp", "ts", "uuid", "trace_id", "request_id"}

# B2：程序校验失败后，把可行动结构化错误回灌 LLM 重生成的最大轮次（1~2 次），仍失败才走程序兜底
_MAX_REGEN = 2


# ---------------- OpenAPI 解析（程序） ----------------
def parse_openapi(spec_path: str | Path) -> list[dict]:
    """解析 OpenAPI/Swagger 文档，提取端点列表。"""
    spec_path = Path(spec_path)
    raw = spec_path.read_text(encoding="utf-8")
    try:
        spec = yaml.safe_load(raw) if spec_path.suffix.lower() in (".yaml", ".yml") else json.loads(raw)
    except Exception as e:
        raise ValueError(f"OpenAPI 文档解析失败: {e}")

    endpoints: list[dict] = []
    for path, methods in (spec.get("paths") or {}).items():
        for method, op in methods.items():
            if method.lower() not in ("get", "post", "put", "delete", "patch"):
                continue
            params = _extract_params(op)
            endpoints.append({
                "method": method.upper(),
                "path": path,
                "summary": op.get("summary", ""),
                "params": params,
                "responses": list((op.get("responses") or {}).keys()),
            })
    if not endpoints:
        raise ValueError("OpenAPI 文档中没有解析到可用端点")
    return endpoints


def _extract_params(op: dict) -> dict:
    """提取请求参数：body schema + path/query 参数。"""
    params: dict[str, Any] = {"path": [], "query": [], "body": None}
    for p in op.get("parameters") or []:
        target = params["path"] if p.get("in") == "path" else params["query"]
        target.append({"name": p.get("name"), "required": p.get("required", False), "type": p.get("schema", {}).get("type", "string")})
    body = (op.get("requestBody") or {}).get("content", {}).get("application/json", {}).get("schema")
    if body:
        props = body.get("properties", {})
        required = set(body.get("required", []))
        params["body"] = {
            "required": sorted(required),
            "properties": {k: {"type": v.get("type", "string"), "required": k in required,
                               "maxLength": v.get("maxLength"), "minimum": v.get("minimum")}
                           for k, v in props.items()},
        }
    return params


# ---------------- Agent ----------------
@register_agent(
    name="api", kind="api", state=State.API_TEST, role="main", mainline=True,
    description="API 契约测试（OpenAPI 解析→用例→pytest→JUnit）",
    harness_default={"max_cases": 12, "guards": ["请求超时 10s", "状态码校验"]},
)
class APITester:
    def __init__(self, llm: BaseLLM, artifacts: ArtifactManager | None = None) -> None:
        self.llm = llm
        self.artifacts = artifacts

    def run(self, task: TestTask, plan: TestPlan, spec_path: str | None = None, base_url: str | None = None,
            rag_context: str = "") -> dict:
        set_agent_context("api_tester")
        base_url = base_url or task.meta.get("base_url")
        spec_path = spec_path or task.meta.get("openapi_path")
        if not spec_path:
            return {"summary": "未提供 OpenAPI 规格，任务阻断", "results": [{
                "name": "openapi_input", "status": "blocked", "error": "缺少 openapi_path/spec_id"}],
                    "base_url": base_url or "", "cases": []}
        if not base_url:
            return {"summary": "未配置 Base URL，任务阻断；不会请求默认 demo", "results": [{
                "name": "base_url", "status": "blocked", "error": "缺少 base_url/environment_id"}],
                    "base_url": "", "cases": []}

        # 1) 接口解析（程序）；任务级范围在生成前过滤。
        endpoints = parse_openapi(spec_path)
        selected_keys = set(task.meta.get("endpoint_keys") or [])
        if selected_keys:
            endpoints = [e for e in endpoints if f"{e['method']} {e['path']}" in selected_keys]
        log_event(logger, "endpoints_parsed", {"count": len(endpoints), "paths": [e["path"] for e in endpoints][:8]})
        if not endpoints:
            return {"summary": "所选接口范围为空，任务阻断", "results": [{
                "name": "openapi_scope", "status": "blocked", "error": "所选接口范围为空"}],
                    "base_url": base_url, "cases": []}

        # 2) 用例生成（B12：知识库三类知识注入 + LLM + 程序校验）
        # C1：把 base_url 透传，生成后立即做只读 dry-run（离线时如实降级）
        cases = self._generate_cases(endpoints, plan, task.requirement, rag_context=rag_context,
                                     base_url=base_url)
        log_event(logger, "cases_generated", {"count": len(cases)})

        # 3) 产物：生成 pytest 代码
        code = self._render_pytest(cases, base_url)
        if self.artifacts:
            self.artifacts.write("api_tester", "api_test_cases", code, "code")

        # 4) 执行
        runtime_env = {"headers": task.meta.get("auth_headers") or {},
                       "variables": task.meta.get("runtime_variables") or {}}
        results = self._execute(code, base_url, task.task_id, runtime_env=runtime_env)
        from web.execution import summarize

        stats = summarize(results)
        summary = (
            f"API 测试完成：{stats['passed']}/{stats['total']} 通过（base_url={base_url}）；"
            f"failed={stats['failed']}, error={stats['error']}, timeout={stats['timeout']}"
        )
        log_event(logger, "api_done", {"passed": stats["passed"], "total": stats["total"],
                                        "error": stats["error"], "timeout": stats["timeout"]})
        return {"summary": summary, "results": results, "base_url": base_url, "cases": cases,
                "status": stats["execution_status"], "counts": stats}

    # ---------------- 用例生成 ----------------
    def _generate_cases(self, endpoints: list[dict], plan: TestPlan, requirement: str,
                        rag_context: str = "", base_url: str | None = None,
                        max_cases: int = 0) -> list[dict]:
        system = (Path(__file__).parent.parent / "prompts" / "api_tester.md").read_text(encoding="utf-8")
        user_base = (
            f"api_case 任务：为以下接口生成测试用例\n"
            f"测试需求：{requirement}\n"
            f"测试计划：{json.dumps(plan.to_dict(), ensure_ascii=False)}\n"
            f"接口清单：{json.dumps(endpoints, ensure_ascii=False)}"
        )
        # B12：知识库三类知识（操作手册/基线用例/上线检查清单）注入，附来源引用
        if rag_context:
            user_base += f"\n【知识库参考上下文（严格参考，来源可追溯）】\n{rag_context}"
        # B3：要求模型对每条预期/断言输出 confidence 与 source_ref
        user_base += ("\n【字段级置信标注】每条用例请额外输出 confidence(0~1 浮点数，对该预期的把握) "
                      "与 source_ref(知识来源片段引用；无出处则留空字符串)。")

        valid_methods = {"GET", "POST", "PUT", "DELETE", "PATCH"}
        valid_categories = {"normal", "negative", "boundary"}
        endpoint_map = {(e["method"], e["path"]): e for e in endpoints}

        # 首轮生成
        raw_cases, errors = self._ask_llm(system, user_base)
        cleaned, errors = self._clean_api_cases(raw_cases, endpoint_map, valid_methods, valid_categories)

        # B2：程序校验失败不直接丢弃兜底，而是把「错误码+信息」回灌 LLM 重生成（限 1~2 次）
        regen = 0
        while errors and regen < _MAX_REGEN:
            regen += 1
            feedback = format_feedback(errors, regen)
            logger.info("B2 回灌重生成第 %s 轮：%s", regen, "；".join(errors[:3]))
            try:
                raw = self.llm.chat_json(system, user_base + "\n" + feedback)
                raw_cases = raw if isinstance(raw, list) else raw.get("cases", [])
            except Exception as e:  # noqa: BLE001 重生成失败 → 停止回灌，走兜底
                logger.warning("B2 第 %s 轮回灌失败，停止：%s", regen, e)
                break
            cleaned, errors = self._clean_api_cases(raw_cases, endpoint_map, valid_methods, valid_categories)

        # 兜底：LLM 没生成任何合法用例时，为前 3 个端点生成程序用例（既有行为保留）
        if not cleaned:
            for ep in endpoints[:3]:
                cleaned.extend(self._rule_cases(ep))

        # C1：生成即验证——静态 Schema 校验 + 只读 dry-run，结论挂在用例上
        for c in cleaned:
            # B3：rule 兜底用例为程序生成，视为高可信（无出处）
            c.setdefault("confidence", 1.0)
            c.setdefault("source_ref", "")
            c["verification"] = verify_api_case(c, endpoint_map, base_url)
        return cleaned[:max_cases] if max_cases and max_cases > 0 else cleaned

    def _ask_llm(self, system: str, user: str) -> tuple[list[dict], list[str]]:
        """首轮 LLM 生成；异常时按既有行为返回空用例（不产错误，避免无意义回灌）。"""
        try:
            raw = self.llm.chat_json(system, user)
        except Exception as e:  # noqa: BLE001
            logger.warning("LLM 用例生成失败，使用程序兜底: %s", e)
            return [], []
        cases = raw if isinstance(raw, list) else raw.get("cases", [])
        return cases, []

    def _clean_api_cases(self, cases: list, endpoint_map: dict,
                         valid_methods: set, valid_categories: set) -> tuple[list[dict], list[str]]:
        """程序校验（最小侵入）：method/path/category 合法、必备字段非空、动态字段过滤。

        返回 (保留用例, 可行动结构化错误)。错误面向 AI 回灌，形如「接口不存在: POST /v2/cart/add」。
        """
        cleaned: list[dict] = []
        errors: list[str] = []
        for c in cases:
            if not isinstance(c, dict):
                continue
            m, p = str(c.get("method", "")).upper(), c.get("path", "")
            # 面向 AI 的可行动错误：非法方法 / 接口不存在
            if m not in valid_methods:
                errors.append(f"非法方法: {c.get('method', '')}（仅允许 {sorted(valid_methods)}）")
                continue
            if (m, p) not in endpoint_map:
                errors.append(f"接口不存在: {m} {p}（不在 OpenAPI paths 中）")
                continue
            if c.get("expect_status") in (None, ""):
                errors.append(f"缺少必填字段: expect_status（用例 {c.get('name', '?')}）")
                continue
            c["method"], c["path"] = m, p
            c["category"] = c.get("category", "normal") if c.get("category") in valid_categories else "normal"
            # 断言字段过滤：去掉动态字段（既有黑名单保留）
            c["expect_fields"] = [f for f in c.get("expect_fields", []) if f not in _DYNAMIC_FIELDS]
            # B3：字段级置信标注收敛到 [0,1]，无出处留空
            c["confidence"] = clamp_confidence(c.get("confidence"))
            c["source_ref"] = str(c.get("source_ref", "") or "")
            cleaned.append(c)
        return cleaned, errors

    def _rule_cases(self, ep: dict) -> list[dict]:
        """程序兜底用例（正常/异常/边界）。"""
        body = ep.get("params", {}).get("body")
        path = ep["path"]
        m = ep["method"]
        stem = path.strip("/").replace("/", "_").replace("{", "").replace("}", "")
        # 按接口语义生成参数（登录→凭证，商品→CRUD 字段）
        if "login" in path:
            good = {"username": "admin", "password": "123456"}
            fields = ["token", "user"]
            boundary = {"username": "x" * 200, "password": "123456"}
            boundary_status = 401
        else:
            good = {"name": "测试商品", "price": 99.9}
            fields = ["id", "name", "price"]
            boundary = {k: ("x" * 200 if isinstance(v, str) else v) for k, v in good.items()}
            boundary_status = 422
        # path 参数（如 /products/{product_id}）用存在的 id
        path_params = {k: 1001 for k in re.findall(r"\{(\w+)\}", path)}
        expect = 200 if "login" in path else (201 if m == "POST" else 200)
        cases = [{
            "name": f"test_{m.lower()}_{stem}_normal", "method": m, "path": path,
            "category": "normal", "params": {**good, **path_params},
            "expect_status": expect, "expect_fields": fields,
        }]
        if m in ("POST", "PUT"):
            cases.append({
                "name": f"test_{m.lower()}_{stem}_missing_field", "method": m, "path": path,
                "category": "negative", "params": {},
                "expect_status": 422, "expect_fields": [],
            })
            cases.append({
                "name": f"test_{m.lower()}_{stem}_boundary", "method": m, "path": path,
                "category": "boundary", "params": boundary,
                "expect_status": boundary_status, "expect_fields": [],
            })
        return cases

    # ---------------- pytest 渲染 ----------------
    @staticmethod
    def _render_pytest(cases: list[dict], base_url: str) -> str:
        lines = [
            '"""AI 生成的 API 测试用例（pytest 风格）—— 请勿手改，重新生成会覆盖。"""',
            "import os",
            "import json",
            "import requests",
            "import pytest",
            "",
            f'BASE_URL = os.environ.get("AI_TEST_BASE_URL") or {json.dumps(base_url)}',
            "HEADERS = json.loads(os.environ.get('AI_TEST_HTTP_HEADERS', '{}'))",
            "VARIABLES = json.loads(os.environ.get('AI_TEST_VARIABLES', '{}'))",
            "",
        ]
        for i, c in enumerate(cases):
            # A17 结构化映射 + 双向追溯：每个用例 = 一个编号步骤块（Step {case}.{step}）
            step_key = f"{i + 1}.1"
            lines.append(f"# Step {step_key}: {c['name']}（{c['method']} {c['path']}，期望 {c.get('expect_status')}）")
            lines.append(f"def test_{i}_{_safe_name(c['name'])}():")
            path = _render_path(c["path"], c.get("params", {}))
            lines.append(f"    resp = requests.{c['method'].lower()}(")
            lines.append(f'        f"{{BASE_URL}}{path}",')
            lines.append("        headers=HEADERS,")
            if c["method"] in ("GET", "DELETE") and c.get("params"):
                lines.append(f"        params={json.dumps(c['params'], ensure_ascii=False)},")
            if c["method"] in ("POST", "PUT", "PATCH") and c.get("params"):
                lines.append(f"        json={json.dumps(c['params'], ensure_ascii=False)},")
            lines.append("        timeout=10,")
            lines.append("    )")
            lines.append(f"    assert resp.status_code == {c['expect_status']}, f\"期望 {c['expect_status']} 实际 {{resp.status_code}}: {{resp.text[:200]}}\"")
            for f in c.get("expect_fields", []):
                lines.append(f"    assert '{f}' in resp.json(), f\"缺少字段 {{'{f}'}}\"")
            lines.append("")
        return "\n".join(lines)

    # ---------------- 执行 ----------------
    def _execute(self, code: str, base_url: str, task_id: str,
                 runtime_env: dict | None = None) -> list[dict]:
        if not self._probe(base_url):
            return [{
                "name": "环境检查", "status": "error", "category": "environment_unreachable",
                "error": f"被测服务不可达: {base_url}（请检查 base_url、网络与鉴权；demo 可启动 python -m uvicorn examples.demo_api:app --port 8100）",
            }]
        # 落盘临时 pytest 文件并执行
        tmp_dir = self.artifacts.run_dir / "api_tester" if self.artifacts else Path("/tmp")
        tmp_dir.mkdir(parents=True, exist_ok=True)
        py_file = tmp_dir / f"run_{task_id[-6:]}.py"
        py_file.write_text(code, encoding="utf-8")
        xml_file = tmp_dir / f"junit_{task_id[-6:]}.xml"
        import os
        import signal

        cmd = [sys.executable, "-m", "pytest", str(py_file), f"--junitxml={xml_file}", "-q", "--tb=no", "-p", "no:cacheprovider"]
        env = dict(os.environ)
        runtime_env = runtime_env or {}
        env["AI_TEST_BASE_URL"] = base_url
        # 密钥/变量仅通过子进程环境传递，不写入 pytest 源码或产物。
        env["AI_TEST_HTTP_HEADERS"] = json.dumps(runtime_env.get("headers") or {}, ensure_ascii=False)
        env["AI_TEST_VARIABLES"] = json.dumps(runtime_env.get("variables") or {}, ensure_ascii=False)
        env["AI_TEST_HTTP_TIMEOUT"] = env.get("AI_TEST_HTTP_TIMEOUT", "10")
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, env=env, start_new_session=True)
        try:
            stdout, _ = proc.communicate(timeout=int(os.environ.get("AI_TEST_PYTEST_TIMEOUT", "120")))
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            stdout, _ = proc.communicate(timeout=10)
            return [{"name": "pytest_run", "status": "timeout", "category": "execution_timeout",
                     "error": f"pytest 超过 {env['AI_TEST_PYTEST_TIMEOUT']}s，进程组已终止；输出：{stdout[-400:]}"}]
        results = self._parse_junit(xml_file)
        if proc.returncode >= 2:
            results.append({"name": "pytest_run", "status": "error", "category": "pytest_internal_error",
                            "error": f"pytest 退出码 {proc.returncode}（内部/收集错误），需检查生成代码与依赖"})
        if not results:  # junit 没生成（如 pytest 崩溃），回退到 stdout 摘要
            from web.execution import sanitize_error
            results = [{"name": "pytest_run", "status": "error", "category": "pytest_crash",
                        "error": sanitize_error(stdout[-800:] or f"pytest exit={proc.returncode}，未生成 JUnit")}]
        return results

    @staticmethod
    def _probe(base_url: str) -> bool:
        import requests

        try:
            requests.get(f"{base_url}/healthz", timeout=3)
            # 能收到任意 HTTP 响应即说明主机可达；healthz 404/401 不代表业务接口不可执行。
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _parse_junit(xml_file: Path) -> list[dict]:
        if not xml_file.exists():
            return []
        tree = ET.parse(xml_file)
        results = []
        for tc in tree.iter("testcase"):
            duration = float(tc.get("time", "0")) * 1000
            failure = tc.find("failure")
            error = tc.find("error")
            skipped = tc.find("skipped")
            if failure is not None:
                results.append({"name": tc.get("name", ""), "status": "failed",
                                "duration_ms": duration, "error": (failure.get("message") or failure.text or "")[:500]})
            elif error is not None:
                results.append({"name": tc.get("name", ""), "status": "error", "category": "test_error",
                                "duration_ms": duration, "error": (error.get("message") or error.text or "")[:500]})
            elif skipped is not None:
                results.append({"name": tc.get("name", ""), "status": "skipped",
                                "duration_ms": duration, "error": (skipped.get("message") or "用例被跳过")[:300]})
            else:
                results.append({"name": tc.get("name", ""), "status": "passed", "duration_ms": duration})
        return results


def _safe_name(s: str) -> str:
    return "".join(ch if ch.isalnum() or ch == "_" else "_" for ch in s)[:80]


def _render_path(path: str, params: dict) -> str:
    """把 path 中的 {param} 占位符替换为用例参数值（或默认值），避免渲染成 Python 变量。"""
    def _repl(m):
        key = m.group(1)
        val = params.get(key, "1")
        return str(val)

    return re.sub(r"\{(\w+)\}", _repl, path)
