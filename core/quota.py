# -*- coding: utf-8 -*-
"""#P2 限流 / 日配额 / 成本核算（按 user_id 维度）。

为什么：多副本 + 公网入口后，单用户刷接口会同时打爆 LLM 账单和检索并发；
生产里必须有"每分钟速率 + 每日次数 + 每日 token 预算"三道闸门，并把花费算出来。

设计取舍：
- 计数落 Redis（多副本共享），没有 Redis / 连不上时自动降级进程内字典（单机可用，
  多副本下各算各的，会打印告警），绝不因为限流组件坏了把主链路打死。
- 只做粗粒度、可解释的计数，不做滑动窗口/令牌桶，方便演示与排障：
    · rpm     ：自然分钟窗口（key 带分钟桶），超限返回距下一分钟的剩余秒数
    · 日次数  ：每天 0 点重置（key 带日期，TTL 2 天）
    · 日 token：同上，按估算 token 累计
- token 用字符数估算（中文 ~1.5 字/token），误差在 10%~20%，够做闸门；
  精确计费应在接真实 usage 后回填（这里 charge() 支持直接传真实值）。
"""
from __future__ import annotations

import os
import threading
import time
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

try:
    import redis as _redis
except Exception:  # noqa: BLE001 - 可选依赖
    _redis = None

_LOCK = threading.RLock()


class _MemoryCounter:
    """进程内降级实现（单机可用；多副本各算各的）。"""

    backend = "memory"

    def __init__(self) -> None:
        self._data: Dict[str, Tuple[float, float]] = {}

    def _now(self) -> float:
        return time.time()

    def _purge(self, key: str) -> None:
        item = self._data.get(key)
        if item and item[1] <= self._now():
            self._data.pop(key, None)

    def incr(self, key: str, ttl: int = 86400) -> int:
        with _LOCK:
            self._purge(key)
            val = self._data.get(key, (0.0, 0.0))[0] + 1
            self._data[key] = (val, self._now() + ttl)
            return int(val)

    def incr_float(self, key: str, amount: float, ttl: int = 86400) -> float:
        with _LOCK:
            self._purge(key)
            val = self._data.get(key, (0.0, 0.0))[0] + float(amount)
            self._data[key] = (val, self._now() + ttl)
            return float(val)

    def get(self, key: str) -> float:
        with _LOCK:
            self._purge(key)
            return float(self._data.get(key, (0.0, 0.0))[0])

    def delete(self, key: str) -> None:
        with _LOCK:
            self._data.pop(key, None)

    def reset(self) -> None:
        with _LOCK:
            self._data.clear()


class _RedisCounter:
    backend = "redis"

    def __init__(self, url: str) -> None:
        self._client = _redis.from_url(url, decode_responses=True,
                                       socket_connect_timeout=3, socket_timeout=3)
        self._client.ping()

    def incr(self, key: str, ttl: int = 86400) -> int:
        val = int(self._client.incr(key))
        if val == 1:
            # 只在首次设置 TTL（避免每次续期把窗口无限延长）
            self._client.expire(key, ttl)
        return val

    def incr_float(self, key: str, amount: float, ttl: int = 86400) -> float:
        val = float(self._client.incrbyfloat(key, float(amount)))
        if self._client.ttl(key) < 0:
            self._client.expire(key, ttl)
        return val

    def get(self, key: str) -> float:
        val = self._client.get(key)
        return float(val) if val is not None else 0.0

    def delete(self, key: str) -> None:
        self._client.delete(key)

    def reset(self) -> None:  # 测试用；生产不调用
        for k in self._client.scan_iter("geo:quota:*"):
            self._client.delete(k)


_counter = None
_config: Optional[Dict[str, Any]] = None


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.environ.get(name, default)).strip())
    except Exception:  # noqa: BLE001
        return default


def _load_config() -> Dict[str, Any]:
    enabled = str(os.environ.get("QUOTA_ENABLED", "false")).strip().lower() in ("1", "true", "yes", "on")
    return {
        "enabled": enabled,
        "rpm": int(_env_float("QUOTA_RPM", 20)),
        "daily_questions": int(_env_float("QUOTA_DAILY_QUESTIONS", 200)),
        "daily_tokens": int(_env_float("QUOTA_DAILY_TOKENS", 200000)),
        "price_in_per_1k": _env_float("QUOTA_PRICE_IN_PER_1K", 0.001),
        "price_out_per_1k": _env_float("QUOTA_PRICE_OUT_PER_1K", 0.002),
    }


def get_config(refresh: bool = False) -> Dict[str, Any]:
    global _config
    with _LOCK:
        if _config is None or refresh:
            _config = _load_config()
        return dict(_config)


def _get_counter():
    """Redis 优先，失败降级进程内字典（只告警一次，不阻断）。"""
    global _counter
    with _LOCK:
        if _counter is not None:
            return _counter
        url = (os.environ.get("REDIS_URL") or "").strip()
        if url and _redis is not None:
            try:
                _counter = _RedisCounter(url)
                print("✅ [#P2] 配额计数后端：redis（多副本共享）")
                return _counter
            except Exception as e:  # noqa: BLE001
                print(f"⚠️ [#P2] Redis 配额后端不可用，降级进程内计数（多副本不共享）：{e}")
        else:
            print("ℹ️ [#P2] 未配置 REDIS_URL，配额计数用进程内字典（单机可用）")
        _counter = _MemoryCounter()
        return _counter


def set_counter_for_tests(counter) -> None:  # 单测注入
    global _counter
    with _LOCK:
        _counter = counter


def set_config_for_tests(cfg: Optional[Dict[str, Any]]) -> None:  # 单测注入
    global _config
    with _LOCK:
        _config = dict(cfg) if cfg else None


def _day() -> str:
    return datetime.now().strftime("%Y%m%d")


def _keys(user_id: str) -> Dict[str, str]:
    uid = str(user_id or "default")
    d = _day()
    return {
        "q": f"geo:quota:{d}:{uid}:q",
        "t": f"geo:quota:{d}:{uid}:t",
        "c": f"geo:quota:{d}:{uid}:c",
    }


def estimate_tokens(text: str) -> int:
    """粗估 token：中文约 1.5 字/token，英文按 4 字符/token 折算，取整下限 1。"""
    s = str(text or "")
    if not s:
        return 0
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    other = len(s) - cjk
    return max(1, int(cjk / 1.5 + other / 4.0) + 1)


def _seconds_to_midnight() -> int:
    now = datetime.now()
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    return max(1, int((tomorrow - now).total_seconds()))


def usage(user_id: str) -> Dict[str, Any]:
    cfg = get_config()
    c = _get_counter()
    k = _keys(user_id)
    return {
        "user_id": str(user_id or "default"),
        "date": _day(),
        "questions": int(c.get(k["q"])),
        "tokens": int(c.get(k["t"])),
        "cost_cny": round(float(c.get(k["c"])), 6),
        "limits": {
            "rpm": cfg["rpm"],
            "daily_questions": cfg["daily_questions"],
            "daily_tokens": cfg["daily_tokens"],
        },
        "enabled": cfg["enabled"],
        "backend": getattr(c, "backend", "unknown"),
    }


def precheck(user_id: str) -> Dict[str, Any]:
    """生成前闸门：先限速（自然分钟），再限日次数/日 token。

    返回 {allowed, reason, retry_after, usage, limits}；reason ∈ rpm/daily_questions/daily_tokens。
    """
    cfg = get_config()
    if not cfg["enabled"]:
        return {"allowed": True, "reason": "", "retry_after": 0,
                "usage": usage(user_id), "limits": cfg}

    c = _get_counter()
    k = _keys(user_id)
    now = time.time()
    rpm_key = f"geo:quota:rpm:{user_id}:{int(now // 60)}"
    n_rpm = c.incr(rpm_key, ttl=120)
    if cfg["rpm"] > 0 and n_rpm > cfg["rpm"]:
        return {
            "allowed": False, "reason": "rpm",
            "retry_after": max(1, 60 - int(now % 60)),
            "usage": usage(user_id), "limits": cfg,
        }

    n_q = c.incr(k["q"], ttl=172800)
    if cfg["daily_questions"] > 0 and n_q > cfg["daily_questions"]:
        return {
            "allowed": False, "reason": "daily_questions",
            "retry_after": _seconds_to_midnight(),
            "usage": usage(user_id), "limits": cfg,
        }

    n_t = c.get(k["t"])
    if cfg["daily_tokens"] > 0 and n_t >= cfg["daily_tokens"]:
        return {
            "allowed": False, "reason": "daily_tokens",
            "retry_after": _seconds_to_midnight(),
            "usage": usage(user_id), "limits": cfg,
        }

    return {"allowed": True, "reason": "", "retry_after": 0,
            "usage": usage(user_id), "limits": cfg}


def charge(user_id: str, tokens_in: int = 0, tokens_out: int = 0) -> Dict[str, Any]:
    """生成后记账（token 与费用）；返回累计用量。失败只告警，不影响回答。"""
    cfg = get_config()
    c = _get_counter()
    k = _keys(user_id)
    tin = max(0, int(tokens_in or 0))
    tout = max(0, int(tokens_out or 0))
    try:
        if tin + tout > 0:
            c.incr_float(k["t"], tin + tout, ttl=172800)
            cost = tin / 1000.0 * cfg["price_in_per_1k"] + tout / 1000.0 * cfg["price_out_per_1k"]
            if cost > 0:
                c.incr_float(k["c"], cost, ttl=172800)
    except Exception as e:  # noqa: BLE001
        print(f"⚠️ [#P2] 配额记账失败（不影响回答）：{e}")
    return usage(user_id)


def reset(user_id: str) -> None:
    """清空某用户当天配额（运维/演示用）。"""
    c = _get_counter()
    for key in _keys(user_id).values():
        try:
            c.delete(key)
        except Exception:  # noqa: BLE001
            pass
