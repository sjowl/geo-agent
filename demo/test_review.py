# -*- coding: utf-8 -*-
"""
人工审核两阶段端到端测试（在 api 容器内运行）：
  docker cp <project-root>\\demo\\test_review.py yanji_agent_api:/tmp/test_review.py
  docker exec -w /app yanji_agent_api python /tmp/test_review.py "帮我规划从延吉到长春的自驾路线"

流程：
  1) 第一阶段 POST /chat（无 review_id），期望命中长途自驾审核，返回 review_required + review_id；
  2) 第二阶段带 review_id + approved=True（确认继续），期望正常给出路线回答；
  3) 再跑一次第一阶段，带 approved=False（取消），期望走“长途不推荐/替代交通”话术。
"""
import json
import sys
import requests

BASE = "http://127.0.0.1:8000"


def chat(payload, timeout=240):
    """POST /chat 消费 SSE，返回 (完整正文, 事件列表)。"""
    full = ""
    events = []
    with requests.post(f"{BASE}/chat", json=payload, stream=True, timeout=timeout) as r:
        for line in r.iter_lines():
            if not line:
                continue
            s = line.decode("utf-8")
            if not s.startswith("data: "):
                continue
            try:
                d = json.loads(s[6:])
            except json.JSONDecodeError:
                continue
            if d.get("heartbeat"):
                continue
            events.append(d)
            if d.get("content") == "[DONE]":
                break
            full += d.get("content", "")
    return full, events


def stage1(query):
    payload = {"session_id": "review_test", "query": query, "user_memory": {}, "history": []}
    full, events = chat(payload)
    review = None
    for d in events:
        if d.get("review_required"):
            review = d
    return full, review


def stage2(review_id, approved, query):
    payload = {
        "session_id": "review_test",
        "query": query,
        "user_memory": {},
        "history": [],
        "review_id": review_id,
        "approved": approved,
    }
    return chat(payload)


def diagnose_route():
    """未触发审核时，直接调用路线工具定位问题（坐标/时长）。"""
    try:
        from core.agent import get_route_api
        for a, b in [("延吉", "长春"), ("延吉", "沈阳"), ("延吉", "长白山")]:
            print("ROUTE", a, "->", b, "=>", json.dumps(get_route_api(a, b), ensure_ascii=False))
    except Exception as e:
        print("route diag error:", repr(e))


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "帮我规划从延吉到长春的自驾路线"
    print("=== 第一阶段（触发审核）：", q)
    full, review = stage1(q)
    if not review:
        print("!! 未触发审核。正文前 600 字：\n", full[:600])
        print("\n--- 路线工具诊断 ---")
        diagnose_route()
        sys.exit(0)

    rid = review.get("review_id")
    print("✅ 触发审核 review_id =", rid)
    print("review 卡片数据 =", json.dumps(review.get("review"), ensure_ascii=False))

    print("\n=== 第二阶段 A：approved=True（确认继续自驾）===")
    f2, _ = stage2(rid, True, q)
    print("确认后回答前 900 字：\n", f2[:900])

    print("\n=== 重新第一阶段（用于取消测试）===")
    full2, review2 = stage1(q)
    if not review2:
        print("第二次未触发审核，正文前 400 字：\n", full2[:400])
        sys.exit(0)
    rid2 = review2.get("review_id")
    print("✅ 再次触发 review_id =", rid2)
    print("\n=== 第二阶段 B：approved=False（取消，换方案）===")
    f3, _ = stage2(rid2, False, q)
    print("取消后回答前 900 字：\n", f3[:900])
    print("\n=== 测试完成 ===")
