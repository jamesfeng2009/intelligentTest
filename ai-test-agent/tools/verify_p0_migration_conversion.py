"""P0-04/07 转换矩阵 + 旧 SQLite 原地迁移验收（真实旧数据保留）。"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TMP = tempfile.mkdtemp(prefix="p0_migration_")
DB_PATH = Path(TMP) / "legacy.db"
sys.path.insert(0, str(ROOT))

PASS = 0


def check(name, cond, detail=""):
    global PASS
    if not cond:
        raise AssertionError(f"{name}: {detail}")
    PASS += 1
    print(f"  ok - {name}")


def test_conversion():
    from web.api_specs import parse_spec, normalize_endpoints, convert_ai_case, SpecValidationError

    doc, _ = parse_spec("""
openapi: 3.0.3
paths:
  /items/{item_id}:
    parameters:
      - name: item_id
        in: path
        required: true
        schema: {type: integer, example: 42}
    put:
      summary: update
      parameters:
        - {name: X-Tenant, in: header, schema: {type: string, example: t1}}
        - {name: dry_run, in: query, schema: {type: boolean, example: false}}
      requestBody:
        content:
          application/json:
            schema:
              type: object
              required: [name]
              properties: {name: {type: string, example: demo}}
      responses: {'200': {description: ok}}
  /login:
    post:
      requestBody:
        content:
          application/json:
            schema:
              type: object
              properties: {username: {type: string}, password: {type: string}}
      responses: {'200': {description: ok}}
""")
    eps = {e["endpoint_id"]: e for e in normalize_endpoints(doc)}
    ep = eps["PUT /items/{item_id}"]
    converted = convert_ai_case({"name": "update", "params": {"item_id": "${item_id}", "dry_run": True},
                                 "headers": {"X-Request": "r1"}, "json": {"name": "x"},
                                 "expect_status": 201, "expect_fields": ["id", "data.name"],
                                 "extractors": [{"name": "id", "from": "body", "path": "$.id"}]},
                                ep, environment_id=7, auth_ref=9)
    step = converted["steps"][0]
    check("PUT path/query/header/body 全转换", step["method"] == "PUT" and
          "${item_id}" in step["path"] and step["params"]["dry_run"] is True and
          step["headers"]["X-Tenant"] == "t1" and step["headers"]["X-Request"] == "r1" and
          step["body"] == {"name": "x"}, str(step)[:1200])
    check("期望状态/字段/提取器保留", step["assertions"][0]["expected"] == 201 and
          any(a.get("path") == "$.data.name" and a["comparator"] == "exists" for a in step["assertions"]) and
          step["extractors"][0]["name"] == "id")
    check("环境和鉴权引用绑定", converted["environment_id"] == 7 and step["auth_ref"] == 9)

    missing = convert_ai_case({"name": "missing id"}, ep)
    check("未提供资源 ID 不使用示例 42", "{{item_id}}" in missing["steps"][0]["path"] and
          "requires_variables" in missing["conversion"] and
          any("item_id" in w for w in missing["conversion"]["warnings"]))
    login = convert_ai_case({"name": "login"}, eps["POST /login"])
    check("登录转换提取 token", any(x["name"] == "token" for x in login["steps"][0]["extractors"]))
    bad = None
    try:
        parse_spec({"openapi": "3.0.3", "paths": {}})
    except SpecValidationError as exc:
        bad = str(exc)
    check("空 paths 拒绝", bool(bad))

    swagger, sw_warnings = parse_spec("""swagger: '2.0'
basePath: /v2
paths:
  /pets/{pet_id}:
    post:
      parameters:
        - {name: pet_id, in: path, required: true, type: string}
        - {name: pet, in: body, required: true, schema: {type: object,
            required: [name], properties: {name: {type: string, example: demo}}}}
      responses: {'200': {description: ok}}
""")
    sw_ep = normalize_endpoints(swagger)[0]
    check("Swagger2 basePath/body 规范化", sw_ep["endpoint_id"] == "POST /v2/pets/{pet_id}" and
          sw_ep["request_body"] == {"name": "demo"} and sw_warnings == [], sw_ep)
    sw_case = convert_ai_case({"name": "pet"}, sw_ep)
    check("Swagger2 路径变量不猜示例", sw_case["steps"][0]["path"] == "/v2/pets/{{pet_id}}" and
          sw_case["steps"][0]["body"] == {"name": "demo"})
    first = convert_ai_case({"name": "stable", "query": {"dry_run": False}}, ep)
    second = convert_ai_case({"name": "stable", "query": {"dry_run": False}}, ep)
    check("同一输入重复转换稳定且单请求节点", first == second and len(first["steps"]) == 1)

    invalid = ["openapi: [unclosed", "openapi: 3.0.3\npaths: []", "not-an-object"]
    for index, raw in enumerate(invalid):
        rejected = False
        try:
            parse_spec(raw)
        except SpecValidationError:
            rejected = True
        check(f"非法规格负向矩阵 {index + 1} 拒绝", rejected)
    oversized = False
    try:
        parse_spec(b" " * (5 * 1024 * 1024 + 1))
    except SpecValidationError:
        oversized = True
    check("超过 5MB 拒绝", oversized)

    from web.api_specs import ensure_public_http_url, SpecFetchError
    for url in ("http://127.0.0.1:8100/openapi.json", "http://169.254.169.254/latest/meta-data/",
                "file:///etc/passwd", "http://localhost/spec"):
        blocked = False
        try:
            ensure_public_http_url(url)
        except SpecFetchError:
            blocked = True
        check("URL 安全阻断 " + url, blocked)


def test_url_fetch():
    """真实本地 HTTP 响应 + 公网主机名校验桩，验证 URL 成功/重定向/大小限制。"""
    import socket
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from urllib.parse import urlparse
    import requests
    from web import api_specs

    yaml_body = b"openapi: 3.0.3\ninfo: {title: fetched, version: '1'}\npaths: {/ping: {get: {responses: {'200': {description: ok}}}}}\n"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == "/redirect":
                self.send_response(302); self.send_header("Location", "/spec.yaml"); self.end_headers(); return
            if self.path == "/large":
                self.send_response(200); self.send_header("Content-Length", str(5 * 1024 * 1024 + 1)); self.end_headers(); return
            if self.path == "/spec.yaml":
                self.send_response(200); self.send_header("Content-Type", "application/yaml")
                self.send_header("Content-Length", str(len(yaml_body))); self.end_headers()
                self.wfile.write(yaml_body); return
            self.send_error(404)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    original_dns = socket.getaddrinfo

    def public_dns(host, *args, **kwargs):
        if host == "spec.example.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        return original_dns(host, *args, **kwargs)

    def local_opener(url, **kwargs):
        parsed = urlparse(url)
        local = f"http://127.0.0.1:{server.server_port}{parsed.path}"
        return requests.get(local, **kwargs)

    socket.getaddrinfo = public_dns
    try:
        doc, final = api_specs.fetch_spec("https://spec.example.test/redirect", opener=local_opener)
        check("URL 真实 HTTP 重定向后解析成功", len(doc["paths"]) == 1 and final.endswith("/spec.yaml"))
        too_large = False
        try:
            api_specs.fetch_spec("https://spec.example.test/large", opener=local_opener)
        except api_specs.SpecFetchError:
            too_large = True
        check("URL Content-Length 超限拒绝", too_large)
    finally:
        socket.getaddrinfo = original_dns
        server.shutdown(); server.server_close()


def make_legacy_db():
    """只建升级前核心表，插入项目/用例/运行/调度，验证 alter + create_all。"""
    conn = sqlite3.connect(DB_PATH)
    conn.executescript("""
CREATE TABLE users (id INTEGER PRIMARY KEY, username VARCHAR(64) UNIQUE,
  role VARCHAR(32), created_at DATETIME);
INSERT INTO users(id,username,role) VALUES (1,'admin','admin');
CREATE TABLE projects (id INTEGER PRIMARY KEY, name VARCHAR(200), description TEXT,
  repo_path VARCHAR(500), owner_id INTEGER, created_at DATETIME);
CREATE TABLE api_cases (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(200),
  description TEXT, endpoint_id INTEGER, environment_id INTEGER, steps JSON, variables JSON,
  pre_script TEXT, post_script TEXT, status VARCHAR(16), tags JSON, created_by VARCHAR(64),
  created_at DATETIME, updated_at DATETIME);
CREATE TABLE asset_runs (id INTEGER PRIMARY KEY, project_id INTEGER, target_type VARCHAR(16),
  target_id INTEGER, engine VARCHAR(32), browser VARCHAR(32), status VARCHAR(16), total INTEGER,
  passed INTEGER, failed INTEGER, steps JSON, summary TEXT, trigger_type VARCHAR(16),
  trigger_by VARCHAR(64), started_at DATETIME, finished_at DATETIME, created_at DATETIME);
CREATE TABLE ui_cases (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(200),
  steps JSON, variables JSON, status VARCHAR(16), browser VARCHAR(32), created_at DATETIME);
CREATE TABLE ui_suites (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(200),
  case_ids JSON, variables JSON, created_at DATETIME);
INSERT INTO ui_cases (id,project_id,name,steps,status,browser) VALUES
 (40,1,'legacy ui','[]','enabled','chromium');
INSERT INTO ui_suites (id,project_id,name,case_ids) VALUES (41,1,'legacy ui suite','[40]');
CREATE TABLE schedules (id INTEGER PRIMARY KEY, project_id INTEGER, name VARCHAR(200),
  target_type VARCHAR(16), target_id INTEGER, cron VARCHAR(64), enabled BOOLEAN,
  last_run_at DATETIME, next_run_at DATETIME, created_at DATETIME);
INSERT INTO projects VALUES (1,'legacy','keep',NULL,NULL,'2025-01-01 00:00:00');
INSERT INTO api_cases (id,project_id,name,status,steps,variables) VALUES
 (10,1,'legacy case','enabled','[{"name":"old"}]','{"a":1}');
INSERT INTO asset_runs (id,project_id,target_type,target_id,status,total,passed,failed)
 VALUES (20,1,'api_case',10,'passed',1,1,0);
INSERT INTO schedules (id,project_id,name,target_type,target_id,cron,enabled)
 VALUES (30,1,'old schedule','api_suite',1,'0 0 * * *',1);
""")
    conn.commit(); conn.close()


def test_migration():
    make_legacy_db()
    os.environ["DATABASE_URL"] = f"sqlite:///{DB_PATH}"
    # 必须在设置环境后导入 web.db。
    from web.db import init_db, engine
    from sqlalchemy import inspect, text

    init_db()
    init_db()  # 幂等重复迁移
    insp = inspect(engine)
    case_cols = {c["name"] for c in insp.get_columns("api_cases")}
    run_cols = {c["name"] for c in insp.get_columns("asset_runs")}
    schedule_cols = {c["name"] for c in insp.get_columns("schedules")}
    check("api_cases 新列齐全", {"source", "review", "version", "content_hash"} <= case_cols, case_cols)
    check("asset_runs 新列齐全", {"task_id", "error", "timeout", "skipped", "blocked",
                                  "passed_rate", "gate", "context", "parent_run_id"} <= run_cols, run_cols)
    ui_cols = {c["name"] for c in insp.get_columns("ui_cases")}
    ui_suite_cols = {c["name"] for c in insp.get_columns("ui_suites")}
    check("P2 UI 新列齐全", {"version", "content_hash", "review", "source", "critical",
                             "requirement_ids", "element_ids", "api_setup_case_ids"} <= ui_cols and
          {"version", "content_hash", "review", "tags", "critical"} <= ui_suite_cols,
          {"ui_cases": sorted(ui_cols), "ui_suites": sorted(ui_suite_cols)})
    check("schedules 新列齐全", {"params", "last_result"} <= schedule_cols, schedule_cols)
    revision_cols = {c["name"] for c in insp.get_columns("case_revisions")}
    check("case_revisions 项目归属列补齐", "project_id" in revision_cols, revision_cols)
    with engine.begin() as conn:
        revision_ownership = conn.execute(text(
            "SELECT id, project_id FROM case_revisions ORDER BY id")).mappings().all()
    check("旧修订仅在唯一项目候选时回填归属",
          all(int(x["project_id"] or 0) == 1 for x in revision_ownership),
          [dict(x) for x in revision_ownership])
    tables = set(insp.get_table_names())
    check("P0/P1 新表创建", {"api_specs", "api_generation_batches", "api_auth_credentials",
                             "api_suites", "api_suite_cases", "api_case_revisions",
                             "project_members", "service_tokens", "ci_runs", "ci_run_items",
                             "ci_idempotency_keys", "ci_audit_logs", "webhook_deliveries",
                             "run_artifacts", "schedule_runs", "ui_case_revisions",
                             "ci_run_attempts", "trace_requirements", "trace_links",
                             "trace_change_impacts", "scenario_batches", "test_data_resources"} <= tables,
                            sorted(tables))
    with engine.begin() as conn:
        case = conn.execute(text("SELECT name,status,steps,version FROM api_cases WHERE id=10")).mappings().one()
        run = conn.execute(text("SELECT passed,total FROM asset_runs WHERE id=20")).mappings().one()
        project = conn.execute(text("SELECT name FROM projects WHERE id=1")).scalar_one()
        sched = conn.execute(text("SELECT name FROM schedules WHERE id=30")).scalar_one()
    check("旧用例数据保留且版本回填", case["name"] == "legacy case" and case["status"] == "enabled" and
          json.loads(case["steps"])[0]["name"] == "old" and case["version"] == 1, dict(case))
    check("旧运行/项目/调度保留", run["passed"] == 1 and run["total"] == 1 and
          project == "legacy" and sched == "old schedule")
    with engine.begin() as conn:
        owner_id = conn.execute(text("SELECT owner_id FROM projects WHERE id=1")).scalar_one()
        admin_members = conn.execute(text(
            "SELECT COUNT(*) FROM project_members WHERE project_id=1 AND username='admin'")).scalar_one()
    check("无 owner 历史项目迁移后归属 admin，重复初始化不重复建成员",
          owner_id == 1 and admin_members == 1,
          {"owner_id": owner_id, "admin_members": admin_members})
    with engine.begin() as conn:
        ui = conn.execute(text("SELECT name,version,review,requirement_ids FROM ui_cases WHERE id=40")).mappings().one()
        suite = conn.execute(text("SELECT name,version FROM ui_suites WHERE id=41")).mappings().one()
        counts = {t: conn.execute(text(f"SELECT COUNT(*) FROM {t}")).scalar_one()
                  for t in ("api_cases", "asset_runs", "ui_cases", "ui_suites", "schedules")}
    ui_review = json.loads(ui["review"]) if isinstance(ui["review"], str) else ui["review"]
    check("旧 UI 行数/关联保留且版本/review 默认完整", ui["name"] == "legacy ui" and
          ui["version"] == 1 and ui_review in ({}, None) and
          json.loads(ui["requirement_ids"] or "[]") == [] and suite["version"] == 1 and
          counts == {"api_cases": 1, "asset_runs": 1, "ui_cases": 1,
                     "ui_suites": 1, "schedules": 1}, dict(ui))
    # 新列默认值可用于后续统一统计，而不是 NULL 导致 TypeError。
    with engine.begin() as conn:
        nullish = conn.execute(text("SELECT error,timeout,skipped,blocked,passed_rate FROM asset_runs WHERE id=20")).mappings().one()
    check("旧运行新增计数有默认值", all(nullish[k] == 0 for k in ("error", "timeout", "skipped", "blocked")) and
          float(nullish["passed_rate"] or 0) == 0, dict(nullish))


def main():
    test_conversion()
    test_url_fetch()
    test_migration()
    print(f"\nP0 MIGRATION/CONVERSION VERIFY: {PASS} passed, 0 failed")


if __name__ == "__main__":
    main()
