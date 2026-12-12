"""P2-3 企业化框架端到端验证（TestClient 打真实 HTTP 路由）。

覆盖三件套：
1) JWT 双 Token：登录拿 access + refresh → access 调 /me → refresh 换新 token →
   旧 refresh 重放被拒（401）→ 新 refresh 可用；DB 只存 refresh 哈希不存明文。
2) 统一配置中心：SystemSetting 键值 CRUD；模型 profile 增删查；env-probe 结构化不崩。
3) 多人评审：发表顶级评论 → 回复（parent_id 层级）→ 模板自动生成检查项 → 树状查询。

用法：python3 tools/verify_enterprise.py   退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

# 必须在 import web.app 前设置（engine 在 import 期创建）
_TMP_DIR = tempfile.mkdtemp(prefix="enterprise_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR) / 'enterprise.db'}"

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

_PASS = 0
_FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if cond:
        _PASS += 1
        print(f"  ✅ {name}")
    else:
        _FAIL += 1
        print(f"  ❌ {name}  {detail}")


def main() -> int:
    from fastapi.testclient import TestClient

    from web.app import app  # noqa: E402
    from web.db import SessionLocal  # noqa: E402
    from web import models as m  # noqa: E402

    with TestClient(app) as client:
        # ---------- 1) 登录 ----------
        r = client.post("/api/auth/login", json={"username": "admin", "password": "123456"})
        check("登录 admin/123456 200", r.status_code == 200, f"got {r.status_code} {r.text[:120]}")
        body = r.json()
        access = body.get("token", "")
        refresh = body.get("refresh_token", "")
        check("登录返回 access token", bool(access), f"len={len(access)}")
        check("登录返回 refresh_token", bool(refresh), f"len={len(refresh)}")

        H = {"Authorization": f"Bearer {access}"}

        # access 直接可用（单 token 链路兼容）
        me = client.get("/api/auth/me", headers=H)
        check("access 调 /api/auth/me 200", me.status_code == 200 and me.json().get("username") == "admin",
              f"got {me.status_code}")

        # refresh 换新 token
        rr = client.post("/api/auth/refresh", json={"refresh_token": refresh})
        check("refresh 换新 token 200", rr.status_code == 200, f"got {rr.status_code} {rr.text[:120]}")
        new_pair = rr.json()
        new_access = new_pair.get("token", "")
        new_refresh = new_pair.get("refresh_token", "")
        check("新 access 与旧 access 不同", new_access and new_access != access, "")
        check("新 refresh 与旧 refresh 不同", new_refresh and new_refresh != refresh, "")

        # 旧 refresh 重放必须被拒
        replay = client.post("/api/auth/refresh", json={"refresh_token": refresh})
        check("旧 refresh 重放被拒(401)", replay.status_code == 401, f"got {replay.status_code}")

        # 新 refresh 可用一次
        rr2 = client.post("/api/auth/refresh", json={"refresh_token": new_refresh})
        check("新 refresh 可正常轮换", rr2.status_code == 200, f"got {rr2.status_code} {rr2.text[:120]}")

        # DB 只存哈希：refresh_tokens 表中无任何一行 token_hash 等于明文 refresh
        db = SessionLocal()
        try:
            rows = db.query(m.RefreshToken).all()
            hashes = {row.token_hash for row in rows}
            check("refresh_tokens 表非空", len(rows) >= 2, f"rows={len(rows)}")
            check("DB 不存 refresh 明文",
                  refresh not in hashes and new_refresh not in hashes,
                  "明文出现在 token_hash 列" if (refresh in hashes or new_refresh in hashes) else "仅存哈希")
            check("旧 refresh 已被 revoked",
                  any(row.revoked for row in rows), "存在 revoked 记录")
        finally:
            db.close()

        # ---------- 2) 统一配置中心 ----------
        up = client.put("/api/system-config/settings", headers=H,
                        json={"key": "ai.provider", "value": "volc", "category": "model"})
        check("PUT 新建 SystemSetting", up.status_code == 200 and up.json().get("key") == "ai.provider",
              f"got {up.status_code}")
        lst = client.get("/api/system-config/settings", headers=H)
        check("GET settings 含新键", lst.status_code == 200 and
             any(i["key"] == "ai.provider" for i in lst.json().get("items", [])), "")
        up2 = client.put("/api/system-config/settings", headers=H,
                         json={"key": "ai.provider", "value": "deepseek", "category": "model"})
        check("PUT 更新 SystemSetting", up2.status_code == 200 and up2.json().get("value") == "deepseek", "")
        dl = client.delete("/api/system-config/settings/ai.provider", headers=H)
        check("DELETE SystemSetting", dl.status_code == 200, f"got {dl.status_code}")

        # 模型 profile
        mp = client.put("/api/system-config/models", headers=H,
                        json={"name": "tester-llm", "base_url": "https://api.example.com/v1",
                              "model": "gpt-x", "api_key": "sk-test-1234567890", "enabled": True})
        check("PUT 模型 profile", mp.status_code == 200, f"got {mp.status_code} {mp.text[:120]}")
        ml = client.get("/api/system-config/models", headers=H)
        prof = next((x for x in ml.json().get("items", []) if x.get("name") == "tester-llm"), None)
        check("GET 模型 profile 已落库", prof is not None, "")
        check("api_key 脱敏不回明文", prof is not None and prof.get("api_key") is None
             and prof.get("api_key_masked", "").startswith("sk-t"),
              f"masked={prof.get('api_key_masked') if prof else None}")

        # 连接测试：无 key 配置 / 不可达都应结构化失败而非 500
        t = client.post("/api/system-config/models/tester-llm/test", headers=H)
        check("连接测试结构化返回(非500)", t.status_code == 200 and "ok" in t.json(),
              f"got {t.status_code} {t.text[:120]}")
        md = client.delete("/api/system-config/models/tester-llm", headers=H)
        check("DELETE 模型 profile", md.status_code == 200, "")

        # env-probe 结构化、不崩
        ep = client.get("/api/system-config/env-probe", headers=H)
        check("env-probe 200 且结构化", ep.status_code == 200 and
             {"chromedriver", "playwright", "chromium"} <= set(ep.json().keys()),
              f"got {ep.status_code} {list(ep.json().keys()) if ep.status_code==200 else ep.text[:120]}")

        # ---------- 3) 多人评审 ----------
        with SessionLocal() as db:
            project = m.Project(name="ENTERPRISE-REVIEW")
            db.add(project); db.flush()
            case = m.TestCase(project_id=project.id, title="ENTERPRISE-COMMENT",
                              case_type="functional", status="draft")
            db.add(case); db.commit()
            review_case_id = case.id
        tpls = client.get("/api/review-comments/templates", headers=H)
        check("模板列表含 3 个", tpls.status_code == 200 and len(tpls.json().get("items", [])) == 3,
              f"got {tpls.status_code}")

        c1 = client.post("/api/review-comments", headers=H,
                        json={"case_id": review_case_id, "case_type": "functional", "content": "主流程覆盖不完整，补一条异常分支"})
        check("发表顶级评论 201", c1.status_code == 201, f"got {c1.status_code} {c1.text[:120]}")
        top_id = c1.json().get("id")

        c2 = client.post("/api/review-comments", headers=H,
                        json={"case_id": review_case_id, "case_type": "functional", "parent_id": top_id,
                              "content": "已补充，见 commit a1b2c3"})
        check("回复评论(parent_id) 201", c2.status_code == 201, f"got {c2.status_code}")

        # 带模板无正文 → 自动生成检查项
        c3 = client.post("/api/review-comments", headers=H,
                        json={"case_id": review_case_id, "case_type": "functional", "template_type": "functional"})
        check("模板自动生成检查项", c3.status_code == 201 and "评审检查项" in c3.json().get("content", ""),
              f"got {c3.status_code}")

        lstc = client.get(f"/api/review-comments?case_id={review_case_id}&case_type=functional", headers=H)
        tree = lstc.json().get("tree", [])
        check("评论树含 2 个根", len(tree) == 2, f"roots={len(tree)}")
        top_node = next((x for x in tree if x["id"] == top_id), None)
        check("根评论下挂有回复", top_node is not None and len(top_node.get("replies", [])) == 1,
              f"replies={len(top_node.get('replies', [])) if top_node else 0}")

        # 越权回复不存在父评论 → 422
        bad = client.post("/api/review-comments", headers=H,
                         json={"case_id": review_case_id, "case_type": "functional", "parent_id": 999999, "content": "x"})
        check("回复不存在父评论被拒(422)", bad.status_code == 422, f"got {bad.status_code}")

    print("=" * 60)
    print(f"通过 {_PASS} / 失败 {_FAIL}")
    print(f"临时库: {_TMP_DIR}")
    print("结果: " + ("全绿 ✅" if _FAIL == 0 else "存在失败 ❌"))
    return 0 if _FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
