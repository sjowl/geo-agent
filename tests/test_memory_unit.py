# -*- coding: utf-8 -*-
"""#T3 跨会话记忆单元测试（纯规则 + 临时数据库，不依赖网络/大模型）。

覆盖：
  1) relevant_items 只召回"与问题相关"的偏好（不相关不注入）；
  2) can_climb=True / walk_level=normal 这类"无约束意义"的值不注入，避免 prompt 噪声；
  3) 空问题 / 空画像返回空；
  4) 画像 store 读写往返 + 清空（用临时 STATE_DB 隔离，不碰真实 state/geo_agent.db）。
"""
import importlib
import os
import tempfile
import unittest
from pathlib import Path

from core import memory as memory_mod


PROFILE = {
    "preference": {"dislike_food": ["香菜"], "like_poi_type": ["博物馆"], "dislike_poi_type": []},
    "physical": {"can_climb": False, "walk_level": "low", "motion_sickness": True},
    "budget": {"daily_max": 300},
    "companion": "family",
}


class MemoryRuleUnitTest(unittest.TestCase):
    def test_relevant_food_and_poi(self):
        hits = memory_mod.relevant_items(PROFILE, "我想吃点东西，顺便推荐个博物馆？")
        fields = {h["field"] for h in hits}
        self.assertIn("preference.dislike_food", fields)
        self.assertIn("preference.like_poi_type", fields)
        # 每条都要有可解释理由和注入文本
        for h in hits:
            self.assertTrue(h["reason"])
            self.assertTrue(h["text"])

    def test_unrelated_query_returns_empty(self):
        self.assertEqual(memory_mod.relevant_items(PROFILE, "延吉的天气怎么样"), [])

    def test_no_constraint_values_not_injected(self):
        p = {"physical": {"can_climb": True, "walk_level": "normal"}}
        hits = memory_mod.relevant_items(p, "想去爬山，走一天")
        self.assertEqual(hits, [])

    def test_empty_inputs(self):
        self.assertEqual(memory_mod.relevant_items({}, "想吃什么"), [])
        self.assertEqual(memory_mod.relevant_items(PROFILE, "   "), [])

    def test_build_memory_context_prompt_text(self):
        ctx = memory_mod.build_memory_context(PROFILE, "帮我规划一天行程，带家人")
        self.assertIn("同行人", ctx["prompt_text"])
        self.assertEqual(ctx["profile"]["budget"]["daily_max"], 300)


class MemoryStoreRoundtripTest(unittest.TestCase):
    """画像落库往返：临时 STATE_DB，避免污染真实状态库。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_state_db = os.environ.get("STATE_DB")
        os.environ["STATE_DB"] = str(Path(self.tmp.name) / "profile_test.db")
        from core import store
        importlib.reload(store)
        self.store = store
        store.delete_memory_profile()

    def tearDown(self):
        try:
            self.store.delete_memory_profile()
        except Exception:
            pass
        if self._old_state_db is None:
            os.environ.pop("STATE_DB", None)
        else:
            os.environ["STATE_DB"] = self._old_state_db
        from core import store
        importlib.reload(store)

    def test_save_and_load_profile(self):
        self.assertTrue(self.store.upsert_memory_profile({"budget": {"daily_max": 200}}, "s1"))
        got = self.store.get_memory_profile()
        self.assertEqual(got.get("budget", {}).get("daily_max"), 200)
        self.assertEqual(got.get("_source_session"), "s1")

    def test_delete_profile(self):
        self.store.upsert_memory_profile({"companion": "alone"})
        self.assertTrue(self.store.delete_memory_profile())
        self.assertEqual(self.store.get_memory_profile(), {})

    def test_profile_id_isolation(self):
        """#生产化：一人多档画像——(user_id, profile_id) 主键隔离，default 档不受影响。"""
        self.store.upsert_memory_profile({"budget": {"daily_max": 100}}, "s1",
                                         user_id="u1", profile_id="default")
        self.store.upsert_memory_profile({"budget": {"daily_max": 500}, "companion": "family"},
                                         "s2", user_id="u1", profile_id="family")
        got_default = self.store.get_memory_profile(user_id="u1", profile_id="default")
        got_family = self.store.get_memory_profile(user_id="u1", profile_id="family")
        self.assertEqual(got_default.get("budget", {}).get("daily_max"), 100)
        self.assertEqual(got_family.get("budget", {}).get("daily_max"), 500)
        self.assertEqual(got_family.get("companion"), "family")
        # 清空只影响指定档位
        self.assertTrue(self.store.delete_memory_profile(user_id="u1", profile_id="family"))
        self.assertEqual(self.store.get_memory_profile(user_id="u1", profile_id="family"), {})
        self.assertEqual(self.store.get_memory_profile(user_id="u1", profile_id="default")
                         .get("budget", {}).get("daily_max"), 100)

    def test_memory_profile_id_normalization(self):
        """档位 id 归一化：空白/非法字符回 default。"""
        self.assertEqual(memory_mod._norm_profile("family "), "family")
        self.assertEqual(memory_mod._norm_profile(""), "default")
        self.assertEqual(memory_mod._norm_profile(None), "default")
        self.assertEqual(memory_mod._norm_profile("a/b"), "ab")


if __name__ == "__main__":
    unittest.main()
