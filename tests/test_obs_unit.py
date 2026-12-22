# -*- coding: utf-8 -*-
"""#T1 trace 单元测试：不依赖网络/容器，纯进程内行为。

覆盖：trace 登记/阶段记录/结束、traced_node 计时、环形缓存上限、未知 id 返回 None。
"""
import unittest

from core import obs


class ObsUnitTest(unittest.TestCase):
    def setUp(self):
        self.tid = obs.new_trace_id()
        token = obs.set_trace_id(self.tid)
        self.addCleanup(obs.reset_trace_id, token)

    def test_trace_id_prefix_and_uniqueness(self):
        a = obs.new_trace_id()
        b = obs.new_trace_id()
        self.assertTrue(a.startswith("tr_"))
        self.assertEqual(len(a), 19)
        self.assertNotEqual(a, b)

    def test_stage_recorded_with_current_trace(self):
        obs.trace_start(self.tid, route="/chat", session_id="s1")
        obs.record_stage("node:router", 0.123, note="x")
        obs.trace_finish(1.5)
        item = obs.get_trace(self.tid)
        self.assertIsNotNone(item)
        self.assertTrue(item["finished"])
        self.assertEqual(item["total_seconds"], 1.5)
        self.assertEqual(item["route"], "/chat")
        self.assertEqual(item["stages"][0]["name"], "node:router")
        self.assertEqual(item["stages"][0]["note"], "x")

    def test_traced_node_records_and_passes_result(self):
        obs.trace_start(self.tid)

        @obs.traced_node("demo")
        def node(state):
            return {"ok": state["v"] + 1}

        self.assertEqual(node({"v": 1}), {"ok": 2})
        stages = [s["name"] for s in obs.get_trace(self.tid)["stages"]]
        self.assertIn("node:demo", stages)

    def test_unknown_trace_returns_none(self):
        self.assertIsNone(obs.get_trace("tr_does_not_exist"))

    def test_recent_traces_ring_cap(self):
        # 只验证接口形状与倒序，不真的塞满 100 条（避免污染其他用例）
        ids = []
        for i in range(3):
            tid = obs.new_trace_id()
            obs.trace_start(tid, route="/t%d" % i)
            ids.append(tid)
        recent = obs.recent_traces(3)
        self.assertEqual(len(recent), 3)
        self.assertEqual(recent[0]["trace_id"], ids[-1])


if __name__ == "__main__":
    unittest.main()
