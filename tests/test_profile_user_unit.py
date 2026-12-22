# -*- coding: utf-8 -*-
"""#P1 多用户画像单元测试（临时 SQLite，不依赖网络/大模型/PG）。

覆盖：
  1) user_id 归一化：空值/非法字符/超长 → default 或安全子串；
  2) 两个用户画像互不可见（隔离）；
  3) 清空某用户不影响另一用户；
  4) list_memory_users 能列出有画像的用户；
  5) memory.py 的 recall(user_id=...) 只召回该用户画像；
  6) 非 default 用户不回退 memory.json（避免读到本机单用户历史数据）。
"""
import importlib
import os
import tempfile
import unittest
from pathlib import Path

from core import memory as memory_mod


class UserProfileStoreUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_state_db = os.environ.get("STATE_DB")
        os.environ["STATE_DB"] = str(Path(self.tmp.name) / "user_profile_test.db")
        from core import store
        importlib.reload(store)
        self.store = store
        store.init_db()

    def tearDown(self):
        for uid in ("alice", "bob"):
            try:
                self.store.delete_memory_profile(user_id=uid)
            except Exception:
                pass
        if self._old_state_db is None:
            os.environ.pop("STATE_DB", None)
        else:
            os.environ["STATE_DB"] = self._old_state_db
        from core import store
        importlib.reload(store)

    def test_normalize_user_id(self):
        self.assertEqual(self.store.normalize_user_id(""), "default")
        self.assertEqual(self.store.normalize_user_id(None), "default")
        self.assertEqual(self.store.normalize_user_id("  alice  "), "alice")
        # 非法字符被剔除，不会拼出注入式 id
        self.assertEqual(self.store.normalize_user_id("a b/c;d"), "abcd")
        self.assertEqual(len(self.store.normalize_user_id("x" * 200)), 64)
        self.assertEqual(self.store.normalize_user_id("!!!###"), "default")

    def test_two_users_isolated(self):
        self.assertTrue(self.store.upsert_memory_profile(
            {"preference": {"dislike_food": ["香菜"]}}, "s_a", user_id="alice"))
        self.assertTrue(self.store.upsert_memory_profile(
            {"companion": "child"}, "s_b", user_id="bob"))

        a = self.store.get_memory_profile(user_id="alice")
        b = self.store.get_memory_profile(user_id="bob")
        self.assertEqual(a.get("preference", {}).get("dislike_food"), ["香菜"])
        self.assertNotIn("companion", a)
        self.assertEqual(b.get("companion"), "child")
        self.assertNotIn("preference", b)
        # 默认用户不受影响
        self.assertEqual(self.store.get_memory_profile(), {})

    def test_delete_one_user_keeps_other(self):
        self.store.upsert_memory_profile({"companion": "family"}, user_id="alice")
        self.store.upsert_memory_profile({"companion": "alone"}, user_id="bob")
        self.assertTrue(self.store.delete_memory_profile(user_id="alice"))
        self.assertEqual(self.store.get_memory_profile(user_id="alice"), {})
        self.assertEqual(self.store.get_memory_profile(user_id="bob").get("companion"), "alone")

    def test_list_memory_users(self):
        self.store.upsert_memory_profile({"companion": "family"}, user_id="alice")
        self.store.upsert_memory_profile({"companion": "child"}, user_id="bob")
        users = self.store.list_memory_users()
        self.assertIn("alice", users)
        self.assertIn("bob", users)


class UserProfileRecallUnitTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self._old_state_db = os.environ.get("STATE_DB")
        os.environ["STATE_DB"] = str(Path(self.tmp.name) / "user_recall_test.db")
        from core import store
        importlib.reload(store)
        self.store = store
        store.init_db()
        self.store.upsert_memory_profile(
            {"preference": {"dislike_food": ["香菜"]}}, user_id="alice")
        self.store.upsert_memory_profile(
            {"preference": {"dislike_food": ["折耳根"]}}, user_id="bob")

    def tearDown(self):
        for uid in ("alice", "bob"):
            try:
                self.store.delete_memory_profile(user_id=uid)
            except Exception:
                pass
        if self._old_state_db is None:
            os.environ.pop("STATE_DB", None)
        else:
            os.environ["STATE_DB"] = self._old_state_db
        from core import store
        importlib.reload(store)

    def test_recall_uses_requested_user(self):
        ctx_a = memory_mod.recall(query="推荐点吃的", user_id="alice")
        ctx_b = memory_mod.recall(query="推荐点吃的", user_id="bob")
        self.assertEqual(ctx_a["user_id"], "alice")
        self.assertIn("香菜", ctx_a["prompt_text"])
        self.assertNotIn("折耳根", ctx_a["prompt_text"])
        self.assertIn("折耳根", ctx_b["prompt_text"])

    def test_non_default_user_no_memory_json_fallback(self):
        # carol 没有画像；即使 memory.json 里有内容，也不能让 carol 读到（单机文件只属于 default）
        prof = memory_mod.load_profile(user_id="carol")
        self.assertEqual({k: v for k, v in prof.items() if not k.startswith("_")}, {})


if __name__ == "__main__":
    unittest.main()
