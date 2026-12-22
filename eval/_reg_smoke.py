#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""#17 最终全量回归 - 主链路抽测（容器内运行，直连 http://localhost:8000）。

覆盖：
T1 普通对话 SSE 分片 + [DONE]
T2 RAG 景点问答（need_map/map_url/回答内容/事件结构）
T3 审核触发 + approve 续跑（resume_source=interrupt）
T4 记忆 GET /memory + POST /memory/reset(scope=session)
T5 视觉降级 event: vision_unavailable(code=vision_disabled) 后继续纯文本

结果写 /app/eval_bench/reg_smoke_result.json，并打印摘要。
"""
import json
import time
import uuid

import requests

BASE = "http://localhost:8000"
TS = time.strftime("%Y%m%d-%H%M%S")
PREFIX = f"reg-20261217-{TS}-"
PNG_B64 = ("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+M8AAAMBAQDJ/pLvAAAAAElFTkSuQmCC")


def sse_chat(payload, timeout=240):
    t0 = time.time()
    events = []
    chunks = []
    final = None
    review = None
    vision = None
    cur_event = "message"
    http_status = None
    err = None
    try:
        with requests.post(f"{BASE}/chat", json=payload, stream=True, timeout=timeout) as r:
            http_status = r.status_code
            for raw in r.iter_lines():
                if not raw:
                    continue
                line = raw.decode("utf-8", errors="replace")
                if line.startswith("event:"):
                    cur_event = line.split(":", 1)[1].strip()
                    continue
                if not line.startswith("data:"):
                    continue
                s = line[5:].strip()
                try:
                    d = json.loads(s)
                except Exception:
                    continue
                d["_event"] = cur_event
                events.append(d)
                if cur_event == "vision_unavailable":
                    vision = d
                if d.get("review_required") and d.get("review_id"):
                    review = d
                if d.get("content") == "[DONE]":
                    final = d
                elif isinstance(d.get("content"), str):
                    chunks.append(d["content"])
                cur_event = "message"
    except Exception as e:  # noqa: BLE001
        err = f"{type(e).__name__}: {e}"
    dt = time.time() - t0
    return {
        "http_status": http_status,
        "elapsed_s": round(dt, 3),
        "events_count": len(events),
        "event_names": [e.get("_event") for e in events],
        "events": events,
        "content": "".join(chunks),
        "final": final,
        "review": review,
        "vision": vision,
        "error": err,
    }


def brief(obj, limit=1200):
    s = json.dumps(obj, ensure_ascii=False)
    return s[:limit]


def main():
    out = {"run_time_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
           "prefix": PREFIX, "base_url": BASE, "sections": {}}

    # 0) 端点
    try:
        d = requests.get(f"{BASE}/docs", timeout=10)
        out["sections"]["docs"] = {"http_status": d.status_code}
    except Exception as e:
        out["sections"]["docs"] = {"error": str(e)}
    try:
        c = requests.get(f"{BASE}/config/capabilities", timeout=10)
        out["sections"]["capabilities"] = {"http_status": c.status_code, "body": c.json()}
    except Exception as e:
        out["sections"]["capabilities"] = {"error": str(e)}

    # T1 普通对话
    sid1 = PREFIX + "greet"
    r1 = sse_chat({"session_id": sid1, "query": "你好，请用一句话介绍延吉。",
                   "user_memory": {}, "history": []})
    out["sections"]["T1_greeting"] = {
        "session_id": sid1, "http_status": r1["http_status"], "elapsed_s": r1["elapsed_s"],
        "events_count": r1["events_count"], "event_names": r1["event_names"],
        "answer_len": len(r1["content"]), "answer_head": r1["content"][:300],
        "final_keys": sorted(list(r1["final"].keys())) if r1["final"] else None,
        "final": r1["final"], "error": r1["error"],
        "assertions": {
            "http_200": r1["http_status"] == 200,
            "has_content_chunk": len(r1["content"]) > 0,
            "has_done": bool(r1["final"] and r1["final"].get("content") == "[DONE]"),
        },
    }

    # T2 RAG 景点问答
    sid2 = PREFIX + "rag"
    r2 = sse_chat({"session_id": sid2, "query": "延吉有哪些值得去的景点？请推荐几个。",
                   "user_memory": {}, "history": []})
    final2 = r2["final"] or {}
    out["sections"]["T2_rag"] = {
        "session_id": sid2, "http_status": r2["http_status"], "elapsed_s": r2["elapsed_s"],
        "events_count": r2["events_count"], "event_names": r2["event_names"],
        "answer_len": len(r2["content"]), "answer_head": r2["content"][:500],
        "final_need_map": final2.get("need_map"), "final_map_url": final2.get("map_url"),
        "final_keys": sorted(list(final2.keys())),
        "event_data_keys": sorted({k for e in r2["events"] for k in e.keys()}),
        "error": r2["error"],
        "assertions": {
            "http_200": r2["http_status"] == 200,
            "has_answer": len(r2["content"]) > 20,
            "has_done": final2.get("content") == "[DONE]",
            "map_or_answer": bool(final2.get("need_map") or final2.get("map_url") or len(r2["content"]) > 20),
        },
    }

    # T3 审核触发 + approve
    sid3 = PREFIX + "review"
    q3 = "从延吉开车到长春大概多久"
    r3a = sse_chat({"session_id": sid3, "query": q3, "user_memory": {}, "history": []})
    rev = r3a["review"]
    rid = rev.get("review_id") if rev else None
    card = (rev or {}).get("review") or {}
    t3 = {"session_id": sid3, "stage1": {
        "http_status": r3a["http_status"], "elapsed_s": r3a["elapsed_s"],
        "review_required": bool(rev), "review_id": rid,
        "card": card, "event_names": r3a["event_names"], "error": r3a["error"],
    }}
    if rid:
        r3b = sse_chat({"session_id": sid3, "query": q3, "user_memory": {}, "history": [],
                        "review_id": rid, "approved": True})
        f3b = r3b["final"] or {}
        t3["stage2"] = {
            "http_status": r3b["http_status"], "elapsed_s": r3b["elapsed_s"],
            "answer_len": len(r3b["content"]), "answer_head": r3b["content"][:400],
            "resume_source": f3b.get("resume_source"),
            "final_keys": sorted(list(f3b.keys())),
            "review_again": bool(r3b["review"]), "error": r3b["error"],
        }
        t3["assertions"] = {
            "stage1_triggered": bool(rid),
            "stage1_card_fields": bool(card.get("origin") and card.get("destination") and card.get("duration_hour") is not None),
            "stage2_http_200": r3b["http_status"] == 200,
            "stage2_resume_interrupt": f3b.get("resume_source") == "interrupt",
            "stage2_nonempty": len(r3b["content"]) > 20,
            "stage2_no_review": not r3b["review"],
        }
    else:
        t3["assertions"] = {"stage1_triggered": False}
    out["sections"]["T3_review_approve"] = t3

    # T4 记忆 GET + session reset
    sid4 = PREFIX + "mem"
    r4 = sse_chat({"session_id": sid4, "query": "我不吃辣，带老人出行，希望节奏慢一点。",
                   "user_memory": {}, "history": []})
    mem_before = None
    try:
        g = requests.get(f"{BASE}/memory", params={"session_id": sid4}, timeout=30)
        mem_before = {"http_status": g.status_code, "body": g.json()}
    except Exception as e:
        mem_before = {"error": str(e)}
    reset = None
    try:
        rs = requests.post(f"{BASE}/memory/reset", json={"session_id": sid4, "scope": "session"}, timeout=30)
        reset = {"http_status": rs.status_code, "body": rs.json()}
    except Exception as e:
        reset = {"error": str(e)}
    mem_after = None
    try:
        g2 = requests.get(f"{BASE}/memory", params={"session_id": sid4}, timeout=30)
        mem_after = {"http_status": g2.status_code, "body": g2.json()}
    except Exception as e:
        mem_after = {"error": str(e)}
    out["sections"]["T4_memory"] = {
        "session_id": sid4, "chat_elapsed_s": r4["elapsed_s"], "chat_answer_len": len(r4["content"]),
        "get_before": mem_before, "reset_session": reset, "get_after": mem_after,
        "assertions": {
            "get_before_200": (mem_before or {}).get("http_status") == 200,
            "reset_200": (reset or {}).get("http_status") == 200,
            "after_session_snapshot_empty": bool(mem_after and isinstance(mem_after.get("body"), dict)
                                                 and not mem_after["body"].get("session_memory")),
        },
    }

    # T5 视觉降级
    sid5 = PREFIX + "vision"
    r5 = sse_chat({"session_id": sid5, "query": "这张图片里有什么？", "user_memory": {},
                    "history": [], "image_base64": f"data:image/png;base64,{PNG_B64}"})
    v = r5["vision"] or {}
    out["sections"]["T5_vision"] = {
        "session_id": sid5, "http_status": r5["http_status"], "elapsed_s": r5["elapsed_s"],
        "event_names": r5["event_names"], "vision_event": v,
        "answer_len": len(r5["content"]), "answer_head": r5["content"][:300], "error": r5["error"],
        "assertions": {
            "vision_unavailable_event": r5["vision"] is not None,
            "vision_code_disabled": v.get("code") == "vision_disabled",
            "text_continues": len(r5["content"]) > 0,
        },
    }

    with open("/app/eval_bench/reg_smoke_result.json", "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=2)
    print("SMOKE_RESULT_WRITTEN /app/eval_bench/reg_smoke_result.json")
    for name, sec in out["sections"].items():
        if isinstance(sec, dict) and "assertions" in sec:
            print(name, "ASSERT", json.dumps(sec["assertions"], ensure_ascii=False))
    print("T1 answer_len", out["sections"]["T1_greeting"]["answer_len"])
    print("T2 need_map", out["sections"]["T2_rag"]["final_need_map"], "map_url", out["sections"]["T2_rag"]["final_map_url"])
    print("T3 stage1 rid", t3["stage1"]["review_id"], "stage2", json.dumps(t3.get("stage2", {}), ensure_ascii=False)[:400])
    print("T4 reset", json.dumps(reset, ensure_ascii=False)[:300])
    print("T5 vision", json.dumps(v, ensure_ascii=False)[:400])


if __name__ == "__main__":
    main()
