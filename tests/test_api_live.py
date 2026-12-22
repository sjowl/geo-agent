# -*- coding: utf-8 -*-
"""
tests/test_api_live.py
======================
对接运行中 API 的集成冒烟（在容器内跑，或宿主机能访问 API 时跑）。

覆盖：能力位、指标端点、待审列表（含过期过滤的线上口径）、审计列表。
不覆盖 /chat（要真实 LLM，耗时且计费），/chat 的端到端仍走 eval 里的性能冒烟。

运行方式（容器内，工作目录 /app）：
    python -m unittest tests.test_api_live -v
本机等价命令：
    docker exec -w /app yanji_agent_api python -m unittest tests.test_api_live -v
"""
import json
import os
import sys
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BASE = os.getenv("API_BASE", "http://127.0.0.1:8000").rstrip("/")
TOKEN = os.getenv("AGENT_API_TOKEN", "").strip()


def _get(path, timeout=10):
    req = urllib.request.Request(BASE + path, method="GET")
    if TOKEN:
        req.add_header("Authorization", "Bearer " + TOKEN)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status, resp.read().decode("utf-8", "replace")


def _api_alive():
    try:
        _get("/config/capabilities", timeout=3)
        return True
    except Exception:  # noqa: BLE001
        return False


@unittest.skipUnless(_api_alive(), f"API 不可达（{BASE}），跳过在线集成冒烟")
class ApiLiveTest(unittest.TestCase):
    def test_capabilities(self):
        status, body = _get("/config/capabilities")
        self.assertEqual(status, 200)
        data = json.loads(body)
        for key in ("vision_enabled", "voice_enabled", "memory_enabled", "interrupt_enabled"):
            self.assertIn(key, data, f"能力位缺少 {key}")
        self.assertIsInstance(data["interrupt_enabled"], bool)

    def test_metrics_prometheus_text(self):
        status, body = _get("/metrics")
        self.assertEqual(status, 200)
        self.assertIn("app_info{", body)
        self.assertIn("http_requests_total", body)

    def test_metrics_summary_json(self):
        status, body = _get("/metrics/summary")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIn("http_total", data)
        self.assertIn("app_counters", data)

    def test_pending_reviews_no_expired(self):
        status, body = _get("/reviews/pending")
        self.assertEqual(status, 200)
        data = json.loads(body)
        items = data.get("pending", [])
        self.assertEqual(data.get("count"), len(items))
        for item in items:
            # 线上口径：返回的每一条都必须是未过期且 pending
            self.assertEqual(item.get("status"), "pending")
            exp = item.get("expires_at")
            if exp:
                from core.store import _now_iso
                self.assertGreater(exp, _now_iso(), f"过期记录泄漏到接口：{item.get('review_id')}")

    def test_audit_reachable(self):
        status, body = _get("/reviews/audit")
        self.assertEqual(status, 200)
        self.assertIn("audit", json.loads(body))

    def test_rag_preview_citations(self):
        """#P1 检索预览：只检索不调 LLM，必须返回带来源/片段的引用。"""
        status, body = _get("/rag/preview?q=%E5%BB%B6%E5%90%89%E7%BE%8E%E9%A3%9F&k=5")
        self.assertEqual(status, 200)
        data = json.loads(body)
        cits = data.get("citations") or []
        self.assertTrue(cits, "引用列表不应为空")
        for c in cits:
            self.assertTrue(c.get("source"), "引用缺少来源")
            self.assertTrue(c.get("snippet"), "引用缺少片段")
            self.assertIn("cosine_sim", c)
            self.assertIn("rank", c)
        self.assertIn("retriever", data.get("retrieval") or {})

    def test_memory_profile_reachable(self):
        """#T3 跨会话画像：结构与召回字段完整（不要求一定有值）。"""
        status, body = _get("/memory/profile?q=%E5%BB%B6%E5%90%89%E7%BE%8E%E9%A3%9F")
        self.assertEqual(status, 200)
        data = json.loads(body)
        self.assertIsInstance(data.get("profile"), dict)
        self.assertIn("meta", data)
        for h in data.get("hits") or []:
            for key in ("field", "value", "reason", "text"):
                self.assertIn(key, h)

    def test_chat_stream_true_streaming_and_trace(self):
        """#T2/#T1 端到端：/chat 必须 token 级推送，done 帧带 trace_id，且 /trace 可查阶段。

        会真实调用一次大模型（约 4-6s），属于本套件里唯一的重用例；失败信息会打印帧摘要。
        """
        import time as _time
        body = json.dumps({"session_id": "pytest_stream", "query": "延吉冷面是什么样的？"}).encode()
        req = urllib.request.Request(BASE + "/chat", data=body,
                                     headers={"Content-Type": "application/json"})
        frames, t0 = [], _time.perf_counter()
        with urllib.request.urlopen(req, timeout=180) as resp:
            self.assertEqual(resp.status, 200)
            for raw in resp:
                line = raw.decode("utf-8", "ignore").strip()
                if not line.startswith("data: "):
                    continue
                data = json.loads(line[6:])
                data["_t"] = _time.perf_counter() - t0
                frames.append(data)
                if data.get("content") == "[DONE]":
                    break
        tokens = [f for f in frames if f.get("content") not in (None, "", "[DONE]")
                  and not f.get("heartbeat")]
        done = frames[-1] if frames else {}
        # 帧合并后（≥12 字或 ≥60ms 一帧），帧数随正文长度变化：
        # 校验"确实是多帧增量推送 + 每帧均字落在合并区间"，而不是死盯帧数>10
        text_len = sum(len((f.get("content") or "")) for f in tokens)
        avg_chars = (text_len / len(tokens)) if tokens else 0
        self.assertGreaterEqual(len(tokens), max(1, min(3, text_len // 12)),
                                f"正文不是增量推送（frames={len(tokens)} len={text_len}）")
        self.assertTrue(len(tokens) >= 2, f"正文只有 {len(tokens)} 帧，疑似退化为整段返回")
        self.assertLessEqual(avg_chars, 40.0, f"每帧均字 {avg_chars:.1f}，帧合并失效或退化成非流式")
        self.assertEqual(done.get("streaming"), "token", f"done 帧异常：{done}")
        trace_id = done.get("trace_id") or ""
        self.assertTrue(trace_id.startswith("tr_"), f"done 帧缺 trace_id：{done}")
        # 首字必须早于整轮结束（真流式的最直接证据）
        self.assertLess(tokens[0]["_t"], done["_t"])

        status, body = _get("/trace/" + trace_id)
        self.assertEqual(status, 200)
        trace = json.loads(body)
        stages = [s.get("name") for s in trace.get("stages") or []]
        self.assertTrue(any(s.startswith("node:") for s in stages), f"trace 无节点阶段：{stages}")
        self.assertIn("stream:first_token", stages)


if __name__ == "__main__":
    unittest.main()
