# -*- coding: utf-8 -*-
"""答案流式通道：让"图里生成的 token"实时流到 SSE，而不是生成完再切片。

背景：ai 之前是 graph.invoke 一次性跑完，再把整段答案按 8 字 / 0.04s 切片假装流式，
首字延迟等于整轮生成时间。现在改成：answer 节点直接消费 `llm_answer.stream()`，
每拿到一个 chunk 就通过本模块的 ContextVar 回调推给 SSE 生成器，SSE 立刻写出。

线程模型：
  图跑在线程池线程里，SSE 生成器在事件循环里。sink 由事件循环侧注册（一个线程安全的
  queue.put），线程侧只是调用回调，不涉及 await，天然安全。

降级：没有注册 sink（直接 graph.invoke、单元测试、CLI 调用）时 emit() 返回 False，
answer 节点自动回退到一次性 invoke，行为与旧版一致。
"""
import contextvars

_sink: contextvars.ContextVar = contextvars.ContextVar("token_sink", default=None)


def set_token_sink(fn):
    """注册 sink（fn(obj: dict)），返回 token 供 reset。"""
    return _sink.set(fn)


def reset_token_sink(token) -> None:
    try:
        _sink.reset(token)
    except Exception:  # noqa: BLE001
        pass


def has_sink() -> bool:
    return _sink.get() is not None


def emit(obj: dict) -> bool:
    """向 sink 推一个事件；没有 sink 或推送失败返回 False（不抛异常，不影响主链路）。"""
    fn = _sink.get()
    if fn is None:
        return False
    try:
        fn(obj)
        return True
    except Exception:  # noqa: BLE001  前端断开/队列异常绝不能打断生成
        return False


def emit_token(text: str) -> bool:
    if not text:
        return False
    return emit({"type": "token", "text": text})


def emit_event(name: str, data: dict) -> bool:
    """结构化事件（如 citations），SSE 侧按 event 名转成对应帧。"""
    return emit({"type": "event", "name": name, "data": data or {}})
