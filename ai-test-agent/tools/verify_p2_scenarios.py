#!/usr/bin/env python3
"""P2-01 真实验收：场景生成、幻觉/冲突阻断、导入启用守卫、隔离、评测与 demo HTTP。

运行：python3 tools/verify_p2_scenarios.py
可选：AI_TEST_VERIFY_DATABASE_URL 使用外部 PostgreSQL；默认临时 SQLite。
所有 LLM 结果均为 mock-rule-v1；本脚本不证明真实模型质量。
"""
from __future__ import annotations

import copy
import json
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_scenarios_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ.pop("AI_TEST_LLM_API_KEY", None)
sys.path.insert(0, str(ROOT))

import uvicorn  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from examples.demo_api import app as demo_app  # noqa: E402
from web.app import app  # noqa: E402
from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402

PASS = 0
FAILURES: list[str] = []
EVIDENCE: dict = {"checks": [], "model_kind": "mock", "real_model_quality_verified": False}


def check(name: str, condition: bool, detail=""):
    global PASS
    if not condition:
        FAILURES.append(f"{name}: {detail}")
        print(f"  FAIL - {name}: {detail}")
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    EVIDENCE["checks"].append({"name": name, "passed": True})
    print(f"  ok - {name}")


def must(resp, expected=200, label=""):
    if resp.status_code != expected:
        raise AssertionError(f"{label}: expected {expected}, got {resp.status_code}: {resp.text[:1800]}")
    return resp.json() if resp.content else None


def login(c: TestClient, username="admin") -> dict:
    data = must(c.post("/api/auth/login", json={"username": username, "password": "123456"}), 200, "login")
    token = data.get("token") or data.get("access_token")
    return {"Authorization": f"Bearer {token}"}


def free_port() -> int:
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    return port


def wait_demo(base: str):
    import requests
    for _ in range(60):
        try:
            if requests.get(base + "/healthz", timeout=0.5).status_code == 200:
                return
        except Exception:
            time.sleep(0.1)
    raise RuntimeError("demo API not ready")


def upload_spec(c, h, pid, content, name="p2-fixed"):
    return must(c.post("/api/api-specs", headers=h, json={
        "project_id": pid, "source_type": "upload", "content": content,
        "name": name, "import_endpoints": True}), 200, "upload p2 spec")


def evaluation(c, h, pid, spec_id):
    return must(c.post("/api/scenario-evaluations", headers=h,
                       json={"project_id": pid, "spec_id": spec_id}), 201, "evaluation")


def main():
    init_db()
    port = free_port()
    config = uvicorn.Config(demo_app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    threading.Thread(target=server.run, daemon=True).start()
    base_url = f"http://127.0.0.1:{port}"
    wait_demo(base_url)

    with TestClient(app) as c:
        ha = login(c, "admin")
        hdev = login(c, "developer")
        pa = must(c.post("/api/projects", headers=ha, json={"name": "P2 A", "key": "P2A"}), 201)
        pb = must(c.post("/api/projects", headers=ha, json={"name": "P2 B", "key": "P2B"}), 201)
        pid, pid_b = pa["id"], pb["id"]
        must(c.post(f"/api/projects/{pid_b}/members", headers=ha,
                    json={"username": "developer", "member_role": "editor"}), 201)
        env = must(c.post("/api/api-environments", headers=ha, json={
            "project_id": pid, "name": "local-demo", "base_url": base_url,
            "variables": {"username": "admin", "password": "123456"}, "is_default": True}), 201)
        spec_text = (ROOT / "examples/p2_openapi.json").read_text(encoding="utf-8")
        spec = upload_spec(c, ha, pid, spec_text)
        spec_b = upload_spec(c, ha, pid_b, spec_text, "p2-fixed-b")
        check("固定 OpenAPI 五个接口入库且 hash 稳定", spec["endpoint_count"] == 5 and len(spec["content_hash"]) == 64,
              str(spec)[:500])

        print("== TR-7.3 固定评测集、版本与连续两次可比较 ==")
        ev1 = evaluation(c, ha, pid, spec["id"])
        ev2 = evaluation(c, ha, pid, spec["id"])
        check("评测标记 mock 且版本元数据完整", ev1["model_kind"] == "mock" and
              ev1["model"] == "mock-rule-v1" and ev1["dataset_version"] == "p2-scenarios-v1" and
              ev1["prompt_version"] and ev1["spec_hash"] == spec["content_hash"] and
              len(ev1["knowledge_snapshot_hash"]) == 64 and ev1["metadata"]["prompt_hash"] and
              ev1["metadata"]["dataset_hash"], str(ev1)[:800])
        check("同一知识快照连续两次 hash 一致", ev1["knowledge_snapshot_hash"] == ev2["knowledge_snapshot_hash"])
        m1, m2 = ev1["metrics"], ev2["metrics"]
        check("固定集 8 个样本全部按预期分类", m1["sample_count"] == 8 and m1["sample_pass_rate"] == 1.0,
              json.dumps([(r["sample_id"], r["passed"], r["actual_issue_codes"]) for r in ev1["results"]], ensure_ascii=False))
        check("五类注入 issue 检出率 100%", m1["injected_issue_expected"] >= 6 and
              m1["injected_issue_detected"] == m1["injected_issue_expected"] and
              m1["injected_issue_recall"] == 1.0, str(m1))
        check("依赖分类与合法链路指标可复算", m1["dependency_correct_rate"] == 1.0 and
              m1["executable_rate"] == 1.0 and m1["executable_samples"] == 2 and
              m1["coverage_rate"] == 1.0 and m1["coverage"]["covered_count"] == 4, str(m1))
        check("历史用例/PRD/缺陷/清单来源命中", m1["source_hit_rate"] == 1.0 and
              any(r["sample_id"] == "history-recall" and
                  "cases" in r["source_requirements"] and r["source_requirements_met"]
                  for r in ev1["results"]), str(m1))
        check("人工修改率未伪造为 0", m1["human_modification_rate"] is None and
              m1["human_modification"]["status"] == "not_measured_real_human" and
              m2["human_modification_rate"] is None)
        comparable_keys = ["sample_count", "sample_pass_rate", "injected_issue_recall",
                           "dependency_correct_rate", "executable_rate", "coverage_rate",
                           "source_hit_rate", "hallucination_endpoint_count", "hallucination_field_count"]
        check("连续两次核心指标完全一致", all(m1[k] == m2[k] for k in comparable_keys),
              json.dumps({k: [m1[k], m2[k]] for k in comparable_keys}, ensure_ascii=False))
        check("两次逐项 issue/图/来源集合一致",
              [(r["sample_id"], r["actual_issue_codes"], r["graph"]) for r in ev1["results"]] ==
              [(r["sample_id"], r["actual_issue_codes"], r["graph"]) for r in ev2["results"]])
        listed = must(c.get(f"/api/scenario-evaluations?project_id={pid}", headers=ha), 200)
        detail = must(c.get(f"/api/scenario-evaluations/{ev1['id']}", headers=ha), 200)
        check("评测结果持久化且可按项目查询", len(listed) >= 2 and detail["id"] == ev1["id"] and
              detail["metrics"] == m1 and detail["results"] == ev1["results"])
        cross = c.get(f"/api/scenario-evaluations/{ev1['id']}", headers=hdev)
        check("普通用户跨项目评测详情 404", cross.status_code == 404, cross.text)
        cross_list = must(c.get(f"/api/scenario-evaluations?project_id={pid}", headers=hdev), 404) if False else None
        denied = c.get(f"/api/scenario-evaluations?project_id={pid}", headers=hdev)
        check("普通用户不可按其他项目列评测", denied.status_code == 404, denied.text)

        print("== TR-7.1 合法场景依赖图、导入与真实 demo 执行 ==")
        happy = next(r for r in ev1["results"] if r["sample_id"] == "happy-path")
        batch = must(c.post("/api/scenario-batches", headers=ha, json={
            "project_id": pid, "spec_id": spec["id"],
            "requirement": "登录后创建商品，查询并更新，保留 product_id 依赖。"}), 201)
        check("场景先生成四节点 DAG 与来源", len(batch["scenarios"][0]["nodes"]) == 4 and
              batch["scenarios"][0]["validation"]["valid"] and
              {e["from"] for e in batch["scenarios"][0]["validation"]["graph"]["edges"]} ==
              {"login", "create-product", "query-product"} and
              all(s.get("source_ref") for s in batch["retrieval"]), str(batch)[:1200])
        imported = must(c.post(f"/api/scenario-batches/{batch['id']}/import", headers=ha,
                               json={"environment_id": env["id"], "indexes": [0]}), 200, "import happy")
        cid = imported["imported"][0]
        case = must(c.get(f"/api/api-cases/{cid}", headers=ha), 200)
        check("合法场景只导入 draft 且保留版本/来源", case["status"] == "draft" and case["version"] == 1 and
              case["source"]["scenario_batch_id"] == batch["id"] and
              case["source"]["validated_content_hash"] and len(case["steps"]) == 4 and
              all(step["type"] == "request" for step in case["steps"]))
        check("OpenAPI 路径转换为执行器变量模板",
              case["steps"][2]["path"] == "/api/v1/products/{{product_id}}" and
              "product_id" not in case["steps"][2]["params"].get("query", {}), str(case["steps"][2]))
        run = must(c.post(f"/api/api-cases/{cid}/run", headers=ha, json={}), 200, "real scenario run")
        check("导入场景真实 HTTP 四步全部通过", run.get("status") == "passed" and
              run.get("passed") == 4 and run.get("total") == 4 and
              [s["status"] for s in run.get("steps", [])] == ["passed"] * 4,
              json.dumps({k: run.get(k) for k in ("status", "passed", "total", "error")}, ensure_ascii=False) +
              json.dumps(run.get("steps"), ensure_ascii=False)[:2000])
        check("token/product_id 真实提取且更新断言成功",
              run.get("extractions", {}).get("token", {}).get("extracted") and
              run.get("extractions", {}).get("product_id", {}).get("extracted"), str(run.get("extractions")))
        enabled = must(c.post("/api/api-cases/batch-review", headers=ha, json={
            "project_id": pid, "case_ids": [cid], "status": "enabled",
            "reviewed_by": "qa-p2", "expected_versions": {str(cid): case["version"]}}), 200, "enable happy")
        check("人工评审后合法场景可批量启用", enabled["updated"] == [cid] and not enabled["rejected"],
              json.dumps(enabled, ensure_ascii=False)[:2000])
        enabled_case = must(c.get(f"/api/api-cases/{cid}", headers=ha), 200)
        check("启用状态与评审人持久化", enabled_case["status"] == "enabled" and
              enabled_case["review"]["reviewed_by"] == "admin" and enabled_case["version"] == 2)

        print("== TR-7.2 问题场景导入/启用/批量启用均不可绕过 ==")
        # 每个反例单独建批次，确保 API 生成与校验使用同一真实项目检索链路。
        for sample_id in ["unknown-endpoint", "unknown-response-field", "knowledge-conflict",
                          "missing-prd", "unfounded-expectation", "dependency-cycle"]:
            sample = next(s for s in json.loads((ROOT / "eval/p2_scenario_dataset.json").read_text())["samples"]
                          if s["id"] == sample_id)
            # 通过评测逐项快照重建批次并持久化，模拟“生成预览后直接导入”。
            row = m.ScenarioBatch(
                project_id=pid, spec_id=spec["id"], requirement=sample["title"],
                model="mock-rule-v1", model_kind="mock", prompt_version="scenario-v1",
                spec_hash=spec["content_hash"], scenarios=[next(r["scenario"] for r in ev1["results"]
                                                                 if r["sample_id"] == sample_id)],
                issues=next(r["issues"] for r in ev1["results"] if r["sample_id"] == sample_id),
                status="needs_confirmation")
            with SessionLocal() as db:
                db.add(row); db.commit(); db.refresh(row); bad_bid = row.id
            resp = c.post(f"/api/scenario-batches/{bad_bid}/import", headers=ha,
                          json={"environment_id": env["id"], "indexes": [0]})
            check(f"{sample_id} 问题场景导入 409", resp.status_code == 409 and
                  resp.json()["detail"]["code"] == "scenario_unresolved", resp.text[:800])

        # 直接构造带场景来源但未解决的 enabled 创建请求，验证创建入口守卫。
        bad_scenario = next(r["scenario"] for r in ev1["results"] if r["sample_id"] == "unknown-endpoint")
        bad_create = c.post("/api/api-cases", headers=ha, json={
            "project_id": pid, "name": "绕过导入的幻觉场景", "environment_id": env["id"],
            "steps": gen_steps_for_verify(bad_scenario), "status": "enabled",
            "reviewed_by": "qa", "source": {"kind": "requirement_scenario",
                                            "scenario_batch_id": bad_bid,
                                            "sample_id": "unknown-endpoint",
                                            "validated_content_hash": "stale"},
            "review": {"reviewed_by": "qa"}})
        check("伪造场景来源 enabled 创建被拒", bad_create.status_code == 409, bad_create.text)

        # 内容被人工修改后，旧校验 hash 失效，不能仅凭 reviewed_by 启用。
        edited = must(c.put(f"/api/api-cases/{cid}", headers=ha, json={
            "version": enabled_case["version"], "status": "draft",
            "review": {"decision": "pending"}}), 200, "disable/edit")
        changed_steps = copy.deepcopy(edited["steps"])
        changed_steps[3]["name"] = "manual edit invalidates validation"
        changed = must(c.put(f"/api/api-cases/{cid}", headers=ha, json={
            "version": edited["version"], "steps": changed_steps}), 200, "manual edit")
        denied = c.post("/api/api-cases/batch-review", headers=ha, json={
            "project_id": pid, "case_ids": [cid], "status": "enabled", "reviewed_by": "qa-p2",
            "expected_versions": {str(cid): changed["version"]}})
        check("人工修改后旧场景校验失效且批量启用 409", denied.status_code == 200 and
              denied.json()["updated"] == [] and
              (denied.json()["rejected"][0].get("code") in
               ("scenario_unresolved", "scenario_revalidation_required") or
               denied.json()["rejected"][0].get("detail", {}).get("code") in
               ("scenario_unresolved", "scenario_revalidation_required")),
              denied.text[:1500])
        revalidated = must(c.post(f"/api/api-cases/{cid}/scenario/revalidate", headers=ha,
                                  json={"version": changed["version"]}), 200, "revalidate")
        check("人工修改可重新校验且 DAG/事实通过", revalidated["valid"] and not revalidated["issues"])
        enabled_again = must(c.post("/api/api-cases/batch-review", headers=ha, json={
            "project_id": pid, "case_ids": [cid], "status": "enabled", "reviewed_by": "qa-p2",
            "expected_versions": {str(cid): revalidated["version"]}}), 200)
        check("重新校验后可恢复启用", enabled_again["updated"] == [cid] and not enabled_again["rejected"])

        # 即使调用方伪造“内容已校验”哈希，守卫也必须复核当前 steps，而不是旧快照。
        with SessionLocal() as db:
            happy_batch = m.ScenarioBatch(
                project_id=pid, spec_id=spec["id"], requirement=happy["title"],
                model="mock-rule-v1", model_kind="mock", prompt_version="scenario-v1",
                spec_hash=spec["content_hash"], scenarios=[happy["scenario"]],
                issues=[], status="draft")
            db.add(happy_batch); db.flush(); happy_batch_id = happy_batch.id
            source_case = db.get(m.ApiCase, cid)
            forged_steps = copy.deepcopy(source_case.steps)
            forged_steps[2]["path"] = "/api/v1/products/{{product_id}}/inventory"
            forged = m.ApiCase(
                project_id=pid, name="伪造校验哈希的幻觉场景", environment_id=env["id"],
                steps=forged_steps, variables={}, status="draft", version=1,
                source={**(source_case.source or {}), "kind": "requirement_scenario",
                        "scenario_batch_id": happy_batch_id, "sample_id": "happy-path",
                        "validation": {"valid": True, "issues": []}},
                review={"decision": "pending"})
            from web import api_assets
            forged.source["validated_content_hash"] = api_assets.content_hash(
                {"steps": forged.steps, "variables": forged.variables})
            forged.content_hash = api_assets.content_hash(api_assets.case_content(forged))
            db.add(forged); db.commit(); forged_id = forged.id
        forged_resp = must(c.post("/api/api-cases/batch-review", headers=ha, json={
            "project_id": pid, "case_ids": [forged_id], "status": "enabled",
            "reviewed_by": "qa-p2"}), 200, "forged hash enable")
        check("伪造匹配哈希仍按当前步骤检出幻觉并拒绝", forged_resp["updated"] == [] and
              any(i.get("code") == "hallucination_endpoint"
                  for r in forged_resp["rejected"] for i in r.get("issues", [])),
              json.dumps(forged_resp, ensure_ascii=False)[:1800])

        print("== TR-7.4 项目知识/来源隔离与秘密不回显 ==")
        other_eval = evaluation(c, ha, pid_b, spec_b["id"])
        check("另一项目独立评测与知识快照可查询", other_eval["project_id"] == pid_b and
              other_eval["id"] != ev1["id"] and other_eval["metrics"]["sample_count"] == 8)
        # 在 B 项目放入独特秘密文本，A 项目检索和生成快照均不得出现。
        secret_text = "SECRET-P2-DO-NOT-LEAK-9f3a：仅属于项目 B 的 PRD。"
        must(c.post("/api/knowledge/upload", headers=ha, json={
            "project_id": pid_b, "doc_type": "prd", "name": "B-only-secret", "content": secret_text}), 201)
        retr_a = must(c.post("/api/knowledge/retrieve", headers=ha, json={
            "project_id": pid, "question": "SECRET-P2-DO-NOT-LEAK-9f3a", "top_k": 20}), 200)
        check("A 项目检索不返回 B 项目知识", secret_text not in json.dumps(retr_a, ensure_ascii=False) and
              all(r.get("doc_type") for r in retr_a))
        batch_a = must(c.get(f"/api/scenario-batches/{batch['id']}", headers=ha), 200)
        eval_a = must(c.get(f"/api/scenario-evaluations/{ev1['id']}", headers=ha), 200)
        combined = json.dumps({"batch": batch_a, "eval": eval_a, "case": case}, ensure_ascii=False)
        check("来源/生成快照不回显 B 项目秘密或登录密码", secret_text not in combined and
              "123456" not in combined and "admin" not in json.dumps(case.get("variables"), ensure_ascii=False))
        cross_import = c.post(f"/api/scenario-batches/{batch['id']}/import", headers=hdev,
                              json={"environment_id": env["id"]})
        check("普通用户跨项目导入 404", cross_import.status_code == 404, cross_import.text)
        cross_batch = c.get(f"/api/scenario-batches/{batch['id']}", headers=hdev)
        check("普通用户跨项目批次详情 404", cross_batch.status_code == 404, cross_batch.text)

        EVIDENCE.update({"project_id": pid, "case_id": cid, "run_status": run.get("status"),
                         "run_passed": run.get("passed"), "run_total": run.get("total"),
                         "evaluation_ids": [ev1["id"], ev2["id"]],
                         "metrics": m1, "knowledge_snapshot_hash": ev1["knowledge_snapshot_hash"],
                         "spec_hash": spec["content_hash"], "demo_base_url": base_url,
                         "database_url_scheme": os.environ["DATABASE_URL"].split(":", 1)[0]})
        out = TMP / "p2_evidence.json"
        out.write_text(json.dumps(EVIDENCE, ensure_ascii=False, indent=2, default=str), encoding="utf-8")
        print(f"\nP2-01 PASS: {PASS} checks; evidence={out}")
        return out


def gen_steps_for_verify(scenario):
    from agents.scenario_generator import scenario_to_steps
    # 反例本身不能转换；这里仅构造 API 层的原始步骤以测试 enabled 守卫。
    steps = []
    for node in scenario["nodes"]:
        path = node["path"]
        for key in node.get("path_params") or {}:
            path = path.replace("{" + key + "}", "{{" + key + "}}")
        steps.append({"type": "request", "name": node["name"], "method": node["method"],
                      "path": path, "body": node.get("body"),
                      "assertions": node.get("assertions") or [],
                      "extractors": node.get("extractors") or [],
                      "depends_on": node.get("depends_on") or [],
                      "scenario_node_id": node["id"]})
    return steps


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nP2-01 FAIL after {PASS} passed checks: {type(exc).__name__}: {exc}")
        raise
