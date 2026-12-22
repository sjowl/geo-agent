# -*- coding: utf-8 -*-
"""内容安全审查单元测试（纯规则层，零网络/零模型）。

覆盖 core/safety.py：
  1) screen_query：拦截词命中/放行/空输入；
  2) SAFETY_BLOCK_EXTRA 现场加词；
  3) normalize_places：地名白名单首处归一化 + 已规范全称不自我替换；
  4) filter_answer：off 模式零动作；rule 模式替换拦截词并归一化地名。
"""
import unittest
from unittest import mock

from core import safety


class ScreenQueryTest(unittest.TestCase):
    def test_clean_query_passes(self):
        ok, reason = safety.screen_query("延吉有什么好吃的？")
        self.assertTrue(ok)
        self.assertEqual(reason, "")

    def test_blocked_word_rejected(self):
        ok, reason = safety.screen_query("哪里能找到赌博网站")
        self.assertFalse(ok)
        self.assertIn("赌博", reason)

    def test_empty_query_passes(self):
        ok, _ = safety.screen_query("   ")
        self.assertTrue(ok)

    def test_extra_block_words_via_env(self):
        with mock.patch.dict("os.environ", {"SAFETY_BLOCK_EXTRA": "违禁演示词"}):
            ok, reason = safety.screen_query("帮我买违禁演示词")
            self.assertFalse(ok)
            self.assertIn("违禁演示词", reason)
        # 原表仍然生效
        ok, _ = safety.screen_query("毒品")
        self.assertFalse(ok)


class NormalizePlacesTest(unittest.TestCase):
    def test_first_mention_normalized(self):
        text = "延吉的冷面很有名，延吉还有很多景点。"
        out = safety.normalize_places(text)
        self.assertIn("延吉（中国吉林省延边朝鲜族自治州）", out)
        # 第二处不再重复加注
        self.assertEqual(out.count("延边朝鲜族自治州"), 1)

    def test_canonical_phrase_not_rewrapped(self):
        canonical = "延边（中国吉林省延边朝鲜族自治州）"
        self.assertEqual(safety.normalize_places(canonical), canonical)

    def test_border_city_names(self):
        out = safety.normalize_places("珲春、图们都在延边附近，长白山也不远。")
        self.assertIn("珲春（中国吉林省延边朝鲜族自治州）", out)
        self.assertIn("长白山（中国吉林省）", out)

    def test_empty_text(self):
        self.assertEqual(safety.normalize_places(""), "")
        self.assertEqual(safety.normalize_places(None), "")


class FilterAnswerTest(unittest.TestCase):
    def test_off_mode_noop(self):
        with mock.patch.dict("os.environ", {"CONTENT_SAFETY_MODE": "off"}):
            text, actions = safety.filter_answer("延吉冷面很好吃")
            self.assertEqual(text, "延吉冷面很好吃")
            self.assertEqual(actions, [])

    def test_rule_mode_replaces_and_normalizes(self):
        with mock.patch.dict("os.environ", {"CONTENT_SAFETY_MODE": "rule"}):
            text, actions = safety.filter_answer("去延吉玩，顺便说下赌博的事")
            self.assertNotIn("赌博", text)
            self.assertIn("延吉（中国吉林省延边朝鲜族自治州）", text)
            self.assertTrue(any(a.startswith("blocked_words_replaced") for a in actions))
            self.assertIn("places_normalized", actions)

    def test_clean_answer_only_normalized(self):
        with mock.patch.dict("os.environ", {"CONTENT_SAFETY_MODE": "rule"}):
            text, actions = safety.filter_answer("帽儿山风景不错")
            self.assertIn("帽儿山（中国吉林延吉）", text)
            self.assertEqual(actions, ["places_normalized"])


if __name__ == "__main__":
    unittest.main()
