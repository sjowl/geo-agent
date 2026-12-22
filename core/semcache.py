# -*- coding: utf-8 -*-
"""高频问句语义缓存 + 检索结果缓存（#生产化 路线图第 6 项）。

口径（与路线图对齐）：
  1) 问句级语义缓存：问句向量近邻相似度 ≥ 0.95 时直接复用历史答案（0 次 LLM/检索调用）；
     向量存 Redis（键 geo:semcache:entries，field -> {q, vec, answer, ts}），
     近邻计算在客户端做余弦（条目数上限 SEMCACHE_MAX_ENTRIES，小规模无需 RediSearch 模块）；
  2) 检索级缓存：rag_search 结果的进程内短 TTL 缓存（同问句短时间重复检索不再打向量库）；
  3) 降级：未配置 Redis / Redis 不可用时退进程内缓存（单机演示同样有效）；
     嵌入模型不可用时退"归一化精确匹配"（只复用完全相同问句，绝不乱复用）。

环境变量：
  SEMCACHE_ENABLED      true 开启（默认 false，演示/评测口径不受影响）
  SEMCACHE_THRESHOLD    相似度阈值（默认 0.95）
  SEMCACHE_TTL          条目存活秒数（默认 86400）
  SEMCACHE_MAX_ENTRIES  条目上限（默认 512，超出淘汰最旧）
  REDIS_URL             复用配额模块同一实例（未配置走进程内缓存）
"""
import hashlib
import json
import math
import os
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

_ENABLED = os.getenv("SEMCACHE_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
_THRESHOLD = float(os.getenv("SEMCACHE_THRESHOLD", "0.95") or 0.95)
_TTL = int(float(os.getenv("SEMCACHE_TTL", "86400") or 86400))
_MAX_ENTRIES = int(float(os.getenv("SEMCACHE_MAX_ENTRIES", "512") or 512))
_REDIS_URL = (os.getenv("REDIS_URL") or "").strip()
_REDIS_KEY = "geo:semcache:entries"

_LOCK = threading.RLock()
# 进程内缓存（Redis 不可用时的降级路径，也是单测注入点）：
# field -> {"q": str, "vec": list|None, "answer": str, "ts": float}
_MEM: Dict[str, Dict[str, Any]] = {}

_REDIS = None
_REDIS_TRIED = False
_EMBEDDER = None
_EMBEDDER_TRIED = False


def is_enabled() -> bool:
    return _ENABLED


def _redis_client():
    """惰性连接 Redis；失败结果也缓存，避免每请求重连。不可用返回 None。"""
    global _REDIS, _REDIS_TRIED
    if _REDIS_TRIED:
        return _REDIS
    _REDIS_TRIED = True
    if not _REDIS_URL:
        return None
    try:
        import redis  # noqa: PLC0415
        _REDIS = redis.Redis.from_url(_REDIS_URL, socket_timeout=1,
                                      socket_connect_timeout=1, decode_responses=True)
        _REDIS.ping()
    except Exception:  # noqa: BLE001
        _REDIS = None
    return _REDIS


def _get_embedder():
    """复用 core.rag 嵌入后端（不落模型则降级为精确匹配）。失败结果缓存。"""
    global _EMBEDDER, _EMBEDDER_TRIED
    if _EMBEDDER_TRIED:
        return _EMBEDDER
    _EMBEDDER_TRIED = True
    try:
        from core.rag import build_embeddings
        _EMBEDDER = build_embeddings()
    except Exception:  # noqa: BLE001
        _EMBEDDER = None
    return _EMBEDDER


def _embed(text: str) -> Optional[List[float]]:
    emb = _get_embedder()
    if emb is None:
        return None
    try:
        return [float(x) for x in emb.embed_query(text)]
    except Exception:  # noqa: BLE001
        return None


def _norm_text(text: str) -> str:
    return "".join((text or "").lower().split())


def _cosine(a: List[float], b: List[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na <= 0 or nb <= 0:
        return 0.0
    return dot / (na * nb)


def _load_all() -> Dict[str, Dict[str, Any]]:
    r = _redis_client()
    if r is not None:
        try:
            raw = r.hgetall(_REDIS_KEY) or {}
            out = {}
            for field, payload in raw.items():
                try:
                    out[field] = json.loads(payload)
                except Exception:  # noqa: BLE001
                    continue
            return out
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        return dict(_MEM)


def _save(field: str, entry: Dict[str, Any], all_entries: Dict[str, Dict[str, Any]]) -> None:
    r = _redis_client()
    if r is not None:
        try:
            mapping = {k: json.dumps(v, ensure_ascii=False) for k, v in all_entries.items()}
            mapping[field] = json.dumps(entry, ensure_ascii=False)
            # 超上限淘汰最旧（按 ts），一次 pipeline 写回并设 TTL
            items = sorted(mapping.items(),
                           key=lambda kv: json.loads(kv[1]).get("ts", 0), reverse=True)
            keep = dict(items[:_MAX_ENTRIES])
            pipe = r.pipeline()
            pipe.delete(_REDIS_KEY)
            if keep:
                pipe.hset(_REDIS_KEY, mapping=keep)
                pipe.expire(_REDIS_KEY, _TTL)
            pipe.execute()
            return
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        _MEM[field] = entry
        # 进程内同样做上限与 TTL 清理
        now = time.time()
        for k in [k for k, v in _MEM.items() if now - v.get("ts", 0) > _TTL]:
            _MEM.pop(k, None)
        while len(_MEM) > _MAX_ENTRIES:
            oldest = min(_MEM, key=lambda k: _MEM[k].get("ts", 0))
            _MEM.pop(oldest, None)


def lookup(query: str) -> Tuple[Optional[str], float]:
    """查语义缓存。返回 (answer, similarity)；未命中返回 (None, 0.0)。"""
    if not _ENABLED or not (query or "").strip():
        return None, 0.0
    entries = _load_all()
    if not entries:
        return None, 0.0
    now = time.time()
    nq = _norm_text(query)
    vec = _embed(query)
    best_field, best_sim = "", 0.0
    for field, e in entries.items():
        if now - e.get("ts", 0) > _TTL:
            continue
        evec = e.get("vec")
        if vec and evec:
            sim = _cosine(vec, evec)
        else:
            # 无向量能力：仅归一化精确匹配视为 1.0，其余不复用
            sim = 1.0 if nq and nq == _norm_text(e.get("q", "")) else 0.0
        if sim > best_sim:
            best_sim, best_field = sim, field
    if best_field and best_sim >= _THRESHOLD:
        return entries[best_field].get("answer") or "", best_sim
    return None, best_sim


def store(query: str, answer: str) -> bool:
    """写入一条问答对（answer 为空不写）。"""
    if not _ENABLED or not (query or "").strip() or not (answer or "").strip():
        return False
    field = uuid.uuid4().hex[:16]
    entries = _load_all()
    _save(field, {
        "q": query,
        "vec": _embed(query),
        "answer": answer,
        "ts": time.time(),
    }, entries)
    return True


def clear() -> int:
    """清空缓存（运维/测试用），返回清除条数。"""
    r = _redis_client()
    if r is not None:
        try:
            n = r.hlen(_REDIS_KEY)
            r.delete(_REDIS_KEY)
            return int(n)
        except Exception:  # noqa: BLE001
            pass
    with _LOCK:
        n = len(_MEM)
        _MEM.clear()
        return n


def stats() -> Dict[str, Any]:
    """运行状态（/metrics/summary 与运维排查用）。"""
    r = _redis_client()
    return {
        "enabled": _ENABLED,
        "backend": "redis" if r is not None else "memory",
        "entries": len(_load_all()),
        "threshold": _THRESHOLD,
        "ttl": _TTL,
        "embedder": "rag" if _get_embedder() is not None else "exact-only",
    }


# ---------------------------------------------------------------- 检索级缓存（进程内 TTL）
_RET_TTL = int(float(os.getenv("RETRIEVAL_CACHE_TTL", "300") or 300))
_RET_MAX = int(float(os.getenv("RETRIEVAL_CACHE_MAX", "128") or 128))
_RET: Dict[str, Tuple[float, Any]] = {}
_RET_LOCK = threading.RLock()


def cached_call(key: str, fn: Callable[[], Any], ttl: int = 0) -> Tuple[Any, bool]:
    """进程内 TTL 缓存的函数调用包装：返回 (result, hit)。

    用于 rag_search 等确定性检索：同一归一化 key 在 ttl 秒内直接复用结果。
    fn 异常时不缓存，异常向上抛（调用方自行降级）。
    """
    ttl = ttl or _RET_TTL
    k = hashlib.sha1(key.encode("utf-8")).hexdigest()
    now = time.time()
    with _RET_LOCK:
        hit = _RET.get(k)
        if hit and now - hit[0] <= ttl:
            return hit[1], True
        # 顺手清理过期，防止长驻进程缓慢膨胀
        for kk in [kk for kk, (ts, _) in _RET.items() if now - ts > ttl]:
            _RET.pop(kk, None)
        while len(_RET) >= _RET_MAX:
            oldest = min(_RET, key=lambda kv: kv[1][0])
            _RET.pop(oldest, None)
    result = fn()
    with _RET_LOCK:
        _RET[k] = (now, result)
    return result, False
