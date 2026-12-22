# -*- coding: utf-8 -*-
"""
tests/test_store_expiry_unit.py
===============================
#P2-20261218 待审过期过滤的单元测试。

要点：list_pending_reviews() 必须在查询层就把 expires_at <= now 的记录过滤掉，
否则超过 TTL 的待审会一直以 status='pending' 出现在 /reviews/pending。

用临时 SQLite（STATE_DB 指向 temp 目录）隔离，不碰真实 state/geo_agent.db。
"""
import importlib
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))


def _iso(delta_seconds: int) -> str:
    """与 store._now_iso / _expiry_iso 同格式（毫秒 + Z），保证可字典序比较。"""
    ts = datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)
    return ts.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class StoreExpiryUnitTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory(prefix="geo_store_test_")
        os.environ["STATE_DB"] = str(Path(cls._tmp.name) / "test_store.db")
        from core import store  # noqa: WPS433  必须在设置 STATE_DB 之后导入/重载

        cls.store = importlib.reload(store)
        assert cls.store.init_db(), "临时库建表失败"

    @classmethod
    def tearDownClass(cls):
        try:
            if getattr(cls.store, "_CONN", None) is not None:
                cls.store._CONN.close()
                cls.store._CONN = None
        except Exception:  # noqa: BLE001
            pass
        os.environ.pop("STATE_DB", None)
        cls._tmp.cleanup()

    def setUp(self):
        st = self.store
        st.save_pending_review("r-valid", "s1", "从延吉西站到帽儿山怎么走", expires_at=_iso(600))
        st.save_pending_review("r-expired", "s1", "过期样例", expires_at=_iso(-60))
        st.save_pending_review("r-expired-2", "s2", "另一个过期样例", expires_at=_iso(-3600))
        st.save_pending_review("r-noexpiry", "s2", "无过期时间样例", expires_at="")

    def test_expired_rows_are_filtered_out(self):
        ids = {r["review_id"] for r in self.store.list_pending_reviews()}
        self.assertIn("r-valid", ids)
        self.assertIn("r-noexpiry", ids)          # 空 expires_at 视为不过期
        self.assertNotIn("r-expired", ids)        # 核心断言：过期的不再返回
        self.assertNotIn("r-expired-2", ids)

    def test_session_filter_still_works_with_ttl(self):
        ids_s1 = {r["review_id"] for r in self.store.list_pending_reviews("s1")}
        self.assertEqual(ids_s1, {"r-valid"})
        ids_s2 = {r["review_id"] for r in self.store.list_pending_reviews("s2")}
        self.assertEqual(ids_s2, {"r-noexpiry"})

    def test_get_expired_returns_none(self):
        self.assertIsNone(self.store.get_pending_review("r-expired"))
        self.assertIsNotNone(self.store.get_pending_review("r-valid"))

    def test_expired_row_kept_in_db_for_cleanup_script(self):
        """读过滤不改写数据：物理清扫仍由 deploy/cleanup_state.py 负责。"""
        rows = self.store._query_all(
            "SELECT review_id, status FROM pending_reviews WHERE review_id=?", ("r-expired",)
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["status"], "pending")

    def test_resolved_not_listed(self):
        self.store.resolve_pending_review("r-valid", approved=True)
        ids = {r["review_id"] for r in self.store.list_pending_reviews("s1")}
        self.assertNotIn("r-valid", ids)


if __name__ == "__main__":
    unittest.main()
