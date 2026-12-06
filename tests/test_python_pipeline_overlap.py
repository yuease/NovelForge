import asyncio
import json
import os
import re
import tempfile
import unittest
from contextlib import aclosing
from unittest.mock import patch

from novel_forge import llm, pipeline, verifier
from novel_forge.pipeline import PipelineRuntime, _overlap_eligible, _seam_replacements, review_action
from novel_forge.storage import Store


class PipelineOverlapTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        self.runtime = PipelineRuntime(self.store)
        self.addAsyncCleanup(self.runtime.close)
        self.enterContext(patch.dict(os.environ, {"NOVEL_FORGE_PIPELINE_OVERLAP": "1",
                                                 "NOVEL_FORGE_PIPELINE_OVERLAP_MIN_CHAPTERS": "0"}))

    def book(self):
        return self.store.create_job({
            "title": "河岸旧案", "premise": "河岸边追查失落的货物", "totalChapters": 2,
            "targetWords": 2000, "wordsPerChapter": 1000, "memeLevel": "none",
            "llmConfig": {"provider": "mock", "model": "writer", "lightModel": "reviewer"},
        })["id"]

    @staticmethod
    def is_second_write(request):
        return "[TASK:CHAPTER_WRITE]" in request["system"] and re.search(r"请撰写第2(?:/\d+)?章", request["prompt"])

    async def test_verified_reuse_keeps_chapter_order_and_independent_commit(self):
        job_id = self.book()
        writing = asyncio.Event()
        observed_versions, events = [], []
        base_publish = self.runtime._publish
        original_commit = self.runtime._commit_chapter
        calls = 0

        async def request(**options):
            nonlocal calls
            if self.is_second_write(options):
                calls += 1
                writing.set()
            return await llm.call_llm(**options)

        async def verify(**options):
            if not writing.is_set():
                await asyncio.wait_for(writing.wait(), 3)
                self.assertIsNone(self.store.get_chapter(job_id, 1))
                self.assertIsNone(self.store.get_chapter(job_id, 2))
                self.assertEqual([n for name, n in events if name == "chapter:started"], [1])
            return {"text": json.dumps({"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}})}

        async def commit(*args, **kwargs):
            observed_versions.append((kwargs["expected_facts_generation"], kwargs["expected_input_versions"]))
            return await original_commit(*args, **kwargs)

        def publish(current_id, name, **fields):
            events.append((name, fields.get("chapterNumber")))
            return base_publish(current_id, name, **fields)

        with (patch.object(pipeline, "call_llm", side_effect=request), patch.object(verifier, "call_llm", side_effect=verify),
              patch.object(self.runtime, "_publish", side_effect=publish), patch.object(self.runtime, "_commit_chapter", side_effect=commit)):
            async with aclosing(self.runtime.run_pipeline(job_id)) as stages:
                phase = await anext(stages)
                phases = []
                while True:
                    phases.append(phase["phase"])
                    if phase["phase"] == "commit" and phase["chapter"] == 2:
                        await anext(stages)
                        break
                    phase = await stages.asend(review_action(phase) if phase["phase"] == "review" else None)

        self.assertEqual([n for name, n in events if name == "chapter:started"], [1, 2])
        self.assertEqual(phases.count("chapter"), 2)
        self.assertEqual(calls, 1)
        self.assertEqual(self.store.get_job_record(job_id)["speedMetrics"]["overlap"]["reused"], 1)
        self.assertGreater(observed_versions[1][0], observed_versions[0][0])
        self.assertEqual([version[0] for version in observed_versions[1][1]], [1])

    async def test_provisional_prompt_marks_prior_tail_and_summary_without_preventing_reuse(self):
        job_id = self.book()
        systems = []

        async def request(**options):
            if self.is_second_write(options):
                systems.append(options["system"])
            return await llm.call_llm(**options)

        review = {"text": json.dumps({"passed": True, "issues": [], "factsDelta": {}, "aiIssues": []})}
        with (patch.object(pipeline, "call_llm", side_effect=request),
              patch.object(verifier, "call_llm", return_value=review)):
            await self.write_two_chapters(job_id)
        notice, = systems
        self.assertIn("上一章末尾和近期摘要中的上一章内容均为待核验临时草稿", notice)
        self.assertEqual(self.store.get_job_record(job_id)["speedMetrics"]["overlap"]["reused"], 1)

    async def write_two_chapters(self, job_id):
        async with aclosing(self.runtime._run_once(job_id)) as stages:
            phase = await anext(stages)
            while phase.get("chapter") != 2 or phase["phase"] != "commit":
                phase = await stages.asend(review_action(phase) if phase["phase"] == "review" else None)
            await anext(stages)

    async def test_prewrite_prompt_budget_failure_waits_until_foreground_chapter(self):
        job_id = self.book()
        original = pipeline._chapter_write_inputs
        attempts = []

        def render(number, job, plan, outline, *args, **kwargs):
            if number == 2:
                attempts.append(kwargs.get("provisional_previous", False))
                outline = {**outline, "keyEvents": ["潮汐" * 40_000]}
            return original(number, job, plan, outline, *args, **kwargs)

        with (patch.object(pipeline, "_chapter_write_inputs", side_effect=render),
              self.assertLogs("novel_forge.verifier", level="WARNING"), self.assertRaises(llm.LLMError) as caught):
            await self.write_two_chapters(job_id)
        self.assertEqual(caught.exception.code, "CHAPTER_PROMPT_BUDGET_EXCEEDED")
        self.assertEqual(attempts, [True, False])
        self.assertIsNotNone(self.store.get_chapter(job_id, 1))
        self.assertIsNone(self.store.get_chapter(job_id, 2))

    async def test_new_location_discards_speculation_even_when_remote_review_passes(self):
        job_id = self.book()
        finished = asyncio.Event()
        writes = []

        async def request(**options):
            reply = await llm.call_llm(**options)
            if self.is_second_write(options):
                writes.append(options["system"])
                finished.set()
                if len(writes) == 1:
                    reply["text"] += "\n他解开缆绳，乘着那条渡船离岸。"
            elif "[TASK:CHAPTER_WRITE]" in options["system"]:
                reply["text"] += "\n渡船已经沉入海底。"
            return reply

        async def verify(**_options):
            delta = {}
            if not finished.is_set():
                await asyncio.wait_for(finished.wait(), 3)
                delta = {"locations": {"渡船": {"location": "海底", "description": "已沉没"}}}
            return {"text": json.dumps({"passed": True, "issues": [], "aiIssues": [], "factsDelta": delta})}

        with (patch.object(pipeline, "call_llm", side_effect=request),
              patch.object(verifier, "call_llm", side_effect=verify)):
            await self.write_two_chapters(job_id)
        saved = self.store.get_job_record(job_id)
        self.assertIn("渡船", saved["canonicalFacts"]["locations"])
        self.assertEqual(saved["speedMetrics"]["overlap"]["discarded"], 1)
        self.assertEqual(len(writes), 2)
        self.assertNotIn("乘着那条渡船离岸", self.store.get_chapter(job_id, 2)["content"])

    async def test_new_balance_discards_an_already_billed_speculative_draft(self):
        job_id = self.book()
        finished = asyncio.Event()
        prompts = []
        proof = "库房余额为900元。"

        async def request(**options):
            reply = await llm.call_llm(**options)
            if self.is_second_write(options):
                prompts.append(options["prompt"])
                finished.set()
            elif "[TASK:CHAPTER_WRITE]" in options["system"]:
                reply = {**reply, "text": reply["text"] + "\n\n" + proof}
            return reply

        async def verify(**options):
            delta = {}
            if not finished.is_set():
                await asyncio.wait_for(finished.wait(), 3)
                self.assertIn(proof, options["prompt"])
                delta = {"memory": {"ledgerBalances": [{"label": "库房余额", "value": "900元", "quote": proof}]}}
            return {"text": json.dumps({"passed": True, "issues": [], "aiIssues": [], "factsDelta": delta})}

        with patch.object(pipeline, "call_llm", side_effect=request), patch.object(verifier, "call_llm", side_effect=verify):
            async with aclosing(self.runtime.run_pipeline(job_id)) as stages:
                phase = await anext(stages)
                while phase.get("chapter") != 2 or phase["phase"] != "commit":
                    phase = await stages.asend(review_action(phase) if phase["phase"] == "review" else None)
                await anext(stages)
        self.assertEqual(len(prompts), 2)
        self.assertIn('"value": "900元"', prompts[1])
        self.assertNotIn('"value": "900元"', prompts[0])
        saved = self.store.get_job_record(job_id)
        self.assertEqual(saved["speedMetrics"]["overlap"]["discarded"], 1)
        self.assertEqual(saved["stageStats"]["chapter_writing"]["calls"], 3)

    async def test_pause_cancels_unreturned_draft_and_does_not_emit_its_events(self):
        job_id = self.book()
        writing = asyncio.Event()
        cancelled = asyncio.Event()

        async def request(**options):
            if self.is_second_write(options):
                writing.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return await llm.call_llm(**options)

        async def verify(**options):
            await asyncio.Future()

        with patch.object(pipeline, "call_llm", side_effect=request), patch.object(verifier, "call_llm", side_effect=verify):
            await self.runtime.start_job(job_id)
            await asyncio.wait_for(writing.wait(), 5)
            paused = await self.runtime.pause_job(job_id)
        self.assertEqual(paused["status"], "paused")
        self.assertTrue(cancelled.is_set())
        self.assertEqual(paused["completedChapters"], 0)
        self.assertEqual(paused["stageStats"]["chapter_writing"]["calls"], 1)
        self.assertFalse(any(task.get_name().startswith("nf-prewrite:") for task in asyncio.all_tasks()))

    def test_overlap_gate_has_strict_rolling_threshold(self):
        job = {"totalChapters": 30}
        options = {"long_memory": False}
        chapters = {n: {"chapterNumber": n, "repairCount": int(n <= 2)} for n in range(1, 11)}
        outlines = {12: {"chapterNumber": 12, "title": "货船归来", "goal": "找到货船"}}
        with patch.dict(os.environ, {"NOVEL_FORGE_PIPELINE_OVERLAP_MIN_CHAPTERS": "10"}):
            self.assertTrue(_overlap_eligible(job, 11, chapters, outlines, [], {}, options))
            chapters[3]["repairCount"] = 1
            self.assertFalse(_overlap_eligible(job, 11, chapters, outlines, [], {}, options))
            chapters[3]["repairCount"] = 0
            self.assertFalse(_overlap_eligible(job, 11, chapters, outlines, [{"endChapter": 11}], {}, options))

    def test_seam_requires_entire_prompt_match_after_local_change(self):
        old, new = "石桥浮起薄雾,船夫放下缆绳。", "石桥浮起薄雾，船夫放下缆绳。"
        before = {"previous": old, "prompt": {"system": "规则", "prompt": "旧线索。" + old}}
        after = {"previous": new, "prompt": {"system": "规则", "prompt": "旧线索。" + new}}
        self.assertEqual(_seam_replacements(before, after, old + "雨又落下来。"), [(old, new)])
        after["prompt"]["prompt"] = "余额80元。" + new
        self.assertEqual(_seam_replacements(before, after, old + "雨又落下来。"), [])

    def test_seam_cannot_change_a_color_with_a_later_synonymous_reference(self):
        old, new = "门边亮着红灯。", "门边亮着绿灯。"
        before = {"previous": old, "prompt": {"system": "规则", "prompt": "旧线索。" + old}}
        after = {"previous": new, "prompt": {"system": "规则", "prompt": "旧线索。" + new}}
        self.assertEqual(_seam_replacements(before, after, old + "他看着那抹绛色，立刻停步。"), [])


if __name__ == "__main__":
    unittest.main()
