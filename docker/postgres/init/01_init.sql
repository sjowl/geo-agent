-- ======================================================================
-- #23 存储分布式化 —— PostgreSQL 初始化脚本
-- ----------------------------------------------------------------------
-- 由 postgres:16-alpine 容器首次初始化空数据目录时经
-- /docker-entrypoint-initdb.d/01_init.sql 自动执行（compose 已只读挂载）。
-- 幂等：全部 CREATE ... IF NOT EXISTS，可重复执行。
--
-- 表结构与 core/store.py 的 SQLite _SCHEMA 逐表逐字段对齐：
--   * 时间戳统一 TEXT 存 UTC ISO8601 字符串（与 SQLite 版一致，便于跨库导出导入）；
--   * approved 用 SMALLINT（0/1），duration_hours 用 DOUBLE PRECISION；
--   * payload_json / meta_json / memory_json 用 TEXT 存 JSON 字符串。
--
-- 注意：
--   * 本脚本只建业务表；LangGraph checkpoint 表由 langgraph-checkpoint-postgres
--     的 PostgresSaver.setup() 自动创建（checkpoints / checkpoint_writes /
--     checkpoint_blobs / checkpoint_migrations），无需在此手工建表；
--   * 若数据卷已初始化过（非空），本脚本不会自动重跑，可手动执行：
--       docker exec -i geo-agent-postgres psql -U geoagent -d geoagent < 01_init.sql
--   * claim 抢占在应用层用条件 UPDATE ... RETURNING 完成（见 core/store.py
--     PostgresStore.claim_pending_review），索引 idx_pending_review_status
--     用于加速 WHERE review_id=? AND status='pending'。
-- ======================================================================

-- 会话表（对应 SQLite sessions）
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title      TEXT DEFAULT '',
    meta_json  TEXT DEFAULT '{}'
);

-- 消息表（对应 SQLite messages）
CREATE TABLE IF NOT EXISTS messages (
    id         BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    role       TEXT NOT NULL,
    content    TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta_json  TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);

-- 待审核表（对应 SQLite pending_reviews；#16 原子 claim 复用 status='resolved' 行）
CREATE TABLE IF NOT EXISTS pending_reviews (
    review_id      TEXT PRIMARY KEY,
    session_id     TEXT DEFAULT '',
    query          TEXT DEFAULT '',
    origin         TEXT DEFAULT '',
    destination    TEXT DEFAULT '',
    duration_hours DOUBLE PRECISION,
    payload_json   TEXT DEFAULT '{}',
    status         TEXT DEFAULT 'pending',
    created_at     TEXT NOT NULL,
    expires_at     TEXT,
    resolved_at    TEXT,
    approved       SMALLINT
);
CREATE INDEX IF NOT EXISTS idx_pending_session        ON pending_reviews(session_id);
CREATE INDEX IF NOT EXISTS idx_pending_status         ON pending_reviews(status);
-- claim 条件 UPDATE 的核心索引（review_id + status）
CREATE INDEX IF NOT EXISTS idx_pending_review_status  ON pending_reviews(review_id, status);

-- 审核审计表（对应 SQLite review_audit）
CREATE TABLE IF NOT EXISTS review_audit (
    id             BIGSERIAL PRIMARY KEY,
    review_id      TEXT DEFAULT '',
    session_id     TEXT DEFAULT '',
    query          TEXT DEFAULT '',
    origin         TEXT DEFAULT '',
    destination    TEXT DEFAULT '',
    duration_hours DOUBLE PRECISION,
    approved       SMALLINT,
    created_at     TEXT NOT NULL,
    resolved_at    TEXT,
    source         TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_session ON review_audit(session_id, id);

-- 记忆快照表（对应 SQLite memory_snapshots）
CREATE TABLE IF NOT EXISTS memory_snapshots (
    session_id  TEXT PRIMARY KEY,
    memory_json TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS memory_profile (
    profile_id     TEXT PRIMARY KEY,
    profile_json   TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    source_session TEXT DEFAULT ''
);

-- #P1 多用户画像：旧 memory_profile 只有单行（全站共用），上生产会串味。
-- 新表以 (user_id, profile_id) 为主键；旧表保留只读兼容、不再写入。
CREATE TABLE IF NOT EXISTS user_profile (
    user_id        TEXT NOT NULL DEFAULT 'default',
    profile_id     TEXT NOT NULL DEFAULT 'default',
    profile_json   TEXT NOT NULL,
    updated_at     TEXT NOT NULL,
    source_session TEXT DEFAULT '',
    PRIMARY KEY (user_id, profile_id)
);
-- 可选：#23 Redis 锁无需建表（SET NX PX + Lua，见 core/store.py _RedisLockManager）。
-- 可选：PG 咨询锁（pg_try_advisory_lock）为会话级内存锁，无需建表。
