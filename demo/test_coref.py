# -*- coding: utf-8 -*-
"""
test_coref.py —— 多轮指代消解端到端验证脚本（在 api 容器内运行）

用法（宿主机 PowerShell，<project-root> 下）：
  docker cp <project-root>\\demo\\test_coref.py yanji_agent_api:/tmp/test_coref.py
  docker exec yanji_agent_api python /tmp/test_coref.py

验证场景：
  第1轮：服务大楼的冷面在哪里？
  第2轮：那他的人均多少钱？   （带第1轮历史，期望后端把“他”改写为“服务大楼的冷面”）
"""
import json
import requests

URL = "http://localhost:8000/chat"


def chat(query, history):
    payload = {
        "session_id": "coref-test",
        "query": query,
        "user_memory": {},
        "history": history,
    }
    full = ""
    map_url = ""
    with requests.post(URL, json=payload, stream=True, timeout=180) as r:
        for line in r.iter_lines():
            if not line:
                continue
            s = line.decode("utf-8")
            if not s.startswith("data: "):
                continue
            try:
                data = json.loads(s[6:])
            except Exception:
                continue
            if data.get("heartbeat"):
                continue
            if data.get("content") == "[DONE]":
                map_url = data.get("map_url", "")
                break
            full += data.get("content", "")
    return full, map_url


def main():
    turn1 = "服务大楼的冷面在哪里？"
    a1, m1 = chat(turn1, [])
    print("=" * 60)
    print("【第1轮】", turn1)
    print("【回答1】", a1)
    print("【地图】", m1)

    # 模拟前端：把第1轮 user/assistant 放进历史，第2轮随请求带上
    history = [
        {"role": "user", "content": turn1},
        {"role": "assistant", "content": a1},
    ]
    turn2 = "那他的人均多少钱？"
    a2, m2 = chat(turn2, history)
    print("=" * 60)
    print("【第2轮】", turn2)
    print("【回答2】", a2)
    print("【地图】", m2)
    print("=" * 60)


if __name__ == "__main__":
    main()
