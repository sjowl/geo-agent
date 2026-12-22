# -*- coding: utf-8 -*-
"""#P2 状态库迁移：SQLite（state/geo_agent.db）→ PostgreSQL。

为什么需要它：多副本部署时业务状态（会话/消息/待审/审计/记忆快照/画像）必须共享，
SQLite 只是单机文件。脚本把现有数据原样搬过去，**幂等**（重复跑不会重复插入）。

用法（在 API 容器里跑，容器内有 psycopg 与 /app/state）：

    docker exec yanji_agent_api python /app/demo/migrate_state_to_pg.py run \
        --sqlite /app/state/geo_agent.db \
        --pg "$DATABASE_URL"        # 或在容器环境里自动读 DATABASE_URL

    # 只看差量、不写入
    docker exec yanji_agent_api python /app/demo/migrate_state_to_pg.py run --dry-run

    # 迁移后核对行数（切 STATE_BACKEND=postgres 之前跑一遍）
    docker exec yanji_agent_api python /app/demo/migrate_state_to_pg.py verify

判据：每张表 "PG 行数 >= SQLite 行数"，且序列（messages.id / review_audit.id）已推进到最大值，
否则后续自增插入会撞主键。
"""
import argparse
import os
import shutil
import sqlite3
import sys
import tempfile

TABLES = [
    # (表名, 主键列（复合主键用列表）, 是否自增 id)
    ("sessions", "session_id", False),
    ("messages", "id", True),
    ("pending_reviews", "review_id", False),
    ("review_audit", "id", True),
    ("memory_snapshots", "session_id", False),
    ("memory_profiles_placeholder", None, False),  # 占位，下面单独处理画像表
    ("user_profile", ["user_id", "profile_id"], False),
]
TABLES = [t for t in TABLES if t[1]]


def _sqlite_cols(conn, table):
    try:
        return [r[1] for r in conn.execute("PRAGMA table_info(%s)" % table)]
    except sqlite3.Error:
        return []


def _pg_cols(cur, table):
    cur.execute(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema='public' AND table_name=%s ORDER BY ordinal_position",
        (table,),
    )
    return [r[0] for r in cur.fetchall()]


def _sig(cols, pk):
    """生成 ON CONFLICT 子句：复合主键用 (a,b)，单主键直接列名。"""
    if isinstance(pk, list):
        return "(" + ", ".join(pk) + ")"
    return "(%s)" % pk


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("cmd", nargs="?", default="run", choices=["run", "verify"])
    ap.add_argument("--sqlite", default=os.getenv("STATE_DB", "/app/state/geo_agent.db"))
    ap.add_argument("--pg", default=os.getenv("DATABASE_URL") or os.getenv("STATE_DATABASE_URL") or "")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--no-copy", action="store_true", help="直接读原库（宿主机跑时用）")
    ap.add_argument("--batch", type=int, default=500)
    args = ap.parse_args()

    if not args.pg:
        print("❌ 缺少 PG 连接串：--pg 或环境变量 DATABASE_URL")
        return 2
    if not os.path.exists(args.sqlite):
        print("❌ SQLite 不存在：%s" % args.sqlite)
        return 2

    import psycopg

    # Docker Desktop 的 9p 挂载对 WAL 库的跨进程打开不稳定（API 进程能开、新进程报
    # "unable to open database file"），所以先拷一份到本地 /tmp 再读，避免假失败。
    src = args.sqlite
    if not args.no_copy:
        tmpdir = tempfile.mkdtemp(prefix="migrate_state_")
        src = os.path.join(tmpdir, "geo_agent.db")
        shutil.copy2(args.sqlite, src)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(args.sqlite + suffix):
                shutil.copy2(args.sqlite + suffix, src + suffix)
        print("· 已复制快照：%s → %s" % (args.sqlite, src))

    lite = sqlite3.connect(src)
    lite.row_factory = sqlite3.Row
    pg = psycopg.connect(args.pg, autocommit=True, prepare_threshold=0)

    summary = []
    with pg.cursor() as cur:
        # user_profile 在旧 PG 卷里可能还没建（init.sql 只在空卷执行），先补建
        cur.execute(
            """
            CREATE TABLE IF NOT EXISTS user_profile (
                user_id TEXT NOT NULL DEFAULT 'default',
                profile_id TEXT NOT NULL DEFAULT 'default',
                profile_json TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                source_session TEXT DEFAULT '',
                PRIMARY KEY (user_id, profile_id)
            )
            """
        )

        for table, pk, has_serial in TABLES:
            s_cols = _sqlite_cols(lite, table)
            if not s_cols:
                print("· %-18s 源表不存在，跳过" % table)
                continue
            p_cols = _pg_cols(cur, table)
            cols = [c for c in s_cols if c in p_cols]
            if not cols:
                print("· %-18s 目标表不存在或列不匹配，跳过" % table)
                continue

            rows = lite.execute("SELECT %s FROM %s" % (", ".join(cols), table)).fetchall()
            before = _count(cur, table)
            inserted = 0
            if rows and not args.dry_run:
                placeholders = ", ".join(["%s"] * len(cols))
                sql = (
                    "INSERT INTO %s (%s) VALUES (%s) ON CONFLICT %s DO NOTHING"
                    % (table, ", ".join(cols), placeholders, _sig(cols, pk))
                )
                for start in range(0, len(rows), args.batch):
                    chunk = rows[start:start + args.batch]
                    params = [tuple(r[c] for c in cols) for r in chunk]
                    cur.executemany(sql, params)
                    inserted += max(cur.rowcount, 0)
            after = _count(cur, table)
            if has_serial and not args.dry_run:
                # 显式写入了 id，必须把序列推到最大值，否则后续自增会撞主键
                cur.execute(
                    "SELECT setval(pg_get_serial_sequence(%s, 'id'), "
                    "GREATEST(COALESCE((SELECT MAX(id) FROM %s), 1), 1))"
                    % ("%s", table),
                    (table,),
                )
            summary.append((table, len(rows), before, after, inserted))
            print("· %-18s 源=%d  PG前=%d  PG后=%d  新插入≈%d%s"
                  % (table, len(rows), before, after, inserted, "（dry-run）" if args.dry_run else ""))

    ok = True
    print("\n" + "-" * 78)
    for table, src, before, after, _ in summary:
        good = after >= src
        ok = ok and good
        print("%s %-18s SQLite=%d  PG=%d" % ("[OK]" if good else "[NG]", table, src, after))
    print("-" * 78)
    print("汇总：%s（%d 张表）" % ("PG 行数均不少于 SQLite" if ok else "存在缺行，请重跑或检查列映射", len(summary)))

    lite.close()
    pg.close()
    return 0 if ok else 1


def _count(cur, table):
    cur.execute("SELECT COUNT(*) FROM %s" % table)
    return int(cur.fetchone()[0])


if __name__ == "__main__":
    sys.exit(main())
