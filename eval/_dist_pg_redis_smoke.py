# -*- coding: utf-8 -*-
"""#15c PG/Redis live 最小冒烟（在 --rm 临时 python 容器内运行，接入 geo-smoke-net）。

前置：geo-smoke-pg / geo-smoke-redis 已启动并健康；本容器环境变量：
  DATABASE_URL=postgresql://geoagent:***@geo-smoke-pg:5432/geoagent
  REDIS_URL=redis://geo-smoke-redis:6379/0
  PYTHONPATH=/app（挂载 <project-root>:/app）

验证：
  PG  : PostgresStore.ping/init_db/save_pending_review；两线程并发 claim 恰好一成一败；
        release_claim 后可再次 claim；清理测试行。
  Redis: _RedisLockManager SET NX PX 加锁、重复加锁失败、错 token Lua 释放失败、
        正确 token 释放成功、释放后可重获；raw redis ping 佐证连通。
结果写 /app/eval/_dist_pg_redis_live_result.json（宿主 <project-root>\\eval\\）。
"""
import json
import os
import sys
import uuid
import threading
import traceback
import datetime

RESULT = {
    "task": "#15c live pg/redis smoke",
    "timestamp": datetime.datetime.now().astimezone().isoformat(),
    "pg": {},
    "redis": {},
    "all_pass": False,
}


def pg_section():
    out = {"executed": True}
    try:
        import psycopg  # noqa: F401  依赖探测
        from core.store import PostgresStore

        url = os.environ["DATABASE_URL"]
        store = PostgresStore(url)
        out["ping"] = bool(store.ping())
        out["init_db"] = bool(store.init_db())

        rid = "smoke-pg-" + uuid.uuid4().hex[:12]
        sid = "smoke-sess-" + uuid.uuid4().hex[:8]
        saved = store.save_pending_review(
            rid, sid, "#15c smoke 并发抢占测试",
            origin="延吉", destination="长春", duration_hours=4.9,
            payload={"smoke": True},
        )
        out["save_pending_review"] = bool(saved)

        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            results.append(store.claim_pending_review(rid, session_id=sid))

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        claimed = [r for r in results if r.get("claimed")]
        not_claimed = [r for r in results if not r.get("claimed")]
        out["concurrent_claim"] = {
            "winners": len(claimed),
            "losers": len(not_claimed),
            "winner_reason": claimed[0].get("reason") if claimed else None,
            "loser_reason": not_claimed[0].get("reason") if not_claimed else None,
            "results": [{"claimed": r.get("claimed"), "reason": r.get("reason")} for r in results],
        }

        rel = store.release_claim(rid)
        out["release_claim"] = bool(rel)
        reclaim = store.claim_pending_review(rid, session_id=sid)
        out["reclaim_after_release"] = {
            "claimed": bool(reclaim.get("claimed")),
            "reason": reclaim.get("reason"),
        }

        with store._connect() as conn, conn.cursor() as cur:
            cur.execute("DELETE FROM pending_reviews WHERE review_id=%s", (rid,))
            conn.commit()
        out["cleanup_row_deleted"] = True

        out["pass"] = bool(
            saved and out["ping"] and len(claimed) == 1 and len(not_claimed) == 1
            and rel and reclaim.get("claimed")
        )
    except Exception as e:  # noqa: BLE001
        out["pass"] = False
        out["error"] = repr(e)
        out["traceback"] = traceback.format_exc()[-1500:]
    RESULT["pg"] = out


def redis_section():
    out = {"executed": True}
    try:
        from core.store import _RedisLockManager

        url = os.environ["REDIS_URL"]
        mgr = _RedisLockManager(url)
        key = "smoke:lock:" + uuid.uuid4().hex[:12]

        t1 = mgr.acquire(key, ttl=30)
        out["acquire_first"] = bool(t1)
        t2 = mgr.acquire(key, ttl=30)
        out["acquire_second_blocked"] = (t2 is None)
        wrong = mgr.release(key, "wrong-token")
        out["release_wrong_token"] = bool(wrong)
        ok = mgr.release(key, t1)
        out["release_correct"] = bool(ok)
        t3 = mgr.acquire(key, ttl=30)
        out["reacquire_after_release"] = bool(t3)
        ok2 = mgr.release(key, t3)
        out["release_after_reacquire"] = bool(ok2)

        import redis as _redis
        r = _redis.Redis.from_url(url, decode_responses=True)
        out["raw_ping"] = bool(r.ping())
        out["pass"] = bool(
            t1 and t2 is None and wrong is False and ok and t3 and ok2 and out["raw_ping"]
        )
    except Exception as e:  # noqa: BLE001
        out["pass"] = False
        out["error"] = repr(e)
        out["traceback"] = traceback.format_exc()[-1500:]
    RESULT["redis"] = out


pg_section()
redis_section()
RESULT["all_pass"] = bool(RESULT["pg"].get("pass") and RESULT["redis"].get("pass"))

with open("/app/eval/_dist_pg_redis_live_result.json", "w", encoding="utf-8") as f:
    json.dump(RESULT, f, ensure_ascii=False, indent=2)
print("LIVE_SMOKE_RESULT " + json.dumps(RESULT, ensure_ascii=False))
sys.exit(0 if RESULT["all_pass"] else 2)
