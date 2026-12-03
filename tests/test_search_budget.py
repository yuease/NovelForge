import asyncio
import multiprocessing
import threading
import time
import unittest
from unittest.mock import patch

from novel_forge import search_budget
from novel_forge.manuscript_tools import search_chapters


class CancellableSearchTests(unittest.IsolatedAsyncioTestCase):
    async def test_cancelling_wait_kills_scanning_child_and_returns_slot(self):
        scanning = threading.Event()
        original_poll = search_budget._poll_result
        polls = 0

        def observe(receiver, deadline, cancel_event):
            nonlocal polls
            polls += 1
            if polls == 2:
                scanning.set()
            return original_poll(receiver, deadline, cancel_event)

        def search(*, cancel_event):
            return search_chapters({1: {"content": "a" * 60 + "!"}}, query=r"(a+)+$", use_regex=True,
                                   cancel_event=cancel_event)

        before = {child.pid for child in multiprocessing.active_children()}
        with patch.object(search_budget, "_poll_result", side_effect=observe), patch.object(search_budget, "SCAN_SECONDS", 10):
            task = asyncio.create_task(search_budget.run_cancellable_search(search))
            try:
                self.assertTrue(await asyncio.to_thread(scanning.wait, 5))
                self.assertTrue({child.pid for child in multiprocessing.active_children()} - before)
            finally:
                started = time.monotonic()
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)
        self.assertTrue(search_budget._slots.acquire(blocking=False))
        try:
            self.assertTrue(search_budget._slots.acquire(blocking=False))
            search_budget._slots.release()
        finally:
            search_budget._slots.release()


class SearchBudgetTests(unittest.TestCase):
    def test_literal_uses_no_process_and_touched_follows_current_page(self):
        book = {2: {"content": "钥匙" * 13}, 1: {"title": "钥匙", "content": "钥匙"}}
        with patch.object(search_budget.multiprocessing, "get_context", side_effect=AssertionError("spawn")):
            data, touched = search_chapters(book, query="钥匙", page=2)
            batch, batch_touched = search_chapters(book, queries=["钥匙", "钥匙"], page=2)
        self.assertEqual(data["共出现"], 15)
        self.assertEqual(batch["按词统计"]["钥匙"], {"次数": 15, "章": [1, 2]})
        self.assertEqual(len(data["命中片段"]), 3)
        self.assertEqual(touched, {2})
        self.assertEqual(batch_touched, touched)

    def test_regex_literal_and_batch_share_bounds_and_existing_order(self):
        book = {2: {"content": "甲" * 800}, 1: {"title": "书", "content": "甲乙"}}
        data, touched = search_chapters(book, queries=["甲+", "乙"], use_regex=True)
        self.assertEqual(data["总命中次数"], 3)
        self.assertEqual([row["章"] for row in data["命中片段"]], [1, 1, 2])
        match = data["命中片段"][-1]
        self.assertEqual((len(match["命中"]), len(match["引文"])), (40, 160))
        self.assertEqual(touched, {1, 2})
        invalid, touched = search_chapters(book, query="[", use_regex=True)
        self.assertIn("无效的正则表达式", invalid["说明"])
        self.assertEqual(touched, set())

    def test_catastrophic_regex_times_out_and_worker_is_reaped(self):
        book = {1: {"content": "a" * 48 + "!"}}
        before = {child.pid for child in multiprocessing.active_children()}
        start = time.monotonic()
        result, touched = search_chapters(book, query=r"(a+)+$", use_regex=True)
        self.assertLess(time.monotonic() - start, 4.5)
        self.assertTrue(result["已截断"])
        self.assertIn("超时", result["说明"])
        self.assertEqual(touched, set())
        self.assertEqual({child.pid for child in multiprocessing.active_children()}, before)
        self.assertEqual(search_chapters(book, query="!")[0]["共出现"], 1)
        self.assertEqual(search_chapters(book, query="a+", use_regex=True)[0]["总命中次数"], 1)

    def test_input_match_and_output_limits_have_explicit_lower_bounds(self):
        data, _ = search_chapters({1: {"content": "钟" * 12_000}}, query="钟")
        self.assertEqual(data["共出现"], 10_000)
        self.assertEqual(len(data["命中片段"]), 12)
        self.assertTrue(data["计数为下界"])
        book = {n: {"content": "甲"} for n in range(1, 5_001)}
        data, touched = search_chapters(book, queries=["甲"], page=200)
        self.assertIn("序列化", data["原因"])
        self.assertLessEqual(len(search_budget._encode(data)), 16 * 1024)
        self.assertEqual(touched, {row["章"] for row in data["命中片段"]})
        with patch.object(search_budget, "MAX_TEXT", 10):
            result, _ = search_chapters({1: {"content": "甲" * 15}}, query="甲$")
            self.assertIn("输入超限", result["原因"])
            result, _ = search_chapters({1: {"content": "甲" * 15}}, query="甲$", use_regex=True)
            self.assertEqual(result["总命中次数"], 0)
            self.assertTrue(result["计数为下界"])
        for args in ({"query": "甲" * 161}, {"queries": ["甲" * 81]}, {"queries": ["甲"] * 41}):
            data, touched = search_chapters(book, **args)
            self.assertTrue(data["已截断"])
            self.assertIn("输入超限", data["原因"])
            self.assertFalse(touched)

    def test_full_regex_slots_reject_without_starting_another_child(self):
        with search_budget._slots, search_budget._slots:
            with patch.object(search_budget.multiprocessing, "get_context", side_effect=AssertionError("spawn")):
                result, _ = search_chapters({1: {"content": "词"}}, query="词", use_regex=True)
        self.assertIn("检索繁忙", result["说明"])
        self.assertTrue(result["计数为下界"])
