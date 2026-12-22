# -*- coding: utf-8 -*-
"""全链路 trace_id 与节点耗时追踪（纯标准库，零新增依赖）

用途：
  1) 每个 HTTP 请求分配一个 trace_id（可透传前端 X-Trace-ID），贯穿 API → 线程池 →
     LangGraph 各节点 → 日志，排障时用一个 id 就能对齐整条链路；
  2) 记录每个节点的耗时（router / rag_search / tool / answer ...），
     `GET /trace/{trace_id}` 可直接看到本次请求的阶段拆解；
  3) 进程内环形缓存最近 100 条 trace，重启即清空（不落库，避免写放大）。

线程模型说明：
  FastAPI 请求在事件循环里拿到 trace_id，图执行在线程池（run_in_executor 不自动复制
  contextvars），因此由调用方把 trace_id 作为参数传进线程、在线程内 set_trace_id()。
"""
import contextvars
import json
import os
import threading
import time
import uuid
from collections import OrderedDict
from datetime import datetime

_trace_cv: contextvars.ContextVar = contextvars.ContextVar("trace_id", default="")

_LOCK = threading.RLock()
_MAX_TRACES = 100
_TRACES: "OrderedDict[str, dict]" = OrderedDict()

# ---------------------------------------------------------------- 生产化：trace 落盘 + JSON 日志 + OTel 可选
# TRACE_SINK_PATH 非空时，trace_finish 后追加写一行 JSON（JSONL），多进程安全（append + 单行）。
# LOG_FORMAT=json 时 obs.log 输出结构化 JSON（含 ts/level/trace_id），便于采集器直接消费。
# OTEL_EXPORTER_OTLP_ENDPOINT 配置且 opentelemetry 可导入时，每次请求导出一个 span；否则零开销跳过。
_SINK_PATH = (os.getenv("TRACE_SINK_PATH") or "").strip()
_LOG_JSON = (os.getenv("LOG_FORMAT") or "").strip().lower() == "json"
_OTEL_ENDPOINT = (os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "").strip()

_SINK_LOCK = threading.Lock()
_OTEL = None
_OTEL_TRIED = False


def _sink_jsonl(payload: dict) -> None:
    if not _SINK_PATH:
        return
    try:
        line = json.dumps(payload, ensure_ascii=False, default=str)
        with _SINK_LOCK:
            with open(_SINK_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception:  # noqa: BLE001 - 落盘失败绝不影响主流程
        pass


def _otel_export(item: dict) -> None:
    """可选 OTel 导出：依赖缺失/未配置时一次性跳过，零新增硬依赖。"""
    global _OTEL, _OTEL_TRIED
    if not _OTEL_ENDPOINT:
        return
    if not _OTEL_TRIED:
        _OTEL_TRIED = True
        try:
            from opentelemetry import trace as _otrace  # noqa: PLC0415
            from opentelemetry.sdk.resources import Resource  # noqa: PLC0415
            from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
            from opentelemetry.sdk.trace.export import BatchSpanProcessor  # noqa: PLC0415
            from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import (  # noqa: PLC0415
                OTLPSpanExporter)
            provider = TracerProvider(resource=Resource.create(
                {"service.name": os.getenv("OTEL_SERVICE_NAME", "geo-agent")}))
            provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(_OTEL_ENDPOINT)))
            _otrace.set_tracer_provider(provider)
            _OTEL = _otrace
        except Exception:  # noqa: BLE001 - 依赖不可用即永久跳过（进程内）
            _OTEL = None
    if _OTEL is None:
        return
    try:
        tracer = _OTEL.get_tracer(__name__)
        with tracer.start_as_current_span(item.get("route") or "request") as span:
            span.set_attribute("trace_id", item.get("trace_id", ""))
            span.set_attribute("session_id", item.get("session_id", ""))
            span.set_attribute("total_seconds", item.get("total_seconds") or 0)
            for st in (item.get("stages") or []):
                span.set_attribute(f"stage.{st.get('name', 'stage')}",
                                   st.get("seconds", 0))
    except Exception:  # noqa: BLE001
        pass


def new_trace_id() -> str:
    """生成 trace_id（前缀 + 16 位十六进制，足够一次演示会话内唯一）。"""
    return "tr_" + uuid.uuid4().hex[:16]


def set_trace_id(trace_id: str):
    """绑定当前上下文 trace_id，返回 token 供 reset。"""
    return _trace_cv.set(trace_id or "")


def reset_trace_id(token) -> None:
    try:
        _trace_cv.reset(token)
    except Exception:  # noqa: BLE001
        pass


def get_trace_id() -> str:
    return _trace_cv.get() or "-"


def log(msg: str, level: str = "info") -> None:
    """统一日志出口：LOG_FORMAT=json 时输出结构化 JSON（含 ts/level/trace_id），
    否则保持旧格式 [trace=xxx] msg（便于 grep）。"""
    tid = get_trace_id()
    if _LOG_JSON:
        print(json.dumps({"ts": datetime.now().isoformat(timespec="milliseconds"),
                          "level": level, "trace_id": tid, "msg": msg},
                         ensure_ascii=False), flush=True)
    else:
        print(f"[trace={tid}] {msg}")


def trace_start(trace_id: str, route: str = "", session_id: str = "") -> None:
    """登记一次请求（线程内调用，幂等）。"""
    if not trace_id:
        return
    with _LOCK:
        item = _TRACES.get(trace_id)
        if item is None:
            item = {
                "trace_id": trace_id,
                "route": route,
                "session_id": session_id,
                "started_at": datetime.now().isoformat(timespec="seconds"),
                "started_ts": time.time(),
                "stages": [],
                "finished": False,
                "total_seconds": None,
            }
            _TRACES[trace_id] = item
            while len(_TRACES) > _MAX_TRACES:
                _TRACES.popitem(last=False)
        else:
            if route:
                item["route"] = route
            if session_id:
                item["session_id"] = session_id


def record_stage(name: str, seconds: float, **extra) -> None:
    """记录一次阶段耗时（节点名 / llm / retrieval / stream ...）。"""
    trace_id = get_trace_id()
    if not trace_id or trace_id == "-":
        return
    try:
        with _LOCK:
            item = _TRACES.get(trace_id)
            if item is None:
                trace_start(trace_id)
                item = _TRACES.get(trace_id)
            if item is not None:
                stage = {"name": name, "seconds": round(float(seconds), 4)}
                stage.update(extra)
                item["stages"].append(stage)
    except Exception:  # noqa: BLE001
        pass


def trace_finish(total_seconds: float = None) -> None:
    trace_id = get_trace_id()
    if not trace_id or trace_id == "-":
        return
    try:
        with _LOCK:
            item = _TRACES.get(trace_id)
            if item is not None and not item["finished"]:
                item["finished"] = True
                item["total_seconds"] = round(
                    float(total_seconds) if total_seconds is not None
                    else time.time() - item["started_ts"], 4
                )
                snapshot = dict(item)
        # 落盘/导出在锁外做（慢 IO 不占内存锁）
        if _SINK_PATH or _OTEL_ENDPOINT:
            snapshot = snapshot if snapshot else dict(_TRACES.get(trace_id) or {})
            if snapshot.get("finished"):
                _sink_jsonl(snapshot)
                _otel_export(snapshot)
    except Exception:  # noqa: BLE001
        pass


def get_trace(trace_id: str):
    """返回某条 trace 的完整阶段拆解；不存在返回 None。"""
    with _LOCK:
        item = _TRACES.get(trace_id)
        return dict(item) if item else None


def recent_traces(limit: int = 20) -> list:
    """最近 N 条 trace（按时间倒序，供排查/演示）。"""
    with _LOCK:
        items = list(_TRACES.values())[-max(1, int(limit)):]
    return [dict(x) for x in reversed(items)]


def traced_node(name: str):
    """节点装饰器：记录耗时 + 标准日志；异常照常抛出（不改变图行为）。"""
    def decorator(fn):
        def wrapper(*args, **kwargs):
            t0 = time.perf_counter()
            try:
                return fn(*args, **kwargs)
            finally:
                cost = time.perf_counter() - t0
                record_stage("node:" + name, cost)
                log(f"node={name} {cost * 1000:.0f}ms")
        wrapper.__name__ = getattr(fn, "__name__", "node")
        wrapper.__doc__ = getattr(fn, "__doc__", None)
        return wrapper
    return decorator
