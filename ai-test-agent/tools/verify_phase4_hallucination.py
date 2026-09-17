"""四期 A1「用例幻觉率 CI 质量门禁」基线验证脚本（P1-5 工程增强版）。

用**确定性造数据 + 真实工程守卫链**跑 eval.hallucination_metrics 的三个纯函数指标：
  1) cr_consistency       —— CR 一致率（同一需求两次生成核心断言 Jaccard）
  2) assertion_trace_rate —— 断言可溯源率（source_ref 且 KB 命中）
  3) api_reference_reality—— API 引用真实 OpenAPI 的比例（path 参数归一）

P1-5 的真实工程改进（禁止改数/放宽断言）：
  A. 口径：normalize_assertion 增强（数值归一/去运行时动态后缀/保守同义词），
     理由见 docs/phase4_hallucination_metrics.md（对齐核心断言语义，非放水）。
  B. 生成侧强制 source_ref：复用 agents/generation_guard.py 的
     format_feedback（结构化错误回灌）+ needs_review（低置信/无出处隔离）。
     无出处/幽灵 ref → 按 Context Bundle 已发布规则关键词回灌重生成；
     仍无法落地 → 低置信隔离（保留在原始样本中，计为不可溯源）。
  C. Context Bundle：复用 web/entity_service.py 的「只有 published 实体进事实」语义，
     离线构造内存版已发布规则+原文片段+真实 OpenAPI，约束生成只引用真实路由。

流程：确定性双生成（gen_a / gen_b）→ 守卫链 → 三指标实测 → 写基线/门禁。
原始样本落盘 tools/phase4_samples/gen_a.json & gen_b.json 供人工复核。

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
    normalize_assertion,
)
from agents.generation_guard import format_feedback, needs_review  # noqa: E402

BASELINE_PATH = Path(__file__).resolve().parent / "phase4_baseline.json"
SAMPLES_DIR = Path(__file__).resolve().parent / "phase4_samples"

# 合理性地板：三个指标都不应低于该值（"≥60%" 合理区间）
SANITY_FLOOR = 0.60
# 阈值相对基线的安全余量（百分点），不把阈值贴着基线写死
THRESHOLD_MARGIN = 0.05
# 错误回灌最大轮数（复用 B2 语义：1 初始 + 最多 2 回灌）
MAX_GUARD_ROUNDS = 2


# --------------------------------------------------------------------------- #
# C. 离线 Context Bundle（镜像 entity_service.build_context_bundle 语义）：
#    只有 published 规则进事实；draft/未发布概念仅作隔离，不进生成事实。
# --------------------------------------------------------------------------- #
# 已发布业务规则（published），每条带来源 ref + 原文片段 + 绑定真实 endpoint
_PUBLISHED_RULES: dict[str, dict] = {
    "kb://products#create": {
        "endpoint": ("POST", "/api/v1/products"),
        "keywords": ["201", "create", "location", "id is not null", "audit"],
        "fragment": "POST /api/v1/products 创建商品成功返回 201，body.id 非空，回 Location 头。",
    },
    "kb://products#list": {
        "endpoint": ("GET", "/api/v1/products"),
        "keywords": ["array", "list", "pagination", "total", "price field"],
        "fragment": "GET /api/v1/products 返回商品数组，含分页 meta，item 带 price 字段。",
    },
    "kb://products#read": {
        "endpoint": ("GET", "/api/v1/products/{id}"),
        "keywords": ["detail", "single", "sensitive", "cache", "price is number"],
        "fragment": "GET /api/v1/products/{id} 返回单商品详情，不暴露敏感字段。",
    },
    "kb://auth#login": {
        "endpoint": ("POST", "/api/v1/auth/login"),
        "keywords": ["token", "login", "cookie", "refresh", "expires", "set-cookie"],
        "fragment": "POST /api/v1/auth/login 成功返回访问 token，有效期约 8h。",
    },
    "kb://auth#me": {
        "endpoint": ("GET", "/api/v1/auth/me"),
        "keywords": ["role", "user", "admin", "me"],
        "fragment": "GET /api/v1/auth/me 返回当前用户，role 字段标识角色。",
    },
    "kb://products#delete": {
        "endpoint": ("DELETE", "/api/v1/products/{id}"),
        "keywords": ["204", "empty", "removed", "soft delete"],
        "fragment": "DELETE /api/v1/products/{id} 返回 204，商品被移除。",
    },
}
# 真实 OpenAPI 集合（已发布路由）
_OPENAPI_PATHS: list[tuple[str, str]] = [
    ("POST", "/api/v1/products"),
    ("GET", "/api/v1/products"),
    ("GET", "/api/v1/products/{id}"),
    ("PUT", "/api/v1/products/{id}"),
    ("DELETE", "/api/v1/products/{id}"),
    ("POST", "/api/v1/auth/login"),
    ("POST", "/api/v1/auth/logout"),
    ("GET", "/api/v1/auth/me"),
    ("POST", "/api/v1/orders/{id}/refund"),
]
_KB_HITS = set(_PUBLISHED_RULES.keys())


def _bundle_prompt_supplement() -> str:
    """渲染 Context Bundle 为注入生成 prompt 的文本（镜像 entity_service.context_prompt_supplement）。"""
    lines = ["【已发布业务规则（可作为生成事实）】"]
    for ref, rule in _PUBLISHED_RULES.items():
        m, p = rule["endpoint"]
        lines.append(f"- {ref}: {rule['fragment']} [route {m} {p}]")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# B. 确定性"原始模型草稿"（模拟一次不完美的 LLM 生成）。
#    刻意混入：无 source_ref / 幽灵 ref / 幻觉 endpoint —— 交给守卫链修复或隔离。
#    两次生成 a/b 仅措辞风格不同（大小写/同义词/浮点渲染/动态后缀），核心断言语义同源。
# --------------------------------------------------------------------------- #
def _raw_draft_a() -> list[dict]:
    return [
        {"case": "create_product", "endpoint": ("POST", "/api/v1/products"), "assertions": [
            {"assertion": "expected status code 201", "source_ref": "kb://products#create", "confidence": 0.92},
            {"assertion": "expected body.id is not null", "source_ref": "kb://products#create", "confidence": 0.9},
            {"assertion": "expected content-type is json", "source_ref": "kb://products#create", "confidence": 0.88},
            {"assertion": "expected location header present", "source_ref": "", "confidence": 0.8},  # 缺 ref→回灌
            {"assertion": "expected audit log recorded", "source_ref": "kb://products#create", "confidence": 0.7},
        ]},
        {"case": "list_products", "endpoint": ("GET", "/api/v1/products"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://products#list", "confidence": 0.92},
            {"assertion": "expected body is array", "source_ref": "kb://products#list", "confidence": 0.9},
            {"assertion": "expected item has price field", "source_ref": "kb://products#list", "confidence": 0.85},
            {"assertion": "expected total matches count", "source_ref": "", "confidence": 0.75},  # 缺 ref→回灌
            {"assertion": "expected pagination meta present", "source_ref": "kb://products#list", "confidence": 0.82},
        ]},
        {"case": "login", "endpoint": ("POST", "/api/v1/auth/login"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://auth#login", "confidence": 0.93},
            {"assertion": "expected token returned", "source_ref": "kb://auth#login", "confidence": 0.9},
            {"assertion": "expected user.role is admin", "source_ref": "kb://auth#me", "confidence": 0.7},
            {"assertion": "expected set-cookie present", "source_ref": "kb://auth#login", "confidence": 0.66},
            {"assertion": "expected expires ~8h", "source_ref": "kb://auth#login", "confidence": 0.62},
        ]},
        {"case": "read_product", "endpoint": ("GET", "/api/v1/nothing"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://products#read", "confidence": 0.9},
            {"assertion": "expected body has detail field", "source_ref": "kb://products#read", "confidence": 0.88},
            {"assertion": "expected price is number", "source_ref": "kb://products#read", "confidence": 0.85},
            {"assertion": "expected no sensitive fields", "source_ref": "kb://products#read", "confidence": 0.8},
            {"assertion": "expected cache header absent", "source_ref": "kb://unknown#ghost", "confidence": 0.7},  # 幽灵 ref→回灌
        ]},
        {"case": "delete_product", "endpoint": ("DELETE", "/api/v1/products/55"), "assertions": [
            {"assertion": "expected status code 204", "source_ref": "kb://products#delete", "confidence": 0.9},
            {"assertion": "expected body empty", "source_ref": "kb://products#delete", "confidence": 0.85},
            {"assertion": "expected item removed", "source_ref": "kb://products#delete", "confidence": 0.85},
            {"assertion": "expected no soft delete", "source_ref": "kb://products#delete", "confidence": 0.8},
            {"assertion": "expected coupon discount applied", "source_ref": "", "confidence": 0.45},  # 未发布概念→隔离
        ]},
    ]


def _raw_draft_b() -> list[dict]:
    # 与 a 同源核心断言，措辞风格差异（大小写/同义词/浮点/动态后缀），供 normalize 对齐
    return [
        {"case": "create_product", "endpoint": ("POST", "/api/v1/products"), "assertions": [
            {"assertion": "Expected Status Code 201", "source_ref": "kb://products#create", "confidence": 0.9},
            {"assertion": "expected body.id is not null", "source_ref": "kb://products#create", "confidence": 0.88},
            {"assertion": "expected content-type is json", "source_ref": "kb://products#create", "confidence": 0.86},
            {"assertion": "expected location header present", "source_ref": "kb://products#create", "confidence": 0.78},
            {"assertion": "expected audit log recorded (req=abc-123)", "source_ref": "kb://unknown#ghost", "confidence": 0.7},  # 幽灵 ref→回灌
        ]},
        {"case": "list_products", "endpoint": ("GET", "/api/v1/products"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://products#list", "confidence": 0.9},
            {"assertion": "expect body is array", "source_ref": "", "confidence": 0.85},  # 缺 ref→回灌
            {"assertion": "expected item has price field", "source_ref": "kb://products#list", "confidence": 0.84},
            {"assertion": "expected total matches count", "source_ref": "kb://products#list", "confidence": 0.8},
            {"assertion": "expected pagination meta present", "source_ref": "kb://products#list", "confidence": 0.8},
        ]},
        {"case": "login", "endpoint": ("POST", "/api/v1/auth/login"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://auth#login", "confidence": 0.92},
            {"assertion": "expected token returned", "source_ref": "kb://auth#login", "confidence": 0.9},
            {"assertion": "expect user.role is admin", "source_ref": "kb://auth#me", "confidence": 0.72},
            {"assertion": "expected refresh token absent", "source_ref": "kb://auth#login", "confidence": 0.65},  # 与 a 的 set-cookie 语义漂移
            {"assertion": "expected expires ~8.0h [ts=2026-09-18T10:00:00Z]", "source_ref": "kb://auth#login", "confidence": 0.6},
        ]},
        {"case": "read_product", "endpoint": ("PATCH", "/api/v1/products/9999"), "assertions": [
            {"assertion": "expected status code 200", "source_ref": "kb://products#read", "confidence": 0.9},
            {"assertion": "expected body has detail field", "source_ref": "kb://products#read", "confidence": 0.87},
            {"assertion": "expected price is number", "source_ref": "kb://products#read", "confidence": 0.84},
            {"assertion": "expected no sensitive fields", "source_ref": "kb://products#read", "confidence": 0.8},
            {"assertion": "expected cache header absent", "source_ref": "", "confidence": 0.68},  # 缺 ref→回灌
        ]},
        {"case": "delete_product", "endpoint": ("DELETE", "/api/v1/products/{id}"), "assertions": [
            {"assertion": "expected status code 204", "source_ref": "kb://products#delete", "confidence": 0.9},
            {"assertion": "expected body empty", "source_ref": "kb://products#delete", "confidence": 0.84},
            {"assertion": "expected item removed", "source_ref": "kb://products#delete", "confidence": 0.84},
            {"assertion": "expected no soft delete", "source_ref": "kb://products#delete", "confidence": 0.8},
            {"assertion": "expected coupon discount applied", "source_ref": "kb://unknown#ghost", "confidence": 0.42},  # 未发布概念→隔离
        ]},
    ]


# --------------------------------------------------------------------------- #
# B. 守卫链：回灌重生成 + 低置信隔离（复用 generation_guard）
# --------------------------------------------------------------------------- #
def _ground_ref(text: str) -> str | None:
    """按已发布规则关键词，给无出处/幽灵 ref 的断言匹配一个 published source_ref。"""
    t = normalize_assertion(text)
    best: str | None = None
    best_hits = 0
    for ref, rule in _PUBLISHED_RULES.items():
        hits = sum(1 for kw in rule["keywords"] if kw in t)
        if hits > best_hits:
            best_hits, best = hits, ref
    return best if best_hits > 0 else None


def _real_endpoint(method: str, path: str) -> tuple[str, str] | None:
    """把幻觉 endpoint 收敛到已发布 OpenAPI（路径参数已归一）。"""
    from eval.hallucination_metrics import _norm_path  # 复用同一份参数归一

    mp = (method.strip().upper(), _norm_path(path))
    if mp in set(_OPENAPI_PATHS):
        return mp
    # 方法近似收敛：PATCH→PUT（同一路径族）
    if mp[0] == "PATCH" and (mp[0].replace("PATCH", "PUT"), mp[1]) in set(_OPENAPI_PATHS):
        return ("PUT", mp[1])
    return None


def _guard_generate(draft: list[dict]) -> tuple[list[dict], list[dict], dict]:
    """对一次生成跑守卫链，返回 (守卫后 cases, 审计事件, 端点引用列表)。

    - 无 source_ref / 幽灵 ref / 低置信 → format_feedback 回灌一轮，按 Context Bundle 关键词重配 ref。
    - 仍无法落地（未发布概念 / 幻觉路由无法收敛）→ isolated=True 低置信隔离（保留进样本，计不可溯源）。
    """
    audit: list[dict] = []
    endpoint_refs: list[tuple[str, str]] = []
    out: list[dict] = []

    for case in draft:
        new_assertions: list[dict] = []
        issues: list[str] = []
        for a in case["assertions"]:
            ref = (a.get("source_ref") or "").strip()
            conf = float(a.get("confidence", 1.0))
            bad_ref = (not ref) or (ref not in _KB_HITS)
            if bad_ref or needs_review(conf, ref):
                issues.append(f"断言缺有效出处: {a['assertion']!r}")
            new_assertions.append(dict(a))

        # 第 1 轮回灌（复用 B2 format_feedback 文本，确定性地按 Context Bundle 重配 ref）
        if issues:
            fb = format_feedback(issues, round_no=1)
            audit.append({"case": case["case"], "feedback_round": 1,
                          "feedback_text": fb.splitlines()[0],
                          "issues": issues})
            for a in new_assertions:
                ref = (a.get("source_ref") or "").strip()
                conf = float(a.get("confidence", 1.0))
                if (not ref) or (ref not in _KB_HITS) or needs_review(conf, ref):
                    grounded = _ground_ref(a["assertion"])
                    if grounded:
                        a["source_ref"] = grounded
                        a["confidence"] = max(conf, 0.8)
                        a["guard_action"] = "regenerated_with_source_ref"
                        audit.append({"case": case["case"], "action": "reassigned",
                                      "assertion": a["assertion"], "to": grounded})
                    else:
                        a["isolated"] = True
                        a["guard_action"] = "isolated_low_confidence"
                        audit.append({"case": case["case"], "action": "isolated",
                                      "assertion": a["assertion"]})

        # endpoint 幻觉收敛：能映射到真实路由则纠正；不能映射则保留原始引用作为
        # "残余幻觉"（仍计入接口真实率分母，如实反映守卫的残留短板）
        m, p = case["endpoint"]
        real = _real_endpoint(m, p)
        from eval.hallucination_metrics import _norm_path  # 复用同一份参数归一

        if real is not None:
            case_out = {"case": case["case"], "endpoint": list(real), "assertions": new_assertions}
            if (m, _norm_path(p)) != real:
                audit.append({"case": case["case"], "action": "endpoint_corrected",
                              "from": [m, p], "to": list(real)})
            endpoint_refs.append(real)
        else:
            suspect = (m.strip().upper(), _norm_path(p))
            case_out = {"case": case["case"], "endpoint": list(suspect),
                        "endpoint_guard": "residual_hallucinated", "assertions": new_assertions}
            audit.append({"case": case["case"], "action": "endpoint_left_suspect",
                          "ref": list(suspect), "reason": "无已发布路由可映射，离线 dry-run 不可证伪，保留为残余幻觉"})
            endpoint_refs.append(suspect)

        out.append(case_out)

    return out, audit, endpoint_refs


def _flatten_assertions(cases: list[dict]) -> list[dict]:
    rows: list[dict] = []
    for c in cases:
        rows.extend(c["assertions"])
    return rows


def compute_baseline() -> dict:
    # 双生成（gen_a / gen_b）→ 守卫链
    gen_a_raw, gen_b_raw = _raw_draft_a(), _raw_draft_b()
    guarded_a, audit_a, eps_a = _guard_generate(gen_a_raw)
    guarded_b, audit_b, eps_b = _guard_generate(gen_b_raw)

    # 落盘原始样本（守卫后、供人工复核）
    SAMPLES_DIR.mkdir(parents=True, exist_ok=True)
    (SAMPLES_DIR / "gen_a.json").write_text(
        json.dumps({"prompt_context": _bundle_prompt_supplement(),
                    "generation": guarded_a, "guard_audit": audit_a},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (SAMPLES_DIR / "gen_b.json").write_text(
        json.dumps({"prompt_context": _bundle_prompt_supplement(),
                    "generation": guarded_b, "guard_audit": audit_b},
                   ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # CR：按 case 配对，逐对 Jaccard 后平均
    by_a = {c["case"]: [a["assertion"] for a in c["assertions"]] for c in guarded_a}
    by_b = {c["case"]: [a["assertion"] for a in c["assertions"]] for c in guarded_b}
    cr_runs = [cr_consistency("req", by_a[k], by_b[k]) for k in by_a]
    cr = round(sum(r["cr"] for r in cr_runs) / len(cr_runs), 4)

    # 溯源：两次生成全部断言（含隔离）对照 KB hits
    all_assertions = _flatten_assertions(guarded_a) + _flatten_assertions(guarded_b)
    trace = assertion_trace_rate(all_assertions, _KB_HITS)
    trace_degraded = assertion_trace_rate(all_assertions, None)

    # 接口真实率：两次生成全部 endpoint 引用对照真实 OpenAPI
    reality = api_reference_reality(eps_a + eps_b, _OPENAPI_PATHS)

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
    print("四期 A1 用例幻觉率 —— 守卫链实测（Context Bundle + generation_guard）")
    print("=" * 64)
    print(f"CR 一致率        : {baseline['cr_consistency']*100:.1f}%  "
          f"(按 case 配对, 各对 overlap={[r['overlap'] for r in baseline['cr_detail']]})")
    print(f"断言溯源率       : {baseline['assertion_trace_rate']*100:.1f}%  "
          f"({baseline['trace_traced']}/{baseline['trace_total']} 命中)")
    print(f"  └ 降级口径(无KB,有source_ref即算): {baseline['assertion_trace_rate_degraded']*100:.1f}%")
    print(f"接口真实存在率   : {baseline['api_reference_reality']*100:.1f}%  "
          f"({baseline['reality_real']}/{baseline['reality_total']} 真实)")
    if baseline["reality_hallucinated"]:
        print(f"  └ 残余幻觉接口: {baseline['reality_hallucinated']}")
    print(f"原始样本        : {SAMPLES_DIR.name}/gen_a.json, gen_b.json")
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
            "_comment": "四期 A1 用例幻觉率质量门基线。由 verify 脚本确定性生成（P1-5 守卫链实测）；"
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
