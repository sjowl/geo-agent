# -*- coding: utf-8 -*-
"""#15a 默认 SQLite 路径回归冒烟包装器（在 yanji_agent_api 容器内运行）。

依次执行：
  1) python /app/demo/test_interrupt.py run      （基线期望 9/9）
  2) python /app/demo/test_persistence.py write  （基线期望 8/8）
  3) python /app/demo/test_persistence.py verify（基线期望 9/9）

捕获每条命令的 returncode/stdout/stderr/耗时，解析 [PASS]/[FAIL] 行计数与
汇总 N/M，组装结构化 JSON 写入 /app/eval_bench/distributed_smoke_sqlite.json，
原始日志写入 /app/eval_bench/distributed_smoke_sqlite.log，随后由宿主 docker cp 回传。

注意：本脚本只做文件级/脚本级回归；现网 uvicorn 未 restart，内存中仍是 #23 前代码。
"""
import subprocess
import json
import time
import os
import re
import sys
import urllib.request
import datetime

TS = datetime.datetime.now().astimezone().isoformat()
CONTAINER = os.environ.get("SMOKE_CONTAINER", "yanji_agent_api")
IMAGE_ID = os.environ.get("SMOKE_IMAGE_ID", "")
OUT_JSON = "/app/eval_bench/distributed_smoke_sqlite.json"
OUT_LOG = "/app/eval_bench/distributed_smoke_sqlite.log"

COMMANDS = [
    {
        "key": "test_interrupt_run",
        "cmd": [sys.executable, "/app/demo/test_interrupt.py", "run"],
        "expected_pass": 9, "expected_fail": 0, "timeout_s": 900,
    },
    {
        "key": "test_persistence_write",
        "cmd": [sys.executable, "/app/demo/test_persistence.py", "write"],
        "expected_pass": 8, "expected_fail": 0, "timeout_s": 300,
    },
    {
        "key": "test_persistence_verify",
        "cmd": [sys.executable, "/app/demo/test_persistence.py", "verify"],
        "expected_pass": 9, "expected_fail": 0, "timeout_s": 300,
    },
]


def main():
    results = []
    log_buf = []
    for c in COMMANDS:
        t0 = time.time()
        timed_out = False
        try:
            p = subprocess.run(
                c["cmd"], cwd="/app", capture_output=True, text=True,
                timeout=c["timeout_s"], encoding="utf-8", errors="replace",
            )
            rc, out, err = p.returncode, p.stdout or "", p.stderr or ""
        except subprocess.TimeoutExpired as e:
            timed_out = True
            rc = -999
            out = e.stdout if isinstance(e.stdout, str) else ""
            err = e.stderr if isinstance(e.stderr, str) else ""
        dur = round(time.time() - t0, 2)
        pass_n = len(re.findall(r"^\[PASS\]", out, re.M))
        fail_n = len(re.findall(r"^\[FAIL\]", out, re.M))
        summary = re.findall(r"(\d+)\s*/\s*(\d+)", out)
        ok = (not timed_out) and rc == 0 and pass_n == c["expected_pass"] and fail_n == c["expected_fail"]
        log_buf.append(
            "===== %s | %s | exit=%s | dur=%ss | pass=%s fail=%s =====\n"
            % (c["key"], " ".join(c["cmd"]), rc, dur, pass_n, fail_n)
        )
        log_buf.append(out)
        if err.strip():
            log_buf.append("\n----- STDERR -----\n" + err)
        results.append({
            "key": c["key"],
            "cmd": c["cmd"],
            "exit_code": rc,
            "duration_s": dur,
            "timed_out": timed_out,
            "parsed_counts": {
                "pass_lines": pass_n,
                "fail_lines": fail_n,
                "summary_matches_tail": summary[-5:],
            },
            "expected": {"pass": c["expected_pass"], "fail": c["expected_fail"]},
            "pass": ok,
            "stdout_tail": out[-4000:],
            "stderr_tail": err[-2000:],
        })

    endpoints = {}
    for path in ["/docs", "/config/capabilities"]:
        try:
            r = urllib.request.urlopen("http://127.0.0.1:8000" + path, timeout=10)
            endpoints[path] = {"status": r.status, "content_type": r.headers.get("content-type")}
        except Exception as e:  # noqa: BLE001
            endpoints[path] = {"error": repr(e)}

    overall = all(r["pass"] for r in results)
    doc = {
        "task": "#15a distributed sqlite smoke",
        "timestamp": TS,
        "container": CONTAINER,
        "image_id": IMAGE_ID,
        "backend_mode": "default SQLite (STATE_BACKEND unset -> sqlite; AUTH_ENABLED unset -> false)",
        "service_restarted_for_23": False,
        "notes": [
            "运行中 uvicorn 进程内存仍是 #23 改动前代码（本轮红线：未 restart）；",
            "demo 脚本经 HTTP 打现网服务，验证默认 SQLite 路径行为不回退；",
            "新代码文件级/进程级验证由 py_compile、容器内导入自检与 --rm 临时容器 TestClient 覆盖，不等于现网服务已加载 #23 代码；",
            "test_persistence write 按脚本自身行为覆盖 /app/state/persist_snapshot.json（基线测试动作，非 memory.json global reset）。",
        ],
        "endpoints": endpoints,
        "commands": results,
        "overall_pass": overall,
        "baseline_expected": {
            "test_interrupt_run": "9/9",
            "test_persistence_write": "8/8",
            "test_persistence_verify": "9/9",
        },
    }
    with open(OUT_JSON, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    with open(OUT_LOG, "w", encoding="utf-8") as f:
        f.write("\n".join(log_buf))
    print("SMOKE_WRAPPER_DONE overall_pass=%s" % overall)
    for r in results:
        print(r["key"], "exit=", r["exit_code"],
              "pass=", r["parsed_counts"]["pass_lines"],
              "fail=", r["parsed_counts"]["fail_lines"], "ok=", r["pass"])


if __name__ == "__main__":
    main()
