# -*- coding: utf-8 -*-
"""#25 简易指标 / 可观测（零新增依赖，纯标准库）

设计目标：
  - 不引入 prometheus_client 等重型依赖，进程内聚合即可满足演示与排障；
  - 线程安全（FastAPI 同步端点跑在线程池、中间件在事件循环），全部计数器加锁；
  - 输出 Prometheus 文本格式，`GET /metrics` 可直接被 curl / Prometheus 抓取；
  - 默认零侵入：不改变任何既有路由行为，只做旁路统计；/metrics 自身不计数，避免自噪声。

指标口径（都是进程级、重启清零）：
  http_requests_total{route,status}             HTTP 请求数（route 用路由模板，避免 session_id 打爆基数）
  http_request_duration_seconds_sum/count{route} HTTP 处理耗时（流式接口只统计到响应头返回）
  app_*                                         业务计数：对话、审核创建/结论、回答完成
  app_uptime_seconds / app_info                 运行时长与构建信息

使用方式：
  from core import metrics
  metrics.inc("app_chat_requests_total")
  metrics.inc("app_review_resolved_total", result="approved")
  metrics.render_prometheus() -> str
"""
import os
import time
import threading
from collections import defaultdict

_LOCK = threading.Lock()

# 进程启动时间（用于 uptime）
_START_TS = time.time()

# HTTP 维度
_HTTP_COUNT = defaultdict(int)       # (route, status) -> count
_HTTP_DUR_SUM = defaultdict(float)   # route -> 累计秒
_HTTP_DUR_CNT = defaultdict(int)     # route -> 次数

# 业务维度：name 或 "name{k=\"v\"}" -> 数值
_APP_COUNTERS = defaultdict(float)

# 通用耗时维度（流式首字延迟等）：name -> sum / count
_TIMING_SUM = defaultdict(float)
_TIMING_CNT = defaultdict(int)

# 最近 N 条请求耗时，用于 /metrics 之外的人工排查（不进 Prometheus 文本，避免高基数）
_RECENT_MAX = 200
_RECENT = []


def _fmt_labels(labels):
    """把 {"a": 1, "b": "x"} 渲染成 Prometheus 标签串；空则返回空串。"""
    if not labels:
        return ""
    parts = []
    for k in sorted(labels):
        v = str(labels[k]).replace("\\", "\\\\").replace('"', '\\"').replace("\n", " ")
        parts.append('%s="%s"' % (k, v))
    return "{" + ",".join(parts) + "}"


def _split_key(key):
    """把 "name{k=\"v\"}" 拆成 ("name", "{k=\"v\"}")；无标签时标签串为空。"""
    if "{" in key:
        base, rest = key.split("{", 1)
        return base, "{" + rest
    return key, ""


def inc(name, value=1.0, **labels):
    """业务计数器 +N。labels 只放低基数字段（如 result="approved"）。"""
    key = name + _fmt_labels(labels) if labels else name
    try:
        with _LOCK:
            _APP_COUNTERS[key] += float(value)
    except Exception:  # noqa: BLE001  统计绝不能影响主链路
        pass


def observe_timing(name, seconds, **labels):
    """通用耗时观测：按 name 累计 sum/count，渲染为 `<name>_seconds_sum/count`。

    用于 stream 首字延迟（app_first_token_seconds）这类非 HTTP 维度指标；
    labels 只放低基数字段（如 kind="token"）。
    """
    key = name + _fmt_labels(labels)
    try:
        with _LOCK:
            _TIMING_SUM[key] += float(seconds)
            _TIMING_CNT[key] += 1
    except Exception:  # noqa: BLE001
        pass


def observe_http(route, status, seconds):
    """记录一次 HTTP 请求：route 用路由模板（如 /sessions/{session_id}/messages）。"""
    route = route or "unknown"
    try:
        with _LOCK:
            _HTTP_COUNT[(route, int(status))] += 1
            _HTTP_DUR_SUM[route] += float(seconds)
            _HTTP_DUR_CNT[route] += 1
            _RECENT.append({
                "ts": time.time(),
                "route": route,
                "status": int(status),
                "seconds": round(float(seconds), 4),
            })
            if len(_RECENT) > _RECENT_MAX:
                del _RECENT[: len(_RECENT) - _RECENT_MAX]
    except Exception:  # noqa: BLE001
        pass


def snapshot():
    """返回一份结构化快照（供 /metrics 之外的调试接口或测试使用）。"""
    with _LOCK:
        return {
            "uptime_seconds": round(time.time() - _START_TS, 1),
            "http_total": {f"{r}|{s}": c for (r, s), c in _HTTP_COUNT.items()},
            "http_duration": {
                r: {"count": _HTTP_DUR_CNT[r], "sum": round(_HTTP_DUR_SUM[r], 4)}
                for r in _HTTP_DUR_CNT
            },
            "app_counters": dict(_APP_COUNTERS),
            "recent": list(_RECENT[-20:]),
        }


def render_prometheus():
    """Prometheus 文本格式（text/plain; version=0.0.4）。"""
    version = os.getenv("APP_VERSION", "dev")
    interrupt = os.getenv("INTERRUPT_ENABLED", "") or "auto"
    backend = os.getenv("STATE_BACKEND", "sqlite") or "sqlite"
    auth = os.getenv("AUTH_ENABLED", "false") or "false"

    lines = []
    # 基本信息
    lines.append("# HELP app_info 构建与运行模式信息")
    lines.append("# TYPE app_info gauge")
    lines.append(
        'app_info{version="%s",state_backend="%s",auth_enabled="%s",interrupt="%s"} 1'
        % (version, backend, auth, interrupt)
    )
    lines.append("# HELP app_uptime_seconds 进程运行时长（秒）")
    lines.append("# TYPE app_uptime_seconds gauge")
    lines.append("app_uptime_seconds %.1f" % (time.time() - _START_TS))

    # 业务计数
    with _LOCK:
        app_items = sorted(_APP_COUNTERS.items())
        http_items = sorted(_HTTP_COUNT.items())
        dur_map = dict(_HTTP_DUR_SUM)
        dur_cnt = dict(_HTTP_DUR_CNT)
        timing_sum = dict(_TIMING_SUM)
        timing_cnt = dict(_TIMING_CNT)

    if timing_cnt:
        lines.append("# HELP app_timing_seconds 通用耗时观测（sum/count，如流式首字延迟）")
        lines.append("# TYPE app_timing_seconds summary")
        for key in sorted(timing_cnt):
            base, labels = _split_key(key)
            lines.append("%s_seconds_sum%s %.6f" % (base, labels, timing_sum.get(key, 0.0)))
            lines.append("%s_seconds_count%s %d" % (base, labels, timing_cnt[key]))

    if app_items:
        lines.append("# HELP app_counters 业务计数器（进程级，重启清零）")
        lines.append("# TYPE app_counters counter")
        for key, val in app_items:
            lines.append(key + " %.0f" % val)

    # HTTP 维度
    lines.append("# HELP http_requests_total HTTP 请求总数")
    lines.append("# TYPE http_requests_total counter")
    for (route, status), cnt in http_items:
        lines.append(
            'http_requests_total{route="%s",status="%d"} %d' % (route, status, cnt)
        )

    lines.append("# HELP http_request_duration_seconds HTTP 处理耗时（流式接口截至响应头）")
    lines.append("# TYPE http_request_duration_seconds summary")
    for route in sorted(dur_cnt):
        lines.append(
            'http_request_duration_seconds_sum{route="%s"} %.6f' % (route, dur_map.get(route, 0.0))
        )
        lines.append(
            'http_request_duration_seconds_count{route="%s"} %d' % (route, dur_cnt[route])
        )

    return "\n".join(lines) + "\n"