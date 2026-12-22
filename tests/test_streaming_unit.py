# -*- coding: utf-8 -*-
"""#T2 流式通道单元测试（无网络：sink 只是普通函数）。

覆盖：无 sink 时 emit 返回 False（降级不报错）；注册 sink 后 token/event 都能收到；
reset 后恢复为无 sink；sink 内部抛异常不会向上冒泡（前端断开不能打断生成）。
"""
import contextvars
import unittest

from core import streaming


class StreamingUnitTest(unittest.TestCase):
    def _run_in_fresh_context(self, fn):
        """在全新 context 里跑，避免 other 用例遗留的 sink 影响断言。"""
        return contextvars.Context().run(fn)

    def test_no_sink_returns_false(self):
        def body():
            self.assertFalse(streaming.has_sink())
            self.assertFalse(streaming.emit_token("hi"))
            self.assertFalse(streaming.emit_event("citations", {"citations": []}))
        self._run_in_fresh_context(body)

    def test_sink_receives_token_and_event(self):
        def body():
            got = []
            token = streaming.set_token_sink(got.append)
            try:
                self.assertTrue(streaming.has_sink())
                self.assertTrue(streaming.emit_token("你好"))
                self.assertTrue(streaming.emit_event("citations", {"citations": [1]}))
            finally:
                streaming.reset_token_sink(token)
            self.assertEqual(got[0], {"type": "token", "text": "你好"})
            self.assertEqual(got[1]["type"], "event")
            self.assertEqual(got[1]["name"], "citations")
            self.assertFalse(streaming.has_sink())
        self._run_in_fresh_context(body)

    def test_sink_exception_is_swallowed(self):
        def body():
            def boom(_obj):
                raise RuntimeError("client gone")
            token = streaming.set_token_sink(boom)
            try:
                self.assertFalse(streaming.emit_token("x"))
            finally:
                streaming.reset_token_sink(token)
        self._run_in_fresh_context(body)

    def test_empty_token_not_emitted(self):
        def body():
            got = []
            token = streaming.set_token_sink(got.append)
            try:
                self.assertFalse(streaming.emit_token(""))
            finally:
                streaming.reset_token_sink(token)
            self.assertEqual(got, [])
        self._run_in_fresh_context(body)


if __name__ == "__main__":
    unittest.main()
