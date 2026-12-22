# -*- coding: utf-8 -*-
"""#P2-4 记忆过滤/抽取判据 单测（纯规则，不加载模型）。"""
import unittest

from core import memfilter


class MemoryFilterUnitTest(unittest.TestCase):
    def test_query_has(self):
        self.assertTrue(memfilter.query_has("延吉一日游怎么安排", memfilter.PLAN_KEYWORDS))
        self.assertFalse(memfilter.query_has("延吉冷面是什么样的", memfilter.PLAN_KEYWORDS))
        self.assertTrue(memfilter.query_has("推荐点好吃的", memfilter.RECO_KEYWORDS))

    def test_signal_keywords(self):
        self.assertTrue(memfilter.query_has("我不吃香菜", memfilter.MEMORY_SIGNAL_KEYWORDS))
        self.assertFalse(memfilter.query_has("延吉冷面是什么样的", memfilter.MEMORY_SIGNAL_KEYWORDS))

    def test_memory_is_actionable(self):
        self.assertFalse(memfilter.memory_is_actionable({}))
        self.assertFalse(memfilter.memory_is_actionable({"physical": {"can_climb": True}}))
        self.assertTrue(memfilter.memory_is_actionable({"physical": {"can_climb": False}}))
        self.assertTrue(memfilter.memory_is_actionable(
            {"preference": {"dislike_food": ["香菜"]}}))

    def test_drop_mountain_when_cannot_climb(self):
        ctx = "帽儿山：延吉近郊的山，可俯瞰全城。\n延边博物馆：免费，室内。\n水上市场：早市小吃多。"
        out, dropped, notes = memfilter.rule_filter_context(
            ctx, {"physical": {"can_climb": False}})
        self.assertNotIn("帽儿山", out)
        self.assertIn("延边博物馆", out)
        self.assertEqual(dropped, 1)
        self.assertTrue(any("不便爬山" in n for n in notes))

    def test_keep_all_when_climb_ok(self):
        ctx = "帽儿山：可俯瞰全城。\n延边博物馆：室内。"
        out, dropped, _ = memfilter.rule_filter_context(ctx, {"physical": {"can_climb": True}})
        self.assertIn("帽儿山", out)
        self.assertEqual(dropped, 0)

    def test_dislike_food_appends_note_without_deleting(self):
        ctx = "服务大楼冷面：主打荞麦冷面。\n丰茂串城：烤肉。"
        out, dropped, notes = memfilter.rule_filter_context(
            ctx, {"preference": {"dislike_food": ["香菜"]}})
        self.assertEqual(dropped, 0)
        self.assertIn("服务大楼冷面", out)
        self.assertIn("忌口", out)
        self.assertTrue(any("香菜" in n for n in notes))

    def test_dislike_poi_type_drops_line(self):
        ctx = "延边博物馆：室内展馆。\n中国朝鲜族民俗园：拍照好。"
        out, dropped, _ = memfilter.rule_filter_context(
            ctx, {"preference": {"dislike_poi_type": ["博物馆"]}})
        self.assertNotIn("延边博物馆", out)
        self.assertIn("民俗园", out)
        self.assertEqual(dropped, 1)

    def test_no_memory_returns_same_text(self):
        ctx = "帽儿山：可俯瞰全城。"
        out, dropped, notes = memfilter.rule_filter_context(ctx, {})
        self.assertEqual(out, ctx)
        self.assertEqual(dropped, 0)
        self.assertEqual(notes, [])


if __name__ == "__main__":
    unittest.main()
