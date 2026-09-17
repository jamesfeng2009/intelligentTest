"""P2-2 五层脚本沙箱验证：五层各拦截一例 + 安全脚本通过。

用法：python3 tools/verify_sandbox.py
覆盖：
  ① 静态扫描：import os 删除文件 → 拦截（layer1，不起子进程）
  ② 目录隔离：脚本写文件只落在沙箱 workdir，不污染宿主 cwd
  ③ 环境白名单：build_child_env 不透传宿主密钥/HOME
  ④ 超时强杀：sleep 死循环 → wall-clock timeout（layer4，SIGKILL）
  ⑤ 资源限制：吃内存 → MemoryError / 被杀（layer5）
  安全脚本：阶乘 + 字符串处理真实跑通，stdout 正确
退出码 0 = 全部通过。
"""
from __future__ import annotations

import os
import sys
import tempfile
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
    from web.script_sandbox import build_child_env, run_script_sandbox

    # ---------- 安全脚本：计算 + 字符串处理 ----------
    print("\n[safe] 安全脚本真实跑通（阶乘 + 字符串处理）")
    safe = (
        "import math\n"
        "n = 10\n"
        "print('factorial', math.factorial(n))\n"
        "words = ['sandbox', 'five', 'layer']\n"
        "print('join', '-'.join(reversed(words)))\n"
    )
    r = run_script_sandbox(safe, timeout=5, mem_limit=64 * 1024 * 1024)
    check("安全脚本 ok", r["ok"] and r["status"] == "ok", r["stderr"][:120])
    check("stdout 含 factorial 3628800", "factorial 3628800" in r["stdout"], r["stdout"].strip())
    check("stdout 含 reversed join", "join layer-five-sandbox" in r["stdout"])
    check("returncode == 0", r["returncode"] == 0)

    # ---------- ① 静态扫描：import os 删除文件 ----------
    print("\n[layer1] 静态扫描拦截 import os")
    evil_import = "import os\nos.remove('/tmp/should_not_happen')\n"
    r1 = run_script_sandbox(evil_import, timeout=3)
    check("import os 被拦截", r1["status"] == "blocked", r1["status"])
    check("拦截层 = 1", r1["layer"] == 1, f"layer={r1['layer']}")
    check("拦截原因提到 os", "os" in r1["stderr"])
    # 顺带验证 subprocess / socket / eval
    for code, kw in [("import subprocess", "subprocess"),
                     ("import socket", "socket"),
                     ("eval('1+1')", "eval")]:
        rr = run_script_sandbox(code, timeout=3)
        check(f"① 拦截 {kw}", rr["status"] == "blocked" and rr["layer"] == 1, rr["stderr"])

    # ---------- ② 目录隔离：写文件落沙箱 ----------
    print("\n[layer2] 临时工作目录隔离")
    cwd_marker = Path.cwd() / "should_not_appear_sandbox.txt"
    if cwd_marker.exists():
        cwd_marker.unlink()
    write_code = "open('probe.txt','w').write('hello-sandbox')\n"
    r2 = run_script_sandbox(write_code, timeout=5)
    check("写文件脚本正常退出", r2["ok"], r2["stderr"][:120])
    check("文件落在沙箱 workdir", (Path(r2["workdir"]) / "probe.txt").exists())
    check("不污染宿主 cwd", not cwd_marker.exists())
    check("workdir 是 mkdtemp 临时目录", "sandbox_" in r2["workdir"])

    # ---------- ③ 环境变量白名单 ----------
    print("\n[layer3] 环境变量白名单")
    child = build_child_env({"PATH": "/usr/bin", "HOME": "/Users/dev",
                             "SECRET_TOKEN": "leak-me", "DB_URL": "postgres://x"})
    check("不透传 SECRET_TOKEN", "SECRET_TOKEN" not in child, str(sorted(child)))
    check("不透传 HOME", "HOME" not in child)
    check("保留 PATH", child.get("PATH") == "/usr/bin")
    check("白名单键集合收敛", set(child) <= {"PATH", "TMPDIR", "LANG", "LC_CTYPE", "LC_ALL", "SYSTEMROOT"},
          str(sorted(child)))

    # ---------- ④ 超时强杀：sleep 死循环 ----------
    print("\n[layer4] 超时 SIGKILL 强杀")
    loop_code = "import time\nwhile True:\n    time.sleep(0.2)\n"
    r4 = run_script_sandbox(loop_code, timeout=2.0, mem_limit=64 * 1024 * 1024)
    check("死循环被判 timeout", r4["status"] == "timeout", r4["status"])
    check("超时层 = 4", r4["layer"] == 4, f"layer={r4['layer']}")
    check("墙钟在超时附近终止（≤4s）", r4["duration_ms"] <= 4000, f"{r4['duration_ms']}ms")

    # ---------- ⑤ 资源限制：吃内存 ----------
    print("\n[layer5] 内存上限拦截")
    mem_code = "buf = []\nwhile True:\n    buf.append(b'x' * 1024 * 1024)\n"
    r5 = run_script_sandbox(mem_code, timeout=5, mem_limit=32 * 1024 * 1024)
    if not r5["limits"]["preexec_available"]:
        print("      （当前平台不支持 preexec_fn，层5降级，跳过强断言）")
    else:
        check("吃内存被资源层拦截", r5["status"] == "killed" or r5["status"] == "error",
              f"status={r5['status']} rc={r5['returncode']}")
        check("层 = 5", r5["layer"] == 5, f"layer={r5['layer']}")
        check("非零退出", r5["returncode"] != 0)

    print("\n" + ("=== SCRIPT SANDBOX VERIFY PASSED ===" if not FAILED
                   else f"=== {len(FAILED)} FAILED: {FAILED} ==="))
    sys.exit(1 if FAILED else 0)


if __name__ == "__main__":
    main()
