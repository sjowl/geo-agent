# -*- coding: utf-8 -*-
"""trace 落盘（JSONL sink）单元测试：TRACE_SINK_PATH 写出结构化一行 JSON。

覆盖 core/obs.py 生产化扩展：
  1) trace_finish 后落盘一行含 trace_id/total_seconds/stages 的 JSON；
  2) TRACE_SINK_PATH 为空时不写文件（默认行为不变）；
  3) LOG_FORMAT=json 时 obs.log 输出结构化 JSON（含 ts/level/trace_id/msg）。
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from core import obs


class TraceSinkTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.sink = Path(self.tmp.name) / "traces.jsonl"
        # 清空进程内 trace 表，避免其它用例串扰
        with obs._LOCK:
            obs._TRACES.clear()

    def tearDown(self):
        self.tmp.cleanup()
        with obs._LOCK:
            obs._TRACES.clear()

    def test_finish_writes_jsonl_line(self):
        with mock.patch.object(obs, "_SINK_PATH", str(self.sink)):
            tid = obs.new_trace_id()
            token = obs.set_trace_id(tid)
            try:
                obs.trace_start(tid, route="/chat", session_id="s1")
                obs.record_stage("node:router", 0.01)
                obs.trace_finish(0.123)
            finally:
                obs.reset_trace_id(token)
            lines = self.sink.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            rec = json.loads(lines[0])
            self.assertEqual(rec["trace_id"], tid)
            self.assertEqual(rec["route"], "/chat")
            self.assertEqual(rec["total_seconds"], 0.123)
            self.assertTrue(any(s["name"] == "node:router" for s in rec["stages"]))

    def test_no_sink_path_no_file(self):
        # 默认 _SINK_PATH=""：trace_finish 不落盘（旧行为）
        tid = obs.new_trace_id()
        token = obs.set_trace_id(tid)
        try:
            obs.trace_start(tid, route="/chat")
            obs.trace_finish(0.05)
        finally:
            obs.reset_trace_id(token)
        self.assertFalse(self.sink.exists())


class JsonLogTest(unittest.TestCase):
    def test_json_log_format(self):
        with mock.patch.object(obs, "_LOG_JSON", True):
            tid = obs.new_trace_id()
            token = obs.set_trace_id(tid)
            try:
                import contextlib, io
                buf = io.StringIO()
                with contextlib.redirect_stdout(buf):
                    obs.log("节点测试消息", level="warning")
                rec = json.loads(buf.getvalue().strip())
                self.assertEqual(rec["trace_id"], tid)
                self.assertEqual(rec["level"], "warning")
                self.assertEqual(rec["msg"], "节点测试消息")
                self.assertIn("ts", rec)
            finally:
                obs.reset_trace_id(token)

    def test_plain_log_format_unchanged(self):
        import contextlib, io
        tid = obs.new_trace_id()
        token = obs.set_trace_id(tid)
        try:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                obs.log("旧格式测试")
            out = buf.getvalue().strip()
            self.assertTrue(out.startswith(f"[trace={tid}]"))
            self.assertEqual(out, f"[trace={tid}] 旧格式测试")
        finally:
            obs.reset_trace_id(token)


if __name__ == "__main__":
    unittest.main()
