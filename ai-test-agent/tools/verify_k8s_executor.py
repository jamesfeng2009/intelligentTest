"""P2-1 k8s 容器执行器框架版验证。

用法：python3 tools/verify_k8s_executor.py
覆盖：
  A. LocalProcessExecutor 分发：安全脚本真跑通，submit/status/logs 三件套闭环
  B. K8sJobExecutor 渲染：yaml.safe_load 通过，且含 containers / activeDeadlineSeconds /
     emptyDir / securityContext 等关键字段
  C. 未配集群 → simulated（本环境无 KUBECONFIG / ~/.kube/config，必为 simulated）
  D. 参数转义防注入：恶意 image/namespace/env 名 / 资源量 → 拒绝；
     脚本内含 shell 元字符 → 只作结构化标量注入，不新增清单键、不破坏 YAML
退出码 0 = 全部通过。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT))

FAILED: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    mark = "OK " if cond else "FAIL"
    print(f"[{mark}] {name}" + (f" — {detail}" if detail else ""))
    if not cond:
        FAILED.append(name)


def main() -> None:
    import yaml

    from web.executors import (ExecutorError, K8sJobExecutor, LocalProcessExecutor,
                               build_executors)

    # ---------- A. LocalProcessExecutor 分发 ----------
    print("\n[A] LocalProcessExecutor 三件套闭环")
    local = LocalProcessExecutor()
    rid = local.submit("print('hello-local-executor', 6*7)\n", {"timeout": 5})
    check("submit 返回 run_id", rid.startswith("local-"), rid)
    st = local.status(rid)
    check("status status==ok", st["status"] == "ok", str(st))
    lg = local.logs(rid)
    check("logs stdout 含 42", "hello-local-executor 42" in lg["stdout"], lg["stdout"].strip())
    check("logs 结构含 stdout/stderr", "stdout" in lg and "stderr" in lg)
    # 浏览器回放分支：优先走真实 playwright_runner（P0-4），否则 simulated 桩
    rid2 = local.submit("", {"mode": "browser_replay", "case_steps": [{"action": "goto"}]})
    st2 = local.status(rid2)
    check("browser_replay 分发结构化",
          st2["run_id"] == rid2 and st2["driver"] == "local"
          and st2["status"] in {"ok", "passed", "failed", "timeout", "simulated", "skipped",
                                "degraded", "error", "blocked"},
          str(st2))

    # ---------- B. K8sJobExecutor 渲染 ----------
    print("\n[B] K8sJobExecutor 渲染合法性")
    k8s = K8sJobExecutor()
    script = "print('in-container')\n"
    run_cfg = {"image": "myreg/ai-test/ui-runner:v1", "namespace": "ai-test-workers",
               "cpu": "500m", "memory": "512Mi", "activeDeadlineSeconds": 300,
               "env": {"BASE_URL": "https://test.example.com"}}
    manifest = k8s.render_job(script, run_cfg)
    yaml_text = k8s.render_yaml(script, run_cfg)

    # 模板静态样例也能 safe_load
    tmpl = (_ROOT / "k8s" / "examples" / "ui-job-template.yaml").read_text(encoding="utf-8")
    check("模板 yaml.safe_load 通过", isinstance(yaml.safe_load(tmpl), dict))

    parsed = yaml.safe_load(yaml_text)
    check("渲染结果 yaml.safe_load 通过", isinstance(parsed, dict))
    check("kind==Job / apiVersion batch/v1",
          parsed.get("kind") == "Job" and parsed.get("apiVersion") == "batch/v1")
    spec = parsed["spec"]["template"]["spec"]
    check("含 containers", isinstance(spec.get("containers"), list) and len(spec["containers"]) >= 1)
    check("containers[0].image 正确", spec["containers"][0]["image"] == "myreg/ai-test/ui-runner:v1")
    check("含 activeDeadlineSeconds", parsed["spec"].get("activeDeadlineSeconds") == 300)
    check("含 emptyDir 卷", any("emptyDir" in v for v in spec.get("volumes", [])))
    check("含 resources limits",
          "limits" in spec["containers"][0].get("resources", {}))
    check("env 注入 BASE_URL",
          any(e.get("name") == "BASE_URL" for e in spec["containers"][0]["env"]))
    check("脚本经 JOB_SCRIPT 注入",
          any(e.get("name") == "JOB_SCRIPT" for e in spec["containers"][0]["env"]))
    check("安全边界 runAsNonRoot", spec.get("securityContext", {}).get("runAsNonRoot") is True)
    check("不挂 SA", spec.get("automountServiceAccountToken") is False)

    # ---------- C. 未配集群 → simulated ----------
    print("\n[C] 未配集群 → simulated")
    # 确保本验证环境确实没有 kubeconfig
    assert not os.environ.get("KUBECONFIG"), "验证环境不应预置 KUBECONFIG"
    rid3 = k8s.submit(script, run_cfg)
    st3 = k8s.status(rid3)
    check("未配集群返回 simulated", st3["status"] == "simulated", st3.get("note", ""))
    check("note 提示未配/不真 apply", "simulated" in st3["status"] and st3["todo"])
    check("submit 不真 apply（manifest 仍在记录里，无真实 Job uid）",
          "job_name" in st3 and "uid" not in st3)

    # ---------- D. 参数转义防注入 ----------
    print("\n[D] 参数转义防注入")
    base_ok = {"image": "reg/ai-test/ui-runner:v1", "namespace": "workers",
               "cpu": "500m", "memory": "512Mi"}
    evil_cases = [
        ("image 注入分号", {"image": "reg/img:v1; rm -rf /"}),
        ("image 引号", {"image": 'reg/img:v1"; echo pwned; "'}),
        ("namespace 大写/越界", {"namespace": "Default; kubectl get ns"}),
        ("namespace 含斜杠", {"namespace": "a/b"}),
        ("namespace 含美元", {"namespace": "evil$"}),
        ("env 名含空格分号", {"env": {"EVIL KEY;": "x"}}),
        ("env 名命令替换", {"env": {"$(whoami)": "x"}}),
        ("env 名带点", {"env": {"a.b": "x"}}),
        ("资源量注入", {"memory": "512Mi; curl evil"}),
        ("资源量带分号", {"cpu": "100m | cat /etc/passwd"}),
        ("activeDeadlineSeconds 非正", {"activeDeadlineSeconds": -1}),
    ]
    for label, cfg in evil_cases:
        merged = {**base_ok, **cfg}
        try:
            k8s.render_job("x=1\n", merged)
            check(f"{label} → 拒绝", False, "未抛错（被放行了）")
        except ExecutorError as e:
            check(f"{label} → 拒绝", e.status == "invalid_input", str(e)[:80])

    # 脚本含 shell/YAML 元字符：必须作为标量安全注入，不得新增键
    nasty_script = "print('a\"b'); import os; os.system('id')  # }\n  injected_key: pwned\n"
    m = k8s.render_job(nasty_script, run_cfg)
    parsed_n = yaml.safe_load(k8s.render_yaml(nasty_script, run_cfg))
    env_items = parsed_n["spec"]["template"]["spec"]["containers"][0]["env"]
    js = next(e["value"] for e in env_items if e["name"] == "JOB_SCRIPT")
    check("脚本原样进 JOB_SCRIPT 标量", "injected_key: pwned" in js)
    check("脚本未新增顶层/清单键（manifest 键集合不变）",
          set(parsed_n.keys()) == {"apiVersion", "kind", "metadata", "spec"}
          and "injected_key" not in parsed_n)
    check("manifest 无 command 字段（不拼 shell）",
          "command" not in parsed_n["spec"]["template"]["spec"]["containers"][0])

    # 注册表自描述
    print("\n[E] 注册表自描述")
    ex = build_executors()
    check("注册表含 local/k8s", set(ex) == {"local", "k8s"}, str(sorted(ex)))
    check("两者都标 framework", all(d.describe()["framework"] for d in ex.values()))

    print("\n" + ("=== K8S EXECUTOR VERIFY PASSED ===" if not FAILED
                   else f"=== {len(FAILED)} FAILED: {FAILED} ==="))
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
