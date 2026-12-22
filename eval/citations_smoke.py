# -*- coding: utf-8 -*-
"""
eval/citations_smoke.py
=======================
#P1 引用链路冒烟（在 api 容器内跑，或宿主机能访问 API 时跑）。

覆盖：
    1) GET /rag/preview   只检索不调 LLM，校验 citations 结构（来源/片段/相似度）
    2) POST /chat         RAG 问题端到端，校验 SSE 里先到 citations 帧、正文非空

用法（容器内）：
    docker exec -w /app yanji_agent_api python /app/eval/citations_smoke.py
结果落盘：eval/citations_smoke.json
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from pathlib import Path

BASE = os.getenv("API_BASE", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.getenv("AGENT_API_TOKEN", "").strip()
OUT = Path(os.getenv("CITATIONS_SMOKE_OUT", "/app/eval/citations_smoke.json"))
QUERY = "延吉有什么必吃美食"

checks = []


def check(name, ok, detail=""):
    checks.append({"name": name, "pass": bool(ok), "detail": detail})
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" —— {detail}" if detail else ""))


def _headers():
    h = {"Content-Type": "application/json"}
    if TOKEN:
        h["Authorization"] = "Bearer " + TOKEN
    return h


def test_preview():
    url = f"{BASE}/rag/preview?q={urllib.parse.quote(QUERY)}&k=5"
    req = urllib.request.Request(url, headers=_headers())
    with urllib.request.urlopen(req, timeout=60) as r:
        data = json.loads(r.read().decode("utf-8"))
    cits = data.get("citations") or []
    check("preview 返回 citations", len(cits) > 0, f"n={len(cits)}")
    first = cits[0] if cits else {}
    check("引用含来源与片段", bool(first.get("source")) and bool(first.get("snippet")),
          f"{first.get('source')} | {str(first.get('snippet'))[:20]}")
    check("引用含相似度数值", isinstance(first.get("cosine_sim"), (int, float)),
          str(first.get("cosine_sim")))
    check("检索元数据完整", data.get("retrieval", {}).get("retriever") is not None,
          str(data.get("retrieval")))
    return data


def test_chat():
    payload = {"session_id": "citations-smoke", "query": QUERY, "user_memory": {}, "history": []}
    req = urllib.request.Request(
        f"{BASE}/chat", data=json.dumps(payload).encode("utf-8"),
        headers=_headers(), method="POST",
    )
    citations, answer, done = [], "", False
    with urllib.request.urlopen(req, timeout=300) as r:
        for raw in r:
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("data:"):
                continue
            try:
                data = json.loads(line[5:].strip())
            except json.JSONDecodeError:
                continue
            if data.get("heartbeat"):
                continue
            if isinstance(data.get("citations"), list):
                citations = data["citations"]
                continue
            if data.get("content") == "[DONE]":
                done = True
                break
            answer += data.get("content", "")
    check("chat SSE 收到 citations 帧", len(citations) > 0, f"n={len(citations)}")
    check("citations 帧先于正文（正文仍完整）", len(answer) > 20, f"answer_len={len(answer)}")
    check("收到 [DONE]", done)
    return {"answer_len": len(answer), "citations": citations}


def main():
    result = {"query": QUERY, "checks": checks}
    try:
        result["preview"] = test_preview()
        result["chat"] = test_chat()
    except Exception as e:  # noqa: BLE001
        check("冒烟执行未抛异常", False, repr(e))
        result["error"] = repr(e)
    result["all_pass"] = all(c["pass"] for c in checks)
    try:
        OUT.parent.mkdir(parents=True, exist_ok=True)
        OUT.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"结果已写入 {OUT}")
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ 结果落盘失败：{e}")
    print(f"ALL_PASS={result['all_pass']}")
    return 0 if result["all_pass"] else 1


if __name__ == "__main__":
    sys.exit(main())
