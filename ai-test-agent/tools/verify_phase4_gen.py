"""第四期 4b/4c-C1 生成链路离线验收脚本。

覆盖（全部离线，临时 SQLite，不依赖真实环境 / ui_service）：
- B1: 实体 draft→published→进 Context（draft 不进事实）；血缘反查；实体改版批量 pending_review
- B2: 程序校验失败 → 结构化错误回灌 LLM 重生成 1~2 次 → 仍失败走程序兜底
- B3: 低置信 / 无出处断言自动进人工审核队列（高置信不进）
- C1: 静态 Schema 校验（缺必填→幻觉嫌疑）；dry-run 只读探测（离线如实标注，写操作跳过）

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP_DIR = tempfile.mkdtemp(prefix="phase4_gen_verify_")
_TMP_DB = Path(_TMP_DIR) / "verify.db"
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP_DB}"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from core.llm import MockLLM  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import entity_service as es  # noqa: E402
from web import review_service as rs  # noqa: E402
from web.models import KnowledgeChunk, KnowledgeDoc, Project  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    results.append((label, ok, detail))


def make_plan():
    from core.models import TestPlan
    return TestPlan(scope=["api"], strategy="x", risk_points=[], scenarios=[], estimates={})


class AlwaysBadLLM(MockLLM):
    """始终产出「接口不存在」非法用例 → 驱动 B2 回灌直至兜底。"""

    def __init__(self) -> None:
        super().__init__()
        self.chat_json_calls = 0

    def chat_json(self, system, user, **kw):  # noqa: D401
        self.chat_json_calls += 1
        # 不论是否带反馈，都返回不存在的接口
        return [{"name": "ghost", "method": "DELETE", "path": "/v2/cart/add",
                 "category": "normal", "expect_status": 200, "expect_fields": []}]


class CorrectorLLM(MockLLM):
    """第 1 次非法；检测到回灌反馈后修正为合法用例。"""

    def __init__(self) -> None:
        super().__init__()
        self.chat_json_calls = 0

    def chat_json(self, system, user, **kw):
        self.chat_json_calls += 1
        if "第 1 次" in user:
            return [{"name": "fixed", "method": "GET", "path": "/api/v1/products/{product_id}",
                     "category": "normal", "expect_status": 200,
                     "params": {"product_id": 1001}, "expect_fields": ["name"],
                     "confidence": 0.9, "source_ref": "prd#1"}]
        return [{"name": "ghost", "method": "DELETE", "path": "/v2/cart/add",
                 "category": "normal", "expect_status": 200, "expect_fields": []}]


def main() -> int:
    init_db()
    db = SessionLocal()

    # ---------- 准备：项目 + 知识文档 + 切片 ----------
    proj = Project(name="verify-gen")
    db.add(proj)
    db.commit()
    db.refresh(proj)
    pid = proj.id
    doc = KnowledgeDoc(project_id=pid, doc_type="prd", name="prd.md", status="ready")
    db.add(doc)
    db.flush()
    chunk = KnowledgeChunk(doc_id=doc.id, seq=1,
                           content="用户下单创建订单，订单关联商品与用户地址。",
                           is_parent=False, source="prd.md#1")
    db.add(chunk)
    db.commit()

    # ---------- B1-1: 抽取实体（默认 draft） ----------
    ents = es.extract_entities_from_doc(db, pid, doc.id, llm=MockLLM())
    check("B1 抽取实体非空", len(ents) > 0, f"抽取 {len(ents)} 个")
    check("B1 抽取结果默认 draft", all(e.status == "draft" for e in ents),
          f"status={set(e.status for e in ents)}")

    # ---------- B1-2: draft 不进 Context 事实 ----------
    bundle = es.build_context_bundle(db, pid)
    check("B1 draft 实体不进 Context published", len(bundle["published_entities"]) == 0,
          f"published={len(bundle['published_entities'])}")
    check("B1 低置信 draft 进待确认(仅探索)", len(bundle["pending_entities"]) > 0,
          f"pending={[e['name'] for e in bundle['pending_entities']]}")

    # ---------- B1-3: 复核通过 → published → 进 Context ----------
    target = ents[0]
    es.review_entity(db, target.id, "approve")
    bundle2 = es.build_context_bundle(db, pid)
    in_pub = any(e["id"] == target.id for e in bundle2["published_entities"])
    check("B1 approve 后实体进 Context published", in_pub, f"published names={[e['name'] for e in bundle2['published_entities']]}")
    supp = es.context_prompt_supplement(bundle2)
    check("B1 待确认识别「勿当事实，仅作探索」", "勿当事实" in supp or "禁止当作既定业务事实" in supp, "")

    # ---------- B1-4: 血缘写入 + 反查 ----------
    es.write_lineage(db, pid, case_id=100, case_type="api", assertions=[
        {"ref": "body.order_id", "confidence": 0.9, "source_ref": "prd#1",
         "entity_id": target.id, "chunk_id": chunk.id},
        {"ref": "body.total", "confidence": 0.4, "source_ref": "", "entity_id": 0, "chunk_id": 0},
    ])
    affected = es.lineage_for_entity(db, target.id)
    check("B1 血缘反查命中受影响用例", len(affected) == 1 and affected[0].case_id == 100,
          f"命中 {len(affected)} 条")

    # ---------- B1-5: 实体改版 → 批量 pending_review ----------
    n = es.touch_entity(db, target.id, reason="订单字段改版")
    after = es.lineage_for_entity(db, target.id)
    check("B1 实体改版批量标 pending_review", n == 1 and all(a.status == "pending_review" for a in after),
          f"affected={n}")

    # ---------- B3: 低置信入审核队列 ----------
    queued = rs.enqueue_low_confidence(db, pid, [
        {"case_id": 100, "case_type": "api", "assertion_ref": "body.total",
         "confidence": 0.4, "source_ref": ""},
        {"case_id": 101, "case_type": "api", "assertion_ref": "body.ok",
         "confidence": 0.95, "source_ref": "prd#1"},
    ])
    pend = rs.list_pending(db, pid)
    check("B3 低置信断言入审核队列", len(queued) == 1, f"queued={len(queued)}")
    check("B3 高置信断言不入队", len(pend) == 1 and pend[0]["assertion_ref"] == "body.total",
          f"pending={[p['assertion_ref'] for p in pend]}")

    # ---------- B2: 回灌重生成 1~2 次后兜底 ----------
    from agents.api_tester import APITester, parse_openapi
    from agents.generation_guard import verify_api_case

    eps = parse_openapi(str(_PROJECT_ROOT / "examples" / "openapi_demo.yaml"))
    plan = make_plan()

    bad = AlwaysBadLLM()
    cases = APITester(bad)._generate_cases(eps, plan, "登录与商品")
    check("B2 非法输出触发 2 次回灌后停止", bad.chat_json_calls == 3,
          f"chat_json 调用 {bad.chat_json_calls} 次（1 初始 + 2 回灌）")
    check("B2 仍失败走程序兜底", len(cases) > 0 and all(c["path"] != "/v2/cart/add" for c in cases),
          f"兜底用例 {len(cases)} 条")

    corr = CorrectorLLM()
    cases2 = APITester(corr)._generate_cases(eps, plan, "登录与商品")
    fixed = [c for c in cases2 if c["name"] == "fixed"]
    check("B2 回灌修正后采纳合法用例", corr.chat_json_calls == 2 and len(fixed) == 1,
          f"chat_json {corr.chat_json_calls} 次，fixed={len(fixed)}")

    # ---------- C1: 静态 Schema 校验 → 幻觉嫌疑 ----------
    endpoint_map = {(e["method"], e["path"]): e for e in eps}
    bad_case = {"method": "POST", "path": "/api/v1/products", "category": "normal",
                "expect_status": 201, "params": {"price": 99.9}, "expect_fields": []}  # 缺必填 name
    v = verify_api_case(bad_case, endpoint_map, base_url=None)
    check("C1 静态缺必填 → 幻觉嫌疑", v["suspect"] and any("缺少必填参数" in s for s in v["static"]),
          f"reasons={v['reasons']}")

    # ---------- C1: dry-run 只读探测（离线如实标注；写操作跳过） ----------
    off_case = {"method": "GET", "path": "/api/v1/products/{product_id}", "category": "normal",
                "expect_status": 200, "params": {"product_id": 1}, "expect_fields": []}
    vo = verify_api_case(off_case, endpoint_map, base_url="http://127.0.0.1:1")  # 不可达
    check("C1 dry-run 离线如实标注且不判幻觉",
          vo["dry_run"]["mode"] == "offline" and not vo["suspect"],
          f"mode={vo['dry_run']['mode']} suspect={vo['suspect']}")
    write_case = {"method": "POST", "path": "/api/v1/products", "category": "normal",
                  "expect_status": 201, "params": {"name": "x", "price": 1}, "expect_fields": []}
    vw = verify_api_case(write_case, endpoint_map, base_url="http://127.0.0.1:8100")
    check("C1 写方法 dry-run 跳过(严禁写操作)", vw["dry_run"]["mode"] == "skipped_write",
          f"mode={vw['dry_run']['mode']}")

    # ---------- C1: UI 定位器预检（ui_service 不可达 → 离线如实标注，不判幻觉） ----------
    from agents.generation_guard import ui_locator_precheck
    ui_r = ui_locator_precheck("css", "#login-btn", "http://127.0.0.1:8080",
                              ui_service_url="http://127.0.0.1:1")  # 不可达
    check("C1 UI 预检离线如实标注不判幻觉",
          ui_r["mode"] == "offline" and not ui_r["suspect"],
          f"mode={ui_r['mode']} suspect={ui_r['suspect']}")

    db.close()

    # ---------- 输出 ----------
    print("=" * 64)
    all_ok = True
    for label, ok, detail in results:
        mark = "✅" if ok else "❌"
        print(f"{mark} {label}  -> {detail}")
        if not ok:
            all_ok = False
    print("=" * 64)
    print(f"临时库: {_TMP_DB}")
    print("结果: " + ("全绿 ✅" if all_ok else "存在失败 ❌"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
