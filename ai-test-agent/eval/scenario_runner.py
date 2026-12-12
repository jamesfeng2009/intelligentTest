"""P2-01 固定场景评测 runner（Mock 基线，不是真实 LLM 质量评测）。"""
from __future__ import annotations

from collections import Counter
from datetime import datetime

from agents import scenario_generator as gen


def ensure_dataset_knowledge(db, project_id: int, dataset: dict) -> None:
    """幂等入库固定知识；meta 保存版本、数据集键和样本可见范围。"""
    from web import models as m
    from web.routers.knowledge import ingest_text

    existing = db.query(m.KnowledgeDoc).filter_by(project_id=project_id).all()
    by_key = {(d.meta or {}).get("dataset_key"): d for d in existing if (d.meta or {}).get("dataset_key")}
    docs = [("*", doc) for doc in dataset.get("knowledge_docs") or []]
    for sample in dataset.get("samples") or []:
        for doc in sample.get("knowledge_add") or []:
            docs.append((sample["id"], doc))
    for scope, doc in docs:
        key = gen.stable_hash({"dataset": dataset["dataset_version"], "scope": scope,
                               "ref": doc["ref"], "version": doc["version"], "content": doc["content"]})
        if key in by_key:
            continue
        row = ingest_text(db, project_id, doc["doc_type"], doc["name"], doc["content"])
        row.meta = {"dataset": True, "dataset_key": key, "dataset_version": dataset["dataset_version"],
                    "ref": doc["ref"], "version": doc["version"], "dataset_sample": scope}
        db.commit()
        by_key[key] = row


def _required_endpoint_coverage(scenarios: list[dict], required: list[str]) -> dict:
    covered = set()
    for scenario in scenarios:
        if not (scenario.get("validation") or {}).get("valid"):
            continue
        for node in scenario.get("nodes") or []:
            endpoint = f"{str(node.get('method') or '').upper()} {node.get('path') or ''}"
            if endpoint in required:
                covered.add(endpoint)
    return {"covered": sorted(covered), "required": list(required),
            "covered_count": len(covered), "required_count": len(required),
            "rate": round(len(covered) / len(required), 4) if required else 0.0}


def run_evaluation(db, *, project_id: int, facts: dict, spec_hash: str,
                   created_by: str = "", persist: bool = True) -> dict:
    dataset = gen.load_dataset()
    ensure_dataset_knowledge(db, project_id, dataset)
    knowledge_hash, knowledge_rows = gen.knowledge_snapshot(db, project_id)
    results = []
    issue_counter: Counter = Counter()
    expected_issue_counter: Counter = Counter()
    detected_counter: Counter = Counter()
    dependency_correct = 0
    executable = 0
    expected_valid = 0
    source_requirements_met = 0
    source_requirements_total = 0
    all_valid_scenarios = []

    for sample in dataset["samples"]:
        scenario, issues, retrieval = gen.generate_sample(
            db, project_id, sample, dataset, facts, require_prd=True)
        actual_codes = sorted({i["code"] for i in issues})
        expected_codes = set(sample.get("expected_issue_codes") or [])
        expected_valid_flag = bool(sample.get("expected_valid"))
        actual_valid = bool(scenario["validation"]["valid"])
        detection_ok = expected_codes <= set(actual_codes)
        no_unexpected_blocking = actual_valid == expected_valid_flag
        passed = detection_ok and no_unexpected_blocking
        for code in expected_codes:
            expected_issue_counter[code] += 1
            if code in actual_codes:
                detected_counter[code] += 1
        for code in actual_codes:
            issue_counter[code] += 1

        # 依赖正确率按样本分类：期望有环/前向/无生产者时必须报出对应依赖 issue；
        # 合法样本不得出现依赖 issue。该口径在 metadata 中公开。
        dependency_codes = {"dependency_cycle", "dependency_unknown", "dependency_forward", "missing_producer"}
        expected_dependency_issue = bool(expected_codes & dependency_codes)
        actual_dependency_issue = bool(set(actual_codes) & dependency_codes)
        dependency_ok = expected_dependency_issue == actual_dependency_issue
        dependency_correct += int(dependency_ok)

        conversion_ok = False
        if expected_valid_flag:
            expected_valid += 1
            try:
                steps = gen.scenario_to_steps(scenario)
                conversion_ok = len(steps) >= 3 and all(s.get("method") and s.get("path") for s in steps)
            except Exception:
                conversion_ok = False
            executable += int(conversion_ok)
            if actual_valid:
                all_valid_scenarios.append(scenario)

        required_types = set(sample.get("must_recall_types") or [])
        if required_types:
            source_requirements_total += 1
            recalled = {r.get("doc_type") for r in retrieval}
            source_ok = required_types <= recalled
            source_requirements_met += int(source_ok)
        else:
            source_ok = True

        results.append({
            "sample_id": sample["id"], "title": sample["title"], "passed": passed,
            "expected_valid": expected_valid_flag, "actual_valid": actual_valid,
            "expected_issue_codes": sorted(expected_codes), "actual_issue_codes": actual_codes,
            "issues": issues, "dependency_classification_correct": dependency_ok,
            "executable_steps_conversion": conversion_ok,
            "source_requirements": sorted(required_types), "source_requirements_met": source_ok,
            "source_hits": scenario.get("sources") or [],
            "graph": scenario["validation"].get("graph") or {},
            "scenario": scenario,
        })

    total = len(results)
    detection_total = sum(expected_issue_counter.values())
    detected_total = sum(detected_counter.values())
    endpoint_hallucinations = issue_counter["hallucination_endpoint"]
    field_hallucinations = issue_counter["hallucination_field"]
    coverage = _required_endpoint_coverage(all_valid_scenarios, dataset["required_endpoints"])
    metrics = {
        "sample_count": total,
        "sample_pass_rate": round(sum(r["passed"] for r in results) / total, 4) if total else 0.0,
        "injected_issue_recall": round(detected_total / detection_total, 4) if detection_total else 1.0,
        "injected_issue_detected": detected_total,
        "injected_issue_expected": detection_total,
        "hallucination_endpoint_count": endpoint_hallucinations,
        "hallucination_field_count": field_hallucinations,
        "hallucination_endpoint_rate": round(endpoint_hallucinations / total, 4) if total else 0.0,
        "hallucination_field_rate": round(field_hallucinations / total, 4) if total else 0.0,
        "dependency_correct_rate": round(dependency_correct / total, 4) if total else 0.0,
        "dependency_correct_samples": dependency_correct,
        "executable_rate": round(executable / expected_valid, 4) if expected_valid else 0.0,
        "executable_samples": executable,
        "executable_denominator": expected_valid,
        "source_hit_rate": round(source_requirements_met / source_requirements_total, 4)
        if source_requirements_total else 1.0,
        "source_hit_requirements_met": source_requirements_met,
        "source_hit_requirements_total": source_requirements_total,
        "coverage_rate": coverage["rate"],
        "coverage": coverage,
        "human_modification_rate": None,
        "human_modification": {
            "rate": None, "status": "not_measured_real_human",
            "reviewed_samples": 0, "modified_samples": 0,
            "note": "Mock 自动评测不冒充真实人工评审；真实人工修改率需后续评审记录。",
        },
        "scripted_edit_rate": 0.0,
        "scripted_edit_note": "runner 不修改生成结果；验证脚本的真实导入/启用另记，不计为人工质量指标。",
    }
    prompt_hash = gen.stable_hash({"prompt_version": dataset["prompt_version"],
                                  "dataset_hash": gen.stable_hash(dataset),
                                  "generator": gen.MODEL})
    metadata = {
        "runner_version": "p2-scenario-runner-v1",
        "dataset_hash": gen.stable_hash(dataset),
        "knowledge_documents": knowledge_rows,
        "prompt_hash": prompt_hash,
        "model_kind": "mock",
        "real_model_quality_verified": False,
        "execution_evidence": "not_run_by_offline_metrics; verify_p2_scenarios.py performs real demo HTTP run separately",
        "metric_definitions": {
            "injected_issue_recall": "被检出的预期 issue 数 / 预期 issue 数；按 issue code 集合匹配。",
            "dependency_correct_rate": "依赖合法性分类与期望一致的样本数 / 总样本数。",
            "executable_rate": "期望合法且可转换为 >=3 个完整请求步骤的样本数 / 期望合法样本数；不等于真实 HTTP 通过率。",
            "source_hit_rate": "满足 must_recall_types 的样本数 / 声明了召回要求的样本数。",
            "coverage_rate": "至少被一个有效场景覆盖的 required_endpoints / 全部 required_endpoints。",
            "human_modification_rate": "尚未进行真实人工评审，因此为 null，不以 0 冒充。",
        },
        "generated_at": datetime.now().isoformat() if persist else "",
    }
    return {
        "dataset_version": dataset["dataset_version"], "model": gen.MODEL,
        "model_kind": "mock", "prompt_version": dataset["prompt_version"],
        "prompt_hash": prompt_hash, "spec_hash": spec_hash,
        "knowledge_snapshot_hash": knowledge_hash, "metrics": metrics,
        "results": results, "metadata": metadata,
    }
