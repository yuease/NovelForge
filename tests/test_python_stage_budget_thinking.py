import json
import os
import re
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

from novel_forge import llm
from novel_forge.pipeline import PipelineRuntime, read_writing_options
from novel_forge.prompt_budget import (
    BUDGET_PROFILES,
    LONG_BOOK_CHAPTER_THRESHOLD,
    default_budget_profile,
    normalize_stage_budgets,
    resolve_stage_budgets,
)
from novel_forge.storage import Store, count_chinese_words
from novel_forge.thinking_policy import (
    is_openai_gemini_model,
    normalize_stage_thinking,
    resolve_stage_thinking,
    thinking_capability,
)

LOCAL = "http://127.0.0.1:2048/v1"


def chat_ok(content, *, reasoning_tokens=0):
    usage = {"prompt_tokens": 100, "completion_tokens": max(20, len(content)), "total_tokens": 120 + len(content)}
    if reasoning_tokens:
        usage["completion_tokens_details"] = {"reasoning_tokens": reasoning_tokens}
    return httpx.Response(200, json={
        "choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}],
        "usage": usage,
    })


class StagePolicyUnitTests(unittest.TestCase):
    def test_openai_gemini_capability_and_argon_calibration(self):
        self.assertTrue(is_openai_gemini_model("openai", "gemini-4-argon"))
        self.assertTrue(is_openai_gemini_model("openai", "gemini-3.8-flash"))
        self.assertTrue(is_openai_gemini_model("openai-compatible", "gemini-4-hydrogen"))
        self.assertFalse(is_openai_gemini_model("openai", "gpt-4o-mini"))
        self.assertEqual(thinking_capability("openai", "gemini-4-argon", LOCAL), "toggle")
        self.assertEqual(thinking_capability("openai", "gemini-3.8-flash", LOCAL), "toggle")

        argon = {"provider": "openai", "model": "gemini-4-argon", "thinkingMode": "auto", "thinkingModeSource": "auto"}
        heavy = {"reasoningHeavy": True}
        light = {"reasoningHeavy": False}
        self.assertEqual(resolve_stage_thinking("book_plan", argon), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("chapter_outlines", argon), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("full_audit", argon), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("chapter_writing", argon, profile=heavy), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("chapter_writing", argon, profile=light), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})

        flash = {"provider": "openai", "model": "gemini-3.8-flash", "thinkingMode": "auto", "thinkingModeSource": "auto"}
        self.assertEqual(resolve_stage_thinking("book_plan", flash), {"thinkingMode": "enabled", "reasoningEffort": "medium"})
        self.assertEqual(resolve_stage_thinking("chapter_verify", flash), {"thinkingMode": "disabled", "reasoningEffort": "low"})
        self.assertEqual(resolve_stage_thinking("drift_patch", flash), {"thinkingMode": "disabled", "reasoningEffort": "low"})
        self.assertEqual(resolve_stage_thinking("fact_extraction", flash), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})
        self.assertEqual(resolve_stage_thinking("arc_archive", flash), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})
        self.assertEqual(resolve_stage_thinking("volume_archive", flash), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})
        self.assertEqual(resolve_stage_thinking("chapter_retitle", flash), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})

    def test_explicit_stage_thinking_overrides_and_user_disable(self):
        cfg = {
            "provider": "openai",
            "model": "gemini-4-argon",
            "thinkingMode": "disabled",
            "thinkingModeSource": "user",
            "stageThinking": {"chapter_writing": "medium", "full_audit": "high", "archive": "low"},
        }
        # medium on gemini-4-argon auto-maps to high so thinking actually activates.
        self.assertEqual(resolve_stage_thinking("chapter_writing", cfg), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("full_audit", cfg), {"thinkingMode": "enabled", "reasoningEffort": "high"})
        self.assertEqual(resolve_stage_thinking("fact_extraction", cfg), {"thinkingMode": "disabled", "reasoningEffort": "low"})
        # Unspecified stage respects explicit user disable.
        self.assertEqual(resolve_stage_thinking("book_plan", cfg), {"thinkingMode": "disabled", "reasoningEffort": "minimal"})

        ds = {
            "provider": "deepseek",
            "model": "deepseek-chat",
            "thinkingMode": "auto",
            "stageThinking": {"book_plan": "medium", "chapter_writing": "off"},
        }
        self.assertEqual(resolve_stage_thinking("book_plan", ds), {"thinkingMode": "enabled", "reasoningEffort": None})
        self.assertEqual(resolve_stage_thinking("chapter_writing", ds, profile={"reasoningHeavy": True}),
                         {"thinkingMode": "disabled", "reasoningEffort": None})
        self.assertEqual(normalize_stage_thinking({"book_plan": "HIGH", "archive": "auto", "bad": "high"}),
                         {"book_plan": "high"})

    def test_siwc_explicit_stage_effort(self):
        cfg = {"provider": "openai-siwc", "model": "gpt-5", "stageThinking": {
            "chapter_writing": "low", "archive": "medium", "full_audit": "high", "book_plan": "off",
        }}
        for stage, effort in (("chapter_repair", "low"), ("fact_extraction", "medium"), ("full_audit", "high"),
                              ("book_plan", None), ("chapter_verify", None)):
            with self.subTest(stage=stage):
                self.assertEqual(resolve_stage_thinking(stage, cfg)["reasoningEffort"], effort)

    def test_stage_budget_profiles_and_precedence(self):
        clean_env = {
            "NOVEL_FORGE_CHAPTER_INPUT_BUDGET": "",
            "NOVEL_FORGE_ARC_INPUT_BUDGET": "",
            "NOVEL_FORGE_REVIEW_INPUT_BUDGET": "",
            "NOVEL_FORGE_REPAIR_INPUT_BUDGET": "",
            "NOVEL_FORGE_AUDIT_INPUT_BUDGET": "",
        }
        with patch.dict(os.environ, clean_env):
            self.assertEqual(resolve_stage_budgets({}), BUDGET_PROFILES["balanced"])
            self.assertEqual(
                resolve_stage_budgets({"llmConfig": {"budgetProfile": "long_book"}}),
                BUDGET_PROFILES["long_book"],
            )
            custom = resolve_stage_budgets({
                "llmConfig": {
                    "budgetProfile": "long_book",
                    "stageBudgets": {"chapter": 20480, "audit": 48000, "repair": 0},
                }
            })
            self.assertEqual(custom["chapter"], 20480)
            self.assertEqual(custom["arc"], 24576)
            self.assertEqual(custom["audit"], 48000)
            self.assertIsNone(custom["repair"])

        # Explicit job override beats env var; env var beats preset.
        with patch.dict(os.environ, {**clean_env, "NOVEL_FORGE_AUDIT_INPUT_BUDGET": "30000"}):
            from_env = resolve_stage_budgets({"llmConfig": {"budgetProfile": "long_book"}})
            self.assertEqual(from_env["audit"], 30000)
            from_job = resolve_stage_budgets({"llmConfig": {"stageBudgets": {"audit": 45000}}})
            self.assertEqual(from_job["audit"], 45000)

        with self.assertRaises(llm.LLMError):
            normalize_stage_budgets({"audit": 250_000})

    def test_long_book_smart_default_budget_by_chapter_count(self):
        clean_env = {
            "NOVEL_FORGE_CHAPTER_INPUT_BUDGET": "",
            "NOVEL_FORGE_ARC_INPUT_BUDGET": "",
            "NOVEL_FORGE_REVIEW_INPUT_BUDGET": "",
            "NOVEL_FORGE_REPAIR_INPUT_BUDGET": "",
            "NOVEL_FORGE_AUDIT_INPUT_BUDGET": "",
        }
        self.assertEqual(LONG_BOOK_CHAPTER_THRESHOLD, 60)
        for chapters, expected in ((None, "balanced"), (False, "balanced"), (True, "balanced"),
                                   (10, "balanced"), (59, "balanced"), (60, "long_book"), (100, "long_book")):
            with self.subTest(chapters=chapters):
                self.assertEqual(default_budget_profile(chapters), expected)

        with patch.dict(os.environ, clean_env):
            # Auto-selects long_book at >= 60 chapters, balanced below 60.
            self.assertEqual(resolve_stage_budgets({"totalChapters": 59}), BUDGET_PROFILES["balanced"])
            self.assertEqual(resolve_stage_budgets({"totalChapters": 60}), BUDGET_PROFILES["long_book"])
            self.assertEqual(resolve_stage_budgets({"totalChapters": 100}), BUDGET_PROFILES["long_book"])
            # Explicit balanced choice on a long book is strictly respected.
            self.assertEqual(
                resolve_stage_budgets({"totalChapters": 100, "llmConfig": {"budgetProfile": "balanced"}}),
                BUDGET_PROFILES["balanced"],
            )
            # Partial custom override on a long book inherits long_book defaults for omitted stages.
            custom_long = resolve_stage_budgets({
                "totalChapters": 100,
                "llmConfig": {"budgetProfile": "custom", "stageBudgets": {"audit": 50_000}},
            })
            self.assertEqual(custom_long["chapter"], BUDGET_PROFILES["long_book"]["chapter"])
            self.assertEqual(custom_long["arc"], BUDGET_PROFILES["long_book"]["arc"])
            self.assertEqual(custom_long["audit"], 50_000)
            # Extending a 40-chapter auto-budget book to 70 chapters upgrades budgets automatically.
            with tempfile.TemporaryDirectory() as directory:
                store = Store(Path(directory))
                short_job = store.create_job({"totalChapters": 40})
                self.assertNotIn("budgetProfile", short_job["llmConfig"])
                self.assertEqual(read_writing_options(short_job)["arc_input_budget"], BUDGET_PROFILES["balanced"]["arc"])
                extended = store.update_job(short_job["id"], {"totalChapters": 70})
                self.assertEqual(read_writing_options(extended)["arc_input_budget"], BUDGET_PROFILES["long_book"]["arc"])
                self.assertEqual(read_writing_options(extended)["audit_input_budget"], BUDGET_PROFILES["long_book"]["audit"])
                long_job = store.create_job({"totalChapters": 100})
                self.assertEqual(read_writing_options(long_job)["arc_input_budget"], BUDGET_PROFILES["long_book"]["arc"])

    def test_private_and_tailscale_ip_detection(self):
        self.assertTrue(llm._is_private_or_local("http://100.115.248.109:2048/v1"))
        self.assertTrue(llm._is_private_or_local("http://192.168.1.50:8080/v1"))
        self.assertTrue(llm._is_private_or_local("http://10.0.0.5:2048/v1"))
        self.assertTrue(llm._is_private_or_local("http://mybox.tail123.ts.net:2048/v1"))
        self.assertFalse(llm._is_private_or_local("https://api.openai.com/v1"))
        self.assertFalse(llm._is_private_or_local("https://us-central1-aiplatform.googleapis.com/v1"))


class StagePolicyIntegrationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.store = Store(Path(self.enterContext(tempfile.TemporaryDirectory())))
        llm.reset_thinking_fallback_cache()
        llm.reset_provider_circuit_state()
        self.addCleanup(llm.reset_thinking_fallback_cache)
        self.addCleanup(llm.reset_provider_circuit_state)

    async def test_openai_reasoning_effort_output_floor_and_400_fallback(self):
        sent = []

        async def handler(request):
            body = json.loads(request.content)
            sent.append(body)
            if len(sent) == 1:
                return chat_ok("正文完成。", reasoning_tokens=888)
            if len(sent) == 2:
                return httpx.Response(400, json={"error": {"message": "Unknown parameter: reasoning_effort"}})
            return chat_ok("降级后正文。")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            # 1) High reasoning effort protects max_tokens floor (>= 16384) and records thoughtsTokens
            r1 = await llm.call_llm(
                provider="openai", base_url=LOCAL, api_key="k", model="gemini-4-argon",
                system="[TASK:CHAPTER_WRITE]\n写作", prompt="正文", max_tokens=2048,
                reasoning_effort="high", retries=0, client=client,
            )
            self.assertEqual(sent[0]["reasoning_effort"], "high")
            self.assertGreaterEqual(sent[0]["max_tokens"], 16_384)
            self.assertEqual(r1["usage"]["thoughtsTokens"], 888)

            # 2) HTTP 400 on reasoning_effort falls back cleanly and caches unsupported key
            r2 = await llm.call_llm(
                provider="openai", base_url=LOCAL, api_key="k", model="gemini-3.8-flash",
                system="[TASK:VERIFY]\n审校", prompt="审校", max_tokens=2048,
                reasoning_effort="low", retries=0, client=client,
            )
            self.assertEqual(sent[1]["reasoning_effort"], "low")
            self.assertNotIn("reasoning_effort", sent[2])
            self.assertEqual(r2["text"], "降级后正文。")

            # 3) Cached unsupported model skips reasoning_effort immediately
            await llm.call_llm(
                provider="openai", base_url=LOCAL, api_key="k", model="gemini-3.8-flash",
                system="[TASK:VERIFY]\n审校", prompt="再次审校", max_tokens=2048,
                reasoning_effort="low", retries=0, client=client,
            )
            self.assertNotIn("reasoning_effort", sent[3])

    async def test_pipeline_sends_calibrated_stage_reasoning_effort_and_persists_budgets(self):
        prose = "贞观三年的秋雨打湿了洛阳漕运司的青石台阶。" * 25
        words = count_chinese_words(prose)
        job = self.store.create_job({
            "title": "大唐算账",
            "premise": "穿越初唐靠历史考据、十六两制换算和复式账目查清漕运亏空",
            "genre": "历史架空",
            "totalChapters": 2,
            "wordsPerChapter": words,
            "targetWords": words * 2,
            "llmConfig": {
                "provider": "openai",
                "baseUrl": LOCAL,
                "apiKey": "k",
                "model": "gemini-4-argon",
                "lightModel": "gemini-3.8-flash",
                "thinkingMode": "auto",
                "budgetProfile": "long_book",
                "stageBudgets": {"audit": 44000},
                "maxRetries": 0,
            },
        })
        opts = read_writing_options(job)
        self.assertEqual(opts["input_budget"], 24_576)
        self.assertEqual(opts["arc_input_budget"], 24_576)
        self.assertEqual(opts["verify_input_budget"], 18_432)
        self.assertEqual(opts["repair_input_budget"], 16_384)
        self.assertEqual(opts["audit_input_budget"], 44_000)

        calls = []

        async def handler(request):
            wire = json.loads(request.content)
            system, prompt = (m["content"] for m in wire["messages"])
            task = re.match(r"\[TASK:(\w+)\]", system)[1]
            calls.append((task, wire["model"], wire.get("reasoning_effort"), wire.get("max_tokens")))
            if task == "CHAPTER_WRITE":
                return chat_ok(prose)
            mock_res = await llm.call_mock_llm(system=system, prompt=prompt)
            return chat_ok(mock_res["text"])

        clean_env = {
            "NOVEL_FORGE_ROLLING_ARC_OUTLINES": "0",
            "NOVEL_FORGE_STORY_LEDGER": "1",
            "NOVEL_FORGE_LONG_MEMORY": "1",
            "NOVEL_FORGE_DRAFT_QUALITY": "0",
            "NOVEL_FORGE_WRITE_AI_GATE": "0",
            "NOVEL_FORGE_CHAPTER_INPUT_BUDGET": "",
            "NOVEL_FORGE_ARC_INPUT_BUDGET": "",
            "NOVEL_FORGE_REVIEW_INPUT_BUDGET": "",
            "NOVEL_FORGE_REPAIR_INPUT_BUDGET": "",
            "NOVEL_FORGE_AUDIT_INPUT_BUDGET": "",
        }
        with patch.dict(os.environ, clean_env):
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                runtime = PipelineRuntime(self.store, client=client)
                await runtime._consume(job["id"])

        by_task = {}
        for task, model, effort, max_tok in calls:
            by_task.setdefault(task, []).append((model, effort, max_tok))

        self.assertEqual(by_task["BOOK_PLAN"][0][:2], ("gemini-4-argon", "high"))
        self.assertEqual(by_task["CHAPTER_OUTLINES"][0][:2], ("gemini-4-argon", "high"))
        self.assertEqual(by_task["CHAPTER_WRITE"][0][:2], ("gemini-4-argon", "high"))
        self.assertGreaterEqual(by_task["CHAPTER_WRITE"][0][2], 16_384)
        self.assertEqual(by_task["VERIFY"][0][:2], ("gemini-3.8-flash", "low"))
        self.assertEqual(by_task["FULL_AUDIT"][0][:2], ("gemini-4-argon", "high"))
        if "FACT_EXTRACTION" in by_task:
            self.assertEqual(by_task["FACT_EXTRACTION"][0][:2], ("gemini-3.8-flash", "minimal"))

        # Updating config persists changes cleanly
        updated = await PipelineRuntime(self.store).update_job_llm_config(job["id"], {
            "budgetProfile": "balanced",
            "stageBudgets": {},
            "stageThinking": {"chapter_verify": "medium"},
        })
        self.assertEqual(updated["llmConfig"]["budgetProfile"], "balanced")
        self.assertNotIn("stageBudgets", updated["llmConfig"])
        self.assertEqual(updated["llmConfig"]["stageThinking"], {"chapter_verify": "medium"})

    async def test_retitle_and_drift_patch_scale_output_budget_for_thinking_models(self):
        sent = []

        async def handler(request):
            body = json.loads(request.content)
            sent.append((body["model"], body.get("reasoning_effort"), body.get("max_tokens")))
            if "补丁" in body["messages"][0]["content"] or "DRIFT_PATCH" in body["messages"][0]["content"]:
                return chat_ok('{"patches": []}')
            return chat_ok("港口夜审")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            runtime = PipelineRuntime(self.store, client=client)
            job_id = self.store.create_job()["id"]
            # 1) Retitle with thinking-capable model (gemini-4-hydrogen) gets 2048 instead of 128
            hydrogen = {"provider": "openai", "baseUrl": LOCAL, "apiKey": "k", "model": "gemini-4-hydrogen"}
            ambiguous_body = "一吨起拍销往内海，两吨起拍运往外港。"
            title, meta = await runtime._reconcile_title(
                job_id, 1, "十吨起拍", ambiguous_body, [], hydrogen,
            )
            self.assertEqual(title, "港口夜审")
            self.assertEqual(meta["method"], "llm")
            self.assertEqual(sent[0], ("gemini-4-hydrogen", "minimal", 2048))

            # 2) Retitle with explicitly elevated archive thinking gets 4096
            await runtime._reconcile_title(
                job_id, 2, "十吨起拍", ambiguous_body, [],
                {**hydrogen, "stageThinking": {"archive": "high"}},
            )
            self.assertEqual(sent[1], ("gemini-4-hydrogen", "high", 4096))

            # 3) Drift patch: low -> 4096, high -> 16384
            prompt = {"system": "[TASK:DRIFT_PATCH]\n返回补丁 JSON", "prompt": "测试"}
            await runtime._request_drift_patch(job_id, hydrogen, prompt)
            self.assertEqual(sent[2], ("gemini-4-hydrogen", "low", 4096))

            await runtime._request_drift_patch(job_id, {**hydrogen, "stageThinking": {"chapter_verify": "high"}}, prompt)
            self.assertEqual(sent[3], ("gemini-4-hydrogen", "high", 16_384))




class FastModelPolicyTests(unittest.IsolatedAsyncioTestCase):
    async def test_calibration_large_word_rewrite_keeps_auxiliary_archive_effort_and_budget(self):
        store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = PipelineRuntime(store)
        self.addAsyncCleanup(runtime.close)
        auxiliary = {"provider": "openai-compatible", "model": "gemini-3.8-flash", "maxTokens": 12_345,
                     "stageThinking": {"chapter_writing": "high", "archive": "medium"}}
        body = "渡船系在岸边。" * 50
        words = count_chinese_words(body)
        job = {"id": "calibrate", "totalChapters": 1, "targetWords": words * 2, "wordsPerChapter": words * 2}
        chapters = {1: {"chapterNumber": 1, "content": body, "wordCount": words}}
        with patch("novel_forge.pipeline.call_llm", return_value={"text": body}) as call:
            with patch.object(runtime, "_record_usage"):
                await runtime._calibrate(job, {}, chapters, words, (words * 2, words * 3), auxiliary)
        request = call.await_args.kwargs
        self.assertEqual((request["model"], request["reasoning_effort"], request["max_tokens"]),
                         ("gemini-3.8-flash", "medium", 12_345))

    async def test_job_configuration_roundtrip_and_stage_overrides(self):
        from novel_forge.thinking_policy import stage_llm_config

        store = Store(self.enterContext(tempfile.TemporaryDirectory()))
        runtime = PipelineRuntime(store)
        self.addAsyncCleanup(runtime.close)
        original = {"provider": "openai-compatible", "baseUrl": LOCAL, "apiKey": "test-private-key",
                    "model": "gemini-4-argon", "lightModel": "gemini-3.8-flash", "fastModel": "  gemini-3.8-flash-lite ",
                    "stageThinking": {"chapter_writing": "high", "archive": "medium"}}
        job = store.create_job({"title": "纸船", "premise": "守住账本", "totalChapters": 1, "llmConfig": original})
        config = store.get_job_record(job["id"])["llmConfig"]
        self.assertEqual(config["fastModel"], "gemini-3.8-flash-lite")
        main = stage_llm_config("chapter_writing", config)
        fast = stage_llm_config("chapter_retitle", config, role="fast")
        self.assertEqual((main["model"], main["reasoningEffort"]), ("gemini-4-argon", "high"))
        self.assertEqual((fast["model"], fast["reasoningEffort"]), ("gemini-3.8-flash-lite", "minimal"))
        public = await runtime.update_job_llm_config(job["id"], {"model": "gemini-4-argon-build"})
        self.assertEqual(public["llmConfig"]["fastModel"], config["fastModel"])
        self.assertNotIn("test-private-key", json.dumps(public))
        cleared = await runtime.update_job_llm_config(job["id"], {"fastModel": "   "})
        self.assertNotIn("fastModel", cleared["llmConfig"])
        for stage in ("word_adjust", "chapter_retitle"):
            legacy = stage_llm_config(stage, cleared["llmConfig"], role="fast")
            self.assertEqual((legacy["model"], legacy["reasoningEffort"]), ("gemini-3.8-flash", "medium"))
        await runtime.update_job_llm_config(job["id"], {"fastModel": "temporary"})
        switched = await runtime.update_job_llm_config(job["id"], {"provider": "mock"})
        self.assertNotIn("fastModel", switched["llmConfig"])
        switched = await runtime.update_job_llm_config(job["id"], {"provider": "deepseek", "fastModel": "deepseek-reasoner"})
        self.assertEqual(switched["llmConfig"]["fastModel"], "deepseek-reasoner")
        self.assertNotIn("fastModel", store.create_job({"llmConfig": {"provider": "mock", "fastModel": None}})["llmConfig"])
