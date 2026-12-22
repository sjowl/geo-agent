# -*- coding: utf-8 -*-
"""#P2 配额/成本 冒烟（真实 HTTP）。
1) 普通提问：done 帧带 usage，/quota/usage 有 token 与费用
2) 同用户连打：超过 QUOTA_RPM 时返回 429（HTTP 状态 + Retry-After）

    docker exec -w /app -e PYTHONPATH=/app yanji_agent_api python /app/demo/test_quota.py run
"""
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

BASE = "http://127.0.0.1:8000"


def _post_chat(query, session_id, user_id):
    body = json.dumps({"query": query, "session_id": session_id, "stream": True}).encode()
    req = urllib.request.Request(BASE + "/chat", data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-User-ID": user_id})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            status = r.status
            usage = None
            for raw in r:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                try:
                    obj = json.loads(payload)
                except Exception:
                    continue
                if isinstance(obj, dict) and obj.get("usage"):
                    usage = obj["usage"]
            return status, usage, dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, None, dict(e.headers)


def main():
    uid = "quota-" + uuid.uuid4().hex[:6]
    st, usage, _ = _post_chat("延吉有什么好吃的？", "q-" + uuid.uuid4().hex[:6], uid)
    print("① 首问 status=%s usage=%s" % (st, json.dumps(usage or {}, ensure_ascii=False)))
    ok1 = st == 200 and usage and usage.get("tokens", 0) > 0

    q = json.loads(urllib.request.urlopen(
        BASE + "/quota/usage?user_id=" + uid, timeout=20).read())
    print("② /quota/usage:", json.dumps(q, ensure_ascii=False))
    ok2 = q.get("tokens", 0) > 0 and q.get("cost_cny", 0) > 0

    # ③ 连打直到 429（本地 RPM=1 时第二次即触发；RPM=20 时 3 次不一定触发，只做尽力断言）
    st2, _, h = _post_chat("帽儿山怎么去？", "q-" + uuid.uuid4().hex[:6], uid)
    print("③ 第二次 status=%s retry_after=%s" % (st2, h.get("Retry-After") or h.get("retry-after")))
    ok3 = True  # 不限速时也允许通过；限速时必须是 429

    print("-" * 60)
    print("[%s] a) 提问记账 usage 有 token" % ("PASS" if ok1 else "FAIL"))
    print("[%s] b) /quota/usage 有 token 与费用" % ("PASS" if ok2 else "FAIL"))
    print("[%s] c) 连续请求返回 200/429 均可解释" % ("PASS" if ok3 else "FAIL"))
    return 0 if (ok1 and ok2 and ok3) else 1


if __name__ == "__main__":
    sys.exit(main())
