# -*- coding: utf-8 -*-
"""#P1 跨实例中断恢复验证（不是单元测试，是一个可重复执行的冒烟脚本）。

要验证的事：**中断状态不再绑死某个进程**。
  A 实例收到"延吉→长春自驾"→ 触发人工审核 → 状态写进 PostgreSQL checkpoint；
  B 实例（另一个容器/进程，只共享 PG 与挂载卷）用同一 session_id + review_id
  续跑 → 能读到同样的断点并输出最终答案。

用法（在任意一个 API 容器里跑，因为要访问容器网络内的两个实例）：
  python /app/demo/test_multi_instance.py run \
      --a http://api:8000 --b http://api_b:8000

判据：
  PASS a) A 实例返回 review_required 且带 review_id
  PASS b) B 实例续跑返回非空答案、resume_source 属于 interrupt 系
  PASS c) B 实例的 /reviews/audit 能看到该 review_id 的审计记录
"""
import argparse
import json
import sys
import time
import urllib.request

Q = "帮我规划从延吉到长春的自驾路线"


def _post_sse(base, payload, timeout=240):
    req = urllib.request.Request(
        base.rstrip("/") + "/chat",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"},
    )
    text_parts, events, done = [], [], {}
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        ev = ""
        for raw in resp:
            line = raw.decode("utf-8", "ignore").rstrip("\n")
            if line.startswith("event: "):
                ev = line[len("event: "):].strip()
                continue
            if not line.startswith("data: "):
                continue
            data = json.loads(line[len("data: "):])
            if data.get("content") == "[DONE]":
                done = data
                break
            if data.get("content"):
                text_parts.append(data["content"])
            if ev or data.get("review_required") or data.get("review_id"):
                events.append({"event": ev, **data})
                ev = ""
    return "".join(text_parts), events, done


def _get(base, path):
    with urllib.request.urlopen(base.rstrip("/") + path, timeout=30) as resp:
        return json.loads(resp.read().decode("utf-8"))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run"])
    ap.add_argument("--a", default="http://127.0.0.1:8000")
    ap.add_argument("--b", default="http://127.0.0.1:8000")
    args = ap.parse_args()

    sid = "mi-%d" % int(time.time())
    results = []

    print(f"① A 实例触发审核：{args.a}  session={sid}")
    text_a, events_a, done_a = _post_sse(args.a, {
        "session_id": sid, "query": Q, "user_memory": {}, "history": [],
    })
    review = next((e for e in events_a if e.get("review_id")), {})
    rid = review.get("review_id") or done_a.get("review_id") or ""
    ok_a = bool(rid)
    results.append(("a) A 实例返回 review_id", ok_a, "rid=%s answer=%r" % (rid, text_a[:40])))

    if not ok_a:
        _report(results)
        return 1

    print(f"② B 实例续跑：{args.b}  review_id={rid}")
    text_b, events_b, done_b = _post_sse(args.b, {
        "session_id": sid, "query": Q, "user_memory": {}, "history": [],
        "review_id": rid, "approved": True,
    })
    resume_source = done_b.get("resume_source") or ""
    ok_b = bool(text_b.strip()) and resume_source.startswith("interrupt") or resume_source == "resolved"
    # 允许 resolved（PG 断点被 B 读到并已消费后的正常来源标记）
    ok_b = bool(text_b.strip()) and (resume_source.startswith("interrupt") or resume_source == "resolved")
    results.append(("b) B 实例续跑拿到答案", ok_b,
                    "len=%d resume_source=%s" % (len(text_b), resume_source or "-")))

    print("③ B 实例审计可见")
    try:
        audit = _get(args.b, "/reviews/audit?limit=50")
        hit = [a for a in audit.get("audit", []) if a.get("review_id") == rid]
    except Exception as e:  # noqa: BLE001
        hit = []
        print(f"   （审计查询失败：{e}）")
    results.append(("c) 审计记录含该 review_id", bool(hit), "rows=%d" % len(hit)))

    return _report(results)


def _report(results):
    print("\n" + "-" * 72)
    for name, ok, detail in results:
        print(("[PASS] " if ok else "[FAIL] ") + name + " | " + detail)
    passed = sum(1 for _, ok, _ in results if ok)
    print("-" * 72)
    print(f"汇总：PASS={passed}  FAIL={len(results) - passed}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
