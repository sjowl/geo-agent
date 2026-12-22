# -*- coding: utf-8 -*-
"""#P2 冒烟：确认写入落到 PG（而不是 SQLite）。

docker exec -w /app -e PYTHONPATH=/app yanji_agent_api python /app/demo/test_state_pg.py run
"""
import json
import sys
import time
import urllib.request
import uuid

BASE = "http://127.0.0.1:8000"


def chat(query, session_id, user_id="pgcheck"):
    body = json.dumps({"query": query, "session_id": session_id,
                       "stream": True, "user_id": user_id}).encode()
    req = urllib.request.Request(BASE + "/chat", data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-User-ID": user_id})
    t0 = time.time()
    first = None
    chunks = []
    with urllib.request.urlopen(req, timeout=180) as r:
        for raw in r:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload or payload == "[DONE]":
                continue
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if obj.get("content") and obj["content"] != "[DONE]":
                if first is None:
                    first = time.time() - t0
                chunks.append(obj["content"])
    return "".join(chunks), first


def main():
    sid = "pgcheck-" + uuid.uuid4().hex[:8]
    ans, first = chat("延吉有什么好吃的？", sid)
    ok_ans = bool(ans.strip())
    print("session:", sid, "answer_len:", len(ans), "first_token:", None if first is None else round(first, 2))

    q = json.loads(urllib.request.urlopen(BASE + "/sessions/%s/messages?limit=10" % sid, timeout=20).read())
    roles = [m["role"] for m in q.get("messages", [])]
    print("通过 API 读回消息数:", q.get("count"), "roles:", roles)

    ok = ok_ans and q.get("count", 0) >= 2
    # 多副本共享校验：--b http://api_b:8000 时，用另一个实例读同一 session，
    # 能读到说明业务库（不是进程内存/SQLite）在共享
    if "--b" in sys.argv:
        base_b = sys.argv[sys.argv.index("--b") + 1].rstrip("/")
        qb = json.loads(urllib.request.urlopen(base_b + "/sessions/%s/messages?limit=10" % sid, timeout=20).read())
        same = qb.get("count") == q.get("count") and qb.get("count", 0) >= 2
        print("实例 B 读回消息数:", qb.get("count"), "→", "共享成功" if same else "共享失败")
        ok = ok and same
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
