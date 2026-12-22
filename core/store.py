# -*- coding: utf-8 -*-
"""
core/store.py
=============
#10 状态持久化后端（纯标准库 sqlite3，不引入重依赖）。

职责：
    1. 会话 / 消息 / 人工审核待审记录 / 审核审计 / 会话记忆快照 五张表的读写；
    2. 数据库默认路径 /app/state/geo_agent.db，可用环境变量 STATE_DB 覆盖；
       相对路径按容器工作目录 /app 解析，本地（无 /app）回退到项目根 ./state；
    3. WAL 模式 + check_same_thread=False + 进程内锁，适配 FastAPI 线程池；
    4. 所有写操作 try/except 容错：DB 不可用时自动降级为进程内内存字典，
       绝不阻断 /chat 主链路（重启后内存降级数据会丢失，仅作兜底）。

表结构：
    sessions          会话主表（session_id PK, 标题/时间/meta）
    messages          会话消息（自增 id, role/content/meta）
    pending_reviews   未决人工审核（review_id PK, 起终点/时长/载荷/状态/过期时间）
    review_audit      审核决策审计（自增 id, approved/来源 source/时间戳）
    memory_snapshots  会话级记忆快照（session_id PK, memory_json）

说明：本模块只负责存储，不调用大模型、不依赖 core.agent，可独立 import / 单测。
"""

import os
import json
import sqlite3
import threading
import uuid
import zlib
from abc import ABC, abstractmethod
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

# ----------------------------------------------------------------------
# 1) 路径解析：STATE_DB 覆盖；默认 /app/state/geo_agent.db；本地回退 ./state
# ----------------------------------------------------------------------
def _resolve_db_path() -> Path:
    env_db = (os.getenv("STATE_DB") or "").strip()
    if env_db:
        p = Path(env_db)
        if not p.is_absolute():
            # 相对路径：容器内按 /app 工作目录解析；本地无 /app 时按当前工作目录
            if Path("/app").is_dir():
                p = Path("/app") / p
            else:
                p = Path.cwd() / p
        return p
    if Path("/app").is_dir():
        return Path("/app/state/geo_agent.db")
    return Path.cwd() / "state" / "geo_agent.db"


DB_PATH: Path = _resolve_db_path()
STATE_DIR: Path = DB_PATH.parent

# 待审审核默认 TTL（秒），与 fastapi_server 模块级内存字典保持一致
REVIEW_TTL_SECONDS = 600

# ----------------------------------------------------------------------
# 2) 进程内连接 / 锁 / 内存降级
# ----------------------------------------------------------------------
_LOCK = threading.RLock()
_CONN: Optional[sqlite3.Connection] = None
_DB_OK: bool = False

# DB 不可用时的内存兜底（结构与表对应；仅进程生命周期内有效）
_MEM_FALLBACK: Dict[str, Any] = {
    "sessions": {},          # session_id -> row dict
    "messages": [],          # list[dict]，带自增 id
    "pending_reviews": {},   # review_id -> row dict
    "audit": [],             # list[dict]，带自增 id
    "memory_snapshots": {},  # session_id -> memory dict
    "memory_profile": {},    # profile_id -> row dict（旧：单用户画像，保留只读兼容）
    "user_profile": {},      # "user_id|profile_id" -> row dict（#P1 多用户画像）
}
_MEM_MSG_ID = 0
_MEM_AUDIT_ID = 0

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title TEXT DEFAULT '',
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS pending_reviews (
    review_id TEXT PRIMARY KEY,
    session_id TEXT DEFAULT '',
    query TEXT DEFAULT '',
    origin TEXT DEFAULT '',
    destination TEXT DEFAULT '',
    duration_hours REAL,
    payload_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    resolved_at TEXT,
    approved INTEGER
);
CREATE INDEX IF NOT EXISTS idx_pending_session ON pending_reviews(session_id);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_reviews(status);
CREATE TABLE IF NOT EXISTS review_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    review_id TEXT DEFAULT '',
    session_id TEXT DEFAULT '',
    query TEXT DEFAULT '',
    origin TEXT DEFAULT '',
    destination TEXT DEFAULT '',
    duration_hours REAL,
    approved INTEGER,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    source TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_session ON review_audit(session_id, id);
CREATE TABLE IF NOT EXISTS memory_snapshots (
    session_id TEXT PRIMARY KEY,
    memory_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_profile (
    profile_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_session TEXT DEFAULT ''
);
-- #P1 多用户画像：旧 memory_profile 只支持单行（全站共用），上生产会串味。
-- 新表以 (user_id, profile_id) 为主键，旧表保留只读兼容、不再写入。
CREATE TABLE IF NOT EXISTS user_profile (
    user_id TEXT NOT NULL DEFAULT 'default',
    profile_id TEXT NOT NULL DEFAULT 'default',
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_session TEXT DEFAULT '',
    PRIMARY KEY (user_id, profile_id)
);
"""


def _now_iso() -> str:
    """UTC ISO8601（毫秒 + Z），字符串可直接字典序比较。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _expiry_iso(ttl_seconds: int = REVIEW_TTL_SECONDS) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=ttl_seconds)).strftime(
        "%Y-%m-%dT%H:%M:%S.%f"
    )[:-3] + "Z"


def _ensure_conn() -> bool:
    """惰性建立连接并建表；失败返回 False（后续走内存降级）。"""
    global _CONN, _DB_OK
    if _CONN is not None and _DB_OK:
        return True
    with _LOCK:
        if _CONN is not None and _DB_OK:
            return True
        try:
            STATE_DIR.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(DB_PATH), check_same_thread=False, timeout=30)
            conn.row_factory = sqlite3.Row
            # WAL：并发读写更稳；busy_timeout 避免锁等待直接报错
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA busy_timeout=30000")
            conn.executescript(_SCHEMA)
            conn.commit()
            _CONN = conn
            _DB_OK = True
            print(f"✅ [#10] 状态库已初始化：{DB_PATH}")
            return True
        except Exception as e:
            _DB_OK = False
            _CONN = None
            print(f"⚠️ [#10] 状态库初始化失败，降级内存存储（不阻断主链路）：{e}")
            return False


def init_db() -> bool:
    """幂等初始化数据库与表；返回是否 DB 可用。"""
    return _ensure_conn()


def _row_to_dict(row: sqlite3.Row) -> Dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def _loads_json(text: Any, default: Any) -> Any:
    if not text:
        return default
    try:
        return json.loads(text)
    except Exception:
        return default


def _execute_write(sql: str, params: tuple = ()) -> Optional[sqlite3.Cursor]:
    """写操作统一入口：加锁 + 提交 + 容错；DB 不可用返回 None。"""
    if not _ensure_conn():
        return None
    try:
        with _LOCK:
            cur = _CONN.execute(sql, params)
            _CONN.commit()
            return cur
    except Exception as e:
        print(f"⚠️ [#10] DB 写失败（已容错）：{e} | sql={sql[:80]}")
        return None


def _query_all(sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
    if not _ensure_conn():
        return []
    try:
        with _LOCK:
            rows = _CONN.execute(sql, params).fetchall()
        return [_row_to_dict(r) for r in rows]
    except Exception as e:
        print(f"⚠️ [#10] DB 查询失败（已容错）：{e} | sql={sql[:80]}")
        return []


def _query_one(sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
    if not _ensure_conn():
        return None
    try:
        with _LOCK:
            row = _CONN.execute(sql, params).fetchone()
        return _row_to_dict(row) if row else None
    except Exception as e:
        print(f"⚠️ [#10] DB 查询失败（已容错）：{e} | sql={sql[:80]}")
        return None


# ----------------------------------------------------------------------
# 3) 会话
# ----------------------------------------------------------------------
def upsert_session(session_id: str, title: str = "", meta: Optional[Dict[str, Any]] = None) -> bool:
    """创建或更新会话；title/meta 为空时不覆盖旧值。"""
    if not session_id:
        return False
    now = _now_iso()
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    # DB 路径
    cur = _execute_write(
        """
        INSERT INTO sessions (session_id, created_at, updated_at, title, meta_json)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET
            updated_at = excluded.updated_at,
            title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE sessions.title END,
            meta_json = CASE WHEN excluded.meta_json <> '{}' THEN excluded.meta_json ELSE sessions.meta_json END
        """,
        (session_id, now, now, title or "", meta_json),
    )
    if cur is not None:
        return True
    # 内存降级
    with _LOCK:
        old = _MEM_FALLBACK["sessions"].get(session_id) or {}
        _MEM_FALLBACK["sessions"][session_id] = {
            "session_id": session_id,
            "created_at": old.get("created_at", now),
            "updated_at": now,
            "title": title or old.get("title", ""),
            "meta_json": meta_json if meta else old.get("meta_json", "{}"),
        }
    return True


def get_session(session_id: str) -> Optional[Dict[str, Any]]:
    if not session_id:
        return None
    row = _query_one("SELECT * FROM sessions WHERE session_id=?", (session_id,))
    if row:
        row["meta"] = _loads_json(row.pop("meta_json", "{}"), {})
        return row
    with _LOCK:
        return _MEM_FALLBACK["sessions"].get(session_id)


# ----------------------------------------------------------------------
# 4) 消息
# ----------------------------------------------------------------------
def append_message(session_id: str, role: str, content: str, meta: Optional[Dict[str, Any]] = None) -> bool:
    """追加一条会话消息。"""
    if not session_id:
        return False
    now = _now_iso()
    meta_json = json.dumps(meta or {}, ensure_ascii=False)
    cur = _execute_write(
        "INSERT INTO messages (session_id, role, content, created_at, meta_json) VALUES (?, ?, ?, ?, ?)",
        (session_id, role, content or "", now, meta_json),
    )
    if cur is not None:
        return True
    with _LOCK:
        global _MEM_MSG_ID
        _MEM_MSG_ID += 1
        _MEM_FALLBACK["messages"].append({
            "id": _MEM_MSG_ID,
            "session_id": session_id,
            "role": role,
            "content": content or "",
            "created_at": now,
            "meta_json": meta_json,
        })
    return True


def list_messages(session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
    """按时间正序返回最近 limit 条消息（id 升序）。"""
    if not session_id:
        return []
    limit = max(1, min(int(limit or 50), 500))
    rows = _query_all(
        "SELECT id, session_id, role, content, created_at, meta_json FROM messages "
        "WHERE session_id=? ORDER BY id ASC LIMIT ?",
        (session_id, limit),
    )
    if rows:
        for r in rows:
            r["meta"] = _loads_json(r.pop("meta_json", "{}"), {})
        return rows
    # 内存降级
    with _LOCK:
        items = [m for m in _MEM_FALLBACK["messages"] if m.get("session_id") == session_id]
        items = items[-limit:]
        out = []
        for m in items:
            mm = dict(m)
            mm["meta"] = _loads_json(mm.pop("meta_json", "{}"), {})
            out.append(mm)
        return out


# ----------------------------------------------------------------------
# 5) 未决人工审核
# ----------------------------------------------------------------------
def save_pending_review(review_id: str, session_id: str, query: str,
                        origin: str = "", destination: str = "",
                        duration_hours: Optional[float] = None,
                        payload: Optional[Dict[str, Any]] = None,
                        status: str = "pending",
                        expires_at: Optional[str] = None) -> bool:
    """写入/覆盖一条未决审核（review_id 唯一）。"""
    if not review_id:
        return False
    now = _now_iso()
    expires_at = expires_at or _expiry_iso()
    payload_json = json.dumps(payload or {}, ensure_ascii=False)
    cur = _execute_write(
        """
        INSERT INTO pending_reviews
            (review_id, session_id, query, origin, destination, duration_hours,
             payload_json, status, created_at, expires_at, resolved_at, approved)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
        ON CONFLICT(review_id) DO UPDATE SET
            session_id=excluded.session_id, query=excluded.query, origin=excluded.origin,
            destination=excluded.destination, duration_hours=excluded.duration_hours,
            payload_json=excluded.payload_json, status=excluded.status,
            expires_at=excluded.expires_at
        """,
        (review_id, session_id or "", query or "", origin or "", destination or "",
         duration_hours, payload_json, status, now, expires_at),
    )
    if cur is not None:
        return True
    with _LOCK:
        _MEM_FALLBACK["pending_reviews"][review_id] = {
            "review_id": review_id, "session_id": session_id or "", "query": query or "",
            "origin": origin or "", "destination": destination or "",
            "duration_hours": duration_hours, "payload_json": payload_json,
            "status": status, "created_at": now, "expires_at": expires_at,
            "resolved_at": None, "approved": None,
        }
    return True


def _decorate_pending(row: Dict[str, Any]) -> Dict[str, Any]:
    row["payload"] = _loads_json(row.pop("payload_json", "{}"), {})
    # approved 落库为 0/1，对外统一为 bool；未决（NULL）保持 None
    if row.get("approved") is not None:
        row["approved"] = bool(row["approved"])
    return row


def _normalize_audit(row: Dict[str, Any]) -> Dict[str, Any]:
    """审计行对外归一化：approved 0/1 -> bool。"""
    row = dict(row)
    if row.get("approved") is not None:
        row["approved"] = bool(row["approved"])
    return row


def get_pending_review(review_id: str) -> Optional[Dict[str, Any]]:
    """按 review_id 取未决审核；已过期（status=pending 且 expires_at 早于现在）返回 None
    并顺手把状态置为 expired。"""
    if not review_id:
        return None
    row = _query_one("SELECT * FROM pending_reviews WHERE review_id=?", (review_id,))
    if row:
        if row.get("status") == "pending" and row.get("expires_at") and row["expires_at"] < _now_iso():
            _execute_write("UPDATE pending_reviews SET status='expired' WHERE review_id=?", (review_id,))
            return None
        return _decorate_pending(row)
    with _LOCK:
        item = _MEM_FALLBACK["pending_reviews"].get(review_id)
        if not item:
            return None
        if item.get("status") == "pending" and item.get("expires_at") and item["expires_at"] < _now_iso():
            item["status"] = "expired"
            return None
        return _decorate_pending(dict(item))


def list_pending_reviews(session_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出 pending 状态审核；session_id 为空时返回全部。

    P2-20261218：查询层过滤已过期的待审（expires_at <= now），避免超过 TTL 的记录
    继续以 status='pending' 出现在 /reviews/pending。此函数只做读过滤、无副作用；
    物理清扫（把过期行改写成 status='expired'）仍由 deploy/cleanup_state.py 负责。
    """
    now = _now_iso()
    ttl_sql = "(expires_at IS NULL OR expires_at = '' OR expires_at > ?)"
    if session_id:
        rows = _query_all(
            "SELECT * FROM pending_reviews WHERE status='pending' AND session_id=? "
            f"AND {ttl_sql} ORDER BY created_at DESC",
            (session_id, now),
        )
    else:
        rows = _query_all(
            "SELECT * FROM pending_reviews WHERE status='pending' "
            f"AND {ttl_sql} ORDER BY created_at DESC",
            (now,),
        )
    if rows:
        return [_decorate_pending(r) for r in rows]
    with _LOCK:
        items = [
            dict(v) for v in _MEM_FALLBACK["pending_reviews"].values()
            if v.get("status") == "pending"
            and (not session_id or v.get("session_id") == session_id)
            and not (v.get("expires_at") and v["expires_at"] <= now)
        ]
        return [_decorate_pending(m) for m in sorted(items, key=lambda x: x.get("created_at", ""), reverse=True)]


def resolve_pending_review(review_id: str, approved: bool, status: str = "resolved",
                           source: str = "") -> bool:
    """审核决策落库：更新状态/结论/解决时间。

    source 仅为调用方兼容保留（标识恢复路径，如 interrupt / memory_ttl / memory_fallback_miss）；
    pending_reviews 表无 source 列，决策来源统一写入 review_audit.source（见 insert_audit）。
    """
    if not review_id:
        return False
    now = _now_iso()
    cur = _execute_write(
        "UPDATE pending_reviews SET status=?, resolved_at=?, approved=? WHERE review_id=?",
        (status, now, 1 if approved else 0, review_id),
    )
    if cur is not None:
        return cur.rowcount > 0
    with _LOCK:
        item = _MEM_FALLBACK["pending_reviews"].get(review_id)
        if item:
            item["status"] = status
            item["resolved_at"] = now
            item["approved"] = 1 if approved else 0
            return True
    return False


# ----------------------------------------------------------------------
# 5b) #16 并发幂等：原子抢占（claim）与失败回滚（release）
# ----------------------------------------------------------------------
def _classify_claim_fail(row: Optional[Dict[str, Any]], session_id: str = "") -> str:
    """claim 未抢到的原因分类（供调用方决定直接拒绝还是回退内存降级）。"""
    if not row:
        return "not_found"
    status = row.get("status")
    if status == "resolved":
        return "already_consumed"
    if status == "expired":
        return "expired"
    if status == "claimed":
        return "claimed"
    if session_id and row.get("session_id") and row.get("session_id") != session_id:
        return "session_mismatch"
    return "not_pending"


def claim_pending_review(review_id: str, session_id: str = "",
                         approved: Optional[bool] = None, source: str = "") -> Dict[str, Any]:
    """#16 原子抢占待审记录（并发幂等核心，修复 TOCTOU）。

    单条条件 UPDATE：仅当 review_id 命中且 status='pending'（可选 session_id 匹配）时，
    把状态置为 resolved 并写入 approved/resolved_at；cursor.rowcount==1 即抢占成功（赢家）。
    赢家才允许调用方执行 Command(resume) 与写 review_audit；输家返回 claimed=False 与原因，
    调用方禁止再次 resume、禁止重复写审计。

    - session_id 为空串时不做会话匹配（内存 miss 补审计等兜底路径使用）；
    - source 仅为调用方语义保留（pending_reviews 表无 source 列，审计来源写 review_audit.source）；
    - DB 不可用时降级到进程内内存字典，同样在锁内完成「状态判定 + 置位」的原子抢占。

    返回：{"claimed": bool, "reason": str, "row": dict|None}
    """
    if not review_id:
        return {"claimed": False, "reason": "invalid_review_id", "row": None}
    now = _now_iso()
    approved_int = 1 if approved else 0
    if _ensure_conn():
        try:
            with _LOCK:
                cur = _CONN.execute(
                    """
                    UPDATE pending_reviews
                       SET status='resolved', resolved_at=?, approved=?
                     WHERE review_id=? AND status='pending'
                       AND (? = '' OR session_id = ?)
                    """,
                    (now, approved_int, review_id, session_id or "", session_id or ""),
                )
                _CONN.commit()
                if cur.rowcount == 1:
                    row = _CONN.execute(
                        "SELECT * FROM pending_reviews WHERE review_id=?", (review_id,)
                    ).fetchone()
                    return {
                        "claimed": True,
                        "reason": "claimed",
                        "row": _decorate_pending(_row_to_dict(row)) if row else None,
                    }
                # 未抢到：回读该行并分类原因（already_consumed/expired/session_mismatch/...）
                row = _CONN.execute(
                    "SELECT * FROM pending_reviews WHERE review_id=?", (review_id,)
                ).fetchone()
                d = _row_to_dict(row) if row else None
                return {
                    "claimed": False,
                    "reason": _classify_claim_fail(d, session_id or ""),
                    "row": _decorate_pending(d) if d else None,
                }
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#16] 原子 claim 失败（转内存降级）：{e}")
    # DB 不可用：进程内内存字典降级（锁内判定+置位，保证同进程并发原子）
    with _LOCK:
        item = _MEM_FALLBACK["pending_reviews"].get(review_id)
        if not item:
            return {"claimed": False, "reason": "not_found", "row": None}
        if item.get("status") != "pending":
            reason = ("already_consumed" if item.get("status") == "resolved"
                       else item.get("status", "not_pending"))
            return {"claimed": False, "reason": reason, "row": _decorate_pending(dict(item))}
        if session_id and item.get("session_id") and item.get("session_id") != session_id:
            return {"claimed": False, "reason": "session_mismatch", "row": _decorate_pending(dict(item))}
        item["status"] = "resolved"
        item["resolved_at"] = now
        item["approved"] = approved_int
        return {"claimed": True, "reason": "claimed", "row": _decorate_pending(dict(item))}


def release_claim(review_id: str) -> bool:
    """#16 赢家 resume 失败时回滚 claim：resolved -> pending，清空 resolved_at/approved。

    仅回滚当前仍为 resolved 的行（避免误清其他赢家已结案记录）；返回是否实际回滚。
    """
    if not review_id:
        return False
    cur = _execute_write(
        "UPDATE pending_reviews SET status='pending', resolved_at=NULL, approved=NULL "
        "WHERE review_id=? AND status='resolved'",
        (review_id,),
    )
    if cur is not None:
        return cur.rowcount > 0
    with _LOCK:
        item = _MEM_FALLBACK["pending_reviews"].get(review_id)
        if item and item.get("status") == "resolved":
            item["status"] = "pending"
            item["resolved_at"] = None
            item["approved"] = None
            return True
    return False


# ----------------------------------------------------------------------
# 6) 审核审计
# ----------------------------------------------------------------------
def insert_audit(review_id: str, session_id: str, query: str,
                 origin: str = "", destination: str = "",
                 duration_hours: Optional[float] = None,
                 approved: bool = False, source: str = "") -> bool:
    """写入一条审核决策审计（source 标识恢复路径：interrupt / memory_ttl / memory_fallback_miss）。"""
    now = _now_iso()
    cur = _execute_write(
        """
        INSERT INTO review_audit
            (review_id, session_id, query, origin, destination, duration_hours,
             approved, created_at, resolved_at, source)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (review_id or "", session_id or "", query or "", origin or "", destination or "",
         duration_hours, 1 if approved else 0, now, now, source or ""),
    )
    if cur is not None:
        return True
    with _LOCK:
        global _MEM_AUDIT_ID
        _MEM_AUDIT_ID += 1
        _MEM_FALLBACK["audit"].append({
            "id": _MEM_AUDIT_ID, "review_id": review_id or "", "session_id": session_id or "",
            "query": query or "", "origin": origin or "", "destination": destination or "",
            "duration_hours": duration_hours, "approved": 1 if approved else 0,
            "created_at": now, "resolved_at": now, "source": source or "",
        })
    return True


def list_audit(session_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
    """按时间倒序返回审计记录。"""
    limit = max(1, min(int(limit or 50), 500))
    if session_id:
        rows = _query_all(
            "SELECT * FROM review_audit WHERE session_id=? ORDER BY id DESC LIMIT ?",
            (session_id, limit),
        )
    else:
        rows = _query_all("SELECT * FROM review_audit ORDER BY id DESC LIMIT ?", (limit,))
    if rows:
        return [_normalize_audit(r) for r in rows]
    with _LOCK:
        items = [a for a in _MEM_FALLBACK["audit"] if not session_id or a.get("session_id") == session_id]
        return [_normalize_audit(a) for a in sorted(items, key=lambda x: x.get("id", 0), reverse=True)[:limit]]


# ----------------------------------------------------------------------
# 7) 会话记忆快照
# ----------------------------------------------------------------------
def upsert_memory_snapshot(session_id: str, memory: Dict[str, Any]) -> bool:
    """写入/覆盖某会话的记忆快照。"""
    if not session_id:
        return False
    now = _now_iso()
    memory_json = json.dumps(memory or {}, ensure_ascii=False)
    cur = _execute_write(
        """
        INSERT INTO memory_snapshots (session_id, memory_json, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(session_id) DO UPDATE SET memory_json=excluded.memory_json, updated_at=excluded.updated_at
        """,
        (session_id, memory_json, now),
    )
    if cur is not None:
        return True
    with _LOCK:
        _MEM_FALLBACK["memory_snapshots"][session_id] = {"memory_json": memory_json, "updated_at": now}
    return True


def get_memory_snapshot(session_id: str) -> Dict[str, Any]:
    """读取会话记忆快照；无则返回 {}。"""
    if not session_id:
        return {}
    row = _query_one("SELECT memory_json FROM memory_snapshots WHERE session_id=?", (session_id,))
    if row:
        return _loads_json(row.get("memory_json"), {})
    with _LOCK:
        item = _MEM_FALLBACK["memory_snapshots"].get(session_id)
        return _loads_json(item.get("memory_json"), {}) if item else {}


def delete_memory_snapshot(session_id: str) -> bool:
    """删除某会话记忆快照（scope=session 重置）。"""
    if not session_id:
        return False
    cur = _execute_write("DELETE FROM memory_snapshots WHERE session_id=?", (session_id,))
    if cur is not None:
        return True
    with _LOCK:
        _MEM_FALLBACK["memory_snapshots"].pop(session_id, None)
    return True


# ----------------------------------------------------------------------
# 7.4) 跨会话偏好画像（#P1 多用户：user_profile，主键 (user_id, profile_id)）
#      旧表 memory_profile（单行 profile_id='default'）保留只读，不再写入。
# ----------------------------------------------------------------------
PROFILE_ID = "default"
USER_ID_DEFAULT = "default"


def normalize_user_id(user_id: Any) -> str:
    """用户 id 归一化：空值 -> default；只保留字母数字下划线短横线，最长 64。"""
    raw = str(user_id or "").strip()
    if not raw:
        return USER_ID_DEFAULT
    safe = "".join(ch for ch in raw if ch.isalnum() or ch in "_-")[:64]
    return safe or USER_ID_DEFAULT


def _profile_fallback_key(user_id: str, profile_id: str) -> str:
    return f"{user_id}|{profile_id}"


def _pg_backend_if_active():
    """#P2 若工厂已切到 PG，则模块级画像函数要转发给 PG 后端。

    背景：core/memory.py 等老调用方直接 import 本模块的函数，不会经过 get_store()；
    STATE_BACKEND=postgres 时若这些函数仍写 SQLite，画像就会"一半在 PG、一半在 SQLite"，
    多副本下互相看不见。SQLiteStore 的适配器本身就是委托本函数，故必须排除它，避免递归。
    """
    be = globals().get("_STORE_SINGLETON")
    return be if isinstance(be, PostgresStore) else None


def upsert_memory_profile(profile: Dict[str, Any], source_session: str = "",
                          user_id: str = USER_ID_DEFAULT,
                          profile_id: str = PROFILE_ID) -> bool:
    """整份覆盖写入某用户的跨会话偏好画像（画像本身是合并后的结果，写入即快照）。"""
    _pg = _pg_backend_if_active()
    if _pg is not None:
        return _pg.upsert_memory_profile(profile, source_session=source_session,
                                         user_id=user_id, profile_id=profile_id)
    user_id = normalize_user_id(user_id)
    now = _now_iso()
    profile_json = json.dumps(profile or {}, ensure_ascii=False)
    cur = _execute_write(
        """
        INSERT INTO user_profile (user_id, profile_id, profile_json, updated_at, source_session)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT(user_id, profile_id) DO UPDATE SET
            profile_json=excluded.profile_json,
            updated_at=excluded.updated_at,
            source_session=excluded.source_session
        """,
        (user_id, profile_id, profile_json, now, source_session or ""),
    )
    if cur is not None:
        return True
    with _LOCK:
        _MEM_FALLBACK["user_profile"][_profile_fallback_key(user_id, profile_id)] = {
            "profile_json": profile_json, "updated_at": now, "source_session": source_session or "",
        }
    return True


def get_memory_profile(user_id: str = USER_ID_DEFAULT,
                       profile_id: str = PROFILE_ID) -> Dict[str, Any]:
    """读取某用户画像；无记录返回 {}（调用方自行回退 memory.json）。"""
    _pg = _pg_backend_if_active()
    if _pg is not None:
        return _pg.get_memory_profile(user_id=user_id, profile_id=profile_id)
    user_id = normalize_user_id(user_id)
    row = _query_one(
        "SELECT profile_json, updated_at, source_session FROM user_profile "
        "WHERE user_id=? AND profile_id=?",
        (user_id, profile_id),
    )
    if not row:
        with _LOCK:
            row = _MEM_FALLBACK["user_profile"].get(_profile_fallback_key(user_id, profile_id))
    if not row:
        return {}
    data = _loads_json(row.get("profile_json"), {})
    if isinstance(data, dict):
        data = dict(data)
    else:
        data = {}
    data["_updated_at"] = row.get("updated_at") or ""
    data["_source_session"] = row.get("source_session") or ""
    return data


def delete_memory_profile(user_id: str = USER_ID_DEFAULT,
                          profile_id: str = PROFILE_ID) -> bool:
    """清空某用户画像（/memory/profile/reset 调用）。"""
    _pg = _pg_backend_if_active()
    if _pg is not None:
        return _pg.delete_memory_profile(user_id=user_id, profile_id=profile_id)
    user_id = normalize_user_id(user_id)
    cur = _execute_write(
        "DELETE FROM user_profile WHERE user_id=? AND profile_id=?", (user_id, profile_id)
    )
    if cur is not None:
        return True
    with _LOCK:
        _MEM_FALLBACK["user_profile"].pop(_profile_fallback_key(user_id, profile_id), None)
    return True


def list_memory_users(limit: int = 50) -> List[str]:
    """列出有画像的用户 id（运维/演示用，按最近更新倒序）。"""
    _pg = _pg_backend_if_active()
    if _pg is not None:
        return _pg.list_memory_users(limit=limit)
    rows = _query_all(
        "SELECT user_id, MAX(updated_at) AS ts FROM user_profile "
        "GROUP BY user_id ORDER BY ts DESC LIMIT ?",
        (int(limit),),
    )
    if rows:
        return [r.get("user_id") or "" for r in rows if r.get("user_id")]
    with _LOCK:
        keys = list(_MEM_FALLBACK["user_profile"].keys())
    return sorted({k.split("|")[0] for k in keys})[: int(limit)]


# ----------------------------------------------------------------------
# 8) 运维辅助
# ----------------------------------------------------------------------
def state_dir() -> Path:
    """返回状态目录（DB 所在目录；compose 已挂载 ./state，容器重建后仍持久）。

    供 memory.json 重置备份等需要落到宿主机挂载目录的辅助文件使用；
    目录不存在时尝试创建，创建失败回退当前工作目录下的 ./state。
    """
    try:
        d = DB_PATH.parent
        d.mkdir(parents=True, exist_ok=True)
        return d
    except Exception:
        return Path.cwd() / "state"


def db_status() -> Dict[str, Any]:
    """返回当前存储状态（供健康检查/排查使用）。"""
    return {
        "db_path": str(DB_PATH),
        "db_ok": bool(_DB_OK),
        "fallback": not bool(_DB_OK),
    }


# ======================================================================
# #23 存储后端抽象（分布式化，纯增量；上方模块级函数与注释全部原样保留）
# ----------------------------------------------------------------------
# 设计原则：
#   1) 上方模块级函数（SQLite 实现 + 内存降级 + #16 原子 claim/release）保持不变，
#      旧调用方（fastapi_server、demo 脚本、历史评测）继续直接 import 调用，行为一致；
#   2) 本区段新增 StoreBackend 抽象、SQLiteStore 适配器（委托上方函数，不复制 SQL）、
#      PostgresStore（psycopg 可选依赖）与 get_store() 工厂；
#   3) STATE_BACKEND=sqlite（默认）/ postgres；缺 psycopg、缺 DATABASE_URL、连不上 PG
#      时工厂明确告警并回退 SQLiteStore，绝不阻断主链路；
#   4) 分布式锁 STATE_LOCK_BACKEND=sqlite（默认，进程内）/ postgres / redis；
#      缺依赖或连不上时回退本地锁并告警，不阻断主链路。
# 依赖策略：psycopg / redis 均为函数内延迟导入，本模块在无这些包时仍可正常 import。
# ======================================================================

# PG 建表 DDL：与上方 SQLite _SCHEMA 逐表逐字段对齐（字段名/默认值语义一致）。
# 时间戳统一用 TEXT 存 UTC ISO8601 字符串（与 SQLite 版一致，便于跨库导出导入）；
# approved 用 SMALLINT（0/1），duration_hours 用 DOUBLE PRECISION。
# 生产初始化脚本另见 docker/postgres/init/01_init.sql（compose profile 首次启动自动执行）。
_PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    title TEXT DEFAULT '',
    meta_json TEXT DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS messages (
    id BIGSERIAL PRIMARY KEY,
    session_id TEXT NOT NULL,
    role TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    meta_json TEXT DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, id);
CREATE TABLE IF NOT EXISTS pending_reviews (
    review_id TEXT PRIMARY KEY,
    session_id TEXT DEFAULT '',
    query TEXT DEFAULT '',
    origin TEXT DEFAULT '',
    destination TEXT DEFAULT '',
    duration_hours DOUBLE PRECISION,
    payload_json TEXT DEFAULT '{}',
    status TEXT DEFAULT 'pending',
    created_at TEXT NOT NULL,
    expires_at TEXT,
    resolved_at TEXT,
    approved SMALLINT
);
CREATE INDEX IF NOT EXISTS idx_pending_session ON pending_reviews(session_id);
CREATE INDEX IF NOT EXISTS idx_pending_status ON pending_reviews(status);
CREATE INDEX IF NOT EXISTS idx_pending_review_status ON pending_reviews(review_id, status);
CREATE TABLE IF NOT EXISTS review_audit (
    id BIGSERIAL PRIMARY KEY,
    review_id TEXT DEFAULT '',
    session_id TEXT DEFAULT '',
    query TEXT DEFAULT '',
    origin TEXT DEFAULT '',
    destination TEXT DEFAULT '',
    duration_hours DOUBLE PRECISION,
    approved SMALLINT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    source TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_session ON review_audit(session_id, id);
CREATE TABLE IF NOT EXISTS memory_snapshots (
    session_id TEXT PRIMARY KEY,
    memory_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS memory_profile (
    profile_id TEXT PRIMARY KEY,
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_session TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS user_profile (
    user_id TEXT NOT NULL DEFAULT 'default',
    profile_id TEXT NOT NULL DEFAULT 'default',
    profile_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    source_session TEXT DEFAULT '',
    PRIMARY KEY (user_id, profile_id)
);
"""


class StoreBackend(ABC):
    """存储后端接口：方法面与上方模块级函数一一对应（fastapi_server 只依赖该接口）。"""

    @abstractmethod
    def init_db(self) -> bool: ...

    @abstractmethod
    def upsert_session(self, session_id: str, title: str = "",
                       meta: Optional[Dict[str, Any]] = None) -> bool: ...

    @abstractmethod
    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    def append_message(self, session_id: str, role: str, content: str,
                      meta: Optional[Dict[str, Any]] = None) -> bool: ...

    @abstractmethod
    def list_messages(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def save_pending_review(self, review_id: str, session_id: str, query: str,
                            origin: str = "", destination: str = "",
                            duration_hours: Optional[float] = None,
                            payload: Optional[Dict[str, Any]] = None,
                            status: str = "pending",
                            expires_at: Optional[str] = None) -> bool: ...

    @abstractmethod
    def get_pending_review(self, review_id: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    def list_pending_reviews(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def resolve_pending_review(self, review_id: str, approved: bool, status: str = "resolved",
                               source: str = "") -> bool: ...

    @abstractmethod
    def claim_pending_review(self, review_id: str, session_id: str = "",
                            approved: Optional[bool] = None, source: str = "") -> Dict[str, Any]: ...

    @abstractmethod
    def release_claim(self, review_id: str) -> bool: ...

    @abstractmethod
    def insert_audit(self, review_id: str, session_id: str, query: str,
                      origin: str = "", destination: str = "",
                      duration_hours: Optional[float] = None,
                      approved: bool = False, source: str = "") -> bool: ...

    @abstractmethod
    def list_audit(self, session_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]: ...

    @abstractmethod
    def upsert_memory_snapshot(self, session_id: str, memory: Dict[str, Any]) -> bool: ...

    @abstractmethod
    def get_memory_snapshot(self, session_id: str) -> Dict[str, Any]: ...

    @abstractmethod
    def delete_memory_snapshot(self, session_id: str) -> bool: ...

    @abstractmethod
    def upsert_memory_profile(self, profile: Dict[str, Any], source_session: str = "",
                              user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool: ...

    @abstractmethod
    def get_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                           profile_id: str = PROFILE_ID) -> Dict[str, Any]: ...

    @abstractmethod
    def delete_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool: ...

    @abstractmethod
    def list_memory_users(self, limit: int = 50) -> List[str]: ...

    # #P1 非抽象：用户 id 归一化是纯函数，两种后端共用（fastapi 注入的是实例，不是模块）
    @staticmethod
    def normalize_user_id(user_id: Any) -> str:
        return normalize_user_id(user_id)

    @abstractmethod
    def state_dir(self) -> Path: ...

    @abstractmethod
    def db_status(self) -> Dict[str, Any]: ...


class SQLiteStore(StoreBackend):
    """SQLite 后端适配器：全部方法委托上方既有模块级函数（含内存降级与 #16 原子 claim）。

    保留类形式是为了让 get_store() 工厂与 PostgresStore 有统一接口；
    不复制任何 SQL 逻辑，默认（STATE_BACKEND 未设置）行为与旧版完全一致。
    """

    def init_db(self) -> bool:
        return init_db()

    def upsert_session(self, session_id: str, title: str = "",
                       meta: Optional[Dict[str, Any]] = None) -> bool:
        return upsert_session(session_id, title=title, meta=meta)

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        return get_session(session_id)

    def append_message(self, session_id: str, role: str, content: str,
                       meta: Optional[Dict[str, Any]] = None) -> bool:
        return append_message(session_id, role, content, meta=meta)

    def list_messages(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        return list_messages(session_id, limit=limit)

    def save_pending_review(self, review_id: str, session_id: str, query: str,
                            origin: str = "", destination: str = "",
                            duration_hours: Optional[float] = None,
                            payload: Optional[Dict[str, Any]] = None,
                            status: str = "pending",
                            expires_at: Optional[str] = None) -> bool:
        return save_pending_review(
            review_id, session_id, query, origin=origin, destination=destination,
            duration_hours=duration_hours, payload=payload, status=status, expires_at=expires_at,
        )

    def get_pending_review(self, review_id: str) -> Optional[Dict[str, Any]]:
        return get_pending_review(review_id)

    def list_pending_reviews(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        return list_pending_reviews(session_id=session_id)

    def resolve_pending_review(self, review_id: str, approved: bool, status: str = "resolved",
                               source: str = "") -> bool:
        return resolve_pending_review(review_id, approved, status=status, source=source)

    def claim_pending_review(self, review_id: str, session_id: str = "",
                             approved: Optional[bool] = None, source: str = "") -> Dict[str, Any]:
        return claim_pending_review(review_id, session_id=session_id, approved=approved, source=source)

    def release_claim(self, review_id: str) -> bool:
        return release_claim(review_id)

    def insert_audit(self, review_id: str, session_id: str, query: str,
                     origin: str = "", destination: str = "",
                     duration_hours: Optional[float] = None,
                     approved: bool = False, source: str = "") -> bool:
        return insert_audit(
            review_id, session_id, query, origin=origin, destination=destination,
            duration_hours=duration_hours, approved=approved, source=source,
        )

    def list_audit(self, session_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        return list_audit(session_id=session_id, limit=limit)

    def upsert_memory_snapshot(self, session_id: str, memory: Dict[str, Any]) -> bool:
        return upsert_memory_snapshot(session_id, memory)

    def get_memory_snapshot(self, session_id: str) -> Dict[str, Any]:
        return get_memory_snapshot(session_id)

    def delete_memory_snapshot(self, session_id: str) -> bool:
        return delete_memory_snapshot(session_id)

    def upsert_memory_profile(self, profile: Dict[str, Any], source_session: str = "",
                              user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool:
        return upsert_memory_profile(profile, source_session=source_session,
                                     user_id=user_id, profile_id=profile_id)

    def get_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                           profile_id: str = PROFILE_ID) -> Dict[str, Any]:
        return get_memory_profile(user_id=user_id, profile_id=profile_id)

    def delete_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool:
        return delete_memory_profile(user_id=user_id, profile_id=profile_id)

    def list_memory_users(self, limit: int = 50) -> List[str]:
        return list_memory_users(limit=limit)

    def state_dir(self) -> Path:
        return state_dir()

    def db_status(self) -> Dict[str, Any]:
        return db_status()


# ----------------------------------------------------------------------
# #23 分布式锁（可选；STATE_LOCK_BACKEND=sqlite|postgres|redis）
# ----------------------------------------------------------------------
class _LocalLockManager:
    """进程内锁（默认 sqlite 后端）：同进程多线程互斥；跨进程/多实例不互斥。

    注意：SQLite 审核抢占的正确性由条件 UPDATE ... WHERE status='pending' 的
    原子性保证（见上方 claim_pending_review），不依赖本锁；本锁仅用于需要
    显式临界区的可选场景。
    """

    backend = "sqlite"

    def __init__(self) -> None:
        self._guard = threading.RLock()
        self._locks: Dict[str, threading.RLock] = {}

    def acquire(self, key: str, ttl: int = 30) -> Optional[str]:
        with self._guard:
            lk = self._locks.setdefault(key, threading.RLock())
        lk.acquire()
        return f"local-{os.getpid()}-{threading.get_ident()}-{uuid.uuid4().hex}"

    def release(self, key: str, token: str) -> bool:
        with self._guard:
            lk = self._locks.get(key)
        if lk is None:
            return False
        try:
            lk.release()
        except RuntimeError:
            return False
        return True


class _RedisLockManager:
    """redis-py 分布式锁：SET key token NX PX <ttl> + 唯一 token + Lua 脚本比对释放。

    释放脚本原子性：仅当 key 当前值等于本持有者 token 时才 DEL，避免误删他人锁。
    """

    backend = "redis"

    _RELEASE_LUA = """
    if redis.call('get', KEYS[1]) == ARGV[1] then
        return redis.call('del', KEYS[1])
    else
        return 0
    end
    """

    def __init__(self, url: str) -> None:
        import redis  # 可选依赖（requirements.optional.txt）
        self._r = redis.Redis.from_url(
            url, socket_timeout=5, socket_connect_timeout=5, decode_responses=True,
        )
        self._r.ping()

    def acquire(self, key: str, ttl: int = 30) -> Optional[str]:
        token = uuid.uuid4().hex
        ok = self._r.set(key, token, nx=True, px=max(1, int(ttl)) * 1000)
        return token if ok else None

    def release(self, key: str, token: str) -> bool:
        try:
            return bool(self._r.eval(self._RELEASE_LUA, 1, key, token))
        except Exception as e:  # noqa: BLE001 - 释放失败仅告警，不阻断主链路
            print(f"⚠️ [#23] Redis 锁释放失败（不阻断）：{e}")
            return False


class _PostgresLockManager:
    """PostgreSQL 咨询锁（pg_try_advisory_lock / pg_advisory_unlock）。

    key 经 crc32 映射为 32-bit 整数；会话级锁，连接关闭时由 PG 自动释放。
    """

    backend = "postgres"

    def __init__(self, conn_str: str) -> None:
        import psycopg  # 可选依赖（requirements.optional.txt）
        self._conn = psycopg.connect(conn_str, autocommit=True, connect_timeout=8)

    def acquire(self, key: str, ttl: int = 30) -> Optional[str]:
        h = zlib.crc32(key.encode("utf-8")) & 0x7FFFFFFF
        with self._conn.cursor() as cur:
            cur.execute("SELECT pg_try_advisory_lock(%s)", (h,))
            ok = cur.fetchone()[0]
        return f"pg-{h}" if ok else None

    def release(self, key: str, token: str) -> bool:
        try:
            h = int(token.split("-", 1)[1])
            with self._conn.cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock(%s)", (h,))
                return bool(cur.fetchone()[0])
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG 咨询锁释放失败（不阻断）：{e}")
            return False


_LOCK_MANAGER: Optional[Any] = None
_LOCK_MANAGER_LOCK = threading.RLock()


def get_lock_manager() -> Any:
    """按 STATE_LOCK_BACKEND 取锁管理器单例（sqlite 默认 / postgres / redis）。

    缺依赖、缺连接串或连不上时打印告警并回退进程内本地锁，绝不抛断主链路。
    """
    global _LOCK_MANAGER
    if _LOCK_MANAGER is not None:
        return _LOCK_MANAGER
    with _LOCK_MANAGER_LOCK:
        if _LOCK_MANAGER is not None:
            return _LOCK_MANAGER
        backend = (os.getenv("STATE_LOCK_BACKEND") or "sqlite").strip().lower()
        try:
            if backend == "redis":
                url = (os.getenv("REDIS_URL") or "redis://localhost:6379/0").strip()
                _LOCK_MANAGER = _RedisLockManager(url)
                print("✅ [#23] 分布式锁后端：redis（SET NX PX + Lua 比对释放）")
            elif backend == "postgres":
                url = (os.getenv("DATABASE_URL") or os.getenv("STATE_DATABASE_URL") or "").strip()
                if not url:
                    raise RuntimeError("STATE_LOCK_BACKEND=postgres 需要配置 DATABASE_URL")
                _LOCK_MANAGER = _PostgresLockManager(url)
                print("✅ [#23] 分布式锁后端：postgres（pg_advisory_lock）")
            else:
                _LOCK_MANAGER = _LocalLockManager()
        except Exception as e:  # noqa: BLE001 - 任何不可用都回退本地锁
            print(f"⚠️ [#23] 锁后端 {backend!r} 不可用，回退进程内本地锁（不阻断主链路）：{e}")
            _LOCK_MANAGER = _LocalLockManager()
            _LOCK_MANAGER.backend = "sqlite-fallback"
        return _LOCK_MANAGER


class PostgresStore(StoreBackend):
    """PostgreSQL 后端（可选依赖 psycopg[binary] v3）。

    - 连接串由 DATABASE_URL（或 STATE_DATABASE_URL）提供；
    - 表结构与 SQLite _SCHEMA 对齐（见 _PG_SCHEMA 与 docker/postgres/init/01_init.sql）；
    - claim 用单条条件 UPDATE ... RETURNING 实现行级原子抢占（等价 SQLite 原子 UPDATE）；
      也可改用 BEGIN; SELECT ... FOR UPDATE SKIP LOCKED; UPDATE; COMMIT 行锁方案，
      二者在并发下都保证只有一个赢家；
    - 任何连接/SQL 异常都被捕获并返回失败结构，不向调用方抛断主链路；
      工厂 get_store() 在 ping() 失败时直接回退 SQLiteStore。
    """

    def __init__(self, conn_str: str = "") -> None:
        self.conn_str = (
            conn_str or os.getenv("DATABASE_URL") or os.getenv("STATE_DATABASE_URL") or ""
        ).strip()
        if not self.conn_str:
            raise RuntimeError("STATE_BACKEND=postgres 但未配置 DATABASE_URL/STATE_DATABASE_URL")
        try:
            import psycopg  # noqa: F401 - 仅探测依赖是否可用
        except Exception as e:  # noqa: BLE001
            raise ImportError(
                f"psycopg 未安装（可选依赖：psycopg[binary]，见 requirements.optional.txt）：{e}"
            ) from e
        self._psycopg = None

    def _connect(self):
        import psycopg
        if self._psycopg is None:
            self._psycopg = psycopg
        # connect_timeout 避免 PG 不可达时长时间挂起；application_name 便于 PG 侧排查。
        return self._psycopg.connect(
            self.conn_str, connect_timeout=8, application_name="geo-agent-store",
        )

    def ping(self) -> bool:
        """工厂初始化连通性检查：SELECT 1；失败抛异常由工厂回退。"""
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
        return True

    @staticmethod
    def _row_to_dict(cur, row) -> Dict[str, Any]:
        if row is None:
            return {}
        cols = [d[0] for d in cur.description]
        return dict(zip(cols, row))

    # #P2 真 bug 修复：psycopg 的 cursor 离开 with 后 description 为空，
    # 原先 "with 里 fetch → with 外 _row_to_dict(cur, row)" 会抛
    # 'NoneType' object is not iterable（表现为 list_messages/list_audit 等方法一律返回空，
    # 迁移到 PG 后 /sessions/{id}/messages 直接查不到历史）。
    # 下面两个助手在 with 内部就把列名固化下来，调用方无需关心游标生命周期。
    def _query_all(self, sql: str, params: tuple = ()) -> List[Dict[str, Any]]:
        with self._connect() as conn:
            with conn.cursor() as cur:
                cur.execute(sql, params)
                cols = [d[0] for d in (cur.description or [])]
                return [dict(zip(cols, r)) for r in (cur.fetchall() or [])]

    def _query_one(self, sql: str, params: tuple = ()) -> Optional[Dict[str, Any]]:
        rows = self._query_all(sql, params)
        return rows[0] if rows else None

    @staticmethod
    def _mask_conn_str(conn_str: str) -> str:
        """日志/状态输出脱敏：隐藏密码，仅保留 scheme/host/db。"""
        try:
            if "@" in conn_str:
                head, tail = conn_str.split("@", 1)
                scheme = head.split("://", 1)[0] if "://" in head else "postgresql"
                user = head.split("://", 1)[1].split(":", 1)[0] if "://" in head else "user"
                db = tail.split("/", 1)[1].split("?", 1)[0] if "/" in tail else ""
                host = tail.split("/", 1)[0]
                return f"{scheme}://{user}:***@{host}/{db}"
        except Exception:  # noqa: BLE001
            pass
        return "postgresql://***"

    def init_db(self) -> bool:
        try:
            with self._connect() as conn:
                with conn.cursor() as cur:
                    cur.execute(_PG_SCHEMA)
                conn.commit()
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PostgresStore init_db 失败：{e}")
            return False

    def upsert_session(self, session_id: str, title: str = "",
                       meta: Optional[Dict[str, Any]] = None) -> bool:
        if not session_id:
            return False
        now = _now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO sessions (session_id, created_at, updated_at, title, meta_json)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (session_id) DO UPDATE SET
                        updated_at = EXCLUDED.updated_at,
                        title = CASE WHEN EXCLUDED.title <> '' THEN EXCLUDED.title ELSE sessions.title END,
                        meta_json = CASE WHEN EXCLUDED.meta_json <> '{}' THEN EXCLUDED.meta_json ELSE sessions.meta_json END
                    """,
                    (session_id, now, now, title or "", meta_json),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG upsert_session 失败：{e}")
            return False

    def get_session(self, session_id: str) -> Optional[Dict[str, Any]]:
        if not session_id:
            return None
        try:
            d = self._query_one("SELECT * FROM sessions WHERE session_id=%s", (session_id,))
            if not d:
                return None
            d["meta"] = _loads_json(d.pop("meta_json", "{}"), {})
            return d
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG get_session 失败：{e}")
            return None

    def append_message(self, session_id: str, role: str, content: str,
                       meta: Optional[Dict[str, Any]] = None) -> bool:
        if not session_id:
            return False
        now = _now_iso()
        meta_json = json.dumps(meta or {}, ensure_ascii=False)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "INSERT INTO messages (session_id, role, content, created_at, meta_json) "
                    "VALUES (%s, %s, %s, %s, %s)",
                    (session_id, role, content or "", now, meta_json),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG append_message 失败：{e}")
            return False

    def list_messages(self, session_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        if not session_id:
            return []
        limit = max(1, min(int(limit or 50), 500))
        try:
            rows = self._query_all(
                "SELECT id, session_id, role, content, created_at, meta_json FROM messages "
                "WHERE session_id=%s ORDER BY id ASC LIMIT %s",
                (session_id, limit),
            )
            out = []
            for d in rows:
                d["meta"] = _loads_json(d.pop("meta_json", "{}"), {})
                out.append(d)
            return out
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG list_messages 失败：{e}")
            return []

    def save_pending_review(self, review_id: str, session_id: str, query: str,
                            origin: str = "", destination: str = "",
                            duration_hours: Optional[float] = None,
                            payload: Optional[Dict[str, Any]] = None,
                            status: str = "pending",
                            expires_at: Optional[str] = None) -> bool:
        if not review_id:
            return False
        now = _now_iso()
        expires_at = expires_at or _expiry_iso()
        payload_json = json.dumps(payload or {}, ensure_ascii=False)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO pending_reviews
                        (review_id, session_id, query, origin, destination, duration_hours,
                         payload_json, status, created_at, expires_at, resolved_at, approved)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL)
                    ON CONFLICT (review_id) DO UPDATE SET
                        session_id=EXCLUDED.session_id, query=EXCLUDED.query, origin=EXCLUDED.origin,
                        destination=EXCLUDED.destination, duration_hours=EXCLUDED.duration_hours,
                        payload_json=EXCLUDED.payload_json, status=EXCLUDED.status,
                        expires_at=EXCLUDED.expires_at
                    """,
                    (review_id, session_id or "", query or "", origin or "", destination or "",
                     duration_hours, payload_json, status, now, expires_at),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG save_pending_review 失败：{e}")
            return False

    def get_pending_review(self, review_id: str) -> Optional[Dict[str, Any]]:
        if not review_id:
            return None
        try:
            d = self._query_one("SELECT * FROM pending_reviews WHERE review_id=%s", (review_id,))
            if not d:
                return None
            if d.get("status") == "pending" and d.get("expires_at") and d["expires_at"] < _now_iso():
                # 过期标记（PG 版独立连接；模块级 _execute_write 是 SQLite 专用，不能复用）
                try:
                    with self._connect() as conn, conn.cursor() as cur:
                        cur.execute(
                            "UPDATE pending_reviews SET status='expired' WHERE review_id=%s",
                            (review_id,),
                        )
                        conn.commit()
                except Exception as e:  # noqa: BLE001 - 标记失败不阻断读取
                    print(f"⚠️ [#23] PG 过期标记失败（不阻断）：{e}")
                return None
            return _decorate_pending(d)
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG get_pending_review 失败：{e}")
            return None

    def list_pending_reviews(self, session_id: Optional[str] = None) -> List[Dict[str, Any]]:
        # P2-20261218：与 SQLite 分支保持一致，查询层过滤已过期待审（expires_at TEXT 定长可字典序比较）
        now = _now_iso()
        ttl_sql = "(expires_at IS NULL OR expires_at = '' OR expires_at > %s)"
        try:
            if session_id:
                rows = self._query_all(
                    "SELECT * FROM pending_reviews WHERE status='pending' AND session_id=%s "
                    f"AND {ttl_sql} ORDER BY created_at DESC",
                    (session_id, now),
                )
            else:
                rows = self._query_all(
                    "SELECT * FROM pending_reviews WHERE status='pending' "
                    f"AND {ttl_sql} ORDER BY created_at DESC",
                    (now,),
                )
            return [_decorate_pending(d) for d in rows]
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG list_pending_reviews 失败：{e}")
            return []

    def resolve_pending_review(self, review_id: str, approved: bool, status: str = "resolved",
                               source: str = "") -> bool:
        if not review_id:
            return False
        now = _now_iso()
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_reviews SET status=%s, resolved_at=%s, approved=%s "
                    "WHERE review_id=%s",
                    (status, now, 1 if approved else 0, review_id),
                )
                ok = cur.rowcount > 0
            return ok
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG resolve_pending_review 失败：{e}")
            return False

    def claim_pending_review(self, review_id: str, session_id: str = "",
                             approved: Optional[bool] = None, source: str = "") -> Dict[str, Any]:
        """#16 幂等 claim 的 PG 实现：条件 UPDATE ... RETURNING 原子抢占。

        可选 Redis 锁（STATE_LOCK_BACKEND=redis）仅作跨实例互斥增强；即使锁未获取，
        DB 条件 UPDATE 仍是最终裁决，保证不会双赢家。
        """
        if not review_id:
            return {"claimed": False, "reason": "invalid_review_id", "row": None}
        now = _now_iso()
        approved_int = 1 if approved else 0
        lock_mgr = get_lock_manager()
        lock_key = f"review:claim:{review_id}"
        token = None
        if getattr(lock_mgr, "backend", "sqlite") == "redis":
            try:
                token = lock_mgr.acquire(lock_key, ttl=30)
                if token is None:
                    print(f"ℹ️ [#23] Redis 锁未获取（可能并发抢占），仍以 DB 条件 UPDATE 为准：{review_id}")
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#23] Redis 锁获取异常（继续 DB 原子 claim）：{e}")
                token = None
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    UPDATE pending_reviews
                       SET status='resolved', resolved_at=%s, approved=%s
                     WHERE review_id=%s AND status='pending'
                       AND (%s = '' OR session_id = %s)
                    RETURNING *
                    """,
                    (now, approved_int, review_id, session_id or "", session_id or ""),
                )
                row = cur.fetchone()
                conn.commit()
                if row:
                    d = self._row_to_dict(cur, row)
                    return {"claimed": True, "reason": "claimed", "row": _decorate_pending(d)}
                # 未抢到：回读该行并分类原因（already_consumed/expired/session_mismatch/...）
                cur.execute("SELECT * FROM pending_reviews WHERE review_id=%s", (review_id,))
                r = cur.fetchone()
                d = self._row_to_dict(cur, r) if r else None
                return {
                    "claimed": False,
                    "reason": _classify_claim_fail(d, session_id or ""),
                    "row": _decorate_pending(d) if d else None,
                }
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] Postgres claim 失败（返回 db_error，调用方回退内存路径）：{e}")
            return {"claimed": False, "reason": "db_error", "row": None}
        finally:
            if token:
                try:
                    lock_mgr.release(lock_key, token)
                except Exception:  # noqa: BLE001
                    pass

    def release_claim(self, review_id: str) -> bool:
        if not review_id:
            return False
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "UPDATE pending_reviews SET status='pending', resolved_at=NULL, approved=NULL "
                    "WHERE review_id=%s AND status='resolved'",
                    (review_id,),
                )
                return cur.rowcount > 0
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG release_claim 失败：{e}")
            return False

    def insert_audit(self, review_id: str, session_id: str, query: str,
                     origin: str = "", destination: str = "",
                     duration_hours: Optional[float] = None,
                     approved: bool = False, source: str = "") -> bool:
        now = _now_iso()
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO review_audit
                        (review_id, session_id, query, origin, destination, duration_hours,
                         approved, created_at, resolved_at, source)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (review_id or "", session_id or "", query or "", origin or "", destination or "",
                     duration_hours, 1 if approved else 0, now, now, source or ""),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG insert_audit 失败：{e}")
            return False

    def list_audit(self, session_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        limit = max(1, min(int(limit or 50), 500))
        try:
            if session_id:
                rows = self._query_all(
                    "SELECT * FROM review_audit WHERE session_id=%s ORDER BY id DESC LIMIT %s",
                    (session_id, limit),
                )
            else:
                rows = self._query_all(
                    "SELECT * FROM review_audit ORDER BY id DESC LIMIT %s", (limit,))
            return [_normalize_audit(d) for d in rows]
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG list_audit 失败：{e}")
            return []

    def upsert_memory_snapshot(self, session_id: str, memory: Dict[str, Any]) -> bool:
        if not session_id:
            return False
        now = _now_iso()
        memory_json = json.dumps(memory or {}, ensure_ascii=False)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO memory_snapshots (session_id, memory_json, updated_at)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (session_id) DO UPDATE SET
                        memory_json=EXCLUDED.memory_json, updated_at=EXCLUDED.updated_at
                    """,
                    (session_id, memory_json, now),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG upsert_memory_snapshot 失败：{e}")
            return False

    def get_memory_snapshot(self, session_id: str) -> Dict[str, Any]:
        if not session_id:
            return {}
        try:
            d = self._query_one(
                "SELECT memory_json FROM memory_snapshots WHERE session_id=%s", (session_id,))
            if not d:
                return {}
            return _loads_json(d.get("memory_json"), {})
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG get_memory_snapshot 失败：{e}")
            return {}

    def delete_memory_snapshot(self, session_id: str) -> bool:
        if not session_id:
            return False
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute("DELETE FROM memory_snapshots WHERE session_id=%s", (session_id,))
                return cur.rowcount > 0
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG delete_memory_snapshot 失败：{e}")
            return False

    def upsert_memory_profile(self, profile: Dict[str, Any], source_session: str = "",
                              user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool:
        user_id = normalize_user_id(user_id)
        now = _now_iso()
        profile_json = json.dumps(profile or {}, ensure_ascii=False)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO user_profile (user_id, profile_id, profile_json, updated_at, source_session)
                    VALUES (%s, %s, %s, %s, %s)
                    ON CONFLICT (user_id, profile_id) DO UPDATE SET
                        profile_json=EXCLUDED.profile_json,
                        updated_at=EXCLUDED.updated_at,
                        source_session=EXCLUDED.source_session
                    """,
                    (user_id, profile_id, profile_json, now, source_session or ""),
                )
            return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG upsert_memory_profile 失败：{e}")
            return False

    def get_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                           profile_id: str = PROFILE_ID) -> Dict[str, Any]:
        user_id = normalize_user_id(user_id)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT profile_json, updated_at, source_session FROM user_profile "
                    "WHERE user_id=%s AND profile_id=%s",
                    (user_id, profile_id),
                )
                row = cur.fetchone()
                if not row:
                    return {}
                d = self._row_to_dict(cur, row)
            data = _loads_json(d.get("profile_json"), {})
            data = dict(data) if isinstance(data, dict) else {}
            data["_updated_at"] = d.get("updated_at") or ""
            data["_source_session"] = d.get("source_session") or ""
            return data
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG get_memory_profile 失败：{e}")
            return {}

    def delete_memory_profile(self, user_id: str = USER_ID_DEFAULT,
                              profile_id: str = PROFILE_ID) -> bool:
        user_id = normalize_user_id(user_id)
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "DELETE FROM user_profile WHERE user_id=%s AND profile_id=%s",
                    (user_id, profile_id),
                )
                # 与 SQLite 侧语义对齐：删除是幂等操作，命中 0 行也算成功
                # （否则 /memory/profile/reset 对空画像会返回 ok=false，看起来像失败）
                return True
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG delete_memory_profile 失败：{e}")
            return False

    def list_memory_users(self, limit: int = 50) -> List[str]:
        try:
            with self._connect() as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT user_id FROM user_profile GROUP BY user_id "
                    "ORDER BY MAX(updated_at) DESC LIMIT %s",
                    (int(limit),),
                )
                return [r[0] for r in cur.fetchall() if r and r[0]]
        except Exception as e:  # noqa: BLE001
            print(f"⚠️ [#23] PG list_memory_users 失败：{e}")
            return []

    def state_dir(self) -> Path:
        # 复用 SQLite 侧的目录解析（STATE_DB 覆盖 / 默认 /app/state 或 ./state），
        # 供 memory.json 备份等宿主文件辅助逻辑使用。
        return state_dir()

    def db_status(self) -> Dict[str, Any]:
        ok = False
        try:
            self.ping()
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        return {
            "backend": "postgres",
            "db_path": self._mask_conn_str(self.conn_str),
            "db_ok": ok,
            "fallback": not ok,
        }


_STORE_SINGLETON: Optional[StoreBackend] = None
_STORE_FACTORY_LOCK = threading.RLock()


def get_store() -> StoreBackend:
    """存储后端工厂（单例）。

    STATE_BACKEND=sqlite（默认）→ SQLiteStore（委托既有模块函数，行为不变）；
    STATE_BACKEND=postgres → PostgresStore；缺 psycopg / 缺 DATABASE_URL / 连接失败时
    打印告警并回退 SQLiteStore，绝不阻断主链路。
    """
    global _STORE_SINGLETON
    if _STORE_SINGLETON is not None:
        return _STORE_SINGLETON
    with _STORE_FACTORY_LOCK:
        if _STORE_SINGLETON is not None:
            return _STORE_SINGLETON
        backend = (os.getenv("STATE_BACKEND") or "sqlite").strip().lower()
        if backend in ("postgres", "postgresql", "pg"):
            try:
                pg = PostgresStore()
                pg.ping()
                _STORE_SINGLETON = pg
                print("✅ [#23] 存储后端：PostgresStore（STATE_BACKEND=postgres）")
                return _STORE_SINGLETON
            except Exception as e:  # noqa: BLE001 - 缺依赖/连不上均回退 sqlite
                print(f"⚠️ [#23] PostgresStore 初始化/连通性检查失败，回退 SQLiteStore（不阻断主链路）：{e}")
        elif backend not in ("sqlite", "local", ""):
            print(f"⚠️ [#23] 未知 STATE_BACKEND={backend!r}，回退 SQLiteStore")
        _STORE_SINGLETON = SQLiteStore()
        return _STORE_SINGLETON
