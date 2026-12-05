import asyncio
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from novel_forge import evaluator
from novel_forge.llm import DEFAULT_MAX_TOKENS, reset_provider_circuit_state
from novel_forge.storage import Store


FIXTURE = Path(__file__).with_name("fixtures") / "test_python_evaluator.json"
_JOB_MODEL = {"provider": "openai", "baseUrl": "http://127.0.0.1:7139/v1", "model": "fixture", "maxRetries": 0}
_CHAPTER = "傍晚时分，钟楼投下逆光。\n海风掠过铜钥匙，许吟从台阶边抬起头。\n"


def reply(data, finish="stop"):
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return httpx.Response(200, json={"choices": [{"message": {"content": text}, "finish_reason": finish}]})


def _verdict(issue=None):
    return {"overallSummary": "投稿前先收束两个悬念。", "aiFlavorIssues": [issue] if issue else [],
            "sixDimensions": {entry["id"]: {"score": 4.5} for entry in evaluator.SIX_DIMENSION_DEFS},
            "rewritePlan": ["检查第3章的重复旁白"]}


def _request(request):
    body = json.loads(request.content)
    messages = body["messages"]
    system, prompt = [message["content"] for message in messages]
    found = re.search(r"请审读第\s+(\d+)~(\d+)\s+章全文", prompt)
    span = f"{found[1]}-{found[2]}" if found else "pro"
    return body["model"], body["max_tokens"], span, system, prompt


def _batch(span, issues=None):
    return {"batchRange": span, "timelineSummary": f"通过的批段 {span}", "aiFlavorIssues": issues or []}


class EvaluationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(directory))
        reset_provider_circuit_state()
        self.addCleanup(reset_provider_circuit_state)

    def book(self, count=6, *, provider="openai"):
        job = self.store.create_job({"title": "夜航测试", "totalChapters": count, "llmConfig": {**_JOB_MODEL, "provider": provider}})
        for number in range(1, count + 1):
            self.store.save_chapter(job["id"], number, {"title": f"第{number}章 甲板", "content": _CHAPTER * 12,
                                                        "summary": f"进展{number}", "status": "needs_review" if number == 2 else "completed"})
        return job["id"]

    def source_hash(self, job_id):
        return evaluator.evaluation_source(self.store.get_job_record(job_id), self.store.get_chapters(job_id))

    async def client(self, handler):
        return await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def test_two_stage_evaluation_only_expands_the_truncated_segment(self):
        job_id = self.book()
        requests, progress = [], []
        initial_budget = 32_768
        issue = {"chapterNumber": 4, "category": "formulaic_reaction", "quote": "钟楼投下逆光", "priority": "P1"}

        def handle(request):
            model, budget, span, system, prompt = _request(request)
            requests.append((model, budget, span))
            if span == "pro":
                self.assertIn("通过的批段 1-3", prompt)
                self.assertIn("通过的批段 4-6", prompt)
                return reply(_verdict({**issue, "priority": "P0"}))
            if span == "4-6" and budget == initial_budget:
                return reply('{"timelineSummary":', "length")
            return reply({**_batch(span, [issue] if span == "4-6" else []), "batchRange": span.replace("-", "–")})

        result = await evaluator.evaluate_book(self.store, job_id, batch_size=3, flash_model="a", pro_model="b",
                                               on_progress=progress.append, client=await self.client(handle),
                                               flash_max_tokens=initial_budget)
        self.assertEqual(requests, [
            ("a", initial_budget, "1-3"), ("a", initial_budget, "4-6"),
            ("a", DEFAULT_MAX_TOKENS, "4-6"), ("b", DEFAULT_MAX_TOKENS, "pro"),
        ])
        self.assertTrue(any("正在自动重跑当前段" in entry for entry in progress))
        report = result["evaluationReport"]
        self.assertEqual(report["totalChapters"], 6)
        self.assertEqual([row["batchRange"] for row in report["batchSummaries"]], ["1-3", "4-6"])
        self.assertEqual([issue["priority"] for issue in report["aiFlavorIssues"]], ["P0"])
        self.assertEqual(report["models"], {"flash": "openai/a", "pro": "openai/b"})
        self.assertIsNone(self.store.get_job_record(job_id)["evaluationCheckpoint"])

    async def test_batch_failure_resume_reuses_durable_batches_and_allows_new_model(self):
        job_id = self.book(9)
        requests = []
        fail = True

        def handle(request):
            model, budget, span, system, _ = _request(request)
            self.assertEqual(budget, DEFAULT_MAX_TOKENS)
            requests.append((model, span))
            if span == "4-6" and fail:
                return reply('{"batchRange":"1-3", "timelineSummary":"错误章号", "aiFlavorIssues":[]}')
            return reply(_batch(span))

        client = await self.client(handle)
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.evaluate_book(self.store, job_id, mode="flash_only", batch_size=3, flash_model="first", client=client)
        self.assertEqual(caught.exception.code, "EVALUATION_INVALID_RESULT")
        saved = self.store.get_job_record(job_id)
        self.assertEqual(saved["evaluationStatus"], "error")
        self.assertEqual([entry["batchRange"] for entry in saved["evaluationCheckpoint"]["batchResults"]], ["1-3"])
        self.assertFalse(evaluator.is_book_evaluation_running(job_id, store=self.store))
        # Old engines considered a whole batch reviewed when just one chapter had a ledger.
        checkpoint = saved["evaluationCheckpoint"]
        checkpoint["batchResults"].append(evaluator._chapter_review_batch(self.store.get_chapters(job_id)[3:6]))
        self.store.update_job(job_id, {"evaluationCheckpoint": checkpoint})
        fail = False
        reopened = Store(self.store.directory)
        result = await evaluator.evaluate_book(reopened, job_id, resume_evaluation=True, flash_model="next", client=client)
        self.assertEqual(requests, [("first", "1-3"), ("first", "4-6"), ("first", "4-6"), ("next", "4-6"), ("next", "7-9")])
        self.assertEqual(result["evaluationReport"]["models"], {"flash": "openai/first、openai/next", "pro": None})

    async def test_restart_recovery_and_source_hash_mismatch(self):
        job_id = self.book(3)
        self.store.update_job(job_id, {"evaluationStatus": "running", "evaluationCheckpoint": {
            "version": 1, "sourceHash": "stale", "mode": "full", "totalBatches": 1, "batchResults": [],
        }})
        await evaluator.recover_interrupted_evaluations(self.store)
        stalled = self.store.get_job_record(job_id)
        self.assertEqual(stalled["evaluationStatus"], "error")
        self.assertIn("已保存", stalled["evaluationProgress"])
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.evaluate_book(self.store, job_id, resume_evaluation=True)
        self.assertEqual(caught.exception.code, "EVALUATION_CHECKPOINT_MISMATCH")
        self.assertEqual(self.store.get_job_record(job_id)["evaluationCheckpoint"], stalled["evaluationCheckpoint"])

    async def test_candidate_resume_emits_progress_without_changing_job_or_chapters(self):
        job_id = self.book(1)
        before = self.store.get_job_record(job_id), self.store.get_chapters(job_id)
        candidate = [{"chapterNumber": number, "title": f"修订第{number}章", "content": _CHAPTER * 2}
                     for number in range(1, 13)]
        fail = True
        calls, patches = [], []

        def handle(request):
            _, _, span, _, prompt = _request(request)
            self.assertIn("修订第", prompt)
            calls.append(span)
            if span == "11-12" and fail:
                return reply("无效格式")
            return reply(_verdict() if span == "pro" else _batch(span))

        client = await self.client(handle)
        options = {"chapters": candidate, "flash": {"provider": "openai", "model": "flash"},
                   "pro": {"provider": "openai", "model": "pro"}, "progress": patches.append, "client": client}
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.evaluate_candidate(self.store, job_id, **options)
        self.assertEqual(caught.exception.code, "EVALUATION_INVALID_RESULT")
        checkpoint = [patch["evaluationCheckpoint"] for patch in patches if patch.get("evaluationCheckpoint")][-1]
        self.assertEqual(evaluator.checkpoint_status(checkpoint)["completedBatches"], 1)
        fail = False
        patches.clear()
        report = await evaluator.evaluate_candidate(self.store, job_id, **options, checkpoint=checkpoint)
        initial = patches[0]["evaluationCheckpoint"]
        self.assertEqual((initial["stage"], len(initial["batchResults"]), initial["totalBatches"]), ("flash", 1, 2))
        stages = [patch["evaluationCheckpoint"]["stage"] for patch in patches if patch.get("evaluationCheckpoint")]
        self.assertEqual(stages, ["flash", "pro", "finalizing"])
        self.assertEqual(calls, ["1-10", "11-12", "11-12", "11-12", "pro"])
        self.assertEqual(report["totalChapters"], 12)
        self.assertEqual(before, (self.store.get_job_record(job_id), self.store.get_chapters(job_id)))
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.evaluate_candidate(self.store, job_id, **{**options, "chapters": candidate[1:]})
        self.assertEqual(caught.exception.code, "EVALUATION_CANDIDATE")
        candidate[0]["content"] += "修订稿又有更新。"
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.evaluate_candidate(self.store, job_id, **options, checkpoint=checkpoint)
        self.assertEqual(caught.exception.code, "EVALUATION_CHECKPOINT_MISMATCH")

    async def test_legacy_failed_batch_repair_then_pro_only(self):
        job_id = self.book()
        job = self.store.get_job_record(job_id)
        chapters = self.store.get_chapters(job_id)
        self.store.update_job(job_id, {"evaluationReport": {
            "sourceHash": evaluator.evaluation_source(job, chapters), "mode": "flash_only", "batchSize": 3,
            "batchSummaries": [{"batchRange": "1-3", "timelineSummary": "已完成的旧初审"},
                               {"batchRange": "4-6", "timelineSummary": "JSON 解析失败（已保留原始片段）"}],
            "aiFlavorIssues": [], "models": {"flash": "openai/old"},
        }})
        calls = []

        def handle(request):
            _, _, span, _, prompt = _request(request)
            calls.append(span)
            if span == "pro":
                self.assertIn("已完成的旧初审", prompt)
                return reply(_verdict())
            return reply(_batch(span))

        client = await self.client(handle)
        repaired = await evaluator.evaluate_book(self.store, job_id, repair_failed_batches=True, flash_model="new", client=client)
        self.assertEqual(repaired["evaluationReport"]["models"]["flash"], "openai/old、openai/new")
        pro = await evaluator.evaluate_book(self.store, job_id, mode="pro_only", client=client)
        self.assertEqual(len(pro["evaluationReport"]["batchSummaries"]), 2)
        self.assertIsNone(pro["evaluationReport"]["models"]["flash"])
        self.assertEqual(calls, ["4-6", "pro"])

    async def test_concurrent_start_and_cancellation_keep_recoverable_checkpoint(self):
        job_id = self.book(3)
        entered = asyncio.Event()

        async def handle(_):
            entered.set()
            await asyncio.Future()

        client = await self.client(handle)
        started = await evaluator.start_book_evaluation(self.store, job_id, mode="flash_only", client=client)
        await asyncio.wait_for(entered.wait(), 3)
        self.assertTrue(evaluator.is_book_evaluation_running(job_id))
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.start_book_evaluation(Store(self.store.directory), job_id, client=client)
        self.assertEqual(caught.exception.code, "EVALUATION_RUNNING")
        job = self.store.get_job_record(job_id)
        self.assertEqual(job["evaluationCheckpoint"]["stage"], "flash")
        task = started["completion"]
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.assertFalse(evaluator.is_book_evaluation_running(job_id))
        self.assertEqual(self.store.get_job_record(job_id)["evaluationStatus"], "error")
        self.assertTrue(self.store.get_job_record(job_id)["evaluationCheckpoint"])

    async def test_reuses_chapter_review_evidence_without_model_scan(self):
        job_id = self.book(3)
        sample = {"category": "over_explaining", "quote": "钟楼投下逆光", "priority": "P1"}
        chapters = self.store.get_chapters(job_id)
        with self.store._write() as db:
            for chapter in chapters:
                self.store._write_chapter(db, job_id, {**chapter, "aiIssues": [sample] if chapter["chapterNumber"] == 2 else []})
        client = await self.client(lambda _: self.fail("the saved chapter review should be reused"))
        result = await evaluator.evaluate_book(self.store, job_id, mode="flash_only", client=client)
        report = result["evaluationReport"]
        self.assertEqual(report["models"]["flash"], "章节审校记录")
        self.assertEqual([(row["chapterNumber"], row["quote"]) for row in report["aiFlavorIssues"]], [(2, sample["quote"])])

    async def test_flash_scans_only_incomplete_or_malformed_chapter_ledger_batches(self):
        job_id = self.book(9)
        chapters = self.store.get_chapters(job_id)
        with self.store._write() as db:
            for row in chapters:
                n = row["chapterNumber"]
                if n != 5:
                    self.store._write_chapter(db, job_id, {**row, "aiIssues": ["bad"] if n == 8 else []})
        scanned = []
        def handle(request):
            span = _request(request)[2]
            scanned.append(span)
            return reply(_batch(span))
        result = await evaluator.evaluate_book(self.store, job_id, mode="flash_only", batch_size=3,
                                               client=await self.client(handle))
        self.assertEqual(scanned, ["4-6", "7-9"])
        self.assertIn("复用", result["evaluationReport"]["batchSummaries"][0]["timelineSummary"])

    async def test_automatic_de_ai_rejects_stale_report_before_writing(self):
        job_id = self.book(3, provider="mock")
        report = {"sourceHash": self.source_hash(job_id), "aiFlavorIssues": [{"chapterNumber": 1, "priority": "P1"}]}
        self.store.update_job(job_id, {"evaluationReport": report})
        self.store.save_chapter(job_id, 3, {"content": "作者改动了远章"})
        before = self.store.get_chapters(job_id)
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual(caught.exception.code, "DE_AI_SOURCE_CHANGED")
        self.assertEqual(self.store.get_chapters(job_id), before)

    async def test_auto_rewrite_rejects_concurrent_remote_edit_in_write_transaction(self):
        job_id = self.book(3)
        chapter = self.store.get_chapter(job_id, 1)
        report = {"sourceHash": self.source_hash(job_id), "aiFlavorIssues": [{"chapterNumber": 1, "priority": "P1"}]}
        self.store.update_job(job_id, {"evaluationReport": report})
        def concurrent_edit(_):
            self.store.save_chapter(job_id, 3, {"content": "作者改了第三章。"})
            return reply(_CHAPTER.replace("钟楼", "灯塔") * 12)
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.de_ai_rewrite_chapters(self.store, job_id, client=await self.client(concurrent_edit))
        self.assertEqual(caught.exception.code, "DE_AI_SOURCE_CHANGED")
        self.assertEqual(self.store.get_chapter(job_id, 1), chapter)
        self.assertEqual(self.store.get_job_record(job_id)["evaluationReport"], report)

    async def test_auto_rewrite_advances_hash_only_for_own_committed_chapters(self):
        job_id = self.book(3, provider="mock")
        for number in (1, 2):
            self.store.save_chapter(job_id, number, {"content": "不仅如此，" + _CHAPTER * 12})
        report = {"sourceHash": self.source_hash(job_id), "aiFlavorIssues": [
            {"chapterNumber": n, "priority": "P1"} for n in (1, 2)]}
        self.store.update_job(job_id, {"evaluationReport": report})
        result = await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual([row["chapterNumber"] for row in result["updatedChapters"]], [1, 2])
        self.assertTrue(all(issue["resolved"] for issue in result["evaluationReport"]["aiFlavorIssues"]))

    async def test_resumed_pro_only_revalidates_unproven_batches_and_pro_review(self):
        job_id = self.book(3)
        stale = {**_batch("1-3"), "timelineSummary": "过期的旧稿摘要"}
        for provenance, date, expected in (({}, "2000", []), ({"batchSourceHash": "obsolete"}, "2099", [_batch("1-3")])):
            with self.subTest(provenance=provenance):
                self.store.update_job(job_id, {
                    "evaluationReport": {"evaluatedAt": date + "-01-01T00:00:00Z", "totalChapters": 3,
                                         "batchSummaries": [_batch("1-3")]},
                    "evaluationCheckpoint": {"version": 1, "sourceHash": self.source_hash(job_id), "mode": "pro_only",
                                            "batchSize": 10, "totalBatches": 0, "forceRescan": False,
                                            "batchResults": [stale], "proReview": _verdict(), **provenance}})
                prompts = []
                def verdict(request):
                    prompts.append(_request(request)[-1])
                    return reply(_verdict())
                result = await evaluator.evaluate_book(self.store, job_id, resume_evaluation=True,
                                                       client=await self.client(verdict))
                self.assertEqual(len(prompts), 1)
                self.assertNotIn(stale["timelineSummary"], prompts[0])
                summaries = result["evaluationReport"]["batchSummaries"]
                self.assertEqual([row["timelineSummary"] for row in summaries], [row["timelineSummary"] for row in expected])

    async def test_legacy_pro_only_stamped_hash_cannot_attest_batches(self):
        job_id = self.book(3)
        source = self.source_hash(job_id)
        stale = {**_batch("1-3"), "timelineSummary": "过期初审记录"}
        report = {"sourceHash": source, "mode": "pro_only", "batchSummaries": [stale]}
        checkpoint = {"version": 1, "sourceHash": source, "batchSourceHash": source, "mode": "pro_only",
                      "batchSize": 10, "totalBatches": 0, "forceRescan": False, "batchResults": [stale],
                      "proReview": _verdict()}
        for saved in (None, checkpoint):
            with self.subTest(resuming=bool(saved)):
                self.store.update_job(job_id, {"evaluationReport": report, "evaluationCheckpoint": saved})
                prompts = []
                def verify(request):
                    prompts.append(_request(request)[-1])
                    return reply(_verdict())
                result = await evaluator.evaluate_book(self.store, job_id, mode="pro_only", client=await self.client(verify))
                self.assertEqual(len(prompts), 1)
                self.assertNotIn(stale["timelineSummary"], prompts[0])
                self.assertEqual(result["evaluationReport"]["batchSummaries"], [])

    async def test_real_pro_only_excludes_mock_report_batches(self):
        job_id = self.book(3)
        mock = (await evaluator.evaluate_book(self.store, job_id, provider="mock"))["evaluationReport"]
        self.assertEqual(mock["batchProvenance"], "mock")
        def verify(request):
            self.assertNotIn(mock["batchSummaries"][0]["timelineSummary"], _request(request)[-1])
            return reply(_verdict())
        for report in (mock, {k: v for k, v in mock.items() if k not in ("batchProvenance", "batchSourceHash")}):
            with self.subTest(legacy="batchProvenance" not in report):
                self.store.update_job(job_id, {"evaluationReport": report})
                result = await evaluator.evaluate_book(self.store, job_id, mode="pro_only", client=await self.client(verify))
                self.assertEqual(result["evaluationReport"]["batchSummaries"], [])

    async def test_verified_batches_survive_pro_only_report_and_resume(self):
        job_id = self.book(3)
        source = self.source_hash(job_id)
        flash = await evaluator.evaluate_book(self.store, job_id, mode="flash_only",
                                              client=await self.client(lambda _: reply(_batch("1-3"))))
        client = await self.client(lambda _: reply(_verdict()))
        for _ in range(2):
            pro = await evaluator.evaluate_book(self.store, job_id, mode="pro_only", client=client)
            self.assertEqual(pro["evaluationReport"]["batchSummaries"], flash["evaluationReport"]["batchSummaries"])
            self.assertEqual(pro["evaluationReport"]["batchSourceHash"], source)
        checkpoint = {"version": 1, "sourceHash": source, "batchSourceHash": source, "batchProvenance": "verified",
                      "mode": "pro_only", "batchSize": 10, "totalBatches": 0, "forceRescan": False,
                      "batchResults": [_batch("1-3")], "proReview": _verdict()}
        self.store.update_job(job_id, {"evaluationCheckpoint": checkpoint, "evaluationReport": None})
        resumed = await evaluator.evaluate_book(self.store, job_id, resume_evaluation=True,
                                                client=await self.client(lambda _: self.fail("unexpected Pro rerun")))
        self.assertEqual(resumed["evaluationReport"]["batchSummaries"], flash["evaluationReport"]["batchSummaries"])

    async def test_rewrite_summary_preserves_report_replaced_after_last_save(self):
        job_id = self.book(1, provider="mock")
        report = {"sourceHash": self.source_hash(job_id), "aiFlavorIssues": [{"chapterNumber": 1, "priority": "P1"}]}
        self.store.update_job(job_id, {"evaluationReport": report})
        new_report = {**report, "overallSummary": "并发评估的结果"}
        save = self.store.save_chapter
        def replace_after_save(*args, **kwargs):
            saved = save(*args, **kwargs)
            self.store.update_job(job_id, {"evaluationReport": new_report})
            return saved
        with patch.object(self.store, "save_chapter", side_effect=replace_after_save):
            result = await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual(result["evaluationReport"], new_report)
        self.assertEqual(self.store.get_job_record(job_id)["evaluationReport"], new_report)

    async def test_pro_only_legacy_reuse_requires_chapter_count_and_timestamps(self):
        job_id = self.book(3)
        base = {"evaluatedAt": "2099-01-01T00:00:00Z", "totalChapters": 3,
                "batchSummaries": [_batch("1-3")]}
        client = await self.client(lambda _: reply(_verdict()))
        for change, expected in (({}, 1), ({"sourceHash": ""}, 1), ({"totalChapters": 4}, 0),
                                 ({"evaluatedAt": "2000-01-01T00:00:00Z"}, 0), ({"evaluatedAt": "?"}, 0)):
            with self.subTest(change=change):
                self.store.update_job(job_id, {"evaluationReport": {**base, **change}})
                result = await evaluator.evaluate_book(self.store, job_id, mode="pro_only", client=client)
                self.assertEqual(len(result["evaluationReport"]["batchSummaries"]), expected)

    async def test_mock_and_surgical_rewrite_protects_short_output_and_facts(self):
        job_id = self.book(2, provider="mock")
        result = await evaluator.evaluate_book(self.store, job_id)
        self.assertIn("Mock", result["evaluationReport"]["overallSummary"])
        before = "不仅如此，" + _CHAPTER * 15
        self.store.save_chapter(job_id, 2, {"title": "第2章 另一处", "content": before, "status": "needs_review"},
                                track_author_edit=False)
        report = result["evaluationReport"]
        self.store.update_job(job_id, {"evaluationReport": {**report, "sourceHash": self.source_hash(job_id), "aiFlavorIssues": [{
            "id": "p1", "chapterNumber": 2, "priority": "P1", "category": "formulaic_reaction", "quote": "不仅如此，", "resolved": False,
        }]}})
        rewrite = await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual(rewrite["updatedChapters"][0]["chapterNumber"], 2)
        self.assertTrue(rewrite["evaluationReport"]["aiFlavorIssues"][0]["resolved"])
        self.assertNotIn("authorEdited", self.store.get_chapter(job_id, 2))
        self.assertEqual(self.store.get_chapter(job_id, 2)["status"], "needs_review")
        self.assertNotIn("不仅如此", self.store.get_chapter(job_id, 2)["content"])
        self.assertEqual(self.store.get_canonical_facts(job_id)["factHistory"], [])

        clean_before = self.store.get_chapter(job_id, 2)
        self.store.save_provider_config({"provider": "openai", "baseUrl": _JOB_MODEL["baseUrl"]})
        short = await self.client(lambda _: reply("过短的稿件。"))
        with self.assertRaises(evaluator.EvaluationError) as caught:
            await evaluator.de_ai_rewrite_chapters(self.store, job_id, chapter_numbers=[2], provider="openai", client=short)
        self.assertEqual(caught.exception.code, "DE_AI_TOO_SHORT")
        self.assertEqual(self.store.get_chapter(job_id, 2), clean_before)

    async def test_surgical_rewrite_conflict_at_save_keeps_author_edit_and_open_issue(self):
        job_id = self.book(1, provider="mock")
        report = {"sourceHash": self.source_hash(job_id),
                  "aiFlavorIssues": [{"id": "i1", "chapterNumber": 1, "priority": "P1", "resolved": False}]}
        self.store.update_job(job_id, {"evaluationReport": report})
        save = self.store.save_chapter

        def interleaved_save(*args, **kwargs):
            save(job_id, 1, {"content": "作者刚保存的正文"})
            return save(*args, **kwargs)

        with patch.object(self.store, "save_chapter", side_effect=interleaved_save):
            with self.assertRaises(evaluator.EvaluationError) as caught:
                await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual(caught.exception.code, "DE_AI_SOURCE_CHANGED")
        self.assertEqual(self.store.get_chapter(job_id, 1)["content"], "作者刚保存的正文")
        self.assertEqual(self.store.get_job_record(job_id)["evaluationReport"], report)

    async def test_surgical_rewrite_and_report_resolution_roll_back_together(self):
        job_id = self.book(1, provider="mock")
        before = self.store.save_chapter(job_id, 1, {"content": "不仅如此，" + _CHAPTER * 12})
        report = {"sourceHash": self.source_hash(job_id),
                  "aiFlavorIssues": [{"id": "i1", "chapterNumber": 1, "priority": "P1", "resolved": False}]}
        self.store.update_job(job_id, {"evaluationReport": report})
        with patch.object(evaluator, "_mark_resolved", side_effect=RuntimeError("report write failed")):
            with self.assertRaisesRegex(RuntimeError, "report write failed"):
                await evaluator.de_ai_rewrite_chapters(self.store, job_id)
        self.assertEqual(self.store.get_chapter(job_id, 1), before)
        self.assertEqual(self.store.get_job_record(job_id)["evaluationReport"], report)

    async def test_surgical_partial_failure_preserves_prior_completed_issue_resolution(self):
        job_id = self.book(2)
        self.store.update_job(job_id, {"evaluationReport": {"evaluatedAt": "2026-11-21T00:00:00Z", "mode": "full",
            "sourceHash": self.source_hash(job_id),
            "aiFlavorIssues": [{"id": f"i{number}", "chapterNumber": number, "priority": "P1", "quote": "钟楼"}
                               for number in range(1, 3)]}})
        original = self.store.get_chapter(job_id, 2)
        calls = []

        def handle(request):
            body = json.loads(request.content)
            self.assertEqual(body["max_tokens"], DEFAULT_MAX_TOKENS)
            self.assertTrue(body["messages"][0]["content"].startswith("[TASK:SURGICAL_DE_AI]"))
            prompt = body["messages"][1]["content"]
            calls.append(prompt)
            return reply(_CHAPTER.replace("钟楼", "灯塔") * 12 if len(calls) == 1 else "短稿。")

        with self.assertRaises(evaluator.EvaluationError):
            await evaluator.de_ai_rewrite_chapters(self.store, job_id, client=await self.client(handle))
        self.assertIn("灯塔", self.store.get_chapter(job_id, 1)["content"])
        self.assertEqual(self.store.get_chapter(job_id, 2), original)
        findings = self.store.get_job_record(job_id)["evaluationReport"]["aiFlavorIssues"]
        self.assertEqual([finding.get("resolved", False) for finding in findings], [True, False])

    async def test_clean_manuscript_allows_empty_issues_and_ready_to_submit(self):
        job_id = self.book(3)
        seen_systems = []

        def handle(request):
            _, _, span, system, _ = _request(request)
            seen_systems.append((span, system))
            if span == "pro":
                return reply({
                    "overallSummary": "成稿节奏紧凑，无硬伤，可直接投稿。",
                    "readiness": "ready_to_submit",
                    "blindReaderFirst3Chapters": {"whyKeepReading": [{"chapterNumber": 1, "quote": "钟楼", "reason": "开篇抓人"}], "whereToSkip": []},
                    "sixDimensions": {entry["id"]: {"score": 4.5, "fixAdvice": ""} for entry in evaluator.SIX_DIMENSION_DEFS},
                    "aiFlavorIssues": [],
                    "rewritePlan": [],
                })
            return reply(_batch(span, []))

        result = await evaluator.evaluate_book(self.store, job_id, batch_size=3, flash_model="a", pro_model="b",
                                               client=await self.client(handle))
        report = result["evaluationReport"]
        self.assertEqual(report["readiness"], "ready_to_submit")
        self.assertEqual(report["aiFlavorIssues"], [])
        self.assertEqual(report["rewritePlan"], [])
        self.assertEqual(report["blindReaderFirst3Chapters"]["whereToSkip"], [])
        self.assertTrue(any("严禁凑条数" in system and "不跨章漏修" in system for span, system in seen_systems if span != "pro"))
        self.assertTrue(any("ready_to_submit" in system and "不跨章合并" in system for span, system in seen_systems if span == "pro"))

    async def test_evaluator_readonly_tools_verify_cross_chapter_and_fallback_when_unsupported(self):
        # 14 chapters with batch_size=4 -> both Flash batches and Pro review have unread chapters outside their prompt.
        job_id = self.book(14)
        self.store.save_chapter(job_id, 1, {"title": "第1章 线索", "content": "林默在第一章把银色旧怀表交给了苏红。" + _CHAPTER * 10})
        self.store.save_chapter(job_id, 12, {"title": "第12章 伏笔", "content": "第十二章苏红拿出那块银色旧怀表。" + _CHAPTER * 10})
        seen_tool_calls = []

        def handle_with_tools(request):
            body = json.loads(request.content)
            msgs = body["messages"]
            first_user = msgs[1]["content"]
            found = re.search(r"请审读第\s+(\d+)~(\d+)\s+章全文", first_user)
            span = f"{found[1]}-{found[2]}" if found else "pro"
            tool_msgs = [m for m in msgs if m.get("role") == "tool"]
            self.assertTrue(body.get("tools"))
            if span == "5-8" and not tool_msgs:
                return httpx.Response(200, json={"choices": [{
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [
                            {"id": "ev_c1", "type": "function",
                             "function": {"name": "search_manuscript", "arguments": json.dumps({"query": "银色旧怀表"})}},
                            {"id": "ev_c2", "type": "function",
                             "function": {"name": "read_chapter", "arguments": json.dumps({"chapter": 1})}},
                            {"id": "ev_c3", "type": "function",
                             "function": {"name": "read_chapter", "arguments": json.dumps({"chapter": 2})}},
                        ],
                    },
                    "finish_reason": "tool_calls",
                }]})
            if span == "5-8" and tool_msgs:
                seen_tool_calls.append(("5-8", tool_msgs))
                self.assertIn("银色旧怀表", tool_msgs[0]["content"])
                self.assertIn("第1章 线索", tool_msgs[1]["content"])
                self.assertEqual([msg["tool_call_id"] for msg in tool_msgs], ["ev_c1", "ev_c2", "ev_c3"])
                self.assertIn("超限未执行", tool_msgs[2]["content"])
                return reply(_batch(span, []))
            if span == "pro" and not tool_msgs:
                return httpx.Response(200, json={"choices": [{
                    "message": {
                        "role": "assistant", "content": None,
                        "tool_calls": [{
                            "id": "ev_pro1", "type": "function",
                            "function": {"name": "read_chapters_batch", "arguments": json.dumps({"chapters": [11, 12], "query": "旧怀表"})},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }]})
            if span == "pro" and tool_msgs:
                seen_tool_calls.append(("pro", tool_msgs))
                self.assertIn("拿出那块银色旧怀表", tool_msgs[0]["content"])
                return reply(_verdict())
            return reply(_batch(span, []))

        with patch.object(evaluator, "MAX_EVAL_TOOLS_PER_ROUND", 2):
            result = await evaluator.evaluate_book(self.store, job_id, batch_size=4, flash_model="f", pro_model="p",
                                                   client=await self.client(handle_with_tools))
        self.assertEqual([tag for tag, _ in seen_tool_calls], ["5-8", "pro"])
        self.assertEqual(result["evaluationReport"]["totalChapters"], 14)

        # Verify TOOLS_UNSUPPORTED falls back cleanly on batch 1 and caches disabled status for subsequent batches.
        fallback_job = self.book(8)
        sent_tools_flags = []

        def handle_reject_tools(request):
            body = json.loads(request.content)
            has_tools = bool(body.get("tools"))
            sent_tools_flags.append(has_tools)
            if has_tools:
                return httpx.Response(400, text='{"error":{"message":"tools parameter not supported"}}')
            _, _, span, _, _ = _request(request)
            return reply(_batch(span, []))

        res_fb = await evaluator.evaluate_book(self.store, fallback_job, mode="flash_only", batch_size=4,
                                               flash_model="legacy-flash", client=await self.client(handle_reject_tools))
        self.assertEqual(len(res_fb["evaluationReport"]["batchSummaries"]), 2)
        # Batch 1 tried with tools (400) -> retried without tools -> Batch 2 skipped tools immediately!
        self.assertEqual(sent_tools_flags, [True, False, False])


class EvaluationCompatibilityTests(unittest.TestCase):
    def test_json_fingerprint_and_signals_match_legacy_reports(self):
        job = {"title": "夜航🚢", "genre": "悬疑", "pov": "第一人称",
               "bookPlan": {"worldview": {"3": "三", "1": "一", "small": 1e-7, "cost": 25.0}}}
        chapters = [{"chapterNumber": 2, "title": "第二章", "content": "指节发白，瞳孔一缩。\n对讲机响了。"},
                    {"chapterNumber": 1, "title": "第一章", "content": "指节发白，指节绷得发白。\n还有一件事。\n"}]
        source, signals = json.loads(FIXTURE.read_text(encoding="utf-8"))["test_json_fingerprint_and_signals_match_legacy_reports"]
        self.assertEqual(evaluator.evaluation_source(job, chapters), source)
        self.assertEqual(evaluator.collect_book_signals(chapters), signals)
        self.assertNotEqual(evaluator.evaluation_source(job, chapters[::-1]), source)

    def test_export_evaluation_report_markdown_json_and_http_routes(self):
        from fastapi.testclient import TestClient
        from novel_forge.app import create_app
        from novel_forge.storage import Store

        report = {
            "evaluatedAt": "2026-11-30T02:00:00Z",
            "mode": "full",
            "models": {"flash": "gemini-3.8-flash", "pro": "gemini-4-argon"},
            "bookTitle": "潮汐档案",
            "totalChapters": 120,
            "totalWords": 300000,
            "readiness": "major_rework",
            "overallSummary": "中后段节奏拖沓，需集中收束三条暗线。",
            "topVerdicts": {
                "openingHook": {"verdict": "强", "summary": "开篇悬念抓人。"},
                "middlePacing": {"verdict": "偏慢", "summary": "中段支线过多。"},
                "endingPayoff": {"verdict": "合格", "summary": "主线回收基本完整。"},
            },
            "sixDimensions": {
                "plotAndPacing": {"score": 2.5, "chapterNumber": 68, "comment": "中段水章偏多", "evidence": "连查三日未果", "fixAdvice": "合并第66-69章"},
            },
            "blindReaderFirst3Chapters": {
                "whyKeepReading": [{"chapterNumber": 1, "quote": "铜钥刻着海燕号", "reason": "悬念钩子利落"}],
                "whereToSkip": [{"chapterNumber": 3, "quote": "他又解释了一遍规则", "reason": "说教偏长"}],
            },
            "aiFlavorIssues": [
                {"id": "i2", "chapterNumber": 80, "category": "over_explaining", "priority": "P1", "quote": "他暗想这就是真相", "impact": "画蛇添足", "suggestion": "删去心理补白"},
                {"id": "i1", "chapterNumber": 12, "category": "inconsistent_details", "priority": "P0", "quote": "三百贯写成五百贯", "impact": "账目矛盾", "suggestion": "统一为三百贯"},
            ],
            "rewritePlan": ["先修前20章账目硬伤", "压缩中段重复调查桥段"],
        }

        md = evaluator.export_evaluation_report(report, book_title="潮汐档案", fmt="md")
        self.assertEqual(md["filename"], "潮汐档案-评估报告.md")
        self.assertIn("# 《潮汐档案》全书评估报告", md["content"])
        self.assertIn("建议大修结构", md["content"])
        self.assertIn("[P0] 第 12 章", md["content"])
        # P0 sorts before P1
        self.assertLess(md["content"].index("[P0]"), md["content"].index("[P1]"))

        js = evaluator.export_evaluation_report(report, book_title="潮汐档案", fmt="json")
        self.assertEqual(js["filename"], "潮汐档案-评估报告.json")
        self.assertEqual(json.loads(js["content"])["readiness"], "major_rework")

        with self.assertRaises(evaluator.EvaluationError):
            evaluator.export_evaluation_report(report, fmt="pdf")

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app(Path(tmp))
            with TestClient(app) as client:
                store: Store = app.state.store
                job = store.create_job({"title": "潮汐档案", "premise": "测试"})
                self.assertEqual(client.get(f"/api/jobs/{job['id']}/evaluation/export").status_code, 409)
                self.assertEqual(client.get("/api/jobs/nonexistent/evaluation/export").status_code, 404)
                store.update_job(job["id"], {"evaluationReport": report})

                r_md = client.get(f"/api/jobs/{job['id']}/evaluation/export?format=md")
                self.assertEqual(r_md.status_code, 200)
                self.assertIn("attachment; filename*=UTF-8''", r_md.headers["content-disposition"])
                self.assertIn("# 《潮汐档案》全书评估报告", r_md.text)

                r_json = client.get(f"/api/jobs/{job['id']}/evaluation/export?format=json")
                self.assertEqual(r_json.status_code, 200)
                self.assertEqual(r_json.json()["totalChapters"], 120)

                r_bad = client.get(f"/api/jobs/{job['id']}/evaluation/export?format=docx")
                self.assertEqual(r_bad.status_code, 400)

