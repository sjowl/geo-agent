# -*- coding: utf-8 -*-
"""memory.json 并发写保护单元测试（宿主机 .venv，随 tests\\run_all.ps1 阶段 1 自动发现）。

对应验收遗留项「memory.json 并发写无锁」的修复（core/tools.py 线程锁 + 原子替换）：
  1) 读写往返：save 后 load 内容一致；
  2) 并发写：多线程同时 save，结束后文件是合法 JSON 且内容为某一线程的完整画像
     （last-writer-wins，不丢"整份"结构）；
  3) 原子性：save 过程不留 .memory_*.tmp 残留临时文件；
  4) MEMORY_PATH 被替换到临时目录，不碰真实 memory.json。

CI 不跑本文件：core/tools 依赖 requests/pandas/dotenv，CI 零依赖口径装不了。
"""
import json
import threading
import tempfile
import unittest
from pathlib import Path

from core import tools


class MemoryIoConcurrencyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self._orig_path = tools.MEMORY_PATH
        tools.MEMORY_PATH = Path(self.tmp.name) / "memory.json"

    def tearDown(self):
        tools.MEMORY_PATH = self._orig_path
        self.tmp.cleanup()

    def _profile(self, tag):
        return {
            "preference": {"like_poi_type": [tag], "dislike_food": []},
            "budget": {"daily_max": 100 + len(tag)},
            "companion": tag,
        }

    def test_roundtrip(self):
        p = self._profile("roundtrip")
        tools.save_memory(p)
        self.assertEqual(tools.load_memory(), p)

    def test_load_missing_file_returns_default(self):
        self.assertEqual(tools.load_memory(), tools.DEFAULT_MEMORY)

    def test_concurrent_saves_keep_file_valid(self):
        errors = []
        barrier = threading.Barrier(8)

        def writer(tag):
            try:
                barrier.wait(timeout=5)  # 8 线程尽量同时开写
                for _ in range(10):
                    tools.save_memory(self._profile(tag))
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=writer, args=(f"t{i}",)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)
        self.assertEqual(errors, [])

        got = tools.load_memory()
        # 文件必然是合法 JSON（load 不抛异常），且是某一线程的完整画像
        self.assertIn(got.get("companion"), {f"t{i}" for i in range(8)})
        self.assertEqual(got["preference"]["like_poi_type"],
                         [got["companion"]])

    def test_no_tmp_leftovers(self):
        tools.save_memory(self._profile("clean"))
        leftovers = list(Path(self.tmp.name).glob(".memory_*"))
        self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main()
