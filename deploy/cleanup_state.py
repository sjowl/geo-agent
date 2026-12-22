# -*- coding: utf-8 -*-
"""#25 状态库清理（在 yanji_agent_api 容器内运行）

解决的问题：
  - 冒烟 / 演练 / 演示历史在 pending_reviews 里越积越多，/reviews/pending 会
    把早已过期的记录也列出来（68 条待审很难看，也不符合业务语义）；
  - 测试会话（persist- / smoke- / int-restart- 前缀）会污染会话列表。

动作（默认 dry-run，只报数不改）：
  1) 把 expires_at 已过期、状态仍是 pending 的记录标记为 expired；
  2) 可选 --include-test：删除测试前缀会话的 sessions / messages /
     pending_reviews / review_audit / memory_snapshots 行。

用法（宿主）：
  docker cp deploy/cleanup_state.py yanji_agent_api:/tmp/cleanup_state.py
  docker exec yanji_agent_api python /tmp/cleanup_state.py            # 预演
  docker exec yanji_agent_api python /tmp/cleanup_state.py --apply    # 执行
  docker exec yanji_agent_api python /tmp/cleanup_state.py --apply --include-test
"""
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone, timedelta

DB = os.environ.get("STATE_DB", "/app/state/geo_agent.db")
TEST_PREFIXES = ("persist-", "smoke-", "int-restart-", "int-", "e2e-", "dist-")
TABLES = ("messages", "pending_reviews", "review_audit", "memory_snapshots", "sessions")


def now_iso():
    return datetime.now(timezone.utc).astimezone().isoformat()


def main():
    apply = "--apply" in sys.argv
    include_test = "--include-test" in sys.argv
    out = {"db": DB, "apply": apply, "include_test": include_test, "ts": now_iso(), "steps": {}}

    if not os.path.exists(DB):
        out["error"] = "状态库不存在：%s" % DB
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 1

    conn = sqlite3.connect(DB, timeout=15)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # 1) 过期未决 → expired
    cutoff = now_iso()
    cur.execute(
        "SELECT COUNT(*) AS n FROM pending_reviews WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?",
        (cutoff,),
    )
    expired_n = cur.fetchone()["n"]
    if apply and expired_n:
        cur.execute(
            "UPDATE pending_reviews SET status='expired', resolved_at=? "
            "WHERE status='pending' AND expires_at IS NOT NULL AND expires_at < ?",
            (cutoff, cutoff),
        )
        conn.commit()
    out["steps"]["expired_pending"] = {"matched": expired_n, "updated": expired_n if apply else 0}

    # 2) 测试会话清理
    like_clause = " OR ".join(["session_id LIKE ?"] * len(TEST_PREFIXES))
    params = tuple(p + "%" for p in TEST_PREFIXES)
    test_counts = {}
    for table in TABLES:
        cur.execute("SELECT COUNT(*) AS n FROM %s WHERE %s" % (table, like_clause), params)
        test_counts[table] = cur.fetchone()["n"]
    deleted = {}
    if apply and include_test:
        for table in TABLES:
            cur.execute("DELETE FROM %s WHERE %s" % (table, like_clause), params)
            deleted[table] = cur.rowcount
        conn.commit()
    out["steps"]["test_sessions"] = {"matched": test_counts, "deleted": deleted}

    # 3) 收尾统计
    cur.execute("SELECT status, COUNT(*) AS n FROM pending_reviews GROUP BY status")
    out["pending_by_status"] = {r["status"]: r["n"] for r in cur.fetchall()}
    cur.execute("SELECT COUNT(*) AS n FROM sessions")
    out["sessions_total"] = cur.fetchone()["n"]
    conn.close()

    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
