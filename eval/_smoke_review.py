# -*- coding: utf-8 -*-
"""_smoke_review.py —— #9 前置冒烟（只读探测，不修改服务文件）。
容器内：docker exec -w /app yanji_agent_api python eval_bench/_smoke_review.py
目的：在 A 并行改造期间确认当前运行后端 /chat 的审核行为（legacy 内存两阶段 vs interrupt 混合态）。
"""
import json
import time
import requests

BASE = "http://localhost:8000"


def chat(payload, timeout=240):
    full = ""
    events = []
    t0 = time.time()
    err = None
    try:
        with requests.post(f"{BASE}/chat", json=payload, stream=True, timeout=timeout) as r:
            print(f"  HTTP {r.status_code} ct={r.headers.get('content-type')}")
            for line in r.iter_lines():
                if not line:
                    continue
                s = line.decode("utf-8", errors="replace")
                if not s.startswith("data: "):
                    continue
                try:
                    d = json.loads(s[6:])
                except Exception:
                    continue
                events.append(d)
                if d.get("heartbeat"):
                    continue
                if d.get("content") == "[DONE]":
                    break
                full += d.get("content", "")
    except Exception as e:
        err = repr(e)
    return full, events, round(time.time() - t0, 2), err


def show(name, payload):
    print(f"\n===== {name} =====")
    print("payload:", json.dumps(payload, ensure_ascii=False)[:300])
    full, events, dt, err = chat(payload)
    print(f"elapsed={dt}s err={err}")
    print(f"answer_len={len(full)} answer_head={full[:300]!r}")
    for d in events:
        if d.get("heartbeat"):
            continue
        keys = {k: v for k, v in d.items() if k != "content"}
        if d.get("review_required") or d.get("review_invalid") or d.get("content") == "[DONE]":
            print("EVENT:", json.dumps(keys, ensure_ascii=False)[:800])
        elif d.get("content"):
            pass
    return full, events


if __name__ == "__main__":
    try:
        cap = requests.get(f"{BASE}/config/capabilities", timeout=10).json()
        print("CAPABILITIES:", json.dumps(cap, ensure_ascii=False))
    except Exception as e:
        print("CAPABILITIES_ERROR:", repr(e))
    q_long = "帮我规划从延吉到长春的自驾路线"
    sid = "smoke-review-20261217-1010"
    f1, e1 = show("STAGE1 长途自驾(延吉->长春)", {
        "session_id": sid, "query": q_long, "user_memory": {}, "history": []
    })
    rid = None
    for d in e1:
        if d.get("review_required") and d.get("review_id"):
            rid = d["review_id"]
            print("REVIEW_CARD:", json.dumps(d.get("review"), ensure_ascii=False)[:900])
    if rid:
        show("STAGE2 approved=True", {
            "session_id": sid, "query": q_long, "user_memory": {}, "history": [],
            "review_id": rid, "approved": True
        })
    show("INVALID review_id", {
        "session_id": sid, "query": q_long, "user_memory": {}, "history": [],
        "review_id": "deadbeefdeadbeefdeadbeefdeadbeef", "approved": True
    })
    show("SHORT 短途(延吉西站)", {
        "session_id": sid, "query": "从延吉到延吉西站打车大概多久", "user_memory": {}, "history": []
    })
    print("\nSMOKE DONE")
