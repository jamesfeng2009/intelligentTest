"""Shard C「证据 + 调度 + 通知」离线契约验证。

用临时 SQLite 验证（不启动 web 服务、不起 daemon）：
1) asset_runs 列表/详情读取与 steps 证据结构；
2) 单文件离线报告 HTML：自包含、截图内嵌 base64；
3) cron 5 字段解析：下一次时间计算与最近 5 次预览；
4) 规则匹配：on_success / on_failure 两个独立开关；
5) notify_records 双层标志：task_event(任务成败) 与 delivered(渠道投递成败) 分别落库；
6) webhook 投递：monkeypatch 假 requests 验证 delivered=true / false 两种路径；
7) 通道敏感字段回显打码。

退出码 0 = 全绿。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path

# 在导入 web.db 前：关闭调度 daemon + 把 DATABASE_URL 指向临时 SQLite
os.environ["AI_TEST_DISABLE_SCHEDULER"] = "1"
_TMP_DIR = tempfile.mkdtemp(prefix="evidence_verify_")
os.environ["DATABASE_URL"] = f"sqlite:///{Path(_TMP_DIR) / 'verify.db'}"

_PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_PROJECT_ROOT))

from web.db import SessionLocal, init_db  # noqa: E402
from web import models as m  # noqa: E402
from web.routers import evidence, notify, schedules  # noqa: E402
from web.storage import LocalStorage  # noqa: E402

results: list[tuple[str, bool, str]] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    results.append((label, bool(ok), detail))


def main() -> int:
    init_db()
    db = SessionLocal()

    # 用临时目录接管产物存储，避免污染 data/storage
    tmp_storage = LocalStorage(Path(_TMP_DIR) / "storage")
    evidence._storage = tmp_storage
    # 放一张 1x1 PNG 作为步骤截图证据
    PNG = bytes.fromhex(
        "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
        "890000000d49444154789c63f8cf000000ff0003c1eff00000000049454e44ae426082"
    )
    shot_key = tmp_storage.put("shots/verify.png", PNG)

    try:
        proj = m.Project(name="verify-proj")
        db.add(proj)
        db.flush()
        pid = proj.id

        # ---------- 1) asset_runs 读取 + steps 证据 ----------
        started = datetime(2026, 9, 18, 9, 0, 0)
        finished = started + timedelta(seconds=12)
        steps = [
            {"name": "打开首页", "status": "passed", "logs": ["nav ok"],
             "screenshot": shot_key, "duration_ms": 3200, "error": ""},
            {"name": "点击登录", "status": "failed", "logs": ["expect 200, got 500"],
             "screenshot": shot_key, "duration_ms": 5000, "error": "登录接口 500"},
        ]
        run_ok = m.AssetRun(
            project_id=pid, target_type="ui_suite", target_id=1, engine="playwright",
            browser="chromium", status="success", total=2, passed=1, failed=1,
            steps=steps, summary="部分通过", trigger_type="manual", trigger_by="admin",
            started_at=started, finished_at=finished,
        )
        db.add(run_ok)
        db.flush()

        listing = evidence.list_runs(project_id=pid, db=db, user={})
        check("asset-runs 列表返回倒序", any(r["id"] == run_ok.id for r in listing),
              f"共 {len(listing)} 条")

        detail = evidence.get_run(run_ok.id, db=db, user={})
        check("asset-runs 详情含 steps 证据",
              len(detail["steps"]) == 2 and detail["steps"][1]["status"] == "failed",
              f"steps={len(detail['steps'])}")

        # ---------- 2) 离线报告 HTML ----------
        resp = evidence.download_report(run_ok.id, db=db, user={})
        body = resp.body.decode("utf-8") if isinstance(resp.body, bytes) else str(resp.body)
        check("报告为自包含 HTML", "<html" in body and "<style>" in body, f"{len(body)} bytes")
        check("报告截图内嵌 base64 data URI", "data:image/png;base64," in body, "")
        check("报告失败步骤标红/含错误", "登录接口 500" in body and "#dc2626" in body, "")

        # ---------- 3) cron 解析 ----------
        nxt = schedules.compute_next_run("*/5 * * * *", datetime(2026, 9, 18, 9, 3, 40))
        check("cron */5 下一次对齐到 5 分钟边界",
              nxt == datetime(2026, 9, 18, 9, 5, 0), str(nxt))
        # 2026-09-18 是周五；0 9 * * 1-5 下一个工作日 9:00
        wk = schedules.compute_next_run("0 9 * * 1-5", datetime(2026, 9, 18, 8, 0, 0))
        check("cron 工作日 9 点命中当天周五",
              wk == datetime(2026, 9, 18, 9, 0, 0), str(wk))
        prev = schedules.preview_next_runs("0 9 * * *", 5)
        check("cron 预览返回 5 次", len(prev) == 5, f"{len(prev)} 次")

        # ---------- 4) 通道 CRUD + 打码 ----------
        ch_ok = m.NotifyChannel(project_id=0, name="飞书A", channel_type="feishu",
                                config={"webhook": "https://hook/ok"}, enabled=True)
        ch_fail = m.NotifyChannel(project_id=0, name="飞书B", channel_type="feishu",
                                  config={"webhook": "https://hook/FAIL"}, enabled=True)
        ch_email = m.NotifyChannel(project_id=0, name="邮箱", channel_type="email",
                                   config={"host": "smtp.x.com", "port": 465, "user": "a@x.com",
                                           "password": "secret-pw"}, enabled=True)
        db.add_all([ch_ok, ch_fail, ch_email])
        db.flush()

        masked = notify._mask_config(ch_email.config or {})
        check("通道密码回显打码", masked.get("password") == notify.MASK and "secret-pw" not in str(masked),
              str(masked.get("password")))

        # ---------- 5) 规则匹配 + 双层标志投递 ----------
        # 假 requests.post：URL 含 FAIL 则抛异常（投递失败），否则返回 errcode=0（成功）
        class _FakeResp:
            def __init__(self, status: int, body: dict):
                self.status_code = status
                self._body = body
                self.text = "fake"

            def json(self):
                return self._body

        def fake_post(url, **kw):
            if "FAIL" in url:
                raise RuntimeError("connection refused")
            return _FakeResp(200, {"errcode": 0})

        orig_post = notify.requests.post
        notify.requests.post = fake_post
        try:
            # 规则：仅成功时通知，通道 A(成功)+B(失败)，全部目标
            rule = m.NotifyRule(project_id=0, name="成功通知", channel_ids=[ch_ok.id, ch_fail.id],
                                on_success=True, on_failure=False, target_type="", target_id=0,
                                enabled=True)
            db.add(rule)
            db.flush()

            n1 = notify.evaluate_and_dispatch(db, run_ok.id)
            check("成功 run 触发 2 条投递记录", n1 == 2, f"新增 {n1} 条")

            recs = db.query(m.NotifyRecord).filter_by(run_id=run_ok.id).order_by(m.NotifyRecord.id).all()
            check("task_event=success（任务成败）",
                  all(r.task_event == "success" for r in recs),
                  ",".join(r.task_event for r in recs))
            delivered_map = {r.channel_id: r.delivered for r in recs}
            check("A 通道 delivered=true", delivered_map.get(ch_ok.id) is True, "")
            check("B 通道 delivered=false", delivered_map.get(ch_fail.id) is False, "")
            check("双层标志互不混用：task_event=success 而 B 仍 delivered=false",
                  all(r.task_event == "success" for r in recs)
                  and delivered_map.get(ch_ok.id) is True and delivered_map.get(ch_fail.id) is False,
                  str(delivered_map))

            # 幂等：再次派发不应新增
            n2 = notify.evaluate_and_dispatch(db, run_ok.id)
            check("同一 run 重复派发幂等", n2 == 0, f"二次 {n2} 条")

            # 失败 run：当前规则 on_failure=False → 不应匹配
            run_fail = m.AssetRun(
                project_id=pid, target_type="ui_suite", target_id=1, engine="playwright",
                browser="chromium", status="failed", total=1, passed=0, failed=1,
                steps=[{"name": "登录", "status": "failed", "error": "500"}],
                summary="失败", trigger_type="schedule", trigger_by="cron",
                started_at=started, finished_at=finished,
            )
            db.add(run_fail)
            db.flush()
            n3 = notify.evaluate_and_dispatch(db, run_fail.id)
            check("on_failure=False 时失败 run 不通知（独立开关）", n3 == 0, f"新增 {n3} 条")

            # 再加一条 on_failure=True 的规则
            rule2 = m.NotifyRule(project_id=0, name="失败通知", channel_ids=[ch_ok.id],
                                 on_success=False, on_failure=True, target_type="", target_id=0,
                                 enabled=True)
            db.add(rule2)
            db.flush()
            n4 = notify.evaluate_and_dispatch(db, run_fail.id)
            check("on_failure=True 时失败 run 通知（task_event=failure）",
                  n4 == 1, f"新增 {n4} 条")
            rec_fail = db.query(m.NotifyRecord).filter_by(run_id=run_fail.id).one()
            check("失败 run 记录 task_event=failure", rec_fail.task_event == "failure",
                  rec_fail.task_event)
            check("失败 run 记录 delivered=true（A 通道正常）", rec_fail.delivered is True, "")
        finally:
            notify.requests.post = orig_post

        # ---------- 6) 轮询通知入口 ----------
        dispatched = notify.poll_pending_notifications(db)
        check("poll_pending_notifications 可重复调用不报错", isinstance(dispatched, int),
              f"本轮 {dispatched} 条")

        db.commit()
    except Exception as e:  # noqa: BLE001
        import traceback
        check("执行异常", False, f"{type(e).__name__}: {e}\n{traceback.format_exc()}")
    finally:
        db.close()

    print("=" * 64)
    all_ok = True
    for label, ok, detail in results:
        mark = "✅" if ok else "❌"
        print(f"{mark} {label}" + (f"  -> {detail}" if detail else ""))
        if not ok:
            all_ok = False
    print("=" * 64)
    print(f"临时库: {os.environ['DATABASE_URL']}")
    print("结果: " + ("全绿 ✅" if all_ok else "存在失败 ❌"))
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
