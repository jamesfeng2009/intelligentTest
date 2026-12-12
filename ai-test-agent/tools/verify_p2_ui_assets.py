#!/usr/bin/env python3
"""P2-04：UI 用例版本/评审/回滚、录制转换、真实 Chromium 证据。

默认启动本仓库 ui_service 的独立端口，不连接开发机 8399 上的未知进程。
"""
from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = Path(tempfile.mkdtemp(prefix="p2_ui_versions_"))
os.environ["DATABASE_URL"] = os.environ.get("AI_TEST_VERIFY_DATABASE_URL") or f"sqlite:///{TMP}/verify.db"
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
os.environ["AI_TEST_STORAGE_DIR"] = str(TMP / "storage")
sys.path.insert(0, str(ROOT))

import requests  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from web.app import app  # noqa: E402
from web.db import init_db  # noqa: E402

PASS = 0


def check(name, condition, detail=""):
    global PASS
    if not condition:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def must(resp, code=200, label=""):
    if resp.status_code != code:
        raise AssertionError(f"{label}: {resp.status_code} {resp.text[:1800]}")
    if not resp.content:
        return None
    return resp.json()


def freeport():
    s = socket.socket(); s.bind(("127.0.0.1", 0)); p = s.getsockname()[1]; s.close(); return p


def mkstep(seq, action, lt, lv, value=None, assertion=None):
    params = {} if value is None else {"value": value}
    return {"seq": seq, "action": action,
            "target": {"element_id": None, "locator_type": lt, "locator_value": lv},
            "params": params, "assert": assertion, "timeout_ms": 15000,
            "on_fail": "abort", "extract": None}


def main():
    init_db()
    ui_port = freeport()
    ui_env = {**os.environ, "PORT": str(ui_port), "AI_TEST_UI_FORCE_SIMULATED": "false"}
    ui_log = open(TMP / "ui_service.log", "w")
    ui_proc = subprocess.Popen(["node", "server.js"], cwd=ROOT / "ui_service",
                              env=ui_env, stdout=ui_log, stderr=subprocess.STDOUT)
    static_port = freeport()
    static_dir = TMP / "site"; static_dir.mkdir()
    (static_dir / "index.html").write_text("""<!doctype html><html><head><meta charset="utf-8"></head><body>
<label for='kw'>关键词</label><input id='kw'/>
<button id='search' onclick='document.getElementById("result").innerText="查询完成";'>搜索</button>
<div id='result'>等待</div><div id='secret'>ui-secret-value-9q3</div></body></html>""", encoding="utf-8")
    static_proc = subprocess.Popen([sys.executable, "-m", "http.server", str(static_port),
                                     "--bind", "127.0.0.1"], cwd=static_dir,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    os.environ["AI_TEST_UI_SERVICE_URL"] = f"http://127.0.0.1:{ui_port}"
    # ui_orch 在 import 时读取 URL；必须在设置后重新加载。
    import importlib
    import web.routers.ui_orch as ui_orch
    importlib.reload(ui_orch)
    from web.app import app as reloaded_app
    for _ in range(100):
        try:
            r = requests.get(f"http://127.0.0.1:{ui_port}/api/health", timeout=.5)
            if r.ok:
                break
        except Exception:
            time.sleep(.1)
    else:
        raise RuntimeError("ui_service 未启动：" + (TMP / "ui_service.log").read_text()[-2000:])

    try:
        with TestClient(reloaded_app) as c:
            token = must(c.post("/api/auth/login", json={"username": "admin", "password": "123456"}), 200)["token"]
            h = {"Authorization": "Bearer " + token}
            pid = must(c.post("/api/projects", headers=h, json={"name": "UI P2", "key": "UIP2"}), 201)["id"]
            base = f"http://127.0.0.1:{static_port}"

            print("== 录制转换诊断与草稿 ==")
            codegen = """
await page.goto('http://127.0.0.1/example');
await page.getByLabel('关键词').fill('hello');
await page.getByRole('button', { name: '搜索' }).click();
await page.waitForTimeout(500);
await page.locator('#bad').fill(
"""
            bad = c.post("/api/ui-import-record", headers=h, json={"codegen": codegen, "project_id": pid})
            check("含无法解析录制行时默认 422，不静默假绿", bad.status_code == 422 and
                  bad.json()["detail"]["error_count"] == 1 and
                  bad.json()["detail"]["errors"][0]["line"] == 6, bad.text[:1400])
            converted = must(c.post("/api/ui-import-record", headers=h, json={
                "codegen": codegen, "project_id": pid, "allow_partial": True,
                "auto_save": True, "name": "recorded-draft"}), 200)
            check("合法行转换为结构化步骤，忽略/错误逐行可见，保存为草稿",
                  converted["count"] == 3 and converted["ignored_count"] >= 1 and
                  converted["case_id"] and converted["draft"] and converted["requires_review"],
                  json.dumps(converted, ensure_ascii=False)[:1400])
            recorded = must(c.get(f"/api/ui-cases/{converted['case_id']}", headers=h), 200)
            check("录制用例 v1/hash/review 初始状态完整", recorded["version"] == 1 and
                  recorded["content_hash"] and recorded["status"] == "draft" and
                  recorded["review"] == {} and recorded["source"]["kind"] == "playwright_codegen")

            natural = must(c.post("/api/ui-import-natural", headers=h, json={
                "text": f"打开 {base}/\n填写 label=关键词 为 natural\n点击 role=button[name=搜索]\n等待文本 查询完成",
                "project_id": pid, "auto_save": True, "name": "natural-draft"}), 200)
            natural_case = must(c.get(f"/api/ui-cases/{natural['case_id']}", headers=h), 200)
            check("自然语言明确指令生成可编辑草稿并保留来源/定位参数",
                  natural["count"] == 4 and natural_case["status"] == "draft" and
                  natural_case["source"]["kind"] == "natural_language" and
                  natural_case["steps"][2]["target"]["params"]["name"] == "搜索")
            invalid_natural = c.post("/api/ui-import-natural", headers=h, json={
                "text": "点击 那个看起来像提交的按钮\n点击 css=#ok", "project_id": pid})
            check("缺失明确目标的自然语言行逐项报错且不保存", invalid_natural.status_code == 422 and
                  invalid_natural.json()["detail"]["line" if False else "errors"][0]["line"] == 1 and
                  invalid_natural.json()["detail"]["count"] == 1)
            invalid_case = c.post("/api/ui-cases", headers=h, json={
                "project_id": pid, "name": "invalid-steps", "status": "enabled",
                "steps": [{"seq": 1, "action": "frobnicate", "target": {}}]})
            check("非法 action/locator/assert 与直接 enabled 均不能创建",
                  invalid_case.status_code in (400, 409, 422), invalid_case.text[:1200])
            viewer_token = must(c.post("/api/auth/login", json={"username": "viewer", "password": "123456"}), 200)["token"]
            vh = {"Authorization": "Bearer " + viewer_token}
            viewer_write = c.post(f"/api/ui-cases/{natural['case_id']}/review", headers=vh,
                                   json={"version": 1, "decision": "approved"})
            # 新建项目只把创建者 admin 写入成员；qa 不是成员，对象级读取应被拒绝。
            qa_token = must(c.post("/api/auth/login", json={"username": "qa", "password": "123456"}), 200)["token"]
            cross = c.get(f"/api/ui-cases/{natural['case_id']}", headers={"Authorization": "Bearer " + qa_token})
            check("viewer 写拒绝；非项目成员跨项目读写返回 404/403",
                  viewer_write.status_code == 403 and cross.status_code in (403, 404),
                  f"viewer={viewer_write.status_code} cross={cross.status_code}")

            print("== 乐观锁、版本、评审、回滚、删除保护 ==")
            steps = [
                mkstep(1, "goto", "url", "", {"url": base + "/"}) if False else
                {"seq": 1, "action": "goto",
                 "target": {"element_id": None, "locator_type": "url", "locator_value": ""},
                 "params": {"url": base + "/"}, "assert": None, "timeout_ms": 30000,
                 "on_fail": "abort", "extract": None},
                mkstep(2, "input", "label", "关键词", "hello"),
                mkstep(3, "click", "role", "button", None),
                mkstep(4, "wait", "css", "#result", None,
                       {"type": "text_visible", "expected": "查询完成"}),
            ]
            # role click 的 name 必须位于 target.params，而非步骤 params。
            steps[2]["target"]["params"] = {"name": "搜索"}
            created = must(c.post("/api/ui-cases", headers=h, json={
                "project_id": pid, "name": "chromium-flow", "steps": steps,
                "variables": {"base_url": base, "password": "ui-history-secret-7q2"}}), 201)
            cid = created["id"]
            stale = c.put(f"/api/ui-cases/{cid}", headers=h,
                          json={"version": 999, "description": "stale"})
            check("过期 version 更新返回 409", stale.status_code == 409, stale.text)
            unapproved = c.post(f"/api/ui-cases/{cid}/run", headers=h, json={})
            check("未评审用例可手动调试，但套件/回归拒绝（稍后验证）", unapproved.status_code == 200,
                  unapproved.text[:1200])
            run0 = unapproved.json()
            check("草稿真实 Chromium 调试通过且非 simulated", run0["status"] == "passed" and
                  run0["simulated"] is False and run0["passed"] == 4,
                  json.dumps(run0, ensure_ascii=False)[:1400])
            approved = must(c.post(f"/api/ui-cases/{cid}/review", headers=h, json={
                "version": 1, "content_hash": created["content_hash"],
                "decision": "approved", "note": "选择器与断言已核对"}), 200)
            check("审批绑定当前 hash 与登录用户", approved["status"] == "enabled" and
                  approved["reviewed"] and approved["review"]["reviewed_by"] == "admin" and
                  approved["review"]["content_hash"] == created["content_hash"])
            changed = must(c.put(f"/api/ui-cases/{cid}", headers=h, json={
                "version": 1, "description": "修改断言预期", "change_note": "v2 人工修改"}), 200)
            check("内容修改升 v2 并使旧审批失效", changed["version"] == 2 and
                  changed["content_hash"] != created["content_hash"] and
                  changed["status"] == "draft" and not changed["reviewed"] and changed["review"] == {})
            old_review = c.post(f"/api/ui-cases/{cid}/review", headers=h, json={
                "version": 2, "content_hash": created["content_hash"], "decision": "approved"})
            check("旧 hash 评审被拒绝", old_review.status_code == 409)
            approved2 = must(c.post(f"/api/ui-cases/{cid}/review", headers=h, json={
                "version": 2, "content_hash": changed["content_hash"], "decision": "approved"}), 200)
            revisions = must(c.get(f"/api/ui-cases/{cid}/revisions", headers=h), 200)
            rev1 = must(c.get(f"/api/ui-cases/{cid}/revisions/1", headers=h), 200)
            check("版本列表与 v1 快照/diff 可追溯", [x["version"] for x in revisions] == [2, 1] and
                  rev1["after"]["content_hash"] == created["content_hash"] and
                  "description" in rev1["diff"])
            raw_revisions = json.dumps(revisions + [rev1], ensure_ascii=False)
            check("历史 before/after/diff 不明文保存密码/token",
                  "ui-history-secret-7q2" not in raw_revisions and
                  rev1["after"]["variables"]["password"] == "********")
            rollback = must(c.post(f"/api/ui-cases/{cid}/rollback", headers=h, json={
                "version": 2, "target_version": 1, "note": "恢复 v1 内容"}), 200)
            check("回滚不覆盖历史而追加 v3，内容恢复且需重新审批",
                  rollback["version"] == 3 and rollback["content_hash"] == created["content_hash"] and
                  rollback["status"] == "draft" and rollback["review"] == {})
            # 重新审批 v3 后用于套件。
            must(c.post(f"/api/ui-cases/{cid}/review", headers=h, json={
                "version": 3, "content_hash": rollback["content_hash"], "decision": "approved"}), 200)
            suite = must(c.post("/api/ui-suites", headers=h, json={
                "project_id": pid, "name": "ui-regression", "case_ids": [cid]}), 201)
            delete_ref = c.delete(f"/api/ui-cases/{cid}", headers=h)
            check("被套件引用的 UI 用例禁止删除", delete_ref.status_code == 409)
            # 再次制造未审批内容，套件必须 blocked。
            draft2 = must(c.put(f"/api/ui-cases/{cid}", headers=h, json={
                "version": 3, "description": "v4 未评审"}), 200)
            suite_blocked = c.post(f"/api/ui-suites/{suite['id']}/run", headers=h, json={})
            check("套件拒绝未审批/hash 不匹配用例并落 blocked 结果",
                  suite_blocked.status_code in (200, 409), suite_blocked.text[:1400])
            body = suite_blocked.json().get("detail") if suite_blocked.status_code == 409 else suite_blocked.json()
            check("阻断原因明确为审核/版本而非浏览器失败", body.get("status") == "blocked" and
                  "review" in json.dumps(body, ensure_ascii=False).lower() or
                  "评审" in json.dumps(body, ensure_ascii=False), json.dumps(body, ensure_ascii=False)[:1600])

            print("== 真实 Chromium 证据与运行冻结 ==")
            # 恢复到已审批 v3 内容的新 v5（描述与 v3 相同则不会升版，因此直接重新审批 v4 也可运行）。
            approved4 = must(c.post(f"/api/ui-cases/{cid}/review", headers=h, json={
                "version": draft2["version"], "content_hash": draft2["content_hash"],
                "decision": "approved", "note": "最终执行版本"}), 200)
            run = must(c.post(f"/api/ui-cases/{cid}/run", headers=h, json={}), 200)
            check("真实 Chromium 4 步全部通过，返回版本/hash 且非 simulated",
                  run["status"] == "passed" and run["simulated"] is False and
                  run["case_version"] == 4 and run["content_hash"] == approved4["content_hash"] and
                  run["passed"] == 4, json.dumps(run, ensure_ascii=False)[:1500])
            shots = [s.get("screenshot") for s in run["steps"] if s.get("screenshot")]
            check("每步截图转存为受控 storage key", len(shots) == 4 and
                  all(str(x).startswith("/storage/ui-evidence/") for x in shots), str(shots))
            for shot in shots:
                data = c.get(f"/api/asset-runs/{run['run_id']}/media",
                             params={"key": str(shot).removeprefix("/storage/")}, headers=h)
                check(f"截图可下载且为非空 PNG {Path(shot).name}", data.status_code == 200 and
                      data.content.startswith(b"\x89PNG") and len(data.content) > 10000,
                      f"status={data.status_code} bytes={len(data.content)}")
            from web.db import SessionLocal
            from web import models as orm
            with SessionLocal() as db:
                row = db.get(orm.AssetRun, run["run_id"])
                raw = json.dumps({"context": row.context, "steps": row.steps}, ensure_ascii=False, default=str)
                artifacts = db.query(orm.RunArtifact).filter_by(run_id=row.id).count()
            check("AssetRun 冻结版本/hash/simulated=false，Artifact 已登记且无秘密",
                  row.context["case_version"] == 4 and
                  row.context["case_content_hash"] == approved4["content_hash"] and
                  row.context["simulated"] is False and artifacts >= 4 and
                  "ui-secret-value-9q3" not in raw,
                  f"artifacts={artifacts} context={row.context}")

            locator_fail = must(c.post("/api/ui-cases", headers=h, json={
                "project_id": pid, "name": "locator-failure",
                "steps": [steps[0], {**steps[1], "seq": 2,
                                      "target": {"locator_type": "css", "locator_value": "#definitely-missing"}}]}), 201)
            locator_run = must(c.post(f"/api/ui-cases/{locator_fail['id']}/run", headers=h, json={}), 200)
            check("定位失败不是 success，错误/截图可定位", locator_run["status"] in ("failed", "error") and
                  locator_run["failed"] + locator_run["error_count"] >= 1 and
                  "definitely-missing" in json.dumps(locator_run, ensure_ascii=False) and
                  any(x.get("screenshot") for x in locator_run["steps"]),
                  json.dumps(locator_run, ensure_ascii=False)[:1300])

            print("== 失败证据与 simulated 明确标识 ==")
            failing = must(c.post("/api/ui-cases", headers=h, json={
                "project_id": pid, "name": "failing-assertion", "variables": {"base_url": base},
                "steps": [steps[0], {**steps[1], "seq": 2},
                          {**steps[3], "seq": 3, "assert": {"type": "text_visible",
                                                             "expected": "不存在的预期文本"}}]}), 201)
            failed_run = must(c.post(f"/api/ui-cases/{failing['id']}/run", headers=h, json={}), 200)
            failed_shots = [x.get("screenshot") for x in failed_run["steps"] if x.get("screenshot")]
            check("断言失败状态 failed 且失败步骤仍保留截图证据", failed_run["status"] == "failed" and
                  failed_run["failed"] >= 1 and len(failed_shots) == 3 and
                  any(x["status"] == "failed" for x in failed_run["steps"]),
                  json.dumps(failed_run, ensure_ascii=False)[:1200])
            for shot in failed_shots[-1:]:
                resp = c.get(f"/api/asset-runs/{failed_run['run_id']}/media",
                             params={"key": str(shot).removeprefix("/storage/")}, headers=h)
                check("失败截图可下载且非空", resp.status_code == 200 and
                      resp.content.startswith(b"\x89PNG") and len(resp.content) > 10000)

            sim_port = freeport()
            sim_log = open(TMP / "ui_sim.log", "w")
            sim_proc = subprocess.Popen(["node", "server.js"], cwd=ROOT / "ui_service",
                                        env={**os.environ, "PORT": str(sim_port),
                                             "AI_TEST_UI_FORCE_SIMULATED": "true"},
                                        stdout=sim_log, stderr=subprocess.STDOUT)
            try:
                for _ in range(80):
                    try:
                        if requests.get(f"http://127.0.0.1:{sim_port}/api/health", timeout=.5).ok:
                            break
                    except Exception:
                        time.sleep(.1)
                # 直接验证独立模拟服务的明确标识；后端映射用同一返回结构通过真实 HTTP 调用检查。
                sim_resp = requests.post(f"http://127.0.0.1:{sim_port}/api/ui/run_steps", json={
                    "task_id": "sim-check", "base_url": base, "steps": steps[:1],
                    "engine": "playwright", "browser": "chromium"})
                sim_data = sim_resp.json()
                check("强制 simulated 服务明确返回 simulated=true 且无截图",
                      sim_data.get("simulated") is True and not sim_data.get("screenshots"),
                      json.dumps(sim_data, ensure_ascii=False)[:1000])
            finally:
                sim_proc.terminate(); sim_proc.wait(timeout=5); sim_log.close()

            old_url = ui_orch.UI_SERVICE_URL
            ui_orch.UI_SERVICE_URL = "http://127.0.0.1:1"
            try:
                no_evidence = must(c.post(f"/api/ui-cases/{locator_fail['id']}/run",
                                          headers=h, json={}), 200)
                check("执行服务不可达/无步骤证据为 error+degraded，绝不记真实通过",
                      no_evidence["status"] in ("error", "blocked") and
                      no_evidence["degraded"] is True and no_evidence["passed"] == 0 and
                      no_evidence["error_count"] >= 1, json.dumps(no_evidence, ensure_ascii=False)[:1200])
            finally:
                ui_orch.UI_SERVICE_URL = old_url

            evidence = {"passed": PASS, "project_id": pid, "case_id": cid,
                        "run_id": run["run_id"], "ui_port": ui_port,
                        "chromium": True, "screenshots": len(shots),
                        "database": os.environ["DATABASE_URL"].split(":", 1)[0]}
            out = TMP / "p2_ui_evidence.json"
            out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
            print(f"\nP2-04 PASS: {PASS} checks; evidence={out}")
            return out
    finally:
        ui_proc.terminate()
        static_proc.terminate()
        try:
            ui_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            ui_proc.kill()
        static_proc.wait(timeout=5)
        ui_log.close()


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        print(f"\nP2-04 FAIL after {PASS} checks: {type(exc).__name__}: {exc}")
        raise
