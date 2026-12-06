import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from novel_forge.arc_planning import (
    SKELETON_CODES, arc_rhythm, derive_arc_themes, find_theme_collisions, horizon_memory, normalize_skeleton,
    skeleton_similarity, validate_arc_plan,
)
from novel_forge.llm import LLMError, call_mock_llm, estimate_tokens
from novel_forge.long_memory import normalize_arc_summary
from novel_forge.pipeline import PipelineRuntime, read_writing_options
from novel_forge.prompt_budget import ARC_PROMPT_BUDGET_EXCEEDED, fit_prompt, read_arc_input_budget
from novel_forge.prompts import build_arc_outlines_prompt, build_chapter_write_prompt
from novel_forge.storage import Store, volume_source_hash


REPEATED_SKELETON = ["investigation", "confrontation"]
OLD_THEMES = ["长绒棉保暖内衣", "跪坐改高脚椅"]
HANDOFF_ACCEPTED = {"1-2": {"available": True, "causal": True}, "2-3": {"available": True, "causal": True}}
QUOTE = "掌柜提起木箱，露出背面的封印。"
TOKEN_LIMIT = 16_384 - 1024


def chapter(number):
    return {"chapterNumber": number, "title": f"灯下第{number}份卷宗", "content": QUOTE,
            "summary": "验明封印后封存卷宗", "status": "verified"}


def candidate(start, count, *, skeleton=None):
    raw = {
        "arcTitle": "巡堤人的账本",
        "arcGoal": "确认账本残页的流向",
        "chapters": [
            {"chapterNumber": n, "title": f"值夜簿第{n}页", "goal": "找出抄录者", "summary": "根据脚印找到抄录者",
             "hook": "抄录者递出残页", "keyEvents": ["辨认堤上的脚印"]}
            for n in range(start, start + count)
        ],
    }
    if skeleton is not None:
        raw["skeleton"] = skeleton
    return raw


def arc_history(lengths, *, skeleton=None):
    rows, start = [], 1
    for index, length in enumerate(lengths, 1):
        rows.append({"arc": index, "startChapter": start, "endChapter": start + length - 1,
                     "mainline": f"第{index}单元完成封印交割",
                     **({"skeleton": skeleton} if skeleton is not None else {})})
        start += length
    return rows


def large_history():
    rows = arc_history([3] * 8 + [5] + [3] * 44 + [4] * 7)
    plans = [{"arcIndex": row["arc"], "startChapter": row["startChapter"], "endChapter": row["endChapter"],
              "arcTitle": f"案卷交割{row['arc']}"} for row in rows]
    for row in rows:
        index = row["arc"]
        row.update(
            themes=[f"封印案卷{index}"], shape="调查卷宗之后完成交割。",
            skeleton=REPEATED_SKELETON,
            usedBeats=[{"chapter": row["startChapter"] + n % 3, "text": f"独有机制{index}号{n}",
                        "quote": "原文只留归档"} for n in range(7 if index == 1 else 4)],
            volumeProgress={"escalation": f"港口传令范围升级{index}", "retiredReused": ["旧库房取证"]},
        )
    rows[9]["themes"] = [*OLD_THEMES]
    rows[8]["themes"] = [OLD_THEMES[1]]
    rows[-1]["driftChecks"] = [
        {"chapter": 189, "kind": "canon", "issue": "误用旧通行令", "fixHint": "改核蓝印通行令", "quote": "只留存档"}
    ]
    volumes = [{"volume": end // 10, "startChapter": end - 9, "endChapter": end, "sourceHash": str(end),
                "mainline": f"{end}章以前的港口卷摘要" + "甲" * 220,
                "turningPoints": [{"chapter": end - n, "text": "蓝印通行令"} for n in range(4)]}
               for end in range(10, 201, 10)]
    facts = {
        "arcSummaries": rows,
        "volumeSummaries": volumes,
        "characters": {f"旧名册{i}": {"role": "港口巡查处临时守夜人" * 36, "sourceChapter": 9} for i in range(75)},
        "foreshadowing": [{"id": f"clue-{i}", "clue": f"收网暗号{i}", "status": "planted", "sourceChapter": i + 1}
                          for i in range(26)],
    }
    return facts, plans


def plan_v2():
    return {
        "planVersion": 2, "title": "港口问案", "logline": "巡堤人调查港口旧案", "canonLocks": {"powerScale": "潮汐术只限预报水位"},
        "volumes": [
            {"volume": 1, "chapters": [1, 189], "escalation": {"threat": "旧卷路标"}},
            {"volume": 2, "chapters": [190, 200], "escalation": {"threat": "海关加封", "cost": "交出旧印",
             "stageTransition": "当面验蓝印后才能入港", "retiredTactics": [{"tactic": "夜访库房", "whyFails": "撤销夜间许可"}]}},
        ],
    }


def outline_material(prompt):
    block = prompt["prompt"].split("【已发生事实与全书路标】\n")[1].split("\n【输出结构】\n")[0]
    return json.loads(block.splitlines()[-1])


def prompt_tokens(prompt):
    return estimate_tokens(f"{prompt['system']}\n{prompt['prompt']}")


class Stage2MemoryTests(unittest.TestCase):
    def test_archive_round_robin_evidence_caps_and_optional_fields(self):
        rows = [chapter(n) for n in range(29, 35)]
        beats = [{"chapter": 29, "text": f"动作{i}", "quote": QUOTE} for i in range(4)]
        beats += [{"chapter": 31, "text": "退还印信", "quote": "从未写过的台词"},
                  {"chapter": 31, "text": "归还木箱", "quote": QUOTE}]
        raw = {"mainline": "封存木箱", "usedBeats": beats, "themes": [" 高脚椅 ", "", "高脚椅", "案" * 26, 5, "封印", "多余"],
               "skeleton": ["investigation", "bad", "investigation", {}, "trial", "investigation", "reward", "scheme", "reveal"],
               "shape": "甲" * 45}
        result = normalize_arc_summary(raw, rows[:4])
        self.assertEqual([(row["chapter"], row["text"]) for row in result["usedBeats"]],
                         [(29, "动作0"), (31, "归还木箱"), (29, "动作1")])
        self.assertEqual(result["themes"], ["高脚椅", "案" * 24, "封印"])
        self.assertEqual(result["skeleton"], ["investigation", "trial", "investigation", "reward", "scheme"])
        self.assertEqual(result["shape"], "甲" * 40)
        self.assertEqual(len(SKELETON_CODES), 16)
        self.assertEqual(normalize_skeleton("investigation"), [])
        raw["usedBeats"] += [{"chapter": n, "text": f"交割{n}", "quote": QUOTE} for n in (30, 32, 33, 34)]
        self.assertEqual([row["chapter"] for row in normalize_arc_summary(raw, rows)["usedBeats"]], list(range(29, 35)))
        legacy = normalize_arc_summary({"mainline": "封存木箱", "themes": [0], "shape": " ", "skeleton": ["bad"]}, rows)
        self.assertEqual(legacy, {"mainline": "封存木箱", "turningPoints": [], "usedBeats": [], "usedHooks": [], "villainStatus": ""})

    def test_horizon_ranges_bounded_recent_beats_and_full_book_themes(self):
        facts, plans = large_history()
        self.assertEqual(sum(len(row["usedBeats"]) for row in facts["arcSummaries"]), 243)
        memory = horizon_memory(facts, plans, 190)
        layers = []
        for layer in ("near", "capsules", "volumes"):
            covered = set()
            for row in memory[layer]:
                start, end = (map(int, row["range"].split("-")) if "range" in row
                              else (row["startChapter"], row["endChapter"]))
                self.assertLess(end, 190)
                covered.update(range(start, end + 1))
            self.assertTrue(covered)
            self.assertFalse(any(covered & past for past in layers))
            layers.append(covered)
        self.assertEqual([arc["endChapter"] for arc in memory["near"]], [189, 185])
        self.assertTrue(all(len(row["mainline"]) <= 90 for row in memory["capsules"]))
        self.assertTrue(all(len(row["turningPoints"]) == 2 and len(row["mainline"]) <= 160 for row in memory["volumes"][:3]))
        self.assertTrue(all("turningPoints" not in row and len(row["mainline"]) <= 60 for row in memory["volumes"][3:]))
        args = {"book_plan": {}, "canonical_facts": facts, "arc_plans": plans, "total_chapters": 200, "arc_index": 61}
        rendered = outline_material(build_arc_outlines_prompt(**args, start_chapter=190))
        self.assertEqual(rendered["recentBeats"], memory["recentBeats"])
        self.assertLessEqual(len(rendered["recentBeats"]), 12)
        self.assertTrue(all(182 <= row["chapter"] <= 189 for row in rendered["recentBeats"]))
        self.assertTrue(all("usedBeats" not in row for row in rendered["nearArcs"]))
        self.assertNotIn("usedBeats", rendered)
        for start in (49, 150, 190):
            material = outline_material(build_arc_outlines_prompt(**args, start_chapter=start))
            self.assertIn("30-32:" + "｜".join(OLD_THEMES), material["themeLedger"])
            self.assertEqual(sum(OLD_THEMES[1] in row for row in material["themeLedger"]), 1)

    def test_horizon_handles_straddling_volume_sparse_arcs_and_legacy_fallback(self):
        arc = {"arc": 1, "startChapter": 9, "endChapter": 13,
               "usedBeats": [{"chapter": 11, "text": "凭蓝印领取额外通行凭证" * 3}]}
        plan = {"arcIndex": 1, "startChapter": 9, "endChapter": 13, "arcTitle": "蓝印核验"}
        volumes = [{"volume": 1, "startChapter": 1, "endChapter": 10, "mainline": "最早卷"},
                   {"volume": 2, "startChapter": 11, "endChapter": 20, "mainline": "第二卷"},
                   {"volume": 3, "startChapter": 21, "endChapter": 30, "mainline": "第三卷"}]
        memory = horizon_memory({"arcSummaries": [arc], "volumeSummaries": volumes}, [plan], 56)
        self.assertEqual([row["range"] for row in memory["volumes"]], ["21-30"])
        self.assertEqual(memory["themes"], [{"range": "9-13", "tags": derive_arc_themes(arc, plan)}])
        self.assertEqual(memory["themes"][0]["tags"][0], "蓝印核验")
        self.assertEqual(len(memory["themes"][0]["tags"][1]), 20)

    def test_rolling_write_shows_theme_and_only_nonoverlapping_volumes(self):
        facts, _ = large_history()
        outline = {"chapterNumber": 150, "title": "换掉旧高脚椅", "goal": "照料来客", "keyEvents": ["把高脚椅移到天井"]}
        result = build_chapter_write_prompt(book_plan=plan_v2(), outline=outline, canonical_facts=facts,
                                            input_budget=16_384, rolling_arc_outlines=True, long_memory=True)
        block = result["prompt"].split("【本章相关规范事实 Relevant Facts（必须严格遵守）】\n")[1]
        rendered, _ = json.JSONDecoder().raw_decode(block)
        self.assertLessEqual(prompt_tokens(result), TOKEN_LIMIT)
        self.assertIn("30-32:跪坐改高脚椅", rendered["horizon"]["themeHits"])
        earlier = rendered["horizon"]["earlierVolume"]
        self.assertEqual(earlier["endChapter"], 140)
        self.assertLessEqual(len(earlier["mainline"]), 140)
        self.assertEqual([row["endChapter"] for row in rendered["longMemory"]["volumeSummaries"]], [140, 130])
        self.assertTrue(all(earlier["endChapter"] < row["startChapter"] for row in rendered["arcSummaries"]))

    def test_rhythm_hard_lengths_and_terminal_exemption(self):
        rows = arc_history([3, 3, 3])
        rhythm = arc_rhythm(rows, rows, start_chapter=10, total_chapters=40)
        self.assertEqual(rhythm["recentLengths"], [3, 3, 3])
        self.assertEqual(rhythm["allowedLengths"], [4, 5, 6])
        params = {"arc_index": 4, "start_chapter": 10, "total_chapters": 40,
                  "allowed_lengths": rhythm["allowedLengths"]}
        for soft in (True, False):
            with self.assertRaisesRegex(ValueError, "4、5、6"):
                validate_arc_plan(candidate(10, 3), **params, soft=soft)
        self.assertEqual(len(validate_arc_plan(candidate(10, 4), **params)[1]), 4)
        for remaining in range(1, 7):
            self.assertEqual(arc_rhythm(rows, rows, start_chapter=10, total_chapters=9 + remaining)["allowedLengths"],
                             [remaining])
        rows = arc_history([3, 3, 3, 3, 4, 3])
        self.assertEqual(arc_rhythm([], rows, start_chapter=20, total_chapters=26)["allowedLengths"], [4])
        rows = arc_history([4] * 6)
        for remaining in range(1, 13):
            self.assertTrue(arc_rhythm(rows, [], start_chapter=25, total_chapters=24 + remaining)["allowedLengths"])

    def test_skeleton_and_theme_checks_are_soft_and_legacy_archives_stay_compatible(self):
        rows = arc_history([3] * 6, skeleton=REPEATED_SKELETON)
        rhythm = arc_rhythm([], rows, start_chapter=19, total_chapters=40)
        self.assertEqual(skeleton_similarity(REPEATED_SKELETON, REPEATED_SKELETON[::-1]), 0.75)
        self.assertEqual(skeleton_similarity([], REPEATED_SKELETON), 0)
        self.assertEqual(rhythm["codeCounts"], {"investigation": 6, "confrontation": 6})
        self.assertEqual(rhythm["cooldownCodes"], REPEATED_SKELETON)
        self.assertTrue(rhythm["repeatSkeletonActive"])
        args = {"start": 19, "total": 40, "arc_index": 7, "allowed_lengths": rhythm["allowedLengths"]}
        raw = candidate(19, 4, skeleton=REPEATED_SKELETON)
        with self.assertRaisesRegex(ValueError, "叙事骨架"):
            validate_arc_plan(raw, **args, rhythm=rhythm)
        self.assertEqual(validate_arc_plan(raw, **args, rhythm=rhythm, soft=False)[0]["skeleton"], REPEATED_SKELETON)
        self.assertTrue(validate_arc_plan(candidate(19, 4, skeleton=["loss", "trial"]), **args, rhythm=rhythm))
        alternate = {**rhythm, "recent4Codes": [*REPEATED_SKELETON, "loss", "trial"]}
        with self.assertRaisesRegex(ValueError, "近期未用过"):
            validate_arc_plan(candidate(19, 4, skeleton=["loss", "trial"]), **args, rhythm=alternate)
        rows[-1].pop("skeleton")
        legacy_rhythm = arc_rhythm([], rows, start_chapter=19, total_chapters=40)
        self.assertFalse(legacy_rhythm["repeatSkeletonActive"])
        self.assertTrue(validate_arc_plan(raw, **args, rhythm=legacy_rhythm))
        self.assertNotIn("skeleton", validate_arc_plan(candidate(19, 4), **args, rhythm=rhythm)[0])
        themes = [{"range": "30-32", "tags": [*OLD_THEMES, "揭开真相"]}]
        raw["chapters"][0]["goal"] = "重新兜售保暖内衣"
        self.assertEqual(find_theme_collisions(raw, themes), [])
        raw["chapters"][1]["title"] = "用高脚椅"  # Four contiguous characters including 改 are needed for this tag.
        self.assertEqual(find_theme_collisions(raw, themes), [])
        raw["chapters"][1]["title"] = "改高脚椅的生意"
        raw["chapters"][2]["summary"] = "揭开真相以后散场"
        self.assertEqual(len(find_theme_collisions(raw, themes)), 2)
        with self.assertRaisesRegex(ValueError, "30-32:长绒棉保暖内衣.*30-32:跪坐改高脚椅"):
            validate_arc_plan(raw, **args, themes=themes)
        self.assertTrue(validate_arc_plan(raw, **args, themes=themes, soft=False))

    def test_outline_budget_protects_v2_material_retry_and_terminal_clues(self):
        facts, plans = large_history()
        preceding = [chapter(n) for n in range(185, 190)]
        preceding[-1]["content"] = "略" * 500 + "门卫举起蓝印通行令。"
        params = {
            "book_plan": plan_v2(), "canonical_facts": facts, "arc_plans": plans, "start_chapter": 190,
            "total_chapters": 200, "arc_index": 61, "preceding_chapters": preceding,
            "continuation_direction": "调查接下来由巡堤人主持",
        }
        unbounded = build_arc_outlines_prompt(**params)
        self.assertGreater(prompt_tokens(unbounded), TOKEN_LIMIT)
        for note in ("", "历史 30-32：旧议题重复。" * 30):
            result = build_arc_outlines_prompt(**params, input_budget=16_384, retry_note=note)
            material = outline_material(result)
            self.assertLessEqual(prompt_tokens(result), TOKEN_LIMIT)
            for value in ("潮汐术只限预报水位", "retiredTactics", "夜访库房", "当面验蓝印后才能入港", "allowedLengths", note):
                self.assertIn(value, result["prompt"])
            self.assertTrue(material["lastEnding"].endswith("门卫举起蓝印通行令。"))
            self.assertEqual(len(material["lastEnding"]), 350)
            self.assertEqual(material["continuationDirection"], params["continuation_direction"])
            self.assertEqual(material["previousArcDriftChecks"][0]["fixHint"], "改核蓝印通行令")
            self.assertEqual(material["nearArcs"][0]["volumeProgress"]["retiredReused"], ["旧库房取证"])
            self.assertEqual(material["patternStats"]["allowedLengths"], [3, 5, 6])
            self.assertEqual(len(material["bookPlan"]["volumes"]), 1)
            self.assertNotIn("原文只留归档", result["prompt"])
            self.assertLessEqual(len(material["canonicalFacts"].get("openForeshadowing", [])), 22)
        terminal = build_arc_outlines_prompt(**{**params, "start_chapter": 195}, input_budget=4_500, finalize_book=True)
        self.assertIn("终局收网单元", terminal["prompt"])
        self.assertIn("禁止开放性续作悬念", terminal["prompt"])
        terminal_material = outline_material(terminal)
        self.assertEqual(len(terminal_material["uncollectedForeshadowing"]), 26)
        self.assertEqual(terminal_material["patternStats"]["allowedLengths"], [6])
        self.assertLessEqual(prompt_tokens(terminal), 4_500 - 1024)

    def test_arc_budget_options_disable_and_report_protected_overflow(self):
        self.assertEqual(read_arc_input_budget(None), 16_384)
        for value in (0, "0"):
            self.assertIsNone(read_arc_input_budget(value))
        for value in ("-1", "invalid", 1024):
            with self.assertRaises(LLMError) as caught:
                read_arc_input_budget(value)
            self.assertEqual((caught.exception.code, caught.exception.status), ("ARC_PROMPT_BUDGET_INVALID", 400))
        options = {"book_plan": {}, "canonical_facts": {}, "start_chapter": 1, "total_chapters": 30, "arc_index": 1}
        with self.assertRaises(LLMError) as caught:
            build_arc_outlines_prompt(**options, input_budget=1025)
        error = caught.exception
        self.assertEqual((error.code, error.status, error.retryable), (ARC_PROMPT_BUDGET_EXCEEDED, 422, False))
        self.assertIn("滚纲", str(error))
        with patch.dict(os.environ, {"NOVEL_FORGE_ARC_INPUT_BUDGET": "0"}):
            budget = read_writing_options()["arc_input_budget"]
            self.assertIsNone(budget)
            self.assertEqual(build_arc_outlines_prompt(**options, input_budget=budget), build_arc_outlines_prompt(**options))
        with self.assertRaises(LLMError) as caught:
            fit_prompt(render=lambda _: {"system": "硬规则", "prompt": ""}, slots=[], input_budget=3, reserve=2)
        self.assertEqual(caught.exception.status, 422)


class Stage2PipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store = Store(self.directory)
        self.runtime = PipelineRuntime(self.store)
        self.addAsyncCleanup(self.runtime.close)
        self.enterContext(patch.dict(os.environ, {
            "NOVEL_FORGE_ARC_INPUT_BUDGET": "", "NOVEL_FORGE_CHAPTER_INPUT_BUDGET": "",
            "NOVEL_FORGE_ROLLING_ARC_OUTLINES": "1", "NOVEL_FORGE_LONG_MEMORY": "1", "NOVEL_FORGE_STORY_LEDGER": "0",
            "NOVEL_FORGE_DRAFT_QUALITY": "1", "NOVEL_FORGE_WRITE_AI_GATE": "1", "NOVEL_FORGE_ARC_REVIEW_MODEL": "",
        }))

    def book(self, total=20):
        return self.store.create_job({
            "title": "铜钥夜航", "premise": "林渊沿钟楼线索查出旧案", "wordsPerChapter": 850,
            "totalChapters": total, "targetWords": total * 850, "autoResumeOnRateLimit": False,
            "llmConfig": {"provider": "mock", "maxRetries": 0},
        })["id"]

    async def test_rolling_volume_archives_include_final_block_and_switch_off_cleanly(self):
        for enabled in ("1", "0"):
            with self.subTest(long_memory=enabled), patch.dict(os.environ, {"NOVEL_FORGE_LONG_MEMORY": enabled}):
                job_id = self.book()
                await self.runtime.start_job(job_id)
                finished = await self.runtime.wait_for_job(job_id)
                self.assertEqual(finished["status"], "completed", finished.get("error"))
                facts = self.store.get_canonical_facts(job_id)
                volumes = facts["volumeSummaries"]
                self.assertEqual([row["endChapter"] for row in volumes], [10, 20] if enabled == "1" else [])
                self.assertEqual(finished["stageStats"].get("volume_archive", {}).get("calls", 0), len(volumes))
                for row in volumes:
                    start, end = row["startChapter"], row["endChapter"]
                    self.assertEqual(start, end - 9)
                    self.assertEqual(row["sourceHash"], volume_source_hash(self.store.get_chapters(
                        job_id, start_chapter=start, end_chapter=end)))
                self.assertTrue(all(row["skeleton"] for row in finished["arcPlans"]))
                for row in facts["arcSummaries"]:
                    self.assertTrue(row["themes"] and row["skeleton"] and row["shape"])
                    self.assertEqual({beat["chapter"] for beat in row["usedBeats"]},
                                     set(range(row["startChapter"], row["endChapter"] + 1)))

    async def test_resume_after_arc_archive_and_at_final_commit_without_duplicate_archives(self):
        job_id = self.book()
        archive = self.runtime._archive
        interrupted, generated = set(), []

        async def interrupt(job_id, start, end, chapters, config):
            if end not in interrupted:
                interrupted.add(end)
                raise LLMError("模拟归档前中断", code="TIMEOUT", status=408, retryable=True)
            generated.append(end)
            await archive(job_id, start, end, chapters, config)

        with patch.object(self.runtime, "_archive", side_effect=interrupt):
            await self.runtime.start_job(job_id)
            first = await self.runtime.wait_for_job(job_id)
            self.assertEqual(first["status"], "interrupted", first.get("error"))
            self.assertEqual(first["completedChapters"], 10)
            facts = self.store.get_canonical_facts(job_id)
            self.assertEqual([row["endChapter"] for row in facts["arcSummaries"]], [5, 10])
            self.assertEqual(facts["volumeSummaries"], [])
            prior_arcs = facts["arcSummaries"]
            await self.runtime.resume_job(job_id)
            second = await self.runtime.wait_for_job(job_id)
            self.assertEqual(second["status"], "interrupted", second.get("error"))
            self.assertEqual(second["completedChapters"], 20)
            volume10 = self.store.get_canonical_facts(job_id)["volumeSummaries"][0]
            await self.runtime.resume_job(job_id)
            finished = await self.runtime.wait_for_job(job_id)
        self.assertEqual(finished["status"], "completed", finished.get("error"))
        self.assertEqual(generated, [10, 20])
        self.assertEqual(finished["stageStats"]["volume_archive"]["calls"], 2)
        self.assertEqual(finished["stageStats"]["arc_archive"]["calls"], 3)
        facts = self.store.get_canonical_facts(job_id)
        self.assertEqual(facts["arcSummaries"][:2], prior_arcs)
        self.assertEqual(facts["volumeSummaries"][0], volume10)
        self.assertEqual([row["endChapter"] for row in facts["volumeSummaries"]], [10, 20])

    async def test_direct_planning_hashes_volume_catchup_and_retries_soft_feedback(self):
        job_id = self.book(40)
        rows = arc_history([5, 5], skeleton=REPEATED_SKELETON)
        for row in rows:
            row["sourceHash"] = f"prior-{row['arc']}"
        arcs = [{"arcIndex": row["arc"], "startChapter": row["startChapter"], "endChapter": row["endChapter"]} for row in rows]
        for n in range(1, 11):
            self.store.save_chapter(job_id, n, chapter(n))
        job = self.store.update_job(job_id, {"bookPlan": {"title": "前版总纲"}, "arcPlans": arcs,
                                            "canonicalFacts": {"arcSummaries": rows}})
        reply = {"text": json.dumps(candidate(11, 5, skeleton=REPEATED_SKELETON))}

        def respond(_job_id, stage, *_args, **_kwargs):
            if stage == "arc_archive":
                return {"text": json.dumps({"mainline": "已归档剧情", "skeleton": REPEATED_SKELETON})}
            self.assertEqual(stage, "chapter_outlines")
            return reply

        with patch.object(self.runtime, "_llm", new=AsyncMock(side_effect=respond)) as llm:
            await self.runtime._plan_arc(job, arcs, {}, 11, {"provider": "mock"}, {"provider": "mock"}, long_memory=True)
        self.assertEqual([call.args[1] for call in llm.await_args_list], ["arc_archive"] * 2 + ["chapter_outlines"] * 2)
        first, retry = [call.args[3] for call in llm.await_args_list if call.args[1] == "chapter_outlines"]
        self.assertNotIn("上次校验未通过", first["prompt"])
        self.assertIn("上次校验未通过：叙事骨架", retry["prompt"])
        self.assertTrue(all(prompt_tokens(prompt) <= TOKEN_LIMIT for prompt in (first, retry)))
        saved = self.store.get_job_record(job_id)
        self.assertEqual(saved["arcPlans"][-1]["skeleton"], REPEATED_SKELETON)
        self.assertEqual(saved["canonicalFacts"]["volumeSummaries"][0]["endChapter"], 10)
        self.assertTrue(any(row["level"] == "warn" and "重试后保留" in row["message"] for row in saved["logs"]))

    async def test_outline_patch_replaces_only_conflicted_chapter_then_saves_once(self):
        job_id = self.book(6)
        job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
        raw = candidate(1, 6)
        raw["chapters"][1]["keyEvents"] = ["焚毁伪造账本"]
        replacement = {**raw["chapters"][1], "keyEvents": ["发现船工的信笺"]}
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        args = {"provider": "mock", "model": "main", "lightModel": "aux", "fastModel": "quick"}
        with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
              patch.object(self.runtime, "_llm", side_effect=[
                  {"text": json.dumps(raw)}, {"text": json.dumps({"chapters": [replacement]})},
                  {"text": json.dumps(HANDOFF_ACCEPTED)},
              ]) as ask, patch.object(self.store, "save_arc_plan", wraps=self.store.save_arc_plan) as save):
            outlines = {}
            await self.runtime._plan_arc(job, [], outlines, 1, args, args)
        save.assert_called_once()
        self.assertEqual([call.args[1] for call in ask.await_args_list],
                         ["chapter_outlines", "outline_patch", "outline_handoff_verify"])
        self.assertEqual(ask.await_args_list[1].args[2]["model"], "quick")
        self.assertEqual(ask.await_args_list[2].args[2]["model"], "aux")
        self.assertEqual(outlines[2], replacement)
        self.assertEqual(outlines[1], raw["chapters"][0])

    async def test_incompatible_or_unconfirmed_handoff_retries_full_outline_before_saving(self):
        raw = candidate(1, 6)
        raw["chapters"][1].update(goal="取出唯一解药", hook="将唯一解药交到药师手里", keyEvents=["焚毁伪造账本"])
        raw["chapters"][2].update(goal="服用药师刚接过的唯一解药", summary="从药师手中取过解药饮下")
        replacement = {**raw["chapters"][1], "keyEvents": ["发现船工的信笺"]}
        destructive = {**replacement, "hook": "唯一解药彻底化为灰烬"}
        pronoun = {**replacement, "hook": "药师接过唯一解药。它随即化为灰烬。"}
        cross_field = {**replacement, "summary": "药师接过唯一解药", "hook": "最终损毁。"}
        missing = {**replacement, "goal": "取出一封信笺", "hook": "将信笺交到药师手里"}
        retry = candidate(1, 6)
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        config = {"provider": "mock", "model": "main", "lightModel": "reader", "fastModel": "quick"}
        for patch_row, verdict in (
            (destructive, None),
            (pronoun, None),
            (cross_field, None),
            ({**replacement, "hook": "药师接过唯一解药。它已经化为灰烬。"}, None),
            ({**replacement, "hook": "药师接过唯一解药。它在火中彻底化为灰烬。"}, None),
            ({**replacement, "hook": "药师接过唯一解药。最终已经化为灰烬。"}, None),
            ({**replacement, "hook": "唯一解药早已被彻底烧成灰烬。"}, None),
            (missing, None),
            (replacement, {**HANDOFF_ACCEPTED, "2-3": {"available": False, "causal": True}}),
            (replacement, {**HANDOFF_ACCEPTED, "2-3": {"available": True, "causal": False}}),
            (replacement, {"1-2": HANDOFF_ACCEPTED["1-2"]}),
            (replacement, {"1-2": True, "2-3": True}),
        ):
            job_id = self.book(6)
            job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
            outlines = {}
            async def respond(_, stage, config, request, *args, **kwargs):
                if stage == "outline_patch":
                    self.assertIn("解药", json.loads(request["prompt"])["frozenHandoffs"]["2-3"]["required"])
                    result = {"chapters": [patch_row]}
                elif stage == "outline_handoff_verify":
                    # The mock unconditionally accepts the destructive patch if called.
                    result = HANDOFF_ACCEPTED if verdict is None else verdict
                else:
                    result = retry if "复用已解决主题" in request["prompt"] else raw
                return {"text": json.dumps(result)}

            with (self.subTest(hook=patch_row["hook"], verdict=verdict),
                  patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                  patch.object(self.runtime, "_llm", side_effect=respond) as ask,
                  patch.object(self.store, "save_arc_plan", wraps=self.store.save_arc_plan) as save):
                await self.runtime._plan_arc(job, [], outlines, 1, config, config)
            save.assert_called_once()
            stages = [call.args[1] for call in ask.await_args_list]
            self.assertEqual(stages, ["chapter_outlines", "outline_patch",
                                     *(["outline_handoff_verify"] if verdict is not None else []), "chapter_outlines"])
            self.assertEqual(outlines[2], retry["chapters"][1])
            saved = self.store.get_job_record(job_id)
            self.assertEqual(len(saved["arcPlans"]), 1)
            self.assertEqual(saved["outlines"], retry["chapters"])

    async def test_full_retry_still_checks_handoffs_before_saving(self):
        for initial_collision, hook in (
            (False, "唯一解药彻底化为灰烬"),
            (True, "唯一解药已经化为灰烬"),
            (True, "唯一解药早已被彻底烧成灰烬"),
            (True, "唯一解药早已被药师烧成灰烬"),
            (True, "唯一解药整瓶化为灰烬"),
            (True, "唯一解药在火中渐渐化为灰烬"),
            (True, "药师接过唯一解药。它在火中化为灰烬。"),
            (True, "药师接过唯一解药。随即化为灰烬。"),
        ):
            with self.subTest(initial_collision=initial_collision, hook=hook):
                job_id = self.book(6)
                job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                raw = candidate(1, 6)
                raw["chapters"][1].update(goal="取出唯一解药", hook=hook)
                raw["chapters"][2].update(goal="服用药师刚接过的唯一解药")
                initial = candidate(1, 6)
                initial["chapters"][1].update(goal="取出唯一解药", keyEvents=["焚毁伪造账本"],
                                              hook="将唯一解药交到药师手里")
                initial["chapters"][2] = raw["chapters"][2]
                horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
                config = {"provider": "mock", "model": "main", "lightModel": "reader", "fastModel": "quick"}
                replies = [initial, {"chapters": []}, raw] if initial_collision else [raw, raw]
                with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                      patch.object(self.runtime, "_llm", side_effect=[{"text": json.dumps(row)} for row in replies]) as ask,
                      patch.object(self.store, "save_arc_plan", wraps=self.store.save_arc_plan) as save):
                    with self.assertRaises(LLMError) as caught:
                        await self.runtime._plan_arc(job, [], {}, 1, config, config)
                self.assertEqual(caught.exception.code, "OUTLINE_PARSE_FAILED")
                self.assertIn("仍需要交接使用", str(caught.exception))
                self.assertEqual([call.args[1] for call in ask.await_args_list],
                                 ["chapter_outlines", *(["outline_patch"] if initial_collision else []), "chapter_outlines"])
                save.assert_not_called()
                saved = self.store.get_job_record(job_id)
                self.assertEqual(saved.get("arcPlans") or [], [])
                self.assertEqual(saved["outlines"], [])

    async def test_handoff_preserves_negation_and_explicit_subjects(self):
        for hook in (
            "唯一解药并未在火中化为灰烬。",
            "药师接过唯一解药。它没有很快化为灰烬。",
            "药师接过唯一解药，拒绝当众焚毁唯一解药。",
            "药师接过唯一解药。证人在火中身亡。",
            "唯一解药交给药师后证人当场失踪。",
            "唯一解药的木盒在火中化为灰烬。",
            "药师接过唯一解药。随后烧毁账本。",
            "药师接过唯一解药。由证人保管的账本在火中化为灰烬。",
        ):
            with self.subTest(hook=hook):
                job_id = self.book(6)
                job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                raw = candidate(1, 6)
                raw["chapters"][1].update(hook=hook)
                raw["chapters"][2].update(goal="服用药师刚接过的唯一解药")
                config = {"provider": "mock"}
                with patch.object(self.runtime, "_llm", return_value={"text": json.dumps(raw)}) as ask:
                    await self.runtime._plan_arc(job, [], {}, 1, config, config)
                ask.assert_awaited_once()
                self.assertEqual(self.store.get_job_record(job_id)["outlines"], raw["chapters"])

    async def test_handoff_scope_and_subjects_on_both_saving_paths(self):
        initial = candidate(1, 6)
        initial["chapters"][1].update(goal="取出唯一解药", hook="将唯一解药交到药师手里", keyEvents=["焚毁伪造账本"])
        initial["chapters"][2].update(goal="服用药师刚接过的唯一解药")
        clean = candidate(1, 6)
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        config = {"provider": "mock", "model": "main", "lightModel": "reader", "fastModel": "quick"}
        for hook, blocked in (
            ("药师接过唯一解药。它不知何时已经化为灰烬。", True),
            ("药师毫不犹豫地焚毁唯一解药", True),
            ("唯一解药在不知不觉中化为灰烬", True),
            ("药师接过唯一解药。不知何时竟已化为灰烬。", True),
            ("药师不愿却不得不当众焚毁唯一解药", True),
            ("药师不能不当众焚毁唯一解药", True),
            ("药师接过唯一解药。木盒随即化为灰烬。", False),
            ("药师接过唯一解药。它的木盒随即化为灰烬。", False),
            ("药师接过唯一解药。随后箱子被彻底烧成灰烬。", False),
            ("药师接过唯一解药。信纸化为灰烬。", False),
            ("药师接过唯一解药。它没有化为灰烬。", False),
            ("药师接过唯一解药。它未遭烧毁。", False),
            ("药师接过唯一解药。他将其焚毁了个干净。", True),
            ("药师接过唯一解药。他将其焚毁了以免落入敌手。", True),
            ("药师接过唯一解药。他随即将其焚毁。", True),
            ("药师接过唯一解药。他随即将其交给病人。", False),
            ("药师接过唯一解药。他把它烧成灰烬。", True),
            ("药师接过唯一解药。他将此物焚毁。", True),
            ("药师把唯一解药当众焚毁。", True),
            ("药师把唯一解药的木盒当众焚毁。", False),
            ("药师接过唯一解药。他把它的木盒烧毁。", False),
            ("唯一解药即将彻底化为灰烬。", True),
            ("药师烧毁了唯一解药。", True),
            ("药师烧毁了唯一解药的木盒。", False),
            ("药师在焚毁唯一解药的同时封住了退路", True),
            ("药师焚毁唯一解药的全过程被拍了下来", True),
            ("药师焚毁唯一解药的木盒", False),
            ("药师焚毁了唯一解药的现场照片。", False),
            ("药师焚毁了唯一解药的全过程录像。", False),
            ("药师焚毁了唯一解药的木盒。", False),
            ("药师接过唯一解药。他将其收好后焚毁了木盒。", False),
            ("药师接过唯一解药。他将其收好后焚毁木盒。", False),
            ("药师接过唯一解药。他将其收好焚毁木盒。", False),
            ("药师接过唯一解药。他将其揣入怀中焚毁了木盒。", False),
            ("药师接过唯一解药。他随即将其焚毁了随后离开。", True),
            ("险些跌倒的药师亲手焚毁了唯一解药", True),
            ("药师险些焚毁了唯一解药", False),
            ("药师不愿在病人的面前焚毁了唯一解药。", False),
            ("药师不曾在后院焚毁唯一解药。", False),
            ("药师在后院焚毁唯一解药。", True),
            ("药师绝不焚毁唯一解药。", False),
            ("药师没在码头焚毁唯一解药。", False),
        ):
            batch = candidate(1, 6)
            batch["chapters"][1].update(goal="取出唯一解药", hook=hook)
            batch["chapters"][2] = initial["chapters"][2]
            for local_patch in (True, False):
                with self.subTest(hook=hook, local_patch=local_patch):
                    job_id = self.book(6)
                    job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                    replies = [initial]
                    stages = ["chapter_outlines", "outline_patch"]
                    if local_patch:
                        replies.append({"chapters": [batch["chapters"][1]]})
                        replies.append(clean if blocked else HANDOFF_ACCEPTED)
                        stages.append("chapter_outlines" if blocked else "outline_handoff_verify")
                    else:
                        replies.extend([{"chapters": []}, batch])
                        stages.append("chapter_outlines")
                    with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                          patch.object(self.runtime, "_llm", side_effect=[{"text": json.dumps(row)} for row in replies]) as ask):
                        if blocked and not local_patch:
                            with self.assertRaises(LLMError) as caught:
                                await self.runtime._plan_arc(job, [], {}, 1, config, config)
                            self.assertEqual(caught.exception.code, "OUTLINE_PARSE_FAILED")
                            self.assertIn("仍需要交接使用", str(caught.exception))
                        else:
                            await self.runtime._plan_arc(job, [], {}, 1, config, config)
                    self.assertEqual([call.args[1] for call in ask.await_args_list], stages)
                    saved = self.store.get_job_record(job_id)
                    self.assertEqual(len(saved.get("arcPlans") or []), int(not blocked or local_patch))
                    expected = (clean["chapters"] if local_patch else []) if blocked else batch["chapters"]
                    self.assertEqual(saved["outlines"], expected)

    async def test_single_model_uses_full_retry_when_handoff_requires_review(self):
        job_id = self.book(6)
        job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
        raw = candidate(1, 6)
        raw["chapters"][1].update(hook="将唯一解药交到药师手里", keyEvents=["焚毁伪造账本"])
        raw["chapters"][2].update(goal="服用药师刚接过的唯一解药")
        retry = candidate(1, 6)
        retry["chapters"][1].update(hook="唯一解药彻底化为灰烬")
        retry["chapters"][2].update(goal="药师另寻备用解药")
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        config = {"provider": "mock", "model": "quick", "fastModel": "quick"}
        with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
              patch.object(self.runtime, "_llm", side_effect=[{"text": json.dumps(row)} for row in (raw, retry)]) as ask):
            await self.runtime._plan_arc(job, [], {}, 1, config, config)
        self.assertEqual([call.args[1] for call in ask.await_args_list], ["chapter_outlines", "chapter_outlines"])
        self.assertEqual(len(self.store.get_job_record(job_id)["arcPlans"]), 1)

    async def test_rolling_plan_blocks_completed_replay_but_allows_unperformed_actions(self):
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        config = {"provider": "mock", "model": "quick"}
        for phrase, blocked in (
            ("药师不愿焚毁伪造账本", False),
            ("药师不愿当众焚毁伪造账本", False),
            ("药师不愿草率焚毁伪造账本", False),
            ("药师不愿随后焚毁伪造账本", False),
            ("药师没有打算焚毁伪造账本", False),
            ("药师无意焚毁伪造账本", False),
            ("药师无意在码头焚毁伪造账本", False),
            ("药师不愿草率处理却最终还是焚毁伪造账本", True),
            ("药师不愿却不得不当众焚毁伪造账本", True),
            ("药师不能不当众焚毁伪造账本", True),
            ("药师毫不犹豫地焚毁伪造账本", True),
            ("药师不慌不忙地焚毁伪造账本", True),
            ("药师不知何时已经焚毁伪造账本", True),
            ("药师未再焚毁伪造账本", False),
            ("药师没去焚毁伪造账本", False),
            ("药师不曾当众焚毁伪造账本", False),
            ("药师没在码头焚毁伪造账本", False),
            ("药师险些焚毁伪造账本", False),
            ("药师差点焚毁伪造账本", False),
            ("药师差点儿焚毁伪造账本", False),
            ("药师毫不犹豫地焚毁了伪造账本", True),
            ("药师焚毁后门的图纸", False),
            ("药师焚毁伪造账本鉴定报告", False),
            ("药师焚毁伪造账本的副本", False),
            ("药师焚毁伪造账本后人群散去", True),
            ("药师焚毁伪造账本后离开码头", True),
            ("药师焚毁伪造账本后才离开码头", True),
            ("药师焚毁伪造账本后走出码头", True),
            ("药师焚毁伪造账本后悄然离去", True),
            ("药师焚毁伪造账本后退回船舱", True),
            ("药师焚毁伪造账本后悔恨不已", True),
            ("药师焚毁伪造账本后怕得发抖", True),
            ("药师焚毁伪造账本后门外传来脚步声", True),
            ("药师焚毁伪造账本并折回仓库", True),
            ("药师焚毁伪造账本背后的登记表", False),
        ):
            with self.subTest(phrase=phrase):
                job_id = self.book(6)
                job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                raw = candidate(1, 6)
                raw["chapters"][1]["keyEvents"] = [phrase]

                async def respond(_job_id, stage, *_args, **_kwargs):
                    return {"text": json.dumps({"chapters": [raw["chapters"][1]]} if stage == "outline_patch" else raw)}

                with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                      patch.object(self.runtime, "_llm", side_effect=respond)):
                    if blocked:
                        with self.assertRaises(LLMError) as caught:
                            await self.runtime._plan_arc(job, [], {}, 1, config, config)
                        self.assertEqual(caught.exception.code, "OUTLINE_PARSE_FAILED")
                        self.assertIn("复用已解决主题", str(caught.exception))
                    else:
                        await self.runtime._plan_arc(job, [], {}, 1, config, config)
                saved = self.store.get_job_record(job_id)
                self.assertEqual(len(saved.get("arcPlans") or []), 0 if blocked else 1)
                self.assertEqual(saved["outlines"], [] if blocked else raw["chapters"])

    async def test_rolling_plan_distinguishes_location_modifiers_and_subsequent_clauses(self):
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        config = {"provider": "mock"}
        for goal, blocked in (
            ("药师不愿在病人的面前焚毁伪造账本", False),
            ("药师不曾在后院焚毁伪造账本", False),
            ("药师在后院焚毁伪造账本", True),
            ("药师焚毁伪造账本后人们纷纷离场", True),
            ("药师焚毁伪造账本后人群散去", True),
            ("药师焚毁伪造账本后人们终于安心了", True),
        ):
            with self.subTest(goal=goal):
                job_id = self.book(6)
                job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                raw = candidate(1, 6)
                raw["chapters"][1]["goal"] = goal
                with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                      patch.object(self.runtime, "_llm", return_value={"text": json.dumps(raw)}) as ask):
                    if blocked:
                        with self.assertRaises(LLMError) as caught:
                            await self.runtime._plan_arc(job, [], {}, 1, config, config)
                        self.assertEqual(caught.exception.code, "OUTLINE_PARSE_FAILED")
                        self.assertIn("复用已解决主题", str(caught.exception))
                    else:
                        await self.runtime._plan_arc(job, [], {}, 1, config, config)
                self.assertEqual([call.args[1] for call in ask.await_args_list], ["chapter_outlines"] * (2 if blocked else 1))
                saved = self.store.get_job_record(job_id)
                self.assertEqual(len(saved.get("arcPlans") or []), 0 if blocked else 1)
                self.assertEqual(saved["outlines"], [] if blocked else raw["chapters"])

    async def test_theme_scope_and_descendant_boundaries_on_both_saving_paths(self):
        initial = candidate(1, 6)
        initial["chapters"][1]["keyEvents"] = ["焚毁伪造账本"]
        clean = candidate(1, 6)
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本", "击败魔王"]}]}
        config = {"provider": "mock", "model": "main", "lightModel": "reader", "fastModel": "quick"}
        for event, blocked in (
            ("险些跌倒的药师亲手焚毁了伪造账本", True),
            ("差点落水的药师焚毁了伪造账本", True),
            ("药师不曾离开码头便焚毁了伪造账本", True),
            ("药师险些跌倒后亲手焚毁了伪造账本", True),
            ("药师险些焚毁了伪造账本", False),
            ("药师不曾当众焚毁伪造账本", False),
            ("药师没在码头焚毁伪造账本", False),
            ("药师不愿当众焚毁伪造账本", False),
            ("王子击败魔王后人中的长子", False),
            ("王子击败魔王后人", False),
            ("王子击败魔王后人的长子", False),
            ("王子击败魔王后人群散去", True),
            ("药师焚毁伪造账本后人群散去", True),
        ):
            batch = candidate(1, 6)
            batch["chapters"][1]["keyEvents"] = [event]
            replacement = {"chapters": [batch["chapters"][1]]}
            for local_patch in (True, False):
                with self.subTest(event=event, local_patch=local_patch):
                    job_id = self.book(6)
                    job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
                    if local_patch:
                        replies = [initial, replacement, clean if blocked else HANDOFF_ACCEPTED]
                    else:
                        replies = [initial, {"chapters": []}, batch]
                    stages = ["chapter_outlines", "outline_patch",
                              "outline_handoff_verify" if local_patch and not blocked else "chapter_outlines"]
                    with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
                          patch.object(self.runtime, "_llm", side_effect=[{"text": json.dumps(row)} for row in replies]) as ask):
                        if blocked and not local_patch:
                            with self.assertRaises(LLMError) as caught:
                                await self.runtime._plan_arc(job, [], {}, 1, config, config)
                            self.assertEqual(caught.exception.code, "OUTLINE_PARSE_FAILED")
                            self.assertIn("复用已解决主题", str(caught.exception))
                        else:
                            await self.runtime._plan_arc(job, [], {}, 1, config, config)
                    self.assertEqual([call.args[1] for call in ask.await_args_list], stages)
                    saved = self.store.get_job_record(job_id)
                    self.assertEqual(len(saved.get("arcPlans") or []), int(local_patch or not blocked))
                    expected = (clean["chapters"] if local_patch else []) if blocked else batch["chapters"]
                    self.assertEqual(saved["outlines"], expected)

    async def test_legacy_only_chapter_never_joins_strong_replacement_targets(self):
        job_id = self.book(6)
        job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
        raw = candidate(1, 6)
        raw["chapters"][1]["keyEvents"] = ["焚毁伪造账本"]
        raw["chapters"][2]["keyEvents"] = ["重新核验保暖内衣"]
        replacement = {**raw["chapters"][1], "keyEvents": ["发现船工的信笺"]}
        horizon = {"themes": [{"range": "1-4", "tags": ["烧毁伪造账本"]}, {"range": "5-8", "tags": ["保暖内衣"]}]}
        config = {"provider": "mock", "model": "main", "lightModel": "reader", "fastModel": "quick"}
        replies = [{"text": json.dumps(item)} for item in (raw, {"chapters": [replacement]}, HANDOFF_ACCEPTED)]
        with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
              patch.object(self.runtime, "_llm", side_effect=replies) as ask):
            outlines = {}
            await self.runtime._plan_arc(job, [], outlines, 1, config, config)
        self.assertEqual(json.loads(ask.await_args_list[1].args[3]["prompt"])["replace"], [2])
        self.assertEqual(outlines[3], raw["chapters"][2])

    async def test_unit_level_replay_retries_full_outline_without_local_patch(self):
        job_id = self.book(6)
        job = self.store.update_job(job_id, {"bookPlan": {"title": "港口调查"}})
        retry = candidate(1, 6)
        raw = {**retry, "arcTitle": "再次焚毁伪造账本"}
        horizon = {"themes": [{"range": "旧卷1-4", "tags": ["烧毁伪造账本"]}]}
        self.assertIn("单元复用", find_theme_collisions(raw, horizon["themes"])[0])
        with (patch("novel_forge.pipeline.horizon_memory", return_value=horizon),
              patch.object(self.runtime, "_llm", side_effect=[{"text": json.dumps(raw)},
                                                               {"text": json.dumps(retry)}]) as ask,
              patch.object(self.store, "save_arc_plan", wraps=self.store.save_arc_plan) as save):
            await self.runtime._plan_arc(job, [], {}, 1, {"provider": "mock"}, {"provider": "mock"})
        self.assertEqual([call.args[1] for call in ask.await_args_list], ["chapter_outlines", "chapter_outlines"])
        save.assert_called_once()

    async def test_volume_catchup_skips_gaps_and_replaces_stale_hashes(self):
        job_id = self.book(30)
        config = {"provider": "mock"}
        committed = {n: self.store.save_chapter(job_id, n, chapter(n)) for n in range(1, 31) if n != 7}
        good_block = [committed[n] for n in range(11, 21)]
        self.assertTrue(self.store.save_volume_summary(job_id, 20, volume_source_hash(good_block), {"mainline": "既有卷摘要"}))
        facts = self.store.get_canonical_facts(job_id)
        facts["volumeSummaries"].append({
            "volume": 3, "startChapter": 21, "endChapter": 30, "sourceHash": "stale", "mainline": "过期摘要",
        })
        self.store.update_job(job_id, {"canonicalFacts": facts})
        await self.runtime._catch_up_volumes(job_id, 30, committed, config)
        committed[7] = self.store.save_chapter(job_id, 7, chapter(7))
        await self.runtime._catch_up_volumes(job_id, 30, committed, config)
        await self.runtime._catch_up_volumes(job_id, 30, committed, config)
        summaries = self.store.get_canonical_facts(job_id)["volumeSummaries"]
        self.assertEqual([row["endChapter"] for row in summaries], [10, 20, 30])
        self.assertEqual(summaries[1]["mainline"], "既有卷摘要")
        self.assertEqual(summaries[2]["sourceHash"], volume_source_hash([committed[n] for n in range(21, 31)]))
        self.assertEqual(self.store.get_job_record(job_id)["stageStats"]["volume_archive"]["calls"], 2)

    async def test_budget_failure_waits_for_manual_resume_and_mock_uses_allowed_lengths(self):
        job_id = self.book(3)
        with patch.dict(os.environ, {"NOVEL_FORGE_ARC_INPUT_BUDGET": "1025"}):
            await self.runtime.start_job(job_id)
            stopped = await self.runtime.wait_for_job(job_id)
            self.assertEqual(stopped["error"]["code"], ARC_PROMPT_BUDGET_EXCEEDED)
            self.assertEqual(stopped["status"], "interrupted")
            self.assertEqual(stopped["checkpoint"]["nextChapter"], 1)
            await self.runtime.recover_interrupted_jobs()
            self.assertFalse(self.runtime.is_job_running(job_id))
        with patch.dict(os.environ, {"NOVEL_FORGE_ARC_INPUT_BUDGET": "0"}):
            await self.runtime.resume_job(job_id)
            finished = await self.runtime.wait_for_job(job_id)
            self.assertEqual(finished["status"], "completed", finished.get("error"))
        prompt = build_arc_outlines_prompt(book_plan={}, canonical_facts={"arcSummaries": arc_history([5] * 3)},
                                           start_chapter=16, total_chapters=40, arc_index=4)
        reply = await call_mock_llm(**prompt)
        planned = json.loads(reply["text"])
        self.assertIn(len(planned["chapters"]), [3, 4, 6])
        self.assertEqual(planned["skeleton"], normalize_skeleton(planned["skeleton"]))



class ThemeEvidenceTests(unittest.TestCase):
    def test_object_head_and_punctuation_scoped_outcome_checks(self):
        themes = [{"range": "1-4", "tags": ["烧毁伪造账本"]}]
        for event, hard_collision in (
            ("焚毁伪造账本鉴定报告", False),
            ("焚毁伪造账本核验记录", False),
            ("再次焚毁伪造账本，随后处理善后", True),
            ("避免再次焚毁伪造账本，随后处理善后", False),
            ("药师拒绝焚毁伪造账本", False),
            ("药师不愿焚毁伪造账本", False),
            ("药师没有打算焚毁伪造账本", False),
            ("药师无意焚毁伪造账本", False),
            ("药师无意把伪造账本焚毁", False),
            ("药师计划焚毁伪造账本", False),
            ("药师焚毁伪造账本后离开码头", True),
            ("药师焚毁伪造账本之后离开码头", True),
            ("药师焚毁伪造账本并离开码头", True),
            ("药师焚毁伪造账本前先离开码头", False),
            ("药师尚未焚毁伪造账本", False),
            ("药师尚未把伪造账本焚毁", False),
            ("药师阻止他焚毁伪造账本", False),
            ("保管员未能阻止他焚毁伪造账本", True),
            ("药师并未焚毁伪造账本再核验真伪", False),
            ("药师先核验真伪再焚毁伪造账本", True),
            ("药师没有核验真伪再焚毁伪造账本", True),
            ("再次焚毁伪造账本以销毁证据", True),
            ("核验真伪以便焚毁伪造账本", False),
        ):
            with self.subTest(event=event):
                arc = {"chapters": [{"chapterNumber": 5, "keyEvents": [event]}]}
                self.assertEqual(bool(find_theme_collisions(arc, themes)), hard_collision)
        themes = [{"range": "1-4", "tags": ["烧毁青炉工厂的旧账本"]}]
        arc = {"chapters": [{"chapterNumber": 5, "keyEvents": ["焚毁长桥工厂的旧账本"]}]}
        self.assertEqual(find_theme_collisions(arc, themes, entities=["青炉工厂", "长桥工厂"]), [])

    def test_object_start_keeps_nouns_beginning_with_hou(self):
        for obj in ("后门的图纸", "后院的木棚", "后路的路标", "后台的幕布"):
            with self.subTest(obj=obj):
                arc = {"chapters": [{"chapterNumber": 5, "keyEvents": [f"焚毁了{obj}"]}]}
                self.assertTrue(find_theme_collisions(arc, [{"range": "1-4", "tags": [f"烧毁{obj}"]}]))

    def test_reversal_adverbs_can_be_part_of_an_object(self):
        for obj in ("最终审查报告", "被迫签署的协议"):
            with self.subTest(obj=obj):
                arc = {"chapters": [{"chapterNumber": 5, "keyEvents": [f"焚毁{obj}"]}]}
                self.assertTrue(find_theme_collisions(arc, [{"range": "1-4", "tags": [f"烧毁{obj}"]}]))

    def test_legacy_evidence_uses_full_fields_and_generic_words_are_not_masked(self):
        from novel_forge.arc_planning import arc_entity_names

        row = {"arcTitle": "港口的故事", "usedBeats": [{"text": "公开码头名册"}, {"text": "焚毁伪造账本"}],
               "turningPoints": [{"text": "移交长桥控制权"}], "mainline": "灯光照过长街" * 12 + "，收购沿河盐铺"}
        memory = horizon_memory({"arcSummaries": [{**row, "arc": 1, "startChapter": 1, "endChapter": 4}]}, [], 5)
        self.assertEqual(memory["themes"][0]["tags"], derive_arc_themes(row))
        self.assertEqual(memory["themeEvidence"][0]["tags"],
                         [row["arcTitle"], *(beat["text"] for beat in row["usedBeats"]),
                          row["turningPoints"][0]["text"], row["mainline"]])
        names = arc_entity_names({"worldview": {"organizations": ["公司", "商会", "组织", "部门", "协会", "集团",
                                                                 "焚毁", "长桥商会"]}}, {})
        self.assertEqual(names, ["长桥商会"])
        arc = {"chapters": [{"chapterNumber": 5, "keyEvents": ["买下沿河盐铺"]}]}
        self.assertTrue(find_theme_collisions(arc, memory["themeEvidence"]))
    def test_longest_entities_do_not_mask_actions_and_late_consequences_do_not_replay(self):
        from novel_forge.arc_planning import arc_entity_names, theme_collision_evidence

        plan = {"title": "青炉旧事", "mainCharacters": [{"name": "乔青", "aliases": ["长桥乔青"]}],
                "worldview": {"organizations": ["长桥青炉工厂", "青炉工厂"]}}
        entities = arc_entity_names(plan, {})
        themes = [{"range": "1-4", "tags": ["长桥乔青在长桥青炉工厂销毁伪造账本", "青炉工厂"]}]
        arc = {"arcTitle": "长桥青炉工厂的清晨", "chapters": [
            {"chapterNumber": 5, "summary": "长桥乔青把旧料送去长桥青炉工厂。"},
            {"chapterNumber": 6, "keyEvents": ["吸取烧毁伪造账本的教训", "在长桥青炉工厂公开伪造账本"]},
            {"chapterNumber": 7, "keyEvents": ["长桥乔青焚毁伪造账本"], "summary": "乔青烧毁伪造账本。"},
        ]}
        hit, = theme_collision_evidence(arc, themes, entities=entities)
        self.assertEqual((hit["chapterNumber"], hit["action"], hit["sourceRange"]), (7, "destroy", "1-4"))
