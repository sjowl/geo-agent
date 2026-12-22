# -*- coding: utf-8 -*-
"""
tests/test_metrics_unit.py
==========================
core/metrics.py 的单元测试：零依赖计数器、HTTP 观测、快照与 Prometheus 文本。

运行方式（两种都行）：
    pytest tests/test_metrics_unit.py -q
    python -m unittest tests.test_metrics_unit -v
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core import metrics  # noqa: E402


class MetricsUnitTest(unittest.TestCase):
    def setUp(self):
        # 每个用例前清空进程内计数，避免互相干扰
        with metrics._LOCK:
            metrics._HTTP_COUNT.clear()
            metrics._HTTP_DUR_SUM.clear()
            metrics._HTTP_DUR_CNT.clear()
            metrics._APP_COUNTERS.clear()
            metrics._RECENT.clear()

    def test_app_counter_accumulates(self):
        metrics.inc("chat_total")
        metrics.inc("chat_total", 2)
        metrics.inc("review_decision_total", result="approved")
        snap = metrics.snapshot()
        self.assertEqual(snap["app_counters"]["chat_total"], 3.0)
        self.assertEqual(snap["app_counters"]['review_decision_total{result="approved"}'], 1.0)

    def test_observe_http_records_route_and_status(self):
        metrics.observe_http("/chat", 200, 0.25)
        metrics.observe_http("/chat", 200, 0.75)
        metrics.observe_http("/reviews/pending", 500, 0.05)
        snap = metrics.snapshot()
        self.assertEqual(snap["http_total"]["/chat|200"], 2)
        self.assertEqual(snap["http_total"]["/reviews/pending|500"], 1)
        self.assertEqual(snap["http_duration"]["/chat"]["count"], 2)
        self.assertAlmostEqual(snap["http_duration"]["/chat"]["sum"], 1.0, places=4)
        self.assertEqual(len(snap["recent"]), 3)

    def test_recent_is_capped(self):
        for i in range(metrics._RECENT_MAX + 15):
            metrics.observe_http("/chat", 200, 0.01)
        self.assertLessEqual(len(metrics.snapshot()["recent"]), 20)

    def test_render_prometheus_contains_key_metrics(self):
        metrics.inc("chat_total", 5)
        metrics.observe_http("/chat", 200, 0.5)
        text = metrics.render_prometheus()
        self.assertIn("# TYPE app_info gauge", text)
        self.assertIn("app_info{", text)
        self.assertIn('route="/chat"', text)
        self.assertIn("http_requests_total", text)
        # Prometheus 文本必须以换行结尾
        self.assertTrue(text.endswith("\n"))


if __name__ == "__main__":
    unittest.main()
