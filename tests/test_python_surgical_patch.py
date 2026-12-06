import asyncio
import json
import unittest
from unittest.mock import patch

from novel_forge import verifier
from novel_forge.chapter_style import build_style_cap_warnings, diagnose_chapter_style
from novel_forge.pipeline import PipelineError, PipelineRuntime
from novel_forge.surgical_patch import Target, apply_edits, body_hash, exact_span, paragraph_targets, style_targets


def edits(*rows):
    return json.dumps({"edits": [{"id": key, "old": old, "new": new} for key, old, new in rows]}, ensure_ascii=False)


class SurgicalEditsTests(unittest.TestCase):
    def test_style_edits_freeze_classifiers_even_when_the_word_count_is_unchanged(self):
        for old, new in (
            ("瞬间他取出三瓶药。", "随即他取出三箱药。"),
            ("瞬间他取出三盏灯。", "随即他取出三龛灯。"),
        ):
            with self.subTest(old=old):
                target = Target("1", 0, len(old), old)
                self.assertIsNone(apply_edits(old, body_hash(old), [target], edits(("1", old, new))))

    def test_edit_budget_rejects_equal_length_event_replacement(self):
        old, new = "瞬间他打开窗户。", "门外飘满了雪花。"
        target = Target("1", 0, len(old), old)
        self.assertIsNone(apply_edits(old, body_hash(old), [target], edits(("1", old, new))))

    def test_fact_authority_requires_the_full_subject_scope_property_and_unit(self):
        plan = {"planVersion": 2, "canonLocks": {
            "currencyAndEra": "旧印章底价为90元。",
            "identityAliases": [{"character": "赵云", "scope": "论坛", "alias": "@北辰"}],
        }}
        price = "canonLocks.currencyAndEra"
        alias = "canonLocks.identityAliases[0].alias"
        for text, quote, ref, allowed in (
            ("买家沉默。旧印章底价为80元。", "旧印章底价为80元", price, True),
            ("新印章底价为80元。", "印章底价为80元", price, False),
            ("新印章底价为80元。", "新印章底价为80元", price, False),
            ("旧印章底价为80块。", "旧印章底价为80块", price, False),
            ("旧印章售价为80元。", "旧印章售价为80元", price, False),
            ("赵云在论坛的网名是@南星。", "赵云在论坛的网名是@南星", alias, False),
            ("赵云在论坛的网名是@southstar。", "赵云在论坛的网名是@southstar", alias, True),
            ("钱宁的网名是@南星。", "钱宁的网名是@南星", alias, False),
            ("赵云在公会的网名是@南星。", "赵云在公会的网名是@南星", alias, False),
            ("钱宁假称赵云在论坛的网名是@南星。", "赵云在论坛的网名是@南星", alias, False),
            ("赵云在论坛的网名是@南星而钱宁用的是本名。", "赵云在论坛的网名是@南星而钱宁用的是本名。", alias, False),
            ("赵云在论坛的网名是@南星，钱宁用本名。", "赵云在论坛的网名是@南星，钱宁用本名。", alias, False),
        ):
            with self.subTest(quote=quote):
                issues = [{"type": "hard_value_conflict", "quote": quote, "planRef": ref}]
                self.assertEqual(bool(verifier._fact_targets(text, issues, plan, {}, {})), allowed)
        for observed, locked in (("该印章底价为80元", "该印章底价为90元"), ("旧印章底价为三", "旧印章底价为四两")):
            with self.subTest(observed=observed):
                plan["canonLocks"]["currencyAndEra"] = locked
                issue = {"type": "hard_value_conflict", "quote": observed, "planRef": price}
                self.assertEqual(verifier._fact_targets(observed + "。", [issue], plan, {}, {}), [])

    def test_alias_edits_preserve_delimiters_and_suffixes(self):
        plan = {"planVersion": 2, "canonLocks": {
            "identityAliases": [{"character": "赵云", "scope": "论坛", "alias": "@北辰"}],
        }}
        prefix = "赵云在论坛的网名是"
        proof = {"factHistory": [{"delta": {"quote": prefix + "「@南星」"}}]}
        values = [(f"{left}@南星{right}吧。", {}) for left, right in zip('「『“"《（(【', '」』”"》）)】')]
        values.extend([("@南星 吧。", proof), ("@南星，才怪！", proof)])
        for value, facts in values:
            with self.subTest(value=value):
                body = prefix + value
                issue = {"type": "hard_value_conflict", "quote": body, "planRef": "canonLocks.identityAliases[0].alias"}
                target, = verifier._fact_targets(body, [issue], plan, {}, facts)
                expected = prefix + value.replace("@南星", "@北辰")
                self.assertEqual(target.expected, expected)
                self.assertEqual(apply_edits(body, body_hash(body), [target], edits(("1", body, expected))), expected)
        body = prefix + "@南星吧。"
        issue["quote"] = body
        self.assertEqual(verifier._fact_targets(body, [issue], plan, {}, {}), [])
        self.assertEqual(verifier._fact_targets(body, [issue], plan, {}, proof), [])
        body = "赵云在论坛的账号：@southstar；权限：发帖。"
        issue["quote"] = body
        target, = verifier._fact_targets(body, [issue], plan, {}, {})
        self.assertEqual(target.expected, body.replace("@southstar", "@北辰"))

    def test_exact_anchor_and_frozen_language(self):
        sentence = "沈宁昨日没有支出三百元，瞬间合上账本。"
        body = f"“保留原话。”\n{sentence}\n她推门离开。"
        start, end = exact_span(body, sentence)
        cue = sentence.index("瞬间")
        target = Target("1", start, end, sentence, editable_spans=((cue, cue + 2),),
                        safe_replacements=(("随即",),))
        digest = body_hash(body)
        replacement = sentence.replace("瞬间", "随即")
        self.assertEqual(apply_edits(body, digest, [target], edits(("1", sentence, replacement)),
                                     names=["沈宁"]), body.replace(sentence, replacement))
        invalid = [
            edits(("1", sentence.replace("，", ","), replacement)),
            edits(("unknown", sentence, replacement)),
            edits(("1", sentence, replacement.replace("三百元", "三百斤"))),
            edits(("1", sentence, replacement.replace("昨日", "明日"))),
            edits(("1", sentence, replacement.replace("没有", "已经"))),
            edits(("1", sentence, replacement.replace("沈宁", "赵海"))),
            edits(("1", sentence, replacement.replace("随即", "随"))),
            edits(("1", sentence, sentence)),
            edits(("1", sentence, replacement))[:-1],
        ]
        for reply in invalid:
            with self.subTest(reply=reply):
                self.assertIsNone(apply_edits(body, digest, [target], reply, names=["沈宁"]))
        self.assertIsNone(apply_edits(body + sentence, body_hash(body + sentence), [target], edits(("1", sentence, replacement))))
        self.assertIsNone(apply_edits(body, "wrong-hash", [target], edits(("1", sentence, replacement))))

    def test_fact_edits_allow_only_authorized_change(self):
        body = "小票确认余额为80元，印章已经盖好。\n他把封好的箱子抱走。"
        target, = paragraph_targets(body, [("余额为80元", "余额为90元")])
        self.assertEqual(apply_edits(body, body_hash(body), [target], edits(("1", target.old, target.expected))),
                         body.replace("80元", "90元"))
        self.assertIsNone(apply_edits(body, body_hash(body), [target],
                                      edits(("1", target.old, target.expected.replace("已经", "还未")))))
        self.assertEqual(paragraph_targets("“余额为80元。”", [("余额为80元", "余额为90元")]), [])

    def test_quantity_signatures_cover_compound_and_unknown_units(self):
        for quantity, changed in (
            ("三平方公里", "三平方厘米"), ("三立方厘米", "三立方毫米"),
            ("五千瓦时", "五千瓦秒"), ("四万美元", "四万日元"),
            ("3 km²", "3 cm²"), ("3 mg", "3 kg"), ("三铢衡度", "三铢衡长"),
            ("三古赤圭", "三古赤尺"), ("三丝米", "三丝尺"),
            ("3 mmol/L", "3 mmol/g"), ("3 mbar", "3 mbit"), ("5 km/h", "5 km/s"),
            ("9.8 m/s^2", "9.8 m/s^3"), ("3 μmol / L", "3 μmol / g"),
            ("3 mmol·L⁻¹", "3 mmol·L⁻²"), ("3 mmol/L⁻¹", "3 mmol/L⁺¹"),
            ("3 mmol/L⁴", "3 mmol/L⁵"), ("9.8 m·s⁻²", "9.8 m·s⁻³"),
            ("3 μmol ⋅ m⁺¹⁰", "3 μmol ⋅ m⁺¹¹"),
            ("9.8 m s⁻²", "9.8 m s⁻³"), ("9.8 m\u2009s⁻²", "9.8 m\u2009s⁻³"),
            ("3 mmol L⁻¹", "3 mmol L⁻²"), ("3 kg\u00a0m^2", "3 kg\u00a0m^3"),
            ("12 N m", "12 N s"), ("3 kPa\tbar", "3 kPa\tPa"),
            ("3 a/b", "3 a/c"), ("3 a·b", "3 a·c"), ("3 qu⁴", "3 qu⁵"),
            ("3 dam", "3 km"), ("3 °F", "3 °C"), ("3 ℉", "3 ℃"), ("3 rpm", "3 bps"),
            ("3 KiB", "3 MiB"), ("3 IU", "3 mIU"), ("3 Gibit", "3 Gib"), ("3 µIU", "3 μIU"),
            ("3 kDa", "3 Da"), ("3 Mbp", "3 Gbp"), ("3 mOsm", "3 Osm"), ("3 Mbps", "3 Gbps"),
        ):
            with self.subTest(quantity=quantity):
                body = f"他把{quantity}的物资划拨给药户。"
                start = body.index(quantity)
                # Isolate the quantity guard from the separate style cue guard.
                target = Target("1", 0, len(body), body, editable_spans=((start, start + len(quantity)),),
                                safe_replacements=((changed,),))
                self.assertIsNone(apply_edits(body, body_hash(body), [target],
                                              edits(("1", body, body.replace(quantity, changed)))))

    def test_quantity_guard_keeps_english_prose_editable(self):
        for body, word, new_word in (
            ("The rope had measured 9.8 m since Tuesday.", "since", "until"),
            ("She carried 3 red balloons.", "red", "blue"),
            ("She carried 3 small boxes.", "small", "large"),
            ("She carried 3 medium boxes.", "medium", "large"),
        ):
            with self.subTest(body=body):
                start = body.index(word)
                target = Target("1", 0, len(body), body, editable_spans=((start, start + len(word)),),
                                safe_replacements=((new_word,),))
                replacement = body.replace(word, new_word)
                self.assertEqual(apply_edits(body, body_hash(body), [target], edits(("1", body, replacement))),
                                 replacement)

    def test_reaction_replacements_allow_only_listed_physical_changes(self):
        for cue, safe in (("瞳孔骤缩", "瞳仁猛缩"), ("倒吸一口凉气", "猛吸一口凉气")):
            with self.subTest(cue=cue):
                body = "\n".join(f"{name}{cue}，留在原地等候天光。" for name in "甲乙丙丁")
                target, = style_targets(body, [{"type": "ai_flavor", "rule": "formulaic_reaction_window"}])
                for replacement, valid in ((safe, True), ("假意呼吸", False), ("夺门而出", False)):
                    new = target.old.replace(cue, replacement)
                    self.assertEqual(apply_edits(body, body_hash(body), [target],
                                                 edits((target.id, target.old, new))) is not None, valid)

    def test_only_diagnosed_non_measure_idioms_are_exempt(self):
        for cue, allowed in (("一丝笑意", True), ("一抹笑意", True), ("一丝米的偏差", False)):
            with self.subTest(cue=cue):
                body = "\n".join(f"{name}察觉{cue}，便轻轻放下信笺。" for name in "甲乙丙丁戊己庚辛壬癸子丑")
                targets = style_targets(body, [{"type": "ai_flavor", "rule": "cliche_filler_density"}])
                self.assertTrue(targets)
                for replacement in ("淡淡", "一缕"):
                    reply = edits(*((target.id, target.old, target.old.replace(cue[:2], replacement)) for target in targets))
                    self.assertEqual(apply_edits(body, body_hash(body), targets, reply) is not None, allowed)

    def test_style_diagnostics_preserve_original_offsets(self):
        parts = [f"第{n}道门在瞬间打开。" for n in range(6)]
        body = "“瞬间别过来。”\n" + "\n".join(parts)
        hits = [hit for hit in diagnose_chapter_style(body) if hit["family"] == "instant"]
        self.assertEqual(len(hits), 6)
        self.assertEqual([hit["sentence"] for hit in hits], parts)
        self.assertTrue(all(body[slice(*hit["span"])] == "瞬间" and hit["excess"] == 1 for hit in hits))
        self.assertEqual(list(diagnose_chapter_style("一丝不苟，一抹布。")), [])
        history = {n: {"pupil": 1, "gasp": 1, "mouth": 1, "throat": 1} for n in (2, 3, 4, 5)}
        self.assertEqual(build_style_cap_warnings(chapter_number=5, reaction_history=history, ai_gate=True), [])
        self.assertEqual(len(build_style_cap_warnings(chapter_number=6, reaction_history=history, ai_gate=True)), 3)


class SurgicalReviewTests(unittest.IsolatedAsyncioTestCase):
    def options(self, body, **extra):
        return {"chapter_number": 7, "chapter_text": body, "min_words": 0, "max_words": 2500,
                "llm_config": {"provider": "openai-compatible", "model": "gemini-4-argon",
                               "lightModel": "gemini-3.8-flash", "fastModel": "gemini-3.8-flash-lite"},
                **extra}

    async def test_successful_style_patch_still_runs_auxiliary_review_and_accounts_each_request(self):
        body = "\n".join(f"{name}推门时瞬间收手，一阵风吹动窗帘。" for name in "甲乙丙丁戊己")
        calls, billed = [], []

        async def model(**request):
            calls.append((request["model"], request["system"].splitlines()[0], request["reasoning_effort"]))
            if "[TASK:STYLE_PATCH]" in request["system"]:
                targets = json.loads(request["prompt"])["targets"]
                self.assertIn("随即", targets[0]["safeReplacements"][0])
                text = edits(*((row["id"], row["old"], row["old"].replace("瞬间", "随即")) for row in targets))
            else:
                self.assertIn("随即收手", request["prompt"])
                text = json.dumps({"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}})
            return {"text": text, "usage": {"totalTokens": 16, "cacheHitTokens": 3}, "durationMs": 5}

        with patch.object(verifier, "call_llm", side_effect=model):
            result = await verifier.verify_and_repair_chapter(
                **self.options(body, chapter_ai_gate=True), on_usage=lambda *args: billed.append(args),
            )
        self.assertTrue(result["passed"])
        self.assertEqual(result["repairCount"], 0)
        self.assertEqual([item[0] for item in calls], ["gemini-3.8-flash-lite", "gemini-3.8-flash"])
        self.assertEqual([item[2] for item in calls], ["minimal", "low"])
        self.assertEqual([item[0] for item in billed], ["style_patch", "chapter_verify"])
        self.assertEqual(result["usage"]["cacheHitTokens"], 6)

    async def test_zero_retries_preserves_original_style_blocked_text(self):
        body = "\n".join(f"{name}瞬间推开木门。" for name in "甲乙丙丁戊己")
        with patch.object(verifier, "call_llm") as model:
            result = await verifier.verify_and_repair_chapter(**self.options(body, chapter_ai_gate=True, max_retries=0))
        model.assert_not_awaited()
        self.assertFalse(result["passed"])
        self.assertEqual(result["chapterText"], body)
        self.assertEqual(result["repairCount"], 0)

    async def test_style_patch_cannot_reverse_action_in_the_target_sentence(self):
        body = "\n".join(f"{name}瞬间护送药师离开药铺。" for name in "甲乙丙丁戊己")
        repaired = body.replace("瞬间", "当即")
        calls = []

        async def model(**request):
            task = request["system"].splitlines()[0]
            calls.append(task)
            if task == "[TASK:STYLE_PATCH]":
                target, = json.loads(request["prompt"])["targets"]
                self.assertEqual(target["editableSpans"], [[1, 3]])
                old = target["old"]
                return {"text": edits((target["id"], old, old.replace("瞬间护送", rewrite)))}
            if task == "[TASK:REPAIR]":
                self.assertIn(body, request["prompt"])
                return {"text": repaired}
            self.assertNotIn("刺杀", request["prompt"])
            self.assertNotIn("拒绝护送", request["prompt"])
            self.assertNotIn("假意护送", request["prompt"])
            return {"text": json.dumps({"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}})}

        for rewrite in ("当即刺杀", "拒绝护送", "假意护送", "未曾护送", "佯装护送", "放弃护送", "被迫护送"):
            with self.subTest(rewrite=rewrite), patch.object(verifier, "call_llm", side_effect=model):
                calls.clear()
                result = await verifier.verify_and_repair_chapter(**self.options(body, chapter_ai_gate=True, max_retries=1))
                self.assertTrue(result["passed"])
                self.assertEqual(result["repairCount"], 1)
                self.assertEqual(result["chapterText"], repaired)
                self.assertEqual(calls, ["[TASK:STYLE_PATCH]", "[TASK:REPAIR]", "[TASK:VERIFY]"])

    async def test_fact_patch_requires_strict_final_review(self):
        body = "印章底价为80元。\n小厮抱着箱子守在门边。"
        plan = {"planVersion": 2, "canonLocks": {"currencyAndEra": "印章底价为90元。"}}
        original = {"passed": False, "issues": [{"type": "hard_value_conflict", "message": "印章底价写错",
                    "quote": "印章底价为80元", "planRef": "canonLocks.currencyAndEra"}], "aiIssues": []}
        final = {"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}}

        async def run(valid):
            calls = []

            async def respond(**request):
                task = request["system"].splitlines()[0]
                calls.append(task)
                if task == "[TASK:FACT_PATCH]":
                    row, = json.loads(request["prompt"])["targets"]
                    self.assertEqual(request["model"], "gemini-3.8-flash-lite")
                    content = edits((row["id"], row["old"], row["authorizedNew"]))
                elif task == "[TASK:REPAIR]":
                    self.assertIn("印章底价为80元", request["prompt"])
                    content = (body + "檐下油灯明灭。" * 20)
                elif len(calls) == 1:
                    content = json.dumps(original)
                elif len(calls) == 3:
                    self.assertIn("印章底价为90元", request["prompt"])
                    content = json.dumps(final)
                    if not valid:
                        content = "```json\n" + content + "\n```"
                else:
                    content = json.dumps(final)
                return {"text": content}

            with patch.object(verifier, "call_llm", side_effect=respond):
                return await verifier.verify_and_repair_chapter(**self.options(body, book_plan=plan, max_retries=1)), calls

        accepted, calls = await run(True)
        self.assertEqual(accepted["chapterText"], body.replace("80元", "90元"))
        self.assertEqual(accepted["repairCount"], 0)
        self.assertIn("[TASK:FACT_PATCH]", calls)
        rejected, calls = await run(False)
        self.assertIn("[TASK:REPAIR]", calls)
        self.assertEqual(rejected["repairCount"], 1)
        self.assertIn("80元", rejected["chapterText"])

    async def test_bounded_alias_fact_patch_preserves_the_suffix_in_remote_recheck(self):
        plan = {"planVersion": 2, "canonLocks": {
            "identityAliases": [{"character": "赵云", "scope": "论坛", "alias": "@北辰"}],
        }}

        prefix = "赵云在论坛的网名是"
        proof = {"factHistory": [{"delta": {"quote": prefix + "「@南星」"}}]}
        for value, old, facts in (
            ("「@南星」吧", "@南星", {}),
            ("@south.star 吧", "@south.star", {}),
            ("@南星 吧", "@南星", proof),
        ):
            with self.subTest(value=value):
                assertion = f"赵云在论坛的网名是{value}。"
                body = assertion + "\n店铺陆续点亮灯火。"
                expected = body.replace(old, "@北辰")
                initial = {"passed": False, "issues": [{"type": "hard_value_conflict", "message": "论坛网名有误",
                           "quote": assertion, "planRef": "canonLocks.identityAliases[0].alias"}], "aiIssues": []}
                clean = {"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}}
                calls = []

                async def model(**request):
                    task = request["system"].splitlines()[0]
                    calls.append(task)
                    if task == "[TASK:FACT_PATCH]":
                        target, = json.loads(request["prompt"])["targets"]
                        return {"text": edits((target["id"], target["old"], target["authorizedNew"]))}
                    self.assertEqual(task, "[TASK:VERIFY]")
                    self.assertIn(body if len(calls) == 1 else expected, request["prompt"])
                    return {"text": json.dumps(initial if len(calls) == 1 else clean)}

                with patch.object(verifier, "call_llm", side_effect=model):
                    result = await verifier.verify_and_repair_chapter(
                        **self.options(body, book_plan=plan, canonical_facts=facts, max_retries=1),
                    )
                self.assertEqual(calls, ["[TASK:VERIFY]", "[TASK:FACT_PATCH]", "[TASK:VERIFY]"])
                self.assertEqual(result["chapterText"], expected)
                self.assertEqual(result["repairCount"], 0)

    async def test_unbounded_alias_goes_to_whole_chapter_repair_without_losing_the_suffix(self):
        plan = {"planVersion": 2, "canonLocks": {
            "identityAliases": [{"character": "赵云", "scope": "论坛", "alias": "@北辰"}],
        }}
        clean = {"passed": True, "issues": [], "aiIssues": [], "factsDelta": {}}

        async def model(**request):
            task = request["system"].splitlines()[0]
            calls.append(task)
            if task == "[TASK:REPAIR]":
                self.assertIn(original, request["prompt"])
                return {"text": repaired}
            self.assertEqual(task, "[TASK:VERIFY]")
            return {"text": json.dumps(initial if len(calls) == 1 else clean)}

        for separator, wrong, suffix, historical_alias in (
            ("是", "@南星", "而钱宁用的是本名。", ""),
            ("是", "@南星", "吧。", ""),
            ("是", "@南", "才怪！", ""),
            ("是", "@南星", "吧 （我记不太清了）。", "@南星"),
            ("是", "@南", "才怪 ——他从没用过这个网名。", ""),
            ("是", "@south南", "吧 （我记不太清了）。", ""),
            ("：", "@南", "才怪；他从没用过这个网名。", ""),
            ("：", "@南星", "吧；我记不太清了。", ""),
            ("是", "@南星", " 吧。", "@南"),
        ):
            assertion = "赵云在论坛的网名" + separator + wrong + suffix
            facts = {"factHistory": [{"delta": {"quote": f"赵云在论坛的网名是「{historical_alias}」"}}]} if historical_alias else {}
            original = assertion + "\n" + "街面上的店铺陆续点亮了灯火。" * 12
            repaired = original.replace(wrong, "「@北辰」", 1)
            initial = {"passed": False, "issues": [{"type": "hard_value_conflict", "message": "论坛网名有误",
                       "quote": assertion, "planRef": "canonLocks.identityAliases[0].alias"}], "aiIssues": []}
            calls = []
            with self.subTest(assertion=assertion), patch.object(verifier, "call_llm", side_effect=model):
                result = await verifier.verify_and_repair_chapter(
                    **self.options(original, book_plan=plan, canonical_facts=facts, max_retries=1),
                )
            self.assertEqual(calls, ["[TASK:VERIFY]", "[TASK:REPAIR]", "[TASK:VERIFY]"])
            self.assertEqual(result["repairCount"], 1)
            self.assertEqual(result["chapterText"], repaired)

    async def test_failed_candidate_fact_extraction_repairs_original_and_propagates_fatal_errors(self):
        body = "印章底价为80元。\n小厮抱着箱子守在门边。"
        plan = {"planVersion": 2, "canonLocks": {"currencyAndEra": "印章底价为90元。"}}
        initial = {"passed": False, "issues": [{"type": "hard_value_conflict", "message": "底价写错",
                   "quote": "印章底价为80元", "planRef": "canonLocks.currencyAndEra"}], "aiIssues": []}
        final = {"passed": True, "issues": [], "aiIssues": []}

        for error in (None, json.JSONDecodeError("bad", "", 0), PipelineError("CAS", "FACTS_CONTEXT_CHANGED"),
                      verifier.LLMError("quota", status=429), verifier.LLMError("no replay", no_replay=True),
                      asyncio.CancelledError()):
            calls = []
            runtime = PipelineRuntime(None, hotspots_feed=object(), meme_store=object())

            async def extract_request(*args):
                if error:
                    raise error
                return {"text": "invalid JSON"}

            async def extract(candidate):
                self.assertIn("90元", candidate)
                if isinstance(error, json.JSONDecodeError):
                    raise error
                return await runtime._extract_chapter_facts("job", 7, {}, {})

            async def respond(**request):
                task = request["system"].splitlines()[0]
                calls.append(task)
                if task == "[TASK:FACT_PATCH]":
                    row, = json.loads(request["prompt"])["targets"]
                    text = edits((row["id"], row["old"], row["authorizedNew"]))
                elif task == "[TASK:REPAIR]":
                    self.assertIn("印章底价为80元", request["prompt"])
                    text = "印章底价为90元。" + "檐下油灯明灭。" * 20
                elif len(calls) == 1:
                    text = json.dumps(initial)
                else:
                    text = json.dumps({**final, **({"factsDelta": {}} if len(calls) > 3 else {})})
                return {"text": text}

            with (self.subTest(error=error), patch.object(runtime, "_llm", side_effect=extract_request),
                  patch.object(verifier, "call_llm", side_effect=respond)):
                review = verifier.verify_and_repair_chapter(
                    **self.options(body, book_plan=plan, max_retries=1, extract_missing_facts=extract),
                )
                if error is None or isinstance(error, json.JSONDecodeError):
                    result = await review
                    self.assertTrue(result["passed"])
                    self.assertEqual(result["repairCount"], 1)
                    self.assertFalse(result.get("surgicalPatches"))
                    self.assertEqual(calls[-2:], ["[TASK:REPAIR]", "[TASK:VERIFY]"])
                else:
                    with self.assertRaises(type(error)) as caught:
                        await review
                    self.assertIs(caught.exception, error)
                    self.assertNotIn("[TASK:REPAIR]", calls)


if __name__ == "__main__":
    unittest.main()
