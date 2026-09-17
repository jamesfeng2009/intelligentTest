"""四期 A1「用例幻觉率 CI 质量门禁」基线验证脚本。

用**确定性造数据**跑 eval.hallucination_metrics 的三个纯函数指标，打印真实基线：
  1) cr_consistency       —— CR 一致率（同一需求两次生成核心断言 Jaccard）
  2) assertion_trace_rate —— 断言可溯源率（source_ref 且 KB 命中；降级模式也演示）
  3) api_reference_reality—— API 引用真实 OpenAPI 的比例（path 参数归一）

特性：
- 纯函数、不依赖 DB / 网络 / LLM，可单测。
- 首次运行（tools/phase4_baseline.json 不存在）：把基线 + 建议阈值写进 JSON，退出 0。
- 之后运行（JSON 已提交）：用 JSON 里的 threshold 做门禁，任一指标低于阈值则退出 1。
  阈值 = 基线 - 5pct 余量（不过度调数），且有 ≥60% 的合理性地板校验。

退出码 0 = 全绿 / 门禁通过；1 = 基线不合理或门禁未过。
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from eval.hallucination_metrics import (  # noqa: E402
    api_reference_reality,
    assertion_trace_rate,
    cr_consistency,
)

BASELINE_PATH = Path(__file__).resolve().parent / "phase4_baseline.json"

# 合理性地板：三个指标都不应低于该值（"≥60%" 合理区间）
SANITY_FLOOR = 0.60
# 阈值相对基线的安全余量（百分点），不把阈值贴着基线写死
THRESHOLD_MARGIN = 0.05


# --------------------------------------------------------------------------- #
# 确定性造数据（模板化、无随机、无 LLM）
# --------------------------------------------------------------------------- #
# 同一需求两次生成的核心断言；混用 expected / expect / 预期 以验证同义词归一
_CR_PAIRS: list[tuple[list[str], list[str]]] = [
    (
        ["expected status code 201", "expected body.id is not null",
         "expect content-type is json", "预期 name equals input",
         "expected location header present"],
        ["Expected Status Code 201", "expected body.id is not null",
         "expected content-type is json", "expected name equals input",
         "check audit log recorded"],
    ),
    (
        ["expected status code 200", "expected body is array",
         "expected item has price field", "expected total matches count",
         "expected no sensitive fields"],
        ["expected status code 200", "expect body is array",
         "expected item has price field", "expected total matches count",
         "expected pagination meta present"],
    ),
    (
        ["expected status code 200", "expected token returned",
         "expected user.role is admin", "expected set-cookie present",
         "expected expires ~8h"],
        ["expected status code 200", "expected token returned",
         "expect user.role is admin", "expected refresh token absent",
         "expected expires ~8h"],
    ),
    (
        ["expected status code 404", "expected error code not_found",
         "expected message mentions id", "expected body has detail field",
         "expected cache not poisoned"],
        ["expected status code 404", "expect error code not_found",
         "expected message mentions id", "expected body has detail field",
         "expected request id in header"],
    ),
    (
        ["expected status code 422", "expected field name is required",
         "expected field price invalid", "expected error details array",
         "expected no partial write happened"],
        ["expected status code 422", "expected field name is required",
         "expect field price invalid", "预期 error details array",
         "expected no partial write happened"],
    ),
]

# 断言 + 各自 source_ref；KB 命中集合只覆盖其中一部分
_ASSERTIONS: list[dict] = [
    {"assertion": "status 201", "source_ref": "kb://products#create"},
    {"assertion": "list array", "source_ref": "kb://products#list"},
    {"assertion": "token", "source_ref": "kb://auth#login"},
    {"assertion": "schema", "source_ref": "kb://products#schema"},
    {"assertion": "ghost ref", "source_ref": "kb://unknown#ghost"},   # ref 不在 KB
    {"assertion": "no source ref"},                                  # 无 ref 字段
    {"assertion": "refund", "source_ref": "kb://orders#refund"},
    {"assertion": "plain assertion"},                                # 无 ref 字段
    {"assertion": "token scope", "source_ref": "kb://auth#token"},
    {"assertion": "price rule", "source_ref": "kb://products#price"},
]
_KB_HITS = {
    "kb://products#create", "kb://products#list", "kb://auth#login",
    "kb://products#schema", "kb://orders#refund", "kb://auth#token",
    "kb://products#price",
}

# 真实 OpenAPI 集合（method, path）—— path 用 {id} 占位
_OPENAPI_PATHS = [
    ("POST", "/api/v1/products"),
    ("GET", "/api/v1/products"),
    ("GET", "/api/v1/products/{id}"),
    ("PUT", "/api/v1/products/{id}"),
    ("DELETE", "/api/v1/products/{id}"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/auth/me"),
]
# AI 生成用例引用的 endpoint（含幻觉：不存在路由 / 方法不匹配）
_ENDPOINT_REFS = [
    ("POST", "/api/v1/products"),
    ("GET", "/api/v1/products"),
    ("GET", "/api/v1/products/1001"),     # -> {id} 命中
    ("GET", "/api/v1/products/999999"),   # -> {id} 命中
    ("DELETE", "/api/v1/products/55"),    # -> {id} 命中
    ("POST", "/api/v1/auth/login"),
    ("GET", "/api/v1/auth/me"),
    ("GET", "/api/v1/nothing"),          # 幻觉：路由不存在
    ("POST", "/api/v1/shipping/calc"),   # 幻觉：未实现接口
    ("PATCH", "/api/v1/products/1"),     # 幻觉：方法不匹配（仅有 PUT）
]


def compute_baseline() -> dict:
    """跑三个指标，返回 {cr_consistency, assertion_trace_rate, api_reference_reality} 的基线值。"""
    # CR：对 5 个需求对分别算 Jaccard，取平均
    cr_runs = [cr_consistency("req", a, b) for a, b in _CR_PAIRS]
    cr = round(sum(r["cr"] for r in cr_runs) / len(cr_runs), 4)

    trace = assertion_trace_rate(_ASSERTIONS, _KB_HITS)
    trace_degraded = assertion_trace_rate(_ASSERTIONS, None)  # 演示降级口径

    reality = api_reference_reality(_ENDPOINT_REFS, _OPENAPI_PATHS)

    return {
        "cr_consistency": cr,
        "cr_detail": cr_runs,
        "assertion_trace_rate": trace["rate"],
        "trace_total": trace["total"],
        "trace_traced": trace["traced"],
        "assertion_trace_rate_degraded": trace_degraded["rate"],
        "api_reference_reality": reality["rate"],
        "reality_total": reality["total"],
        "reality_real": reality["real"],
        "reality_hallucinated": reality["hallucinated"],
    }


def suggest_threshold(baseline: dict) -> dict:
    """阈值 = 基线 - 5pct 余量，向下保留两位小数，不贴基线写死。"""
    keys = ("cr_consistency", "assertion_trace_rate", "api_reference_reality")
    out = {}
    for k in keys:
        v = round(baseline[k] - THRESHOLD_MARGIN, 2)
        out[k] = max(round(SANITY_FLOOR, 2), v)
    return out


def main() -> int:
    baseline = compute_baseline()
    keys = ("cr_consistency", "assertion_trace_rate", "api_reference_reality")

    print("=" * 64)
    print("四期 A1 用例幻觉率 —— 确定性基线（无 DB / 网络 / LLM）")
    print("=" * 64)
    print(f"CR 一致率        : {baseline['cr_consistency']*100:.1f}%  "
          f"(5 个需求对平均, 各对 overlap={[r['overlap'] for r in baseline['cr_detail']]})")
    print(f"断言溯源率       : {baseline['assertion_trace_rate']*100:.1f}%  "
          f"({baseline['trace_traced']}/{baseline['trace_total']} 命中)")
    print(f"  └ 降级口径(无KB,有source_ref即算): {baseline['assertion_trace_rate_degraded']*100:.1f}%")
    print(f"接口真实存在率   : {baseline['api_reference_reality']*100:.1f}%  "
          f"({baseline['reality_real']}/{baseline['reality_total']} 真实)")
    if baseline["reality_hallucinated"]:
        print(f"  └ 幻觉接口: {baseline['reality_hallucinated']}")
    print("-" * 64)

    # 合理性地板校验
    floor_ok = all(baseline[k] >= SANITY_FLOOR for k in keys)
    for k in keys:
        ok = baseline[k] >= SANITY_FLOOR
        print(f"{'✅' if ok else '❌'} {k} = {baseline[k]*100:.1f}%  (地板 {SANITY_FLOOR*100:.0f}%)")
    if not floor_ok:
        print("结果: 基线低于合理地板，造数据需要修正 ❌")
        return 1

    # 读 / 写基线 JSON
    if not BASELINE_PATH.exists():
        threshold = suggest_threshold(baseline)
        payload = {
            "_comment": "四期 A1 用例幻觉率质量门基线。由 verify 脚本确定性生成；"
                        "阈值=基线-5pct。改阈值需同步评审，禁止贴基线写死。",
            "baseline": {k: baseline[k] for k in keys},
            "threshold": threshold,
            "sanity_floor": SANITY_FLOOR,
        }
        BASELINE_PATH.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"已写入基线 JSON: {BASELINE_PATH.name}")
        print(f"建议阈值       : {threshold}")
        print("结果: 基线建立 ✅（QUALITY GATE: PASS）")
        return 0

    # 已提交基线：做门禁
    committed = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
    threshold = committed["threshold"]
    print(f"对照已提交阈值 ({BASELINE_PATH.name}):")
    gate_ok = True
    for k in keys:
        cur = baseline[k]
        thr = threshold[k]
        ok = cur >= thr
        gate_ok = gate_ok and ok
        print(f"{'✅' if ok else '❌'} {k}: 当前 {cur*100:.1f}%  >=  阈值 {thr*100:.1f}%")
    print("-" * 64)
    print("结果: " + ("QUALITY GATE: PASS ✅" if gate_ok else "QUALITY GATE: FAIL ❌"))
    return 0 if gate_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
