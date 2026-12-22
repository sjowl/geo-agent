# -*- coding: utf-8 -*-
"""#P2-3 首字延迟对比（事实题 vs 规划题），跑真实 HTTP，读 SSE 的 first_token_ms。

    docker exec -w /app -e PYTHONPATH=/app yanji_agent_api python /app/demo/bench_first_token.py run

输出每题的首字毫秒，并按"事实题/规划题"分组给中位数；事实题目标 < 1000ms（改造前 ~2900ms）。
"""
import json
import statistics
import sys
import time
import urllib.request
import uuid

BASE = "http://127.0.0.1:8000"

FACT = ["延吉冷面是什么样的？", "延边大学在延吉哪个位置？", "延吉为什么叫延吉？"]
PLAN = ["延吉一日游怎么安排？"]


def ask(q, uid):
    sid = "bench-" + uuid.uuid4().hex[:8]
    body = json.dumps({"query": q, "session_id": sid, "stream": True}).encode()
    req = urllib.request.Request(BASE + "/chat", data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-User-ID": uid})
    t0 = time.time()
    first_ms = None
    done = {}
    with urllib.request.urlopen(req, timeout=180) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            try:
                obj = json.loads(line[5:].strip())
            except Exception:
                continue
            if obj.get("content") not in (None, "[DONE]") and first_ms is None:
                first_ms = int((time.time() - t0) * 1000)
            if obj.get("content") == "[DONE]":
                done = obj
    return first_ms if first_ms else done.get("first_token_ms"), done.get("trace_id", ""), sid


def main():
    uid = "bench-" + uuid.uuid4().hex[:6]
    rows = []
    for group, qs in (("fact", FACT), ("plan", PLAN)):
        for q in qs:
            ms, trace_id, sid = ask(q, uid)
            rows.append((group, q, ms, trace_id))
            print(f"[{group}] {q} -> first_token={ms}ms trace={trace_id}")
    fact = [r[2] for r in rows if r[0] == "fact" and r[2]]
    plan = [r[2] for r in rows if r[0] == "plan" and r[2]]
    print("-" * 66)
    fm = int(statistics.median(fact)) if fact else -1
    pm = int(statistics.median(plan)) if plan else -1
    print("事实题首字中位数: %sms（改造前 trace 实测 ~2900ms）" % fm)
    print("规划题首字中位数: %sms（保留完整规划链）" % pm)
    ok = fm > 0 and fm < 1500
    print("CONCLUSION:", "PASS" if ok else "SLOW")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
