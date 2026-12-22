# -*- coding: utf-8 -*-
"""#P2 限流/日配额/成本核算 单测（注入进程内计数器，不依赖 Redis/PG）。"""
import unittest

from core import quota


def _cfg(**kw):
    base = {
        "enabled": True,
        "rpm": 100,
        "daily_questions": 100,
        "daily_tokens": 1_000_000,
        "price_in_per_1k": 0.001,
        "price_out_per_1k": 0.002,
    }
    base.update(kw)
    return base


class QuotaUnitTest(unittest.TestCase):
    def setUp(self):
        quota.set_counter_for_tests(quota._MemoryCounter())

    def tearDown(self):
        quota.set_counter_for_tests(None)
        quota.set_config_for_tests(None)

    def test_disabled_always_allowed(self):
        quota.set_config_for_tests(_cfg(enabled=False))
        for _ in range(5):
            self.assertTrue(quota.precheck("u1")["allowed"])

    def test_rpm_limit(self):
        quota.set_config_for_tests(_cfg(rpm=2))
        self.assertTrue(quota.precheck("u1")["allowed"])
        self.assertTrue(quota.precheck("u1")["allowed"])
        third = quota.precheck("u1")
        self.assertFalse(third["allowed"])
        self.assertEqual(third["reason"], "rpm")
        self.assertTrue(1 <= third["retry_after"] <= 60)

    def test_daily_questions_limit(self):
        quota.set_config_for_tests(_cfg(daily_questions=2))
        self.assertTrue(quota.precheck("u2")["allowed"])
        self.assertTrue(quota.precheck("u2")["allowed"])
        third = quota.precheck("u2")
        self.assertFalse(third["allowed"])
        self.assertEqual(third["reason"], "daily_questions")
        self.assertGreater(third["retry_after"], 0)

    def test_daily_tokens_budget(self):
        quota.set_config_for_tests(_cfg(daily_tokens=100))
        self.assertTrue(quota.precheck("u3")["allowed"])
        quota.charge("u3", 60, 60)  # 累计 120 > 100
        blocked = quota.precheck("u3")
        self.assertFalse(blocked["allowed"])
        self.assertEqual(blocked["reason"], "daily_tokens")
        self.assertEqual(blocked["usage"]["tokens"], 120)

    def test_users_isolated(self):
        quota.set_config_for_tests(_cfg(daily_questions=1))
        self.assertTrue(quota.precheck("alice")["allowed"])
        self.assertFalse(quota.precheck("alice")["allowed"])
        self.assertTrue(quota.precheck("bob")["allowed"])

    def test_cost_math(self):
        quota.set_config_for_tests(_cfg())
        u = quota.charge("u4", 1000, 1000)
        self.assertAlmostEqual(u["cost_cny"], 0.003, places=6)
        self.assertEqual(u["tokens"], 2000)

    def test_estimate_tokens(self):
        self.assertEqual(quota.estimate_tokens(""), 0)
        zh = quota.estimate_tokens("延吉有什么好吃的")
        en = quota.estimate_tokens("what to eat in yanji")
        self.assertTrue(1 <= zh <= len("延吉有什么好吃的"))
        self.assertTrue(1 <= en <= len("what to eat in yanji"))

    def test_reset_clears_usage(self):
        quota.set_config_for_tests(_cfg())
        quota.precheck("u5")
        quota.charge("u5", 10, 10)
        self.assertGreater(quota.usage("u5")["tokens"], 0)
        quota.reset("u5")
        u = quota.usage("u5")
        self.assertEqual(u["tokens"], 0)
        self.assertEqual(u["questions"], 0)


if __name__ == "__main__":
    unittest.main()
