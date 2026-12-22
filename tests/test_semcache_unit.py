# -*- coding: utf-8 -*-
"""语义缓存单元测试（进程内降级路径，不依赖 Redis、不加载嵌入模型）。

覆盖 core/semcache.py：
  1) 未启用时 lookup/store 都是 no-op；
  2) 启用 + 无嵌入器（exact-only 口径）：完全相同问句命中、不同问句不命中；
  3) cached_call：TTL 内命中、TTL 外未命中、异常不缓存；
  4) stats/clear 基本行为。

注意：semcache 模块级常量在 import 时读取环境变量；测试用 mock.patch 直接改
模块属性（_ENABLED / _get_embedder / _TTL 等），不污染其它用例。
"""
import unittest
from unittest import mock

from core import semcache


def _force_exact_mode(m):
    """强制 exact-only 口径：不加载 BGE 嵌入模型（宿主回归要秒级完成）。"""
    m._EMBEDDER_TRIED = True
    m._EMBEDDER = None


class SemcacheDisabledTest(unittest.TestCase):
    def test_disabled_is_noop(self):
        with mock.patch.object(semcache, "_ENABLED", False):
            ans, sim = semcache.lookup("延吉冷面")
            self.assertIsNone(ans)
            self.assertFalse(semcache.store("延吉冷面", "好吃"))
            self.assertEqual((ans, sim), (None, 0.0))


class SemcacheExactMatchTest(unittest.TestCase):
    def setUp(self):
        with mock.patch.object(semcache, "_ENABLED", True), \
             mock.patch.object(semcache, "_REDIS_URL", ""), \
             mock.patch.object(semcache, "_redis_client", return_value=None):
            semcache._MEM.clear()
            _force_exact_mode(semcache)
            self.assertTrue(semcache.store("延吉冷面是什么味道", "延吉冷面偏甜酸，配辣白菜。"))

    def tearDown(self):
        semcache._MEM.clear()

    def test_exact_query_hits(self):
        with mock.patch.object(semcache, "_ENABLED", True), \
             mock.patch.object(semcache, "_redis_client", return_value=None), \
             mock.patch.object(semcache, "_get_embedder", return_value=None), \
             mock.patch.object(semcache, "_TTL", 86400):
            ans, sim = semcache.lookup("延吉冷面是什么味道")
            self.assertIsNotNone(ans)
            self.assertEqual(sim, 1.0)
            self.assertIn("冷面", ans)

    def test_normalization_ignores_case_and_spaces(self):
        with mock.patch.object(semcache, "_ENABLED", True), \
             mock.patch.object(semcache, "_redis_client", return_value=None), \
             mock.patch.object(semcache, "_get_embedder", return_value=None), \
             mock.patch.object(semcache, "_TTL", 86400):
            ans, sim = semcache.lookup("延吉 冷面 是 什么 味道")
            self.assertIsNotNone(ans)
            self.assertEqual(sim, 1.0)

    def test_different_query_misses_without_vectors(self):
        with mock.patch.object(semcache, "_ENABLED", True), \
             mock.patch.object(semcache, "_redis_client", return_value=None), \
             mock.patch.object(semcache, "_get_embedder", return_value=None), \
             mock.patch.object(semcache, "_TTL", 86400):
            ans, sim = semcache.lookup("长白山天气怎么样")
            self.assertIsNone(ans)
            self.assertEqual(sim, 0.0)

    def test_stats_shape(self):
        with mock.patch.object(semcache, "_redis_client", return_value=None):
            st = semcache.stats()
            self.assertIn("enabled", st)
            self.assertIn("backend", st)
            self.assertEqual(st["backend"], "memory")


class CachedCallTest(unittest.TestCase):
    def setUp(self):
        semcache._RET.clear()

    def tearDown(self):
        semcache._RET.clear()

    def test_ttl_hit_and_expiry(self):
        calls = {"n": 0}

        def fn():
            calls["n"] += 1
            return {"rag": "context"}

        r1, hit1 = semcache.cached_call("k", fn, ttl=60)
        r2, hit2 = semcache.cached_call("k", fn, ttl=60)
        self.assertEqual(r1, r2)
        self.assertFalse(hit1)
        self.assertTrue(hit2)
        self.assertEqual(calls["n"], 1)

        # 模拟过期
        k = list(semcache._RET.keys())[0]
        ts, val = semcache._RET[k]
        semcache._RET[k] = (ts - 61, val)
        _, hit3 = semcache.cached_call("k", fn, ttl=60)
        self.assertFalse(hit3)
        self.assertEqual(calls["n"], 2)

    def test_exception_not_cached(self):
        calls = {"n": 0}

        def bad():
            calls["n"] += 1
            raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            semcache.cached_call("k2", bad, ttl=60)
        self.assertEqual(calls["n"], 1)
        self.assertEqual(len(semcache._RET), 0)  # 异常结果不缓存
        # 失败后下次仍会调用（未缓存）
        with self.assertRaises(RuntimeError):
            semcache.cached_call("k2", bad, ttl=60)
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main()
