"""配置型规则 Agent：不写代码，按 UI 上填的规则跑 HTTP 检查。

由 registry 在 build_registry() 时从 agent_configs 表动态造 AgentSpec，
entry 指向本类；实例化后由 orchestrator 把 rule_config 注入实例属性。

config 结构（存在 AgentConfig.rule_config）：
{
  "rule_type": "http",
  "rules": [
    {"name": "...", "url": "...", "method": "GET",
     "expected_status": 200, "must_contain": "...", "must_not_contain": "...",
     "timeout_ms": 5000}
  ],
  "blockers": [
    {"name": "...", "match_text": "...", "match_status_min": 500}
  ]
}
"""
from __future__ import annotations

import logging
from typing import Any

import requests

from .base import BaseTester

logger = logging.getLogger("ai_test.agents.rule")


class RuleBasedTester(BaseTester):
    """按配置执行 HTTP 检查的通用 Agent。rule_config 由调度器注入。"""

    # 调度器（orchestrator）在 entry(llm, artifacts) 后设置；自检时也可直接赋值
    rule_config: dict = {}

    def run(self, task, plan, rag_context: str = "") -> dict:  # noqa: ARG002
        cfg = self.rule_config or {}
        rules: list[dict] = cfg.get("rules", [])
        blockers: list[dict] = cfg.get("blockers", [])
        results: list[dict] = []

        if not rules:
            return self.pack([], "规则型 Agent：未配置任何检查规则")

        for rule in rules:
            results.append(self._exec_http_rule(rule, blockers))

        passed = sum(1 for r in results if r.get("status") == "passed")
        failed = len(results) - passed
        summary = f"规则检查 {len(results)} 项：通过 {passed}，失败 {failed}"
        self.write("rule_results.json", {"rules": rules, "blockers": blockers, "results": results})
        return self.pack(results, summary)

    # ---- 单条规则执行 ----
    def _exec_http_rule(self, rule: dict, blockers: list[dict]) -> dict:
        name = rule.get("name") or rule.get("url", "未命名规则")
        url = rule.get("url", "")
        method = (rule.get("method") or "GET").upper()
        expected_status = int(rule.get("expected_status") or 200)
        must_contain = rule.get("must_contain") or ""
        must_not_contain = rule.get("must_not_contain") or ""
        timeout = float(rule.get("timeout_ms") or 5000) / 1000.0

        if not url:
            return {"name": name, "status": "failed", "detail": "未配置 URL"}

        try:
            resp = requests.request(method, url, timeout=timeout, allow_redirects=True)
            body = resp.text
            actual_status = resp.status_code
        except Exception as e:  # noqa: BLE001 网络错误/超时
            return {"name": name, "status": "failed", "detail": f"请求失败: {e}"}

        # 拦截规则：命中即失败（优先级高于校验）
        for blk in blockers:
            blk_name = blk.get("name") or "拦截规则"
            if blk.get("match_status_min") and actual_status >= int(blk["match_status_min"]):
                return {"name": name, "status": "failed",
                        "detail": f"命中拦截「{blk_name}」：状态码 {actual_status} ≥ {blk['match_status_min']}"}
            if blk.get("match_text") and blk["match_text"] in body:
                return {"name": name, "status": "failed",
                        "detail": f"命中拦截「{blk_name}」：响应包含 {blk['match_text']!r}"}

        # 校验规则
        if actual_status != expected_status:
            return {"name": name, "status": "failed",
                    "detail": f"状态码 {actual_status} ≠ 期望 {expected_status}"}
        if must_contain and must_contain not in body:
            return {"name": name, "status": "failed",
                    "detail": f"响应未包含期望内容 {must_contain!r}"}
        if must_not_contain and must_not_contain in body:
            return {"name": name, "status": "failed",
                    "detail": f"响应不应包含 {must_not_contain!r}"}

        return {"name": name, "status": "passed",
                "detail": f"{method} {url} → {actual_status}"}
