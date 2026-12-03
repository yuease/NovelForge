import json
import os
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256
from itertools import product
from pathlib import Path
from unittest.mock import patch

from novel_forge.long_memory import drift_id
from novel_forge.storage import (
    StorageError, Store, arc_archive_request, arc_context_version, chapter_version, count_chinese_words, manuscript_fingerprint,
    _audit_legacy_clue_ids, _clue_receipt_disagreements, _rollback_facts, _same_clue_value,
    _strip_clue_contributions, _strip_clue_field_value,
    fact_input_versions,
    replace_drift_fact_deltas, revision_manuscript_state,
    volume_source_hash,
)


FIXTURE = Path(__file__).with_name("fixtures") / "test_python_storage.json"
SOURCE = "潮门只在退潮时开启。姚青说天亮前回来。"
INITIAL_MEMORY = {"memory": {
    "characterStates": {"姚青": {"seen": True, "currentGoal": "找回船灯", "quote": SOURCE}},
    "constraints": [{"text": "潮门只能在退潮时开启", "quote": SOURCE}],
    "commitments": [{"text": "天亮前回来", "deadline": "次日天亮", "quote": SOURCE}],
    "subplots": [{"text": "调查旧船", "quote": SOURCE}],
}}


class PythonStorageTests(unittest.TestCase):
    def test_discarded_archive_retires_only_its_unsupported_automatic_drifts(self):
        for legacy in (False, True):
            for support in ("verified", "missing_start", "stale_digest", "enabled_without_flag", "disabled_after_enabled"):
                with self.subTest(legacy=legacy, support=support):
                    self._assert_discarded_archive_drifts(legacy, support)

    def _assert_discarded_archive_drifts(self, legacy, support):
        job = self.store.create_job({"totalChapters": 3})["id"]
        for number in range(1, 4):
            self.store.save_chapter(job, number, {"content": f"码头账本第{number}页。"})
        checks = [{"chapter": 1, "kind": "value", "issue": issue, "quote": "账册仍无可用余额。"}
                  for issue in ("自动未处理", "自动暂缓", "作者暂缓", "多重来源", "其他代次")]
        doomed = {"arc": 1, "startChapter": 1, "endChapter": 2, "sourceHash": "old", "driftChecks": checks[:-1]}
        if not legacy:
            doomed["archiveGeneration"] = 7
        shared = {**checks[3], "quote": "第二份账簿补录扣款。"}
        arc = {"arcIndex": 2, "startChapter": 1, "endChapter": 3}
        source_mode = support in ("enabled_without_flag", "disabled_after_enabled")
        source, inputs = self.archive_inputs(job, arc, story_ledger=source_mode)
        surviving = {"arc": 2, "startChapter": 1, "endChapter": 3, "archiveGeneration": 8,
                     "sourceHash": source, "inputHash": inputs["expected_input_hash"], "storyLedger": source_mode,
                     "driftChecks": [shared]}
        if support == "missing_start":
            surviving.pop("startChapter")
        elif support == "stale_digest":
            surviving["inputHash"] = "old-input"
        elif support == "enabled_without_flag":
            surviving.pop("storyLedger")
        rows = [{**check, "id": drift_id(check), "arc": 1, "detectedSourceHash": "old", "status": status,
                 **({"detectedArchiveGeneration": 7} if not legacy else {})}
                for check, status in zip(checks, ("open", "deferred", "deferred", "open", "open"))]
        rows[2].update(reason="作者复查", resolution={"by": "human"})
        rows[4].update(detectedArchiveGeneration=9)
        record = self.store.update_job(job, {"canonicalFacts": {"arcSummaries": [doomed, surviving], "driftLedger": rows}})
        versions = fact_input_versions(self.store.get_chapters(job), 4)
        self.assertTrue(self.store.discard_arc_archive(job, doomed, before=4, expected_input_versions=versions,
                                                      story_ledger=support == "enabled_without_flag",
                                                      expected_facts_generation=record["factsGeneration"]))
        facts = self.store.get_canonical_facts(job)
        self.assertEqual(facts["arcSummaries"], [surviving])
        opened, deferred, author, supported, other = facts["driftLedger"]
        self.assertEqual([(row["status"], row["reason"]) for row in (opened, deferred)], [("dismissed", "archive_superseded")] * 2)
        self.assertEqual(author, rows[2])
        self.assertEqual(other, rows[4])
        if support in ("verified", "enabled_without_flag"):
            self.assertEqual((supported["status"], supported["arc"], supported["detectedArchiveGeneration"], supported["quote"]),
                             ("open", 2, 8, shared["quote"]))
        else:
            self.assertEqual((supported["status"], supported["reason"]), ("dismissed", "archive_superseded"))

    def archive_inputs(self, job_id, arc, *, story_ledger=False):
        snapshot = self.store.job_detail(job_id, public=False)
        source, fingerprint, _ = arc_archive_request(snapshot["job"], arc, snapshot["chapters"], story_ledger=story_ledger)
        return source, {"story_ledger": story_ledger, "expected_input_hash": fingerprint}

    def test_latent_replay_ambiguity_blocks_prefix_reads_and_chapter_fact_writes(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number, identifier in ((1, "A"), (2, "B")):
            self.store.save_chapter(job, number, {"content": "发现封条。"}, facts_delta={"foreshadowing": [
                {"id": identifier, "clue": "封条"},
            ]})
        fifth = self.store.save_chapter(job, 5, {"content": "回收封条。", "verification": {"passed": True}})
        sixth = self.store.save_chapter(job, 6, {"content": "后文"})
        record = self.store.update_job(job, lambda current: {"canonicalFacts": {**current["canonicalFacts"], "factHistory": [
            *current["canonicalFacts"]["factHistory"], {"chapter": 5, "delta": {"foreshadowing": [{"clue": "封条", "status": "paid_off"}]}},
        ]}})
        self.assertFalse(self.store.get_chapter(job, 5).get("factsStale"))
        versions = fact_input_versions(self.store.get_chapters(job), 6)
        calls = (lambda: self.store.chapter_review_context(job, 6), lambda: self.store.downstream_snapshot(job, 6),
                 lambda: self.store.save_chapter(job, 6, {**sixth, "status": "verified"}, facts_delta={"items": {"暗号": {}}},
                                                 expected_chapter=sixth, expected_facts_generation=record["factsGeneration"],
                                                 expected_input_versions=versions),
                 lambda: self.store.commit_chapter_facts(job, 6, {"items": {"暗号": {}}}))
        for attempt in calls:
            with self.assertRaises(StorageError) as error:
                attempt()
            self.assertEqual((error.exception.status, error.exception.code, error.exception.details),
                             (409, "FACTS_STALE", {"staleChapters": [5]}))
        self.assertEqual(self.store.get_chapter(job, 6), sixth)
        self.assertEqual(self.store.get_canonical_facts(job)["items"], {})
        self.assertEqual(self.store.chapter_review_context(job, 5)["chapter"], fifth)
        self.store.commit_chapter_facts(job, 6, {})
        self.assertTrue(self.store.get_chapter(job, 5)["factsStale"])
        self.assertFalse(self.store.get_chapter(job, 6).get("factsStale"))

    def test_generated_clue_ids_are_logged_and_survive_replay_and_removal_of_unrelated_clues(self):
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                job = self.store.create_job({"totalChapters": 6})["id"]
                first = self.store.save_chapter(job, 1, {"content": "发现木箱。"}, facts_delta={"foreshadowing": [{"clue": "X"}]})
                self.store.save_chapter(job, 2, {"content": "发现两枚钥匙。"}, facts_delta={"foreshadowing": [
                    {"clue": "B"}, {"clue": "C"},
                ]})
                facts = self.store.get_canonical_facts(job)
                ids = {row["clue"]: row["id"] for row in facts["foreshadowing"]}
                self.assertEqual({row["clue"]: row["id"] for row in facts["factHistory"][1]["delta"]["foreshadowing"]},
                                 {"B": ids["B"], "C": ids["C"]})
                if legacy:
                    ids = {"X": "fs_1_1", "B": "fs_2_2", "C": "fs_2_3"}
                payoff = {"clue": "B", "id": ids["B"], "status": "paid_off"}
                if legacy:
                    fifth = self.store.save_chapter(job, 5, {"content": "用 B 开门。"})
                    history = [{**row, "delta": {"foreshadowing": [{"clue": clue["clue"]}
                                for clue in row["delta"]["foreshadowing"]]}} for row in facts["factHistory"]]
                    history.append({"chapter": 5, "delta": {"foreshadowing": [payoff]}})
                    materialized = [{**row, "id": ids[row["clue"]]} for row in facts["foreshadowing"]]
                    materialized[1].update(status="paid_off", payoffChapter=5)
                    self.store.update_job(job, {"canonicalFacts": {"factHistory": history, "foreshadowing": materialized,
                                                                   "factReplayVersion": 8, "factReplayBase": []}})
                else:
                    fifth = self.store.save_chapter(job, 5, {"content": "用 B 开门。"}, facts_delta={"foreshadowing": [payoff]})
                self.store.save_chapter(job, 1, first, facts_delta={})
                facts = self.store.get_canonical_facts(job)
                self.assertEqual({row["clue"]: (row["id"], row["status"]) for row in facts["foreshadowing"]},
                                 {"B": (ids["B"], "paid_off"), "C": (ids["C"], "planted")})
                self.assertFalse(self.store.get_chapter(job, 5).get("factsStale"))
                self.assertEqual(self.store.get_chapter(job, 5)["content"], fifth["content"])
                self.assertEqual({row["clue"]: row["id"] for row in facts["factHistory"][1]["delta"]["foreshadowing"]},
                                 {"B": ids["B"], "C": ids["C"]})

                self.store.save_chapter(job, 4, {"content": "另有一枚印章。"}, facts_delta={"foreshadowing": [
                    {"clue": "印章", "id": "fs_2_90"},
                ]})
                self.store.save_chapter(job, 4, self.store.get_chapter(job, 4), facts_delta={})
                self.store.save_chapter(job, 2, self.store.get_chapter(job, 2), facts_delta={"foreshadowing": [
                    {"clue": name} for name in ("B", "C", "D")
                ]})
                added = next(row for row in self.store.get_canonical_facts(job)["foreshadowing"] if row["clue"] == "D")
                self.assertEqual(added["id"], "fs_2_91")

    def test_sparse_baseline_uses_its_outer_chapter_in_prefixes_and_slot_counting(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number in (2, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        secret = {"id": "secret", "clue": "第五章密码"}
        self.store.update_job(job, {"canonicalFacts": {"factReplayVersion": 11, "factReplayBase": [
            {"kind": "foreshadowing", "key": None, "chapter": 5, "record": secret},
        ]}})
        self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], [])
        migrated = self.store.commit_chapter_facts(job, 6, {})
        snapshot, = migrated["factReplayBase"]
        self.assertEqual((snapshot["chapter"], snapshot["record"]["plantedChapter"]), (5, 5))
        self.assertEqual(self.store.chapter_review_context(job, 5)["factsBefore"]["foreshadowing"], [])

        for sparse in (True, False):
            with self.subTest(sparse=sparse):
                job = self.store.create_job({"totalChapters": 6})["id"]
                for number in (1, 2, 3, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                first = {"id": "X", "clue": "木匣"}
                snapshot = first if sparse else {**first, "plantedChapter": 1}
                plant = {"clue": "旧门印"}
                rename = {"id": "X", "clue": "木盒", "sourceChapter": 3}
                payoff = {"id": "fs_2_2", "clue": "新门印", "plantedChapter": 2, "status": "paid_off"}
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 11,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": snapshot}],
                    "foreshadowing": [rename, {**payoff, "payoffChapter": 5}],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": [row]}}
                                    for number, row in ((2, plant), (3, rename), (5, payoff))],
                }})
                migrated = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual([(row["id"], row["plantedChapter"]) for row in migrated["foreshadowing"]],
                                 [("X", 1), ("fs_2_2", 2)])
                self.assertEqual(migrated["factHistory"][0]["delta"]["foreshadowing"], [{**plant, "id": "fs_2_2"}])
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [])

    def test_sparse_paid_off_baseline_stays_in_its_outer_chapter(self):
        for version, origin_field in ((7, None), (11, None), (12, None), (13, None),
                                      (7, "plantedChapter"), (12, "sourceChapter"), (14, "plantedChapter"), (14, "sourceChapter")):
            with self.subTest(version=version, origin_field=origin_field):
                job = self.store.create_job({"totalChapters": 6})["id"]
                for number in (2, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                paid = {"id": "X", "clue": "第五章密码", "status": "paid_off",
                        "quote": "暗门密码是七九三。", "details": "第五章才揭晓。"}
                if origin_field:
                    paid["clue"] = "银锁"
                    paid[origin_field] = 1
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 5, "record": paid}],
                    "foreshadowing": [paid],
                }})
                plant = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "planted"}
                early = [plant] if origin_field else []
                self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], early)
                result = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual(sorted(entry["chapter"] for entry in result["factReplayBase"]), [1, 5] if origin_field else [5])
                self.assertEqual(result["foreshadowing"][0]["payoffChapter"], 5)
                self.assertEqual(result["foreshadowing"][0]["quote"], paid["quote"])
                self.assertEqual(result["foreshadowing"][0]["details"], paid["details"])
                self.assertEqual(self.store.chapter_review_context(job, 5)["factsBefore"]["foreshadowing"], early)

    def test_independent_baseline_occupies_its_slot_before_a_same_chapter_anonymous_plant(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number in (1, 3, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        first = {"id": "fs_1_1", "clue": "木匣", "plantedChapter": 1}
        plant = {"clue": "旧门印"}
        rename = {"id": "fs_1_1", "clue": "木盒"}
        payoff = {"id": "fs_1_2", "clue": "新门印", "status": "paid_off"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 8,
            "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": first}],
            "foreshadowing": [{**first, **rename}, {**payoff, "plantedChapter": 1, "payoffChapter": 5}],
            "factHistory": [{"chapter": number, "delta": {"foreshadowing": [row]}}
                            for number, row in ((1, plant), (3, rename), (5, payoff))],
        }})
        migrated = self.store.commit_chapter_facts(job, 6, {})
        self.assertEqual([(row["id"], row["clue"], row.get("payoffChapter")) for row in migrated["foreshadowing"]],
                         [("fs_1_1", "木盒", None), ("fs_1_2", "新门印", 5)])
        self.assertEqual(migrated["factHistory"][0]["delta"]["foreshadowing"], [{**plant, "id": "fs_1_2"}])
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [])

    def test_anonymous_same_chapter_update_does_not_displace_a_baseline_plant(self):
        for update_first in (False, True):
            with self.subTest(update_first=update_first):
                job = self.store.create_job({"totalChapters": 6})["id"]
                for number in (1, 3, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                first = {"id": "fs_1_1", "clue": "木匣", "plantedChapter": 1}
                plant = {"clue": "旧门印"}
                update = {"clue": "木匣", "details": "匣面刻着梅纹。"}
                rename = {"id": "fs_1_1", "clue": "木盒"}
                payoff = {"id": "fs_1_2", "clue": "新门印", "status": "paid_off"}
                source = [update, plant] if update_first else [plant, update]
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 8,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": first}],
                    "foreshadowing": [{**first, **update, **rename}, {**payoff, "plantedChapter": 1, "payoffChapter": 5}],
                    "factHistory": [{"chapter": 1, "delta": {"foreshadowing": source}},
                                    {"chapter": 3, "delta": {"foreshadowing": [rename]}},
                                    {"chapter": 5, "delta": {"foreshadowing": [payoff]}}],
                }})
                migrated = self.store.commit_chapter_facts(job, 6, {})
                values = {row["clue"]: row["id"] for row in migrated["factHistory"][0]["delta"]["foreshadowing"]}
                self.assertEqual(values, {"木匣": "fs_1_1", "旧门印": "fs_1_2"})
                self.assertEqual([(row["id"], row["clue"]) for row in migrated["foreshadowing"]],
                                 [("fs_1_1", "木盒"), ("fs_1_2", "新门印")])
                self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [])

    def test_legacy_plant_keeps_its_id_after_an_unjournaled_plant_occupied_a_slot(self):
        for version, storage, renamed in ((8, "both", False), (10, "snapshot", False), (10, "materialized", False),
                                          (10, "both", False), (11, "snapshot", True), (8, "materialized", True)):
            with self.subTest(version=version, storage=storage, renamed=renamed):
                job = self.store.create_job({"totalChapters": 6})["id"]
                for number in (1, 2, 3, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                first = {"clue": "木匣", "id": "X", "plantedChapter": 1}
                plant = {"clue": "旧门印"}
                payoff = {"clue": "新门印", "id": "fs_2_2", "plantedChapter": 2, "status": "paid_off"}
                snapshots = [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": first}]
                rename = {"id": "X", "clue": "木盒"}
                if storage == "materialized":
                    rename["sourceChapter"] = 3
                events = [(2, plant), (3, rename), (5, payoff)] if renamed else [(2, plant), (5, payoff)]
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": snapshots if storage != "materialized" else [],
                    "foreshadowing": [*([{**first, **rename} if renamed else first] if storage != "snapshot" else []),
                                    {**payoff, "payoffChapter": 5}],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": [clue]}}
                                    for number, clue in events],
                }})
                migrated = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual([(row["id"], row["clue"]) for row in migrated["foreshadowing"]],
                                 [("X", "木盒" if renamed else "木匣"), ("fs_2_2", "新门印")])
                self.assertEqual(migrated["factHistory"][0]["delta"]["foreshadowing"], [{**plant, "id": "fs_2_2"}])
                before = self.store.chapter_review_context(job, 5)["factsBefore"]["foreshadowing"]
                self.assertEqual((before[1]["id"], before[1]["clue"], before[1]["status"]),
                                 ("fs_2_2", "旧门印", "planted"))
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [])

    def test_legacy_anonymous_plant_may_reuse_another_clues_retired_name(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number in (1, 2, 3, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        first = {"id": "A", "clue": "旧门印"}
        rename = {"id": "A", "clue": "木盒"}
        plant = {"clue": "旧门印", "details": "门框有三笔。"}
        payoff = {"id": "fs_3_2", "clue": "新门印", "status": "paid_off"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 8, "factReplayBase": [],
            "foreshadowing": [{**rename, "plantedChapter": 1}, {**payoff, "plantedChapter": 3, "payoffChapter": 5}],
            "factHistory": [{"chapter": n, "delta": {"foreshadowing": [row]}}
                            for n, row in ((1, first), (2, rename), (3, plant), (5, payoff))],
        }})
        facts = self.store.commit_chapter_facts(job, 6, {})
        self.assertEqual([(row["id"], row["clue"]) for row in facts["foreshadowing"]],
                         [("A", "木盒"), ("fs_3_2", "新门印")])
        self.assertEqual(facts["factHistory"][2]["delta"]["foreshadowing"], [{**plant, "id": "fs_3_2"}])
        self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_rechecking_an_unchanged_baseline_plant_keeps_its_later_payoff(self):
        job = self.store.create_job({"totalChapters": 5})["id"]
        self.store.save_chapter(job, 1, {"content": "发现旧门印。"})
        plant = {"id": "fs_1_1", "clue": "旧门印", "plantedChapter": 1}
        payoff = {"id": "fs_1_1", "clue": "新门印", "status": "paid_off"}
        self.store.save_chapter(job, 5, {"content": "新门印打开了门。"})
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 10,
            "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": plant}],
            "foreshadowing": [{**plant, **payoff, "payoffChapter": 5}],
            "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}}],
        }})
        review = self.store.chapter_review_context(job, 1)
        self.store.save_chapter(job, 1, review["chapter"], facts_delta={"foreshadowing": [{"clue": plant["clue"]}]},
                                expected_facts_generation=review["factsGeneration"],
                                expected_input_versions=review["inputVersions"])
        facts = self.store.get_canonical_facts(job)
        row, = facts["foreshadowing"]
        self.assertEqual((row["id"], row["clue"], row["payoffChapter"]), ("fs_1_1", "新门印", 5))
        self.assertEqual(facts["factHistory"][-1]["delta"]["foreshadowing"], [payoff])
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [])

    def test_recheck_keeps_positioned_anonymous_plant_when_an_explicit_id_used_the_name(self):
        for mode in ("review", "reextract", "drift", "inserted_event"):
            with self.subTest(mode=mode):
                job = self.store.create_job({"totalChapters": 6})["id"]
                clues = [{"id": "A", "clue": "旧门印"}, {"id": "A", "clue": "木盒"}, {"clue": "旧门印"}]
                self.store.save_chapter(job, 3, {"content": "木盒与门印。"}, facts_delta={"foreshadowing": clues})
                payoff = {"foreshadowing": [{"id": "fs_3_1", "clue": "新门印", "status": "paid_off"}]}
                self.store.save_chapter(job, 5, {"content": "回收门印。"}, facts_delta=payoff)
                delta = {"foreshadowing": clues}
                if mode == "reextract":
                    facts = self.store.commit_chapter_facts(job, 3, delta)
                elif mode == "drift":
                    facts = replace_drift_fact_deltas(self.store.get_canonical_facts(job), {3: delta}, timestamp="test")
                else:
                    if mode == "inserted_event":
                        delta = {"foreshadowing": [{"id": "new", "clue": "新增线索"}, *clues]}
                    context = self.store.chapter_review_context(job, 3)
                    self.store.save_chapter(job, 3, context["chapter"], facts_delta=delta,
                                            expected_facts_generation=context["factsGeneration"],
                                            expected_input_versions=context["inputVersions"])
                    facts = self.store.get_canonical_facts(job)
                rows = {row["id"]: row for row in facts["foreshadowing"]}
                self.assertEqual((rows["A"]["clue"], rows["fs_3_1"]["clue"], rows["fs_3_1"]["payoffChapter"]),
                                 ("木盒", "新门印", 5))
                self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"][-1]["id"], "fs_3_1")
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_recheck_uses_content_evidence_for_reordered_same_name_plants(self):
        for evidence, reinforced in (("quote", False), ("details", False), ("keeper", False), ("location", False),
                                     ("ambiguous", False), ("contradiction", False), ("quote", True), ("ambiguous", True)):
            with self.subTest(evidence=evidence, reinforced=reinforced):
                job = self.store.create_job({"totalChapters": 6})["id"]
                plants = [{"id": identifier, "clue": "封条", "plantedChapter": 3,
                           "quote": f"{color}色封条压住门角。", "details": f"{color}色",
                           "keeper": f"{color}衣人", "location": {"room": f"{color}屋"},
                           **({"status": "reinforced"} if reinforced else {})}
                          for identifier, color in (("A", "红"), ("B", "蓝"))]
                self.store.save_chapter(job, 3, {"content": "".join(plant["quote"] for plant in plants)},
                                        facts_delta={"foreshadowing": plants})
                for number, plant in zip((5, 6), plants):
                    payoff = {**plant, "status": "paid_off", "clue": f"第{number}章回收门印"}
                    self.store.save_chapter(job, number, {"content": "回收门印。"}, facts_delta={"foreshadowing": [payoff]})
                anonymous = [{"clue": "封条", "plantedChapter": 3} for _ in plants]
                if reinforced:
                    for row in anonymous:
                        row["status"] = "reinforced"
                if evidence in ("quote", "details", "keeper", "location"):
                    for raw, plant in zip(anonymous, reversed(plants)):
                        value = plant[evidence]
                        raw[evidence] = {"room": f" {value['room']} "} if evidence == "location" else f" {value} "
                elif evidence == "contradiction":
                    for raw in anonymous:
                        raw["quote"] = "绿色封条压住门角。"
                chapter = self.store.get_chapter(job, 3)
                self.store.save_chapter(job, 3, chapter, facts_delta={"foreshadowing": anonymous})
                facts = self.store.get_canonical_facts(job)
                if evidence in ("ambiguous", "contradiction"):
                    self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [3, 5, 6])
                else:
                    bound = facts["factHistory"][0]["delta"]["foreshadowing"]
                    self.assertEqual([row["id"] for row in bound], ["B", "A"])
                    self.assertEqual({row["id"]: row["payoffChapter"] for row in facts["foreshadowing"]}, {"A": 5, "B": 6})
                    self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_explicit_rename_does_not_reserve_the_id_of_an_anonymous_original_plant(self):
        for update in ({"id": "A", "clue": "木盒"}, {"id": "A", "clue": "封条", "details": "封条有暗纹。"},
                       {"id": "A", "clue": "封条", "details": "封条有暗纹。", "plantedChapter": 3}):
            with self.subTest(update=update):
                job = self.store.create_job({"totalChapters": 6})["id"]
                first = {"clue": "封条"}
                self.store.save_chapter(job, 3, {"content": "封条封着木盒。"},
                                        facts_delta={"foreshadowing": [{**first, "id": "A"}, update]})
                chapter = self.store.get_chapter(job, 3)
                self.store.save_chapter(job, 3, chapter, facts_delta={"foreshadowing": [first, update]})
                facts = self.store.get_canonical_facts(job)
                self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"], [{**first, "id": "A"}, update])
                self.assertEqual([(row["id"], row["clue"]) for row in facts["foreshadowing"]], [("A", update["clue"])])
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_single_conflicting_birth_gets_a_new_id_before_payoff_pruning(self):
        for field, old, new in (("keeper", "甲", "乙"), ("location", {"gate": "东门"}, {"gate": "西门"}),
                                ("quote", "红封条", "蓝封条"), ("details", "红", "蓝")):
            with self.subTest(field=field):
                job = self.store.create_job({"totalChapters": 5})["id"]
                birth = {"id": "fs_3_8", "clue": "封条", field: old}
                self.store.save_chapter(job, 3, {"content": "东门红封条。"}, facts_delta={"foreshadowing": [birth]})
                self.store.save_chapter(job, 5, {"content": "回收。"}, facts_delta={"foreshadowing": [
                    {**birth, "status": "paid_off"}]})
                self.store.save_chapter(job, 3, {"content": "西门蓝封条。"},
                                        facts_delta={"foreshadowing": [{"clue": "封条", field: new}]})
                clue, = self.store.get_canonical_facts(job)["foreshadowing"]
                self.assertEqual((clue["id"], clue[field], clue["payoffChapter"]), ("fs_3_9", new, None))
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [5])

    def test_same_name_explicit_births_without_planted_chapters(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        seals = [{"id": cid, "clue": "封条", "status": "planted", "details": color}
                 for cid, color in (("A", "红"), ("B", "蓝"))]
        self.store.save_chapter(job, 1, {"content": "红蓝两枚封条。"}, facts_delta={"foreshadowing": seals})
        facts = self.store.get_canonical_facts(job)
        self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"], seals)
        self.assertEqual([(r["id"], r["plantedChapter"]) for r in facts["foreshadowing"]], [("A", 1), ("B", 1)])
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [])

    def test_rechecked_homonymous_births_without_planted_chapters_keep_their_payoffs(self):
        for mode in ("forward", "reverse", "insert", "insert_before_both", "cross_chapter"):
            with self.subTest(mode=mode):
                job = self.store.create_job({"totalChapters": 7})["id"]
                a = {"id": "A", "clue": "封条", "details": "红色"}
                b = {**a, "id": "B", "details": "蓝色"}
                if mode == "cross_chapter":
                    self.store.save_chapter(job, 1, {"content": "红封条。"}, facts_delta={"foreshadowing": [a]})
                    seeds = [b]
                else:
                    seeds = [a] if mode == "insert" else [a, b]
                chapter = self.store.save_chapter(job, 3, {"content": "封条。"}, facts_delta={
                    "foreshadowing": [{**r, "plantedChapter": 3} for r in seeds]})
                expected = {"A": 5}
                if mode != "insert":
                    expected["B"] = 6
                for cid, payoff in expected.items():
                    self.store.save_chapter(job, payoff, {"content": "回收。"}, facts_delta={"foreshadowing": [
                        {"id": cid, "clue": cid + "号封条", "status": "paid_off"}]})
                incoming = list(reversed(seeds)) if mode == "reverse" else seeds
                rows = [{k: v for k, v in r.items() if k != "id"} for r in incoming]
                if mode.startswith("insert"):
                    rows.insert(0, {"clue": "封条", "details": "绿色"})
                    expected["fs_3_1"] = None
                self.store.save_chapter(job, 3, chapter, facts_delta={"foreshadowing": rows})
                facts = self.store.get_canonical_facts(job)
                self.assertEqual({r["id"]: r["payoffChapter"] for r in facts["foreshadowing"]}, expected)
                logged = next(r["delta"]["foreshadowing"] for r in facts["factHistory"] if r["chapter"] == 3)
                self.assertEqual([r["id"] for r in logged],
                                 (["fs_3_1"] if mode.startswith("insert") else []) + [r["id"] for r in incoming])
                self.assertTrue(all(r.get("plantedChapter") == 3 for r in logged))
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_same_chapter_update_repeating_the_birth_quote_does_not_reserve_the_id(self):
        for sequence in ("supplement", "supplement_then_repeat", "repeat_then_supplement", "repeat_only"):
            with self.subTest(sequence=sequence):
                job = self.store.create_job({"totalChapters": 5})["id"]
                quote = "红色封条压住门角。"
                first = {"clue": "封条", "quote": quote}
                birth = {**first, "id": "A"}
                later = {**birth, "details": "封条内侧有暗纹。"}
                updates = {"supplement": [later], "supplement_then_repeat": [later, birth],
                           "repeat_then_supplement": [birth, later], "repeat_only": [birth, birth]}[sequence]
                self.store.save_chapter(job, 3, {"content": quote}, facts_delta={"foreshadowing": [birth, *updates]})
                self.store.save_chapter(job, 3, self.store.get_chapter(job, 3),
                                        facts_delta={"foreshadowing": [first, *updates]})
                facts = self.store.get_canonical_facts(job)
                clue, = facts["foreshadowing"]
                self.assertEqual((clue["id"], clue["quote"], clue["details"]),
                                 ("A", quote, "" if sequence == "repeat_only" else later["details"]))
                self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"], [birth, *updates])
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_recheck_keeps_a_distinct_anonymous_birth_before_the_explicit_original(self):
        for old_updates in (False, True):
            with self.subTest(old_updates=old_updates):
                job = self.store.create_job({"totalChapters": 5})["id"]
                red = {"id": "A", "clue": "封条", "quote": "红封条在门角。"}
                blue = {"clue": "封条", "quote": "蓝封条在木匣上。"}
                old = [red, {**red, "details": "有暗纹。"}, red] if old_updates else [red]
                self.store.save_chapter(job, 3, {"content": red["quote"], "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": old})
                review = self.store.chapter_review_context(job, 3)
                self.store.save_chapter(job, 3, {**review["chapter"], "content": blue["quote"] + red["quote"]},
                                        facts_delta={"foreshadowing": [blue, red]},
                                        expected_facts_generation=review["factsGeneration"],
                                        expected_input_versions=review["inputVersions"])
                facts = self.store.get_canonical_facts(job)
                self.assertEqual([(row["id"], row["quote"]) for row in facts["foreshadowing"]],
                                 [("fs_3_1", blue["quote"]), ("A", red["quote"])])
                self.assertEqual([row["id"] for row in facts["factHistory"][0]["delta"]["foreshadowing"]],
                                 ["fs_3_1", "A"])
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"], [])

    def test_recheck_pairs_the_only_compatible_anonymous_birth_with_a_later_explicit_update(self):
        for evidence, payoff in (("quote", False), ("quote", True), ("keeper", False),
                                 ("location", False), ("ambiguous", False)):
            with self.subTest(evidence=evidence, payoff=payoff):
                job = self.store.create_job({"totalChapters": 5})["id"]
                red = {"id": "A", "clue": "封条", "quote": "印记在门角。", "keeper": "掌柜",
                       "location": {"room": "祠堂"}}
                blue = {field: value for field, value in red.items() if field != "id"}
                if evidence != "ambiguous":
                    blue[evidence] = {"quote": "印记在木匣。", "keeper": "门房",
                                      "location": {"room": "库房"}}[evidence]
                update = {**red, "details": "有暗纹。"}
                if payoff:
                    update["status"] = "paid_off"
                self.store.save_chapter(job, 3, {"content": "封条压住门角。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [red, update, red]})
                review = self.store.chapter_review_context(job, 3)
                anonymous_red = {field: value for field, value in red.items() if field != "id"}
                rows = [blue, anonymous_red, update] if evidence in ("quote", "ambiguous") else [blue, update]
                self.store.save_chapter(job, 3, {**review["chapter"], "content": "重新核对封条。"},
                                        facts_delta={"foreshadowing": rows},
                                        expected_facts_generation=review["factsGeneration"],
                                        expected_input_versions=review["inputVersions"])
                facts = self.store.get_canonical_facts(job)
                logged = facts["factHistory"][0]["delta"]["foreshadowing"]
                expected = {"quote": ["fs_3_1", "A", "A"], "ambiguous": ["A"]}.get(evidence, ["fs_3_1", "A"])
                self.assertEqual([row["id"] for row in logged], expected)
                self.assertEqual(self.store.downstream_snapshot(job, 3)["staleChapters"],
                                 [3] if evidence == "ambiguous" else [])
                if evidence != "ambiguous":
                    self.assertEqual([(row["id"], row[evidence]) for row in facts["foreshadowing"]],
                                     [("fs_3_1", blue[evidence]), ("A", red[evidence])])
                if payoff:
                    self.assertEqual(facts["foreshadowing"][1]["payoffChapter"], 3)

    def test_legacy_plant_keeps_its_id_when_a_later_payoff_renames_it(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number in (1, 2, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        first = {"clue": "木匣"}
        plant = {"clue": "旧门印"}
        payoff = {"clue": "新门印", "id": "fs_2_2", "plantedChapter": 2, "status": "paid_off"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 8, "factReplayBase": [],
            "foreshadowing": [{**first, "id": "fs_1_1", "plantedChapter": 1},
                            {**payoff, "payoffChapter": 5}],
            "factHistory": [{"chapter": number, "delta": {"foreshadowing": [clue]}}
                            for number, clue in ((1, first), (2, plant), (5, payoff))],
        }})
        migrated = self.store.commit_chapter_facts(job, 6, {})
        self.assertEqual([(row["id"], row["clue"]) for row in migrated["foreshadowing"]],
                         [("fs_1_1", "木匣"), ("fs_2_2", "新门印")])
        self.assertEqual(migrated["factHistory"][1]["delta"]["foreshadowing"], [{**plant, "id": "fs_2_2"}])
        before = self.store.chapter_review_context(job, 5)["factsBefore"]["foreshadowing"]
        self.assertEqual((before[1]["id"], before[1]["clue"], before[1]["status"]),
                         ("fs_2_2", "旧门印", "planted"))
        self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [])

    def test_rechecking_unchanged_anonymous_plant_preserves_later_renamed_payoff(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        plant = {"foreshadowing": [{"clue": "旧门印"}]}
        self.store.save_chapter(job, 2, {"content": "门上有旧门印。"}, facts_delta=plant)
        payoff = {"foreshadowing": [{"id": "fs_2_1", "clue": "新门印", "status": "paid_off"}]}
        self.store.save_chapter(job, 5, {"content": "新门印打开了门。"}, facts_delta=payoff)
        review = self.store.chapter_review_context(job, 2)
        self.store.save_chapter(job, 2, review["chapter"].copy(), facts_delta=plant,
                                expected_facts_generation=review["factsGeneration"],
                                expected_input_versions=review["inputVersions"])
        facts = self.store.get_canonical_facts(job)
        row, = facts["foreshadowing"]
        self.assertEqual((row["id"], row["clue"], row["status"], row["payoffChapter"]),
                         ("fs_2_1", "新门印", "paid_off", 5))
        self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"], [{"id": "fs_2_1", "clue": "旧门印"}])
        self.assertEqual(facts["factHistory"][1]["delta"], payoff)
        self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [])

    def test_rechecking_a_plant_prefers_its_original_id_over_another_clues_future_alias(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        first = {"foreshadowing": [{"id": "A", "clue": "木盒"}]}
        plant = {"foreshadowing": [{"clue": "旧门印", "details": "门框有三笔。"}]}
        rename = {"foreshadowing": [{"id": "A", "clue": "旧门印", "details": "木盒上的记号也叫旧门印。"}]}
        payoff = {"foreshadowing": [{"id": "fs_2_1", "clue": "新门印", "status": "paid_off"}]}
        for number, delta in ((1, first), (2, plant), (3, rename), (5, payoff)):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"}, facts_delta=delta)
        review = self.store.chapter_review_context(job, 2)
        self.store.save_chapter(job, 2, review["chapter"].copy(), facts_delta=plant,
                                expected_facts_generation=review["factsGeneration"],
                                expected_input_versions=review["inputVersions"])
        facts = self.store.get_canonical_facts(job)
        self.assertEqual([(row["id"], row["clue"], row.get("payoffChapter")) for row in facts["foreshadowing"]],
                         [("A", "旧门印", None), ("fs_2_1", "新门印", 5)])
        self.assertEqual(facts["factHistory"][1]["delta"]["foreshadowing"], [{**plant["foreshadowing"][0], "id": "fs_2_1"}])
        self.assertEqual(facts["factHistory"][-1]["delta"], payoff)
        self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [])

    def test_rechecking_anonymous_plant_with_two_prior_ids_marks_chapter_stale(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        first = self.store.save_chapter(job, 2, {"content": "门上有两枚印。"}, facts_delta={"foreshadowing": [
            {"id": identifier, "clue": "门印", "plantedChapter": 2} for identifier in ("A", "B")
        ]})
        saved = self.store.save_chapter(job, 2, first, facts_delta={"foreshadowing": [{"clue": "门印"}]})
        self.assertTrue(saved["factsStale"])
        self.assertEqual(self.store.get_canonical_facts(job)["foreshadowing"], [])

    def test_field_updates_and_conflicting_stable_id_origins_require_unique_clues(self):
        for update in ({"plantedChapter": 1, "details": "找到密钥"}, {"details": "找到密钥"},
                       {"id": "A", "plantedChapter": 5, "status": "planted"}):
            with self.subTest(update=update):
                job = self.store.create_job({"totalChapters": 5})["id"]
                self.store.save_chapter(job, 1, {"content": "发现两枚封条。"}, facts_delta={"foreshadowing": [
                    {"id": identifier, "clue": "封条", "plantedChapter": 1} for identifier in ("A", "B")
                ]})
                fifth = self.store.save_chapter(job, 5, {"content": "查线索。"}, facts_delta={"foreshadowing": [
                    {"clue": "封条", **update},
                ]})
                self.assertTrue(fifth["factsStale"])
                facts = self.store.get_canonical_facts(job)
                self.assertEqual([(row["id"], row["plantedChapter"]) for row in facts["foreshadowing"]], [("A", 1), ("B", 1)])
                self.assertEqual(facts["factHistory"][-1]["delta"]["foreshadowing"], [])

    def test_append_replays_old_or_ambiguous_books_and_drops_generated_phantom_clues(self):
        for stored_version, status in ((7, "reinforced"), (8, "reinforced"), (9, "reinforced"), (8, None)):
            with self.subTest(stored_version=stored_version, status=status):
                job = self.store.create_job({"totalChapters": 7})["id"]
                for number in (1, 2, 5, 6):
                    self.store.save_chapter(job, number, {"content": "调查封条。", "verification": {"passed": True}})
                plants = [{"id": identifier, "clue": "封条", "plantedChapter": number, "status": "planted"}
                          for number, identifier in ((1, "A"), (2, "B"))]
                reinforcement = {"clue": "封条", "details": "找到锁孔。"}
                if status:
                    reinforcement["status"] = status
                phantom = {"clue": "门禁印记", "id": "fs_5_3", "plantedChapter": 5, "sourceChapter": 5,
                           "status": "paid_off", "quote": "找到封条真正的编号。", "details": "后续已回收", "payoffChapter": 6}
                reference = {"clue": "门禁印记", "id": "fs_5_3", "status": "paid_off", "quote": phantom["quote"]}
                self.store.update_job(job, {"canonicalFacts": {"factReplayVersion": stored_version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 5, "record": phantom}],
                    "foreshadowing": [*plants, phantom], "factHistory": [
                        {"chapter": number, "delta": {"foreshadowing": [clue]}}
                        for number, clue in zip((1, 2, 5, 6), (*plants, reinforcement, reference))
                    ],
                }})
                self.assertFalse(self.store.get_chapter(job, 5).get("factsStale"))
                facts = self.store.commit_chapter_facts(job, 7, {})
                self.assertGreater(facts["factReplayVersion"], stored_version)
                self.assertEqual([row["id"] for row in facts["foreshadowing"]], ["A", "B"])
                self.assertNotIn("fs_5_3", json.dumps(facts["factReplayBase"]))
                self.assertEqual([row["delta"]["foreshadowing"] for row in facts["factHistory"][-3:-1]], [[], []])
                self.assertEqual(self.store.downstream_snapshot(job, 5)["staleChapters"], [5, 6])

    def test_legacy_slot_order_preserves_a_real_same_name_plant_and_only_removes_the_ghost(self):
        job = self.store.create_job({"totalChapters": 8})["id"]
        for number in (1, 2, 5, 6, 7):
            self.store.save_chapter(job, number, {"content": f"第{number}章查封条。", "verification": {"passed": True}})
        first, second = [{"id": identifier, "clue": "封条", "plantedChapter": number}
                         for number, identifier in ((1, "A"), (2, "B"))]
        legitimate = {"clue": "封条", "plantedChapter": 5, "status": "planted"}
        rejected = {"clue": "封条", "status": "reinforced", "details": "更多封条证据。"}
        real_payoff = {"id": "fs_5_3", "clue": "封条", "status": "paid_off"}
        ghost_payoff = {"id": "fs_5_4", "clue": "门禁印记", "status": "paid_off"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 8, "factReplayBase": [],
            "foreshadowing": [first, second, {**real_payoff, "plantedChapter": 5, "payoffChapter": 6},
                            {**ghost_payoff, "plantedChapter": 5, "payoffChapter": 7}],
            "factHistory": [{"chapter": number, "delta": {"foreshadowing": clues}} for number, clues in (
                (1, [first]), (2, [second]), (5, [legitimate, rejected]), (6, [real_payoff]), (7, [ghost_payoff]),
            )],
        }})
        migrated = self.store.commit_chapter_facts(job, 8, {})
        self.assertEqual([row["id"] for row in migrated["foreshadowing"]], ["A", "B", "fs_5_3"])
        self.assertEqual(migrated["foreshadowing"][-1]["payoffChapter"], 6)
        self.assertEqual([entry["delta"]["foreshadowing"] for entry in migrated["factHistory"][2:5]],
                         [[{**legitimate, "id": "fs_5_3"}], [real_payoff], []])
        self.assertEqual(self.store.downstream_snapshot(job, 5)["staleChapters"], [5, 7])

    def test_legacy_ghost_slots_include_unchronicled_materialized_plants(self):
        for storage, renamed in (("materialized", False), ("both", False), ("both", True), ("materialized", True)):
            with self.subTest(storage=storage, renamed=renamed):
                job = self.store.create_job({"totalChapters": 9})["id"]
                for number in (1, 2, 3, 5, 6, 7, 8):
                    self.store.save_chapter(job, number, {"content": f"第{number}章查封条。", "verification": {"passed": True}})
                first, second = [{"id": identifier, "clue": "封条", "plantedChapter": number}
                                 for number, identifier in ((1, "A"), (2, "B"))]
                unjournaled = {"id": "X", "clue": "暗格", "plantedChapter": 3}
                rename = {"id": "X", "clue": "密匣"}
                legitimate = {"clue": "封条", "plantedChapter": 5, "status": "planted"}
                rejected = {"clue": "封条", "status": "reinforced", "details": "更多封条证据。"}
                real_payoff = {"id": "fs_5_4", "clue": "旧库封印", "status": "paid_off"}
                ghost_payoff = {"id": "fs_5_5", "clue": "门禁印记", "status": "paid_off"}
                events = [(1, [first]), (2, [second]), (5, [legitimate, rejected]), (6, [real_payoff]), (7, [ghost_payoff])]
                if renamed:
                    events.append((8, [rename]))
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 10,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 3, "record": unjournaled}]
                                      if storage == "both" else [],
                    "foreshadowing": [first, second, {**unjournaled, **rename} if renamed else unjournaled,
                                    {**real_payoff, "plantedChapter": 5, "payoffChapter": 6},
                                    {**ghost_payoff, "plantedChapter": 5, "payoffChapter": 7}],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": clues}} for number, clues in events],
                }})
                migrated = self.store.commit_chapter_facts(job, 9, {})
                self.assertEqual([(row["id"], row.get("payoffChapter")) for row in migrated["foreshadowing"]],
                                 [("A", None), ("B", None), ("X", None), ("fs_5_4", 6)])
                self.assertEqual([entry["delta"]["foreshadowing"] for entry in migrated["factHistory"][2:5]],
                                 [[{**legitimate, "id": "fs_5_4"}], [real_payoff], []])
                self.assertEqual(self.store.downstream_snapshot(job, 5)["staleChapters"], [5, 7])

    def test_arc_summary_requires_the_input_hash_captured_before_generation(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        arc = {"arcIndex": 1, "startChapter": 2, "endChapter": 3}
        self.store.update_job(job, {"arcPlans": [arc]})
        quote = "备用金余额八十元。"
        first = self.store.save_chapter(job, 1, {"content": quote}, facts_delta={})
        for number in (2, 3):
            self.store.save_chapter(job, number, {"content": f"账目第{number}页。"}, facts_delta={})
        source, old = self.archive_inputs(job, arc, story_ledger=True)
        self.store.save_chapter(job, 1, first, facts_delta={"memory": {"ledgerBalances": [
            {"label": "备用金", "value": "80元", "quote": quote},
        ]}}, story_ledger=True)
        same_source, current = self.archive_inputs(job, arc, story_ledger=True)
        self.assertEqual(same_source, source)
        self.assertNotEqual(current, old)
        self.assertFalse(self.store.save_arc_summary(job, arc, source, {"mainline": "旧账"}, story_ledger=True))
        self.assertFalse(self.store.save_arc_summary(job, arc, source, {"mainline": "旧账"}, **old))
        self.assertEqual(self.store.get_canonical_facts(job)["arcSummaries"], [])
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "余额80元"}, **current))

    def test_checkpoint_rejects_partial_or_stale_fact_receipts(self):
        job = self.store.create_job({"totalChapters": 2})["id"]
        chapter = self.store.save_chapter(job, 1, {"content": "仓库钥匙。"}, facts_delta={})
        snapshot = self.store.job_detail(job, public=False)
        generation = snapshot["job"]["factsGeneration"]
        versions = fact_input_versions(snapshot["chapters"], 2)
        self.store.save_chapter(job, 1, chapter, facts_delta={"items": {"钥匙": {"owner": "甲"}}})
        outlines = [{"chapterNumber": 2, "title": "过时章纲"}]
        for receipt in ({"expected_facts_generation": None}, {"expected_input_versions": None}, {"facts_before": None},
                        {"expected_facts_generation": generation}, {"expected_input_versions": versions},
                        {"facts_before": 2, "expected_facts_generation": generation},
                        {"facts_before": 2, "expected_input_versions": versions},
                        {"facts_before": 2, "expected_facts_generation": generation, "expected_input_versions": versions}):
            with self.subTest(receipt=receipt):
                self.assertIsNone(self.store.save_checkpoint(job, {"nextChapter": 2}, outlines=outlines, **receipt))
        self.assertFalse(self.store.get_job_record(job).get("outlines"))
        self.assertEqual(self.store.save_checkpoint(job, {"nextChapter": 2})["nextChapter"], 2)

    def test_payoff_with_a_plant_chapter_resolves_the_stable_id_and_ambiguous_payoff_marks_dirty(self):
        for origin in (2, None, 3):
            with self.subTest(origin=origin):
                job = self.store.create_job({"totalChapters": 5})["id"]
                for number, identity in ((1, "A"), (2, "B")):
                    self.store.save_chapter(job, number, {"content": f"第{number}章发现一枚封条。"}, facts_delta={
                        "foreshadowing": [{"id": identity, "clue": "封条"}],
                    })
                payoff = {"clue": "封条", "status": "paid_off"}
                if origin is not None:
                    payoff["plantedChapter"] = origin
                chapter = self.store.save_chapter(job, 5, {"content": "查证封条来源。", "verification": {"passed": True}},
                                                  facts_delta={"foreshadowing": [payoff]})
                facts = self.store.get_canonical_facts(job)
                self.assertEqual({row["id"]: row["status"] for row in facts["foreshadowing"]},
                                 {"A": "planted", "B": "paid_off" if origin == 2 else "planted"})
                self.assertEqual(bool(chapter.get("factsStale")), origin != 2)
                logged = facts["factHistory"][-1]["delta"]["foreshadowing"]
                if origin == 2:
                    self.assertEqual(logged, [{**payoff, "id": "B"}])
                    self.assertEqual(chapter["verification"]["factsDelta"]["foreshadowing"], logged)
                else:
                    self.assertEqual(logged, [])
                    self.assertNotIn("factsDelta", chapter["verification"])
                    self.assertTrue(self.store.get_job_record(job)["chapterIndex"]["5"]["factsStale"])

    def test_migration_keeps_same_named_unjournaled_clues_separate_on_replay(self):
        for identities in (("A", "B"), (None, None)):
            with self.subTest(identities=identities):
                job = self.store.create_job({"totalChapters": 4})["id"]
                rows = [{"clue": "封条", "plantedChapter": number, "status": "planted", "id": identity}
                        for number, identity in enumerate(identities, 1)]
                self.store.update_job(job, {"canonicalFacts": {"factReplayVersion": 6, "factReplayBase": [],
                                                               "foreshadowing": rows}})
                saved = self.store.commit_chapter_facts(job, 3, {})
                self.assertEqual(saved["foreshadowing"], rows)
                reopened = Store(self.store.directory).delete_uncommitted_facts(job, 4)
                self.assertEqual(reopened["foreshadowing"], rows)

    def test_migration_does_not_keep_a_legacy_payoff_attributed_to_the_wrong_plant(self):
        for version in (6, 7, 8):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 6})["id"]
                self.store.save_chapter(job, 2, {"content": "另一枚封条。"})
                first = {"id": "A", "clue": "封条", "plantedChapter": 1, "quote": "仓门扣着封条。", "details": "旧印记"}
                second = {"id": "B", "clue": "封条", "plantedChapter": 2}
                third = {"id": "C", "clue": "封条", "plantedChapter": 3}
                evidence = {"quote": "密码是七九三。", "relatedChapters": [2, 5], "details": "密码写在纸背"}
                payoff = {"clue": "封条", "plantedChapter": 2, "status": "paid_off", **evidence}
                if version == 8:
                    payoff["id"] = "B"
                wrong = {**first, **evidence, "keeper": "掌柜", "sourceChapter": 1, "relatedChapters": [1, 2, 5]}
                if version == 6:
                    wrong.update(plantedChapter=2, status="paid_off", payoffChapter=5)
                else:
                    wrong.update(status="planted", payoffChapter=None)
                baseline = [{"kind": "foreshadowing", "key": None, "chapter": 1, "overlay": True, "record": wrong}] if version >= 7 else []
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version, "factReplayBase": baseline,
                    "foreshadowing": [wrong, {**second, "status": "planted"}, {**third, "status": "paid_off", "payoffChapter": 5}],
                    "factHistory": [{"chapter": n, "delta": {"foreshadowing": [row]}}
                                    for n, row in ((1, first), (2, second), (3, third), (5, payoff))],
                }})
                migrated = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual({row["id"]: (row["plantedChapter"], row["status"], row.get("payoffChapter"))
                                  for row in migrated["foreshadowing"]},
                                 {"A": (1, "planted", None), "B": (2, "paid_off", 5), "C": (3, "paid_off", 5)})
                before = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                earlier, = before
                self.assertEqual((earlier["quote"], earlier["details"], earlier["relatedChapters"], earlier["keeper"]),
                                 (first["quote"], first["details"], [1], "掌柜"))
                self.assertEqual(migrated["factHistory"][3]["delta"]["foreshadowing"], [{**payoff, "id": "B"}])

    def test_legacy_sparse_clue_overlay_uses_related_evidence_from_the_full_row(self):
        for version in (7, 8, 9):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 6})["id"]
                self.store.save_chapter(job, 2, {"content": "另一枚封条。"})
                first, second, third = [{"id": identifier, "clue": "封条", "plantedChapter": number}
                                       for number, identifier in enumerate(("A", "B", "C"), 1)]
                evidence = {"quote": "密码是七九三。", "details": "密码写在纸背。"}
                overlay = {**first, **evidence, "mark": "三道划痕"}
                if version == 9:
                    overlay.pop("plantedChapter")
                payoff = {**second, **evidence, "relatedChapters": [2, 5], "status": "paid_off"}
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1,
                                        "overlay": True, "record": overlay}],
                    "foreshadowing": [{**first, "relatedChapters": [1, 5], "keeper": "掌柜"}, second,
                                    {**third, "status": "paid_off", "payoffChapter": 5}],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": [clue]}}
                                    for number, clue in ((1, first), (2, second), (3, third), (5, payoff))],
                }})
                earlier, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual((earlier["id"], earlier["relatedChapters"], earlier["keeper"]), ("A", [1], "掌柜"))
                self.assertEqual(earlier["mark"], "三道划痕")
                self.assertNotIn("quote", earlier)
                self.assertNotIn("密码", earlier.get("details", ""))
                facts = self.store.commit_chapter_facts(job, 6, {})
                rows = {row["id"]: row for row in facts["foreshadowing"]}
                self.assertEqual((rows["B"]["quote"], rows["C"]["payoffChapter"]), (evidence["quote"], 5))
                self.assertNotIn(evidence["quote"], json.dumps(facts["factReplayBase"], ensure_ascii=False))

    def test_legacy_overlay_uses_the_clues_name_at_the_payoff_not_its_final_name(self):
        sparse = [(version, paid, True) for version, paid in ((9, False), (10, False), (7, True), (8, True), (10, True), (11, True))]
        full = [(version, True, False) for version in (7, 8, 10, 11)]
        for version, paid_later, is_overlay in [*sparse, *full]:
            with self.subTest(version=version, paid_later=paid_later, is_overlay=is_overlay):
                job = self.store.create_job({"totalChapters": 8})["id"]
                for number in (1, 2, 3, 5, 6, 7):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                first, second, third = [{"id": identifier, "clue": "封条", "plantedChapter": number}
                                       for number, identifier in enumerate(("A", "B", "C"), 1)]
                evidence = {"quote": "第五章的密码是七九三。", "details": "密码写在纸背。"}
                rename = {**first, "clue": "仓门徽记"}
                overlay = {**rename, **evidence, "relatedChapters": [1, 5], "mark": "三道划痕"}
                payoff = {**second, **evidence, "relatedChapters": [2, 5], "status": "paid_off"}
                final_a = {**rename, "relatedChapters": [1, 5, 6]}
                events = [(1, first), (2, second), (3, third), (5, payoff), (6, rename)]
                if paid_later:
                    own_payoff = {**rename, "status": "paid_off", "payoffChapter": 7}
                    events.append((7, own_payoff))
                    final_a.update(own_payoff, **evidence, relatedChapters=[1, 5, 6, 7])
                    overlay.update(status="paid_off", payoffChapter=7)
                if not is_overlay:
                    overlay.pop("plantedChapter")
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1,
                                        **({"overlay": True} if is_overlay else {}), "record": overlay}],
                    "foreshadowing": [final_a, {**payoff, "payoffChapter": 5},
                                    {**third, "status": "paid_off", "payoffChapter": 5}],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": [clue]}}
                                    for number, clue in events],
                }})
                earlier, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual((earlier["clue"], earlier["relatedChapters"], earlier["mark"]), ("封条", [1], "三道划痕"))
                self.assertNotIn("quote", earlier)
                self.assertNotIn("密码", earlier.get("details", ""))
                self.assertEqual(earlier["status"], "planted")
                facts = self.store.commit_chapter_facts(job, 8, {})
                rows = {row["id"]: row for row in facts["foreshadowing"]}
                self.assertEqual((rows["A"]["clue"], rows["A"]["relatedChapters"], rows["A"].get("payoffChapter")),
                                 ("仓门徽记", [1, 6, 7] if paid_later else [1, 6], 7 if paid_later else None))
                self.assertNotIn("quote", rows["A"])
                self.assertEqual((rows["B"]["quote"], rows["C"]["payoffChapter"]), (evidence["quote"], 5))
                self.assertNotIn(evidence["quote"], json.dumps(facts["factReplayBase"], ensure_ascii=False))

    def test_materialized_only_plant_does_not_move_later_journal_fields_into_its_birth(self):
        for anonymous, grounded in ((False, False), (True, False), (False, True)):
            with self.subTest(anonymous=anonymous, grounded=grounded):
                job = self.store.create_job({"totalChapters": 6})["id"]
                quote = "密码是七九三。"
                for number in (1, 2, 5):
                    self.store.save_chapter(job, number, {"content": quote if number == 1 and grounded else f"第{number}章。"})
                plant = {"id": "X", "clue": "封条", "plantedChapter": 1}
                payoff = {"clue": "封条", "status": "paid_off", "quote": quote, "details": "第五章首次揭露。",
                          "sourceChapter": 5, "updatedAtChapter": 5}
                if not anonymous:
                    payoff["id"] = "X"
                else:
                    payoff["plantedChapter"] = 1
                    payoff.pop("sourceChapter")
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 11, "factReplayBase": [],
                    "foreshadowing": [{**plant, **payoff, "payoffChapter": 5, "relatedChapters": [1, 5]}],
                    "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}}],
                }})
                early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(early.get("quote"), quote if grounded else None)
                self.assertEqual(early.get("details", ""), "")
                self.assertEqual(early["relatedChapters"], [1])
                self.assertIsNone(early.get("payoffChapter"))
                facts = self.store.commit_chapter_facts(job, 6, {})
                final, = facts["foreshadowing"]
                self.assertEqual((final["quote"], final["details"], final["payoffChapter"]), (quote, payoff["details"], 5))
                early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(early.get("quote"), quote if grounded else None)
                self.assertEqual(early.get("details", ""), "")

    def test_later_clue_writes_are_withheld_from_empty_and_full_birth_baselines(self):
        for version, copied in ((11, False), (13, False), (7, True), (8, True), (10, True), (11, True), (13, True)):
            with self.subTest(version=version, copied=copied):
                job = self.store.create_job({"totalChapters": 7})["id"]
                for number in (1, 2, 5, 6):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                first = {"id": "X", "clue": "封条", "plantedChapter": 1}
                payoff = {"clue": "封条", "plantedChapter": 1, "status": "paid_off",
                          "quote": "暗门密码是七九三。", "details": "第五章首次揭露。"}
                later = {**first, "details": "第六章的补充说明。"}
                paid = {**first, **payoff, "payoffChapter": 5, "relatedChapters": [1, 5]}
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": paid}] if copied else [],
                    "foreshadowing": [{**paid, **later, "relatedChapters": [1, 5, 6]}],
                    "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}},
                                    {"chapter": 6, "delta": {"foreshadowing": [later]}}],
                }})
                before, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertNotIn("quote", before)
                self.assertFalse(before.get("details"))
                self.assertNotEqual(before.get("status"), "paid_off")
                result = self.store.commit_chapter_facts(job, 7, {})
                after, = result["foreshadowing"]
                self.assertEqual((after["id"], after["quote"], after["details"], after["payoffChapter"]),
                                 ("X", payoff["quote"], later["details"], 5))
                after_payoff, = self.store.chapter_review_context(job, 6)["factsBefore"]["foreshadowing"]
                self.assertEqual((after_payoff["quote"], after_payoff["details"]), (payoff["quote"], payoff["details"]))

    def test_materialized_clue_without_id_does_not_leak_anonymous_payoff_fields(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        for number in (1, 2, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        plant = {"id": None, "clue": "银锁", "plantedChapter": 1, "keeper": "守庙人"}
        payoff = {"clue": "银锁", "plantedChapter": 1, "status": "paid_off",
                  "quote": "银锁刻着暗门密码。", "details": "第五章首次揭露。"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 14, "factReplayBase": [],
            "foreshadowing": [{**plant, **payoff, "payoffChapter": 5, "relatedChapters": [1, 5]}],
            "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}}],
        }})
        early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
        self.assertEqual((early["clue"], early["keeper"], early.get("quote"), early.get("details")), ("银锁", "守庙人", None, None))
        self.assertEqual(early["relatedChapters"], [1])
        final, = self.store.commit_chapter_facts(job, 6, {})["foreshadowing"]
        self.assertEqual((final["quote"], final["details"], final["payoffChapter"]), (payoff["quote"], payoff["details"], 5))

    def test_rollback_strips_an_anonymous_payoff_quote_from_every_unsupported_plant(self):
        job = self.store.create_job({"totalChapters": 7})["id"]
        for number in (1, 2, 5, 6):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        quote = "第五章才揭开暗门密码。"
        payoff = {"clue": "旧门印", "plantedChapter": 1, "status": "paid_off", "quote": quote}
        renames = [{"clue": clue, "plantedChapter": 1} for clue in ("铜锁", "银锁")]
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 19, "factReplayBase": [],
            "foreshadowing": [{**payoff, **row, "id": None, "payoffChapter": 5, "relatedChapters": [1, 5, 6]}
                            for row in renames],
            "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}},
                            {"chapter": 6, "delta": {"foreshadowing": renames}}],
        }})
        self.store.delete_uncommitted_facts(job, 2)
        result = self.store.get_canonical_facts(job)
        self.assertCountEqual([row["clue"] for row in result["foreshadowing"]], ["铜锁", "银锁"])
        for row in result["foreshadowing"]:
            self.assertNotIn("quote", row)
        for entry in result["factReplayBase"]:
            self.assertNotIn("quote", entry["record"])
        self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [1])

    def test_late_full_snapshot_separates_plant_payoff_and_observation_chapters(self):
        for grounded, paid in ((True, True), (False, True), (False, False)):
            with self.subTest(grounded=grounded, paid=paid):
                job = self.store.create_job({"totalChapters": 8})["id"]
                quote = "银锁刻着暗门密码。"
                for number in (2, 5, 6, 7):
                    self.store.save_chapter(job, number, {"content": quote if number == 5 and grounded else f"第{number}章。"})
                plant = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "planted"}
                observation = {**plant, "quote": quote, "details": "第六章观察。", "relatedChapters": [5, 6]}
                if paid:
                    observation.update(status="paid_off", payoffChapter=5)
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 15,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 6, "record": observation}],
                    "foreshadowing": [observation],
                }})
                def assert_timeline():
                    self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], [plant])
                    at_payoff, = self.store.chapter_review_context(job, 6)["factsBefore"]["foreshadowing"]
                    self.assertEqual(at_payoff["status"], "paid_off" if paid else "planted")
                    self.assertEqual(at_payoff.get("quote"), quote if grounded else None)
                    self.assertNotIn("details", at_payoff)
                    at_observation, = self.store.chapter_review_context(job, 7)["factsBefore"]["foreshadowing"]
                    self.assertEqual((at_observation["quote"], at_observation["details"]), (quote, observation["details"]))
                assert_timeline()
                self.store.commit_chapter_facts(job, 8, {})
                assert_timeline()

    def test_late_observation_keeps_the_origin_payoff_and_its_grounded_quote_at_birth(self):
        job = self.store.create_job({"totalChapters": 8})["id"]
        quote = "守庙人当场打开了银锁。"
        self.store.save_chapter(job, 1, {"content": quote})
        for number in (2, 6, 7):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off", "payoffChapter": 1, "quote": quote}
        observation = {**paid, "details": "第六章才发现的裂痕。", "relatedChapters": [1, 6]}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 16,
            "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 6, "record": observation}],
            "foreshadowing": [observation],
        }})
        for migrated in (False, True):
            if migrated:
                self.store.commit_chapter_facts(job, 8, {})
            early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
            self.assertEqual(early, paid)
            later, = self.store.chapter_review_context(job, 7)["factsBefore"]["foreshadowing"]
            self.assertEqual((later["status"], later["payoffChapter"], later["quote"], later["details"]),
                             ("paid_off", 1, quote, observation["details"]))

    def test_origin_payoff_snapshot_folds_after_the_same_chapter_planting_journal(self):
        job = self.store.create_job({"totalChapters": 8})["id"]
        quote = "守庙人当场打开了银锁。"
        born = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "planted"}
        self.store.save_chapter(job, 1, {"content": quote}, facts_delta={"foreshadowing": [born]})
        for number in (2, 6, 7):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        observation = {**born, "status": "paid_off", "payoffChapter": 1, "quote": quote, "details": "第六章观察。"}
        facts = self.store.get_canonical_facts(job)
        facts.update(factReplayVersion=17, foreshadowing=[observation],
                     factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 6, "record": observation}])
        self.store.update_job(job, {"canonicalFacts": facts})
        for migrated in (False, True):
            if migrated:
                facts = self.store.commit_chapter_facts(job, 8, {})
                supplement, = [entry for entry in facts["factReplayBase"] if entry.get("postFold")]
                self.assertEqual((supplement["chapter"], supplement["record"]["payoffChapter"]), (1, 1))
            early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
            self.assertEqual((early["status"], early["payoffChapter"], early["quote"]), ("paid_off", 1, quote))
            self.assertFalse(early.get("details"))

    def test_explicitly_reopening_a_prior_payoff_clears_the_payoff_chapter(self):
        job = self.store.create_job({"totalChapters": 4})["id"]
        paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off"}
        self.store.save_chapter(job, 1, {"content": "银锁开了。"}, facts_delta={"foreshadowing": [paid]})
        reopened = {**paid, "status": "open"}
        self.store.save_chapter(job, 2, {"content": "银锁又锁上了。"}, facts_delta={"foreshadowing": [reopened]})
        row, = self.store.get_canonical_facts(job)["foreshadowing"]
        self.assertEqual((row["status"], row["payoffChapter"]), ("open", None))

    def test_explicit_same_chapter_reopening_is_not_a_legacy_post_fold_payment(self):
        for status in ("open", "planted"):
            with self.subTest(status=status):
                job = self.store.create_job({"totalChapters": 3})["id"]
                paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off", "payoffChapter": 1}
                reopened = {**paid, "status": status, "payoffChapter": None}
                self.store.save_chapter(job, 1, {"content": "银锁打开又重新扣上。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [paid, reopened]})
                self.store.save_chapter(job, 2, {"content": "第二章。"})
                row, = self.store.get_canonical_facts(job)["foreshadowing"]
                self.assertEqual((row["status"], row["payoffChapter"]), (status, None))
                early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual((early["status"], early["payoffChapter"]), (status, None))
                self.assertEqual(self.store.get_chapter(job, 1)["verification"]["factsDelta"]["foreshadowing"][-1], reopened)

    def test_legacy_same_chapter_payment_snapshot_is_applied_after_planting_without_marker(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        planted = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "planted"}
        self.store.save_chapter(job, 1, {"content": "银锁当场打开。"}, facts_delta={"foreshadowing": [planted]})
        self.store.save_chapter(job, 2, {"content": "第二章。"})
        paid = {**planted, "status": "paid_off", "payoffChapter": 1}
        facts = self.store.get_canonical_facts(job)
        facts.update(factReplayVersion=18, foreshadowing=[paid],
                     factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 1, "record": paid}])
        self.store.update_job(job, {"canonicalFacts": facts})
        early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
        self.assertEqual((early["status"], early["payoffChapter"]), ("paid_off", 1))
        result = self.store.commit_chapter_facts(job, 3, {})
        supplement, = [entry for entry in result["factReplayBase"] if entry.get("postFold")]
        self.assertEqual((supplement["chapter"], supplement["record"]["payoffChapter"]), (1, 1))

    def test_stored_post_fold_payment_does_not_override_an_explicit_reopening(self):
        for version in (18, 19, 20):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 3})["id"]
                paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off", "payoffChapter": 1}
                reopened = {**paid, "status": "open", "payoffChapter": None}
                self.store.save_chapter(job, 1, {"content": "银锁打开又扣上。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [paid, reopened]})
                self.store.save_chapter(job, 2, {"content": "第二章。"})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=version, foreshadowing=[paid],
                             factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 1, "record": paid,
                                              "postFold": True}])
                self.store.update_job(job, {"canonicalFacts": facts})
                for migrated in (False, True):
                    if migrated:
                        result = self.store.commit_chapter_facts(job, 3, {})
                        if version < 20:
                            self.assertEqual(result["factReplayBase"], [])
                            self.assertEqual(result["foreshadowing"][0]["status"], "open")
                    early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                    self.assertEqual((early["status"], early["payoffChapter"]), ("open", None))

    def test_idless_cross_chapter_rename_with_payoff_evidence_is_stale_without_leaking(self):
        job = self.store.create_job({"totalChapters": 7})["id"]
        for number in (1, 2, 5, 6):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        payoff = {"clue": "旧门印", "plantedChapter": 1, "status": "paid_off",
                  "quote": "银锁刻着暗门密码。", "details": "第五章首次揭露。"}
        rename = {"clue": "银锁", "plantedChapter": 1}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 15, "factReplayBase": [],
            "foreshadowing": [{**payoff, **rename, "id": None, "payoffChapter": 5, "relatedChapters": [1, 5, 6]}],
            "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}},
                            {"chapter": 6, "delta": {"foreshadowing": [rename]}}],
        }})
        saved = self.store.get_canonical_facts(job)
        stale = set()
        early, = _rollback_facts(saved, 2, stale_dependents=stale)["foreshadowing"]
        self.assertEqual(stale, {1})
        self.assertNotIn("quote", early)
        self.assertNotIn("details", early)
        self.store.commit_chapter_facts(job, 7, {})
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [1, 5, 6])
        early, = _rollback_facts(self.store.get_canonical_facts(job), 2)["foreshadowing"]
        self.assertNotIn("quote", early)
        self.assertNotIn("details", early)

    def test_unqualified_anonymous_payment_marks_alias_chapters_and_scrubs_all_matching_plants(self):
        job = self.store.create_job({"totalChapters": 7})["id"]
        for number in (1, 2, 5, 6):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        payment = {"clue": "旧门印", "status": "paid_off", "quote": "暗门密码"}
        renames = [{"clue": name, "plantedChapter": 1} for name in ("铜锁", "银锁")]
        facts = {"factReplayVersion": 20, "factReplayBase": [],
                 "foreshadowing": [{**payment, **row, "payoffChapter": 5} for row in renames],
                 "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payment]}},
                                 {"chapter": 6, "delta": {"foreshadowing": renames}}]}
        self.store.update_job(job, {"canonicalFacts": facts})
        with self.assertRaises(StorageError) as blocked:
            self.store.chapter_review_context(job, 2)
        self.assertEqual(blocked.exception.details, {"staleChapters": [1]})
        self.store.commit_chapter_facts(job, 7, {})
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [1, 5, 6])
        rollback = self.store.delete_uncommitted_facts(job, 2)
        self.assertCountEqual([row["clue"] for row in rollback["foreshadowing"]], ["铜锁", "银锁"])
        for row in [*rollback["foreshadowing"], *(entry["record"] for entry in rollback["factReplayBase"])]:
            self.assertNotIn("quote", row)

    def test_superseded_post_fold_retains_independent_source_facts(self):
        for version in (18, 19, 20):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 6})["id"]
                plant = {"id": "X", "clue": "封条", "plantedChapter": 1}
                paid = {**plant, "status": "paid_off", "payoffChapter": 1}
                reopened = {**plant, "status": "open"}
                patch = {**paid, "keeper": "守庙人", "location": {"wing": "东厢"}}
                later = {**plant, "keeper": "掌柜", "location": {"wing": "北厢"}}
                self.store.save_chapter(job, 1, {"content": "守庙人在东厢封门。"},
                                        facts_delta={"foreshadowing": [paid, reopened]})
                self.store.save_chapter(job, 4, {"content": "交给北厢掌柜。"}, facts_delta={"foreshadowing": [later]})
                for n in (2, 5):
                    self.store.save_chapter(job, n, {"content": f"第{n}章。"})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=version, factReplayBase=[{
                    "kind": "foreshadowing", "key": None, "chapter": 1, "record": patch, "postFold": True}])
                self.store.update_job(job, {"canonicalFacts": facts})
                for migrated in (False, True):
                    if migrated:
                        self.store.commit_chapter_facts(job, 6, {})
                    for n, expected in ((2, patch), (5, later)):
                        row, = self.store.chapter_review_context(job, n)["factsBefore"]["foreshadowing"]
                        self.assertEqual((row["status"], row["payoffChapter"], row["keeper"], row["location"]),
                                         ("open", None, expected["keeper"], expected["location"]))

    def test_legacy_materialized_prefix_blocks_read_and_write_and_rollback_scrubs_each_later_field(self):
        job = self.store.create_job({"totalChapters": 7})["id"]
        for number in (1, 2, 5, 6):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        payoff = {"clue": "旧门印", "plantedChapter": 1, "status": "paid_off",
                  "quote": "银锁刻着暗门密码。", "details": "第五章首次揭露。"}
        rename = {"clue": "银锁", "plantedChapter": 1, "details": "第六章补充细节。"}
        self.store.update_job(job, {"canonicalFacts": {
            "factReplayVersion": 16, "factReplayBase": [],
            "foreshadowing": [{**payoff, **rename, "id": None, "payoffChapter": 5, "relatedChapters": [1, 5, 6]}],
            "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [payoff]}},
                            {"chapter": 6, "delta": {"foreshadowing": [rename]}}],
        }})
        original = self.store.get_canonical_facts(job)
        chapter = self.store.get_chapter(job, 2)
        actions = (
            ("chapter_review_context", lambda: self.store.chapter_review_context(job, 2)),
            ("downstream_snapshot", lambda: self.store.downstream_snapshot(job, 2)),
            ("commit_chapter_facts", lambda: self.store.commit_chapter_facts(job, 2, {"items": {"新证物": {}}})),
            ("save_chapter", lambda: self.store.save_chapter(job, 2, {**chapter, "content": "新正文。"},
                                                            facts_delta={"items": {"新证物": {}}})),
        )
        for name, action in actions:
            with self.subTest(entry=name), self.assertRaises(StorageError) as caught:
                action()
            self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.details),
                             (409, "FACTS_STALE", {"staleChapters": [1]}))
        self.assertEqual(self.store.get_canonical_facts(job), original)
        self.assertEqual(self.store.get_chapter(job, 2), chapter)
        after = self.store.delete_uncommitted_facts(job, 2)
        seed, = after["foreshadowing"]
        self.assertNotIn("quote", seed)
        self.assertNotIn("details", seed)
        self.assertNotIn("quote", json.dumps(after["factReplayBase"], ensure_ascii=False))
        self.assertNotIn(rename["details"], json.dumps(after["factReplayBase"], ensure_ascii=False))
        self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [1])

    def test_idless_payoff_fields_are_attributed_independently_of_shared_details(self):
        for copper_payoff, silver_payoff in ((4, 5), (5, 5), (5, None)):
            with self.subTest(copper_payoff=copper_payoff, silver_payoff=silver_payoff):
                job = self.store.create_job({"totalChapters": 7})["id"]
                for number in (1, 2, 5, 6):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                old_name = {"clue": "旧门印", "plantedChapter": 1, "status": "paid_off",
                            "quote": "银锁刻着暗门密码。", "details": "锁面有划痕。"}
                current = {"clue": "银锁", "plantedChapter": 1, "details": "第六章补充细节。"}
                copper = {"id": None, "clue": "铜锁", "plantedChapter": 1, "status": "paid_off",
                          "payoffChapter": copper_payoff, "details": old_name["details"]}
                silver = {**old_name, **current, "id": None, "relatedChapters": [1, 5, 6]}
                if silver_payoff is not None:
                    silver["payoffChapter"] = silver_payoff
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 17, "factReplayBase": [], "foreshadowing": [copper, silver],
                    "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [old_name]}},
                                    {"chapter": 6, "delta": {"foreshadowing": [current]}}],
                }})
                after = self.store.delete_uncommitted_facts(job, 2)
                rows = {row["clue"]: row for row in after["foreshadowing"]}
                self.assertEqual(set(rows), {"铜锁", "银锁"})
                self.assertNotIn("quote", rows["银锁"])
                self.assertNotIn(current["details"], json.dumps(after["factReplayBase"], ensure_ascii=False))
                self.assertNotIn(old_name["quote"], json.dumps(after["factReplayBase"], ensure_ascii=False))
                self.assertEqual(self.store.downstream_snapshot(job, 1)["staleChapters"], [1])

    def test_legacy_receipt_only_clue_blocks_all_prefix_publish_paths(self):
        for identity in ({"id": "X"}, {"id": None}, {}):
            with self.subTest(identity=identity):
                job = self.store.create_job({"totalChapters": 5})["id"]
                original = self.store.save_chapter(job, 1, {"content": "门口贴着封条。", "verification": {"passed": True}},
                                                   facts_delta={"foreshadowing": [{"id": "X", "clue": "封条"}]})
                self.store.save_chapter(job, 1, {**original, "verification": {"passed": True,
                    "factsDelta": {"foreshadowing": [{**identity, "clue": "封条"}]}}})
                chapter = self.store.save_chapter(job, 2, {"content": "守着仓门。"})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=16, foreshadowing=[], factReplayBase=[])
                facts["factHistory"][0]["delta"] = {"items": {"门闩": {}}}
                self.store.update_job(job, {"canonicalFacts": facts})
                actions = (
                    lambda: self.store.chapter_review_context(job, 2),
                    lambda: self.store.downstream_snapshot(job, 2),
                    lambda: self.store.commit_chapter_facts(job, 2, {"items": {"新证物": {}}}),
                    lambda: self.store.save_chapter(job, 2, {**chapter, "content": "修改正文。"},
                                                    facts_delta={"items": {"新证物": {}}}),
                )
                for action in actions:
                    with self.assertRaises(StorageError) as caught:
                        action()
                    self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.details),
                                     (409, "FACTS_STALE", {"staleChapters": [1]}))
                self.assertEqual(self.store.get_canonical_facts(job), facts)
                self.assertEqual(self.store.get_chapter(job, 2), chapter)

    def test_unchanged_anonymous_receipt_event_can_acquire_an_id(self):
        born = {"id": "X", "clue": "封条"}
        note = {"id": None, "clue": "封条", "quote": "门框贴着封条。"}
        assigned = {**note, "id": "X", "quote": " 门框贴着封条. "}
        self.assertEqual(_clue_receipt_disagreements([born, assigned], [born, note]), set())
        self.assertEqual(_clue_receipt_disagreements([assigned], [note]), set())
        self.assertTrue(_clue_receipt_disagreements([], [note]))

    def test_legacy_overlay_sparse_and_nested_copies_strip_only_later_writes(self):
        for shape in ("overlay", "sparse", "sparse_source", "sparse_planted", "unlinked", "full_nested", "verified_nested"):
            with self.subTest(shape=shape):
                job = self.store.create_job({"totalChapters": 6})["id"]
                first = {"id": "X", "clue": "封条", "plantedChapter": 1, "status": "planted"}
                location = {"room": "暗门密码", "marks": ["三道刻痕。", {"orientation": "向东"}]}
                padded = {"room": " 暗门密码 ", "marks": [" 三道刻痕. ", {"orientation": " 向东 "}]}
                if shape == "verified_nested":
                    first["location"] = location
                self.store.save_chapter(job, 1, {"content": "封条压住门角。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [first]})
                for number in (2, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                write = {**first, "status": "paid_off", "payoffChapter": 5, "quote": "第五章密码。", "location": location}
                copy = {"id": "X", "quote": " 第五章密码. ", "relatedChapters": [1, 5]}
                if shape in ("sparse_source", "sparse_planted", "unlinked"):
                    del copy["relatedChapters"]
                    if shape == "unlinked":
                        copy = {**first, **copy}
                    else:
                        copy["sourceChapter" if shape == "sparse_source" else "plantedChapter"] = 1
                if shape in ("full_nested", "verified_nested"):
                    copy = {**write, **copy, "location": padded}
                base = {"kind": "foreshadowing", "key": None, "chapter": 1, "record": copy}
                if shape == "overlay":
                    base["overlay"] = True
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=19, factReplayBase=[base], foreshadowing=[write])
                facts["factHistory"].append({"chapter": 5, "delta": {"foreshadowing": [write]}})
                self.store.update_job(job, {"canonicalFacts": facts})
                for migrated in (False, True):
                    if migrated:
                        migrated_facts = self.store.commit_chapter_facts(job, 6, {})
                    early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                    self.assertNotIn("quote", early)
                    self.assertEqual(early.get("location"), location if shape == "verified_nested" else None)
                if shape in ("overlay", "sparse", "sparse_source", "sparse_planted"):
                    self.assertEqual(migrated_facts["factReplayBase"], [])
                self.assertEqual(migrated_facts["foreshadowing"][0]["quote"], write["quote"])

    def test_legacy_nested_write_scrubs_only_shared_paths_and_keeps_source_text(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        first = {"id": "X", "clue": "封条", "plantedChapter": 1}
        self.store.save_chapter(job, 1, {"content": "祠堂门楣刻着「向东」。", "verification": {"passed": True}},
                                facts_delta={"foreshadowing": [first]})
        for number in (2, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        write = {**first, "location": {"inside": {"room": "密码", "sign": "向东"}}}
        copy = {**first, "location": {"site": "祠堂", "inside": {"room": " 密码 ", "sign": "向东"}}}
        facts = self.store.get_canonical_facts(job)
        facts.update(factReplayVersion=19, factReplayBase=[
            {"kind": "foreshadowing", "key": None, "chapter": 1, "record": copy}
        ], foreshadowing=[write])
        facts["factHistory"].append({"chapter": 5, "delta": {"foreshadowing": [write]}})
        self.store.update_job(job, {"canonicalFacts": facts})
        for migrated in (False, True):
            if migrated:
                self.store.commit_chapter_facts(job, 6, {})
            early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
            self.assertEqual(early["location"], {"site": "祠堂", "inside": {"sign": "向东"}})
        self.assertEqual(self.store.get_canonical_facts(job)["foreshadowing"][0]["location"], write["location"])

    def test_clue_value_normalization_preserves_nested_types_and_list_order(self):
        self.assertTrue(_same_clue_value({"marks": [{"label": " 符号. "}, True]}, {"marks": [{"label": "符号。"}, True]}))
        self.assertFalse(_same_clue_value({"marks": [True]}, {"marks": [1]}))
        self.assertFalse(_same_clue_value(["先", "后"], ["后", "先"]))
        self.assertFalse(_same_clue_value({"field": None}, {}))

    def test_full_birth_copy_uses_ordered_multi_event_receipt_and_nested_list_paths(self):
        for multiple in (False, True):
            with self.subTest(multiple=multiple):
                job = self.store.create_job({"totalChapters": 6})["id"]
                first = {"id": "X", "clue": "封条", "plantedChapter": 1, "details": "旧记号"}
                supplement = {"id": "X", "clue": "封条", "keeper": "守庙人", "details": ""}
                self.store.save_chapter(job, 1, {"content": "封条压住门角。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [first, supplement]})
                for n in (2, 5):
                    self.store.save_chapter(job, n, {"content": f"第{n}章。"})
                floor = {"floor": "一楼", "site": "祠堂", "room": " 密码 "}
                floors = [floor]
                written = [{"room": "密码"}]
                if multiple:
                    floors.append({"floor": "二楼", "site": "佛堂", "room": " 密码 "})
                    written[0]["floor"] = "一楼"
                copy = {**first, "quote": "第五章密码", "location": {"floors": floors}}
                write = {**copy, "location": {"floors": written}}
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=20, factReplayBase=[{
                    "kind": "foreshadowing", "key": None, "chapter": 1, "record": copy}], foreshadowing=[write])
                facts["factHistory"].append({"chapter": 5, "delta": {"foreshadowing": [write]}})
                self.store.update_job(job, {"canonicalFacts": facts})
                for migrated in (False, True):
                    if migrated:
                        self.store.commit_chapter_facts(job, 6, {})
                    row, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                    self.assertNotIn("quote", row)
                    self.assertEqual((row["keeper"], row["details"]), ("守庙人", ""))
                    retained = row["location"]["floors"]
                    self.assertEqual(retained[0]["site"], "祠堂")
                    self.assertNotIn("room", retained[0])
                    if multiple:
                        self.assertEqual(retained[1:], floors[1:])
                    else:
                        self.assertEqual(retained[0]["floor"], "一楼")

    def test_list_contributions_match_unique_paths_and_protect_receipt_and_fallback_values(self):
        seed = [{"id": "A", "site": "祠堂", "lock": {"room": " 甲 ", "keeper": "龙"}},
                {"id": "B", "site": "东门", "lock": {"room": "乙", "keeper": "龙"}}]
        writes = [{"id": "B", "lock": {"room": "乙"}}, {"lock": {"room": "甲"}}]
        receipt = [{"id": "B", "lock": {"room": " 乙 "}}]
        fallback = [{"id": "A", "lock": {"room": "原值"}}]
        result = _strip_clue_field_value(seed, writes, "", receipt, fallback=fallback)
        self.assertEqual(result, [{**seed[0], "lock": {"room": "原值", "keeper": "龙"}}, seed[1]])
        for ambiguous in ([{"lock": {"keeper": "龙"}}], [{"id": "C", "lock": {"room": "甲"}}]):
            self.assertEqual(_strip_clue_field_value(seed, ambiguous, "", {}), seed)
        self.assertEqual(_strip_clue_field_value([{"room": "甲"}], [{"room": "甲"}], "", {}, fallback=None), None)

    def test_successive_list_writes_keep_floor_identity_and_remove_empty_floors(self):
        for shape in ("complete", "v21_partial"):
            with self.subTest(shape=shape):
                job = self.store.create_job({"totalChapters": 8})["id"]
                plant = {"clue": "封条", "id": "X", "plantedChapter": 1}
                self.store.save_chapter(job, 1, {"content": "祠堂有封条。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [plant]})
                self.store.save_chapter(job, 2, {"content": "门关着。"})
                second = {"floor": "二楼", "site": "佛堂", "room": "密码5"}
                floors = [{"floor": "一楼", "site": "祠堂", "room": "密码5", "note": "秘密6"}, second,
                          {"floor": "三楼", "room": "密码5"}]
                if shape == "v21_partial":
                    floors = [{"site": "祠堂", "note": "秘密6"}, second]
                for n, written in ((5, [{"floor": "一楼", "room": "密码5"}, {"floor": "三楼", "room": "密码5"}]),
                                   (6, [{"floor": "一楼", "note": "秘密6"}])):
                    self.store.save_chapter(job, n, {"content": f"第{n}章。"}, facts_delta={"foreshadowing": [
                        {**plant, "location": {"floors": written}}]})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=21, factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 1,
                             "record": {**plant, "location": {"floors": floors}}}])
                self.store.update_job(job, {"canonicalFacts": facts})
                expected = [{"floor": "一楼", "site": "祠堂"}, second]
                before = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(before[0]["location"]["floors"], expected)
                migrated = self.store.commit_chapter_facts(job, 7, {})
                self.assertEqual(migrated["factReplayVersion"], 25)
                baseline, = [e["record"]["location"]["floors"] for e in migrated["factReplayBase"] if e["chapter"] == 1]
                self.assertEqual(baseline, expected)
                self.store.update_job(job, {"canonicalFacts": {**migrated, "factReplayVersion": 21}})
                self.assertEqual(self.store.commit_chapter_facts(job, 8, {})["factReplayBase"], migrated["factReplayBase"])
                self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], before)

    def test_list_selector_survives_when_supported_by_source_body_or_receipt(self):
        first = {"floor": "一楼", "room": "密码5"}
        second = {"floor": "二楼", "site": "佛堂"}
        for body, receipt, retained in (("封条在一楼。", [], True), ("", [{"floor": "一楼"}], True),
                                        ("", [{"floor": "二楼"}], False)):
            with self.subTest(body=body, receipt=receipt):
                result = _strip_clue_field_value([first, second], [first], body, receipt)
                self.assertEqual(result, [{"floor": "一楼"}, second] if retained else [second])

    def test_migration_strips_unique_payload_when_all_floor_selectors_are_missing(self):
        floors = [{"site": "祠堂", "note": "秘密6"}, {"site": "佛堂"}]
        note = {"floor": "一楼", "note": "秘密6"}
        ambiguous = [floors[0], {**floors[1], "note": "秘密6"}]
        self.assertEqual(_strip_clue_field_value(ambiguous, [note], "", []), ambiguous)
        for version in (21, 22):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 7})["id"]
                plant = {"id": "X", "clue": "封条", "plantedChapter": 1}
                self.store.save_chapter(job, 1, {"content": "祠堂有封条。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [plant]})
                self.store.save_chapter(job, 2, {"content": "门关着。"})
                passwords = [{"floor": "一楼", "room": "密码5"}, {"floor": "二楼", "room": "密码5"}]
                for n, written in ((5, passwords), (6, [note])):
                    self.store.save_chapter(job, n, {"content": f"第{n}章。"}, facts_delta={"foreshadowing": [
                        {**plant, "location": {"floors": written}}]})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=version, factReplayBase=[{"kind": "foreshadowing", "key": None,
                             "chapter": 1, "record": {**plant, "location": {"floors": floors}}}])
                self.store.update_job(job, {"canonicalFacts": facts})
                expected = [{"site": "祠堂"}, {"site": "佛堂"}]
                before, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(before["location"]["floors"], expected)
                migrated = self.store.commit_chapter_facts(job, 7, {})
                self.assertEqual(migrated["factReplayVersion"], 25)
                baseline, = [e["record"] for e in migrated["factReplayBase"] if e["chapter"] == 1]
                self.assertEqual(baseline["location"]["floors"], expected)
                self.assertEqual(migrated["foreshadowing"][0]["location"]["floors"], [note])

    def test_migration_remembers_floor_identity_between_chapter_writes(self):
        plant = {"id": "X", "clue": "封条", "plantedChapter": 1}
        for version, addressed, same_floor in product((21, 22, 23, 24), (True, False), (True, False)):
            with self.subTest(version=version, addressed=addressed, same_floor=same_floor):
                job = self.store.create_job({"totalChapters": 7})["id"]
                self.store.save_chapter(job, 1, {"content": "祠堂有封条。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [plant]})
                self.store.save_chapter(job, 2, {"content": "门关着。"})
                note = "秘密6" if same_floor else "旧注"
                floors = [{"site": "祠堂"}, {"site": "佛堂"}]
                if addressed:
                    for floor, label in zip(floors, ("一楼", "二楼")):
                        floor["floor"] = label
                expected = [row.copy() for row in floors]
                floors[0].update(room="密码5", note=note)
                if same_floor:
                    floors[1]["note"] = expected[1]["note"] = note
                else:
                    expected[0]["note"] = note
                for chapter, patch in ((5, {"floor": "一楼", "room": "密码5"}),
                                       (6, {"floor": "一楼" if same_floor else "二楼", "note": note})):
                    self.store.save_chapter(job, chapter, {"content": f"第{chapter}章。"},
                                            facts_delta={"foreshadowing": [{**plant, "location": {"floors": [patch]}}]})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=version, factReplayBase=[{"kind": "foreshadowing", "key": None,
                             "chapter": 1, "record": {**plant, "location": {"floors": floors}}}])
                self.store.update_job(job, {"canonicalFacts": facts})
                before, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(before["location"]["floors"], expected)
                migrated = self.store.commit_chapter_facts(job, 7, {})
                baseline, = [e["record"] for e in migrated["factReplayBase"] if e["chapter"] == 1]
                self.assertEqual(baseline["location"]["floors"], expected)
                self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], [before])

    def test_contribution_selectors_follow_compaction_of_outer_and_inner_lists(self):
        floors = [{"mark": "刮痕"}, {"site": "祠堂", "room": "密码5", "note": "秘密6"}, {"site": "佛堂", "note": "秘密6"}]
        seed = {"buildings": [{"mark": "裂缝"}, {"name": "旧宅", "floors": floors}]}
        first = {"buildings": [{"mark": "裂缝"}, {"name": "旧宅", "floors": [
            {"floor": "地下", "mark": "刮痕"}, {"floor": "一楼", "room": "密码5"}]}]}
        later = {"buildings": [{"name": "旧宅", "floors": [{"floor": "一楼", "note": "秘密6"}]}]}
        result = _strip_clue_contributions(seed, {}, [(5, first), (6, later)])
        self.assertEqual(result, {"buildings": [{"name": "旧宅", "floors": [{"site": "祠堂"}, floors[2]]}]})

    def test_legacy_floor_receipt_takes_precedence_over_later_matching_note(self):
        plant = {"id": "X", "clue": "封条", "plantedChapter": 1}
        floors = [{"site": "佛堂", "note": "暗号"}, {"site": "祠堂"}]
        receipt = {**plant, "location": {"floors": [{"floor": "二楼", **floors[0]}]}}
        later = {**plant, "location": {"floors": [{"floor": "一楼", "note": "暗号"}]}}
        for version in (None, 10):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 7})["id"]
                self.store.save_chapter(job, 1, {"content": "发现封条。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [receipt]})
                self.store.save_chapter(job, 2, {"content": "第二章。"})
                self.store.save_chapter(job, 6, {"content": "发现暗号。"}, facts_delta={"foreshadowing": [later]})
                facts = self.store.get_canonical_facts(job)
                # The old book retains the verified birth receipt and a baseline, but only the later journal entry.
                facts["factHistory"] = [e for e in facts["factHistory"] if e["chapter"] == 6]
                facts["factReplayBase"] = [{"kind": "foreshadowing", "key": None, "chapter": 1,
                                            "record": {**plant, "location": {"floors": floors}}}]
                if version is None:
                    del facts["factReplayVersion"]
                else:
                    facts["factReplayVersion"] = version
                self.store.update_job(job, {"canonicalFacts": facts})
                before, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual(before["location"]["floors"], floors)
                migrated = self.store.commit_chapter_facts(job, 7, {})
                self.assertEqual(migrated["factReplayVersion"], 25)
                baseline, = [e["record"] for e in migrated["factReplayBase"] if e["chapter"] == 1 and not e.get("overlay")]
                self.assertEqual(baseline["location"]["floors"], floors)
                self.assertEqual(migrated["foreshadowing"][0]["location"], later["location"])

    def test_clean_paid_off_baseline_keeps_its_own_fields_when_later_journal_repeats_them(self):
        for version, linked in ((7, False), (11, False), (14, False), (15, True)):
            with self.subTest(version=version, linked=linked):
                job = self.store.create_job({"totalChapters": 6})["id"]
                paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off", "payoffChapter": 1,
                        "keeper": "守庙人", "details": "第一章详情", "quote": "银锁只在月下弹开。"}
                for number in (1, 2, 5):
                    text = "".join(paid[field] for field in ("keeper", "details", "quote")) if number == 1 else f"第{number}章。"
                    self.store.save_chapter(job, number, {"content": text})
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": version,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1,
                                        "record": {**paid, "relatedChapters": [1, 5]} if linked else paid}],
                    "foreshadowing": [{**paid, "relatedChapters": [1, 5]}],
                    "factHistory": [{"chapter": 5, "delta": {"foreshadowing": [paid]}}],
                }})
                early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                expected = {**paid, "relatedChapters": [1]} if linked else paid
                self.assertEqual(early, expected)
                self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual(self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"], [expected])

    def test_later_confirmed_payoff_keeps_grounded_source_fields_but_not_a_new_quote(self):
        for source in ("verified", "no_evidence"):
            with self.subTest(source=source):
                job = self.store.create_job({"totalChapters": 6})["id"]
                paid = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "paid_off", "payoffChapter": 1,
                        "keeper": "守庙人", "details": "旧锁只开过一次。"}
                later = {**paid, "quote": "银锁背面的密码是七九三。"}
                if source == "verified":
                    self.store.save_chapter(job, 1, {"content": "守庙人打开银锁。", "verification": {"passed": True}},
                                            facts_delta={"foreshadowing": [paid]})
                for number in (2, 5):
                    self.store.save_chapter(job, number, {"content": f"第{number}章。"})
                facts = self.store.get_canonical_facts(job)
                facts.update(factReplayVersion=16, factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 1,
                                                                    "record": {**later, "quote": f" {later['quote'].rstrip('。')}. ",
                                                                               "relatedChapters": [1, 5]}}],
                             foreshadowing=[{**later, "quote": f" {later['quote']} "}])
                facts["factHistory"].append({"chapter": 5, "delta": {"foreshadowing": [later]}})
                self.store.update_job(job, {"canonicalFacts": facts})
                early, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual((early["status"], early["payoffChapter"], early["keeper"], early["details"]),
                                 ("paid_off", 1, paid["keeper"], paid["details"]))
                self.assertNotIn("quote", early)
                result = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual(result["foreshadowing"][0]["quote"], later["quote"])
                self.assertNotIn("quote", self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"][0])

    def test_source_body_and_verified_receipt_protect_independent_plant_fields(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        first = {"id": "X", "clue": "银锁", "plantedChapter": 1, "status": "planted", "details": "第一章细节"}
        self.store.save_chapter(job, 1, {"content": "守庙人拎起银锁。", "verification": {"passed": True}},
                                facts_delta={"foreshadowing": [first]})
        for number in (2, 5):
            self.store.save_chapter(job, number, {"content": f"第{number}章。"})
        payoff = {**first, "status": "paid_off", "payoffChapter": 5, "keeper": "守庙人", "quote": "第五章新写入密码。"}
        facts = self.store.get_canonical_facts(job)
        facts.update(factReplayVersion=15, factReplayBase=[{"kind": "foreshadowing", "key": None, "chapter": 1,
                                                            "record": {**payoff, "relatedChapters": [1, 5]}}],
                     foreshadowing=[payoff])
        facts["factHistory"][0]["delta"]["foreshadowing"][0].pop("details")
        facts["factHistory"].append({"chapter": 5, "delta": {"foreshadowing": [payoff]}})
        self.store.update_job(job, {"canonicalFacts": facts})
        stale = set()
        early, = _rollback_facts(facts, 2, chapters=self.store.get_chapters(job), stale_dependents=stale)["foreshadowing"]
        self.assertEqual(stale, {1})
        self.assertEqual((early["keeper"], early["details"]), (payoff["keeper"], first["details"]))
        self.assertNotIn("quote", early)

    def test_modern_automatic_births_are_not_merged_using_global_legacy_slots(self):
        for version, missing_birth in ((11, False), (12, False), (13, False), (13, True)):
            with self.subTest(version=version, missing_birth=missing_birth):
                job = self.store.create_job({"totalChapters": 6})["id"]
                self.store.save_chapter(job, 1, {"content": "木匣。"},
                                        facts_delta={"foreshadowing": [{"clue": "木匣"}]})
                self.store.save_chapter(job, 2, {"content": "铜钥匙和银钥匙。"}, facts_delta={
                    "foreshadowing": [{"clue": "铜钥匙"}, {"clue": "银钥匙", "plantedChapter": 2, "status": "reinforced"}],
                })
                self.store.save_chapter(job, 5, {"content": "银钥匙打开了门。"}, facts_delta={
                    "foreshadowing": [{"id": "fs_2_2", "clue": "银钥匙", "status": "paid_off"}],
                })
                facts = self.store.get_canonical_facts(job)
                facts["factReplayVersion"] = version
                if missing_birth:
                    facts["factHistory"][1]["delta"]["foreshadowing"].pop()
                self.store.update_job(job, {"canonicalFacts": facts})
                result = self.store.commit_chapter_facts(job, 6, {})
                self.assertEqual(result["factHistory"][1]["delta"]["foreshadowing"][0]["id"], "fs_2_1")
                self.assertEqual({row["id"] for row in result["foreshadowing"]}, {"fs_1_1", "fs_2_1", "fs_2_2"})
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [2, 5] if missing_birth else [])

    def test_migration_retains_split_automatic_ids_and_marks_only_affected_chapters(self):
        for mode in ("expected_slot", "wrong_slot", "multiple", "unlogged", "fields", "payoff_copy", "copy_without_birth"):
            with self.subTest(mode=mode):
                job = self.store.create_job({"totalChapters": 7})["id"]
                quote = "守庙人把旧门印交给姚青。"
                for number in (1, 2, 5, 6):
                    self.store.save_chapter(job, number, {"content": quote if number == 2 and mode == "fields" else f"第{number}章。"})
                first = {"id": "X", "clue": "木匣", "plantedChapter": 1}
                orphan = "fs_2_4" if mode == "wrong_slot" else "fs_2_2"
                later = {"id": orphan, "clue": "新门印", "status": "paid_off", "plantedChapter": 2}
                update = {"id": orphan, "clue": "终局门印", "status": "reinforced", "plantedChapter": 2}
                broken = [{"id": "fs_2_3", "clue": "旧门印"}]
                if mode == "multiple":
                    broken = [{"id": "fs_2_6", "clue": "旧门印"}, {"id": "fs_2_7", "clue": "另一个印"}]
                elif mode in ("unlogged", "copy_without_birth"):
                    broken = []
                history = [{"chapter": 5, "delta": {"foreshadowing": [later]}},
                           {"chapter": 6, "delta": {"foreshadowing": [update]}}]
                if broken:
                    history.insert(0, {"chapter": 2, "delta": {"foreshadowing": broken}})
                baseline = [{"kind": "foreshadowing", "key": None, "chapter": 1, "record": first}]
                materialized = [{**row, "plantedChapter": 2} for row in broken]
                if mode == "fields":
                    materialized[0]["keeper"] = "守庙人"
                    later.update(keeper="总管", quote="总管举起新的门印。")
                    history.pop()
                    baseline.append({"kind": "foreshadowing", "key": None, "chapter": 2, "overlay": True,
                                     "record": {**broken[0], "plantedChapter": 2, "quote": quote}})
                if mode in ("payoff_copy", "copy_without_birth"):
                    later["quote"] = "暗门密码是七九三。"
                    baseline.append({"kind": "foreshadowing", "key": None, "chapter": 2,
                                     "record": {**later, "payoffChapter": 5}})
                    history[-2]["delta"]["foreshadowing"] = [{key: value for key, value in later.items() if key != "id"}]
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 13 if mode in ("fields", "payoff_copy", "copy_without_birth") else 11,
                    "factReplayBase": baseline,
                    "foreshadowing": [first, *materialized,
                                    {**later, **(update if mode != "fields" else {}), "payoffChapter": 5}],
                    "factHistory": history,
                }})
                old = self.store.get_canonical_facts(job)
                before = json.dumps(old, sort_keys=True)
                affected = set() if mode == "unlogged" else ({2, 5} if mode == "fields" else {2, 5, 6})
                self.assertEqual(_audit_legacy_clue_ids(old), affected)
                self.assertEqual(json.dumps(old, sort_keys=True), before)
                facts = self.store.commit_chapter_facts(job, 7, {})
                self.assertEqual(facts["factReplayVersion"], 25)
                rows = {row["id"]: row for row in facts["foreshadowing"]}
                self.assertEqual(set(rows), {"X", orphan, *(row["id"] for row in broken)})
                self.assertEqual(rows[orphan]["payoffChapter"], 5)
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], sorted(affected))
                if broken:
                    self.assertEqual(facts["factHistory"][0]["delta"]["foreshadowing"], broken)
                if mode == "fields":
                    self.assertEqual((rows["fs_2_3"]["keeper"], rows["fs_2_3"]["quote"]), ("守庙人", quote))
                    self.assertEqual((rows[orphan]["keeper"], rows[orphan]["quote"]), (later["keeper"], later["quote"]))
                    early = {row["id"]: row for row in _rollback_facts(facts, 3)["foreshadowing"]}
                    self.assertEqual((early["fs_2_3"]["clue"], early["fs_2_3"]["keeper"], early["fs_2_3"]["quote"]),
                                     ("旧门印", "守庙人", quote))

    def test_automatic_clue_audit_leaves_both_keys_and_verified_chapter_receipts_intact(self):
        cases = [(version, False) for version in (11, 12, 13, 14)]
        cases.extend((version, True) for version in (8, 11, 12, 13, 14, 15))
        for version, anonymous in cases:
            with self.subTest(version=version, anonymous=anonymous):
                job = self.store.create_job({"totalChapters": 6})["id"]
                self.store.save_chapter(job, 1, {"content": "木匣。"}, facts_delta={"foreshadowing": [{"clue": "木匣"}]})
                silver = {"id": "fs_2_2", "clue": "银钥匙", "plantedChapter": 2}
                copper = {"id": "fs_2_3", "clue": "铜钥匙", "plantedChapter": 2}
                delta = {"foreshadowing": [silver, copper]}
                self.store.save_chapter(job, 2, {"content": "两把钥匙。", "status": "verified",
                                                "verification": {"passed": True}}, facts_delta=delta)
                self.store.save_chapter(job, 5, {"content": "银钥匙开锁。", "status": "verified",
                                                "verification": {"passed": True}}, facts_delta={
                    "foreshadowing": [{**silver, "status": "paid_off"}],
                })
                original_verifications = {number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)}
                facts = self.store.get_canonical_facts(job)
                facts["factReplayVersion"] = version
                facts["factHistory"][1]["delta"]["foreshadowing"] = (
                    [{"clue": copper["clue"], "plantedChapter": 2}] if anonymous else [copper]
                )
                self.store.update_job(job, {"canonicalFacts": facts})
                if version == 15 and anonymous:
                    chapter = self.store.get_chapter(job, 2)
                    self.assertEqual(_audit_legacy_clue_ids(facts, chapters=[chapter]), {2, 5})
                    for suspect in ({"factsStale": True}, {"status": "needs_review"}, {"content": "正文已更改。"}):
                        self.assertEqual(_audit_legacy_clue_ids(facts, chapters=[{**chapter, **suspect}]), set())
                with self.assertRaises(StorageError) as caught:
                    self.store.downstream_snapshot(job, 5)
                self.assertEqual(caught.exception.code, "FACTS_STALE")
                migrated = self.store.commit_chapter_facts(job, 8, {})
                self.assertEqual({row["id"]: row["clue"] for row in migrated["foreshadowing"]},
                                 {"fs_1_1": "木匣", "fs_2_2": "银钥匙", "fs_2_3": "铜钥匙"})
                self.assertEqual(migrated["factHistory"][1]["delta"]["foreshadowing"], [copper])
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [2, 5])
                self.assertEqual({number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)},
                                 original_verifications)
                self.assertEqual(original_verifications[2]["factsDelta"], delta)

    def test_receipt_audit_detects_swapped_same_name_ids_and_missing_birth(self):
        for version in (14, 16):
            with self.subTest(version=version):
                job = self.store.create_job({"totalChapters": 8})["id"]
                self.store.save_chapter(job, 1, {"content": "木匣。"}, facts_delta={"foreshadowing": [{"clue": "木匣"}]})
                red = {"id": "fs_2_2", "clue": "封条", "plantedChapter": 2,
                       "quote": "红色封条压住门角。", "details": "红色"}
                blue = {**red, "id": "fs_2_3", "quote": "蓝色封条压住门角。", "details": "蓝色"}
                key = {"id": "fs_2_4", "clue": "铜钥匙", "plantedChapter": 2}
                receipt = {"foreshadowing": [red, blue, key]}
                self.store.save_chapter(job, 2, {"content": red["quote"] + blue["quote"] + "门边放着铜钥匙。",
                                                "status": "verified", "verification": {"passed": True}},
                                        facts_delta=receipt)
                self.store.save_chapter(job, 5, {"content": "红色封条揭开了。", "status": "verified",
                                                "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [{**red, "status": "paid_off"}]})
                before = {number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)}
                facts = self.store.get_canonical_facts(job)
                facts["factReplayVersion"] = version
                bad_rows = [{**red, "id": blue["id"]}, {**blue, "id": red["id"]},
                            {field: value for field, value in key.items() if field != "id"}]
                facts["factHistory"][1]["delta"]["foreshadowing"] = bad_rows
                self.store.update_job(job, {"canonicalFacts": facts})
                self.assertEqual(_audit_legacy_clue_ids(facts, chapters=self.store.get_chapters(job)), {2, 5})
                result = self.store.commit_chapter_facts(job, 8, {})
                self.assertEqual(result["factReplayVersion"], 25)
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], [2, 5])
                self.assertEqual({number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)}, before)
                self.assertEqual(before[2]["factsDelta"], receipt)

    def test_receipt_audit_matches_full_ordered_event_sequences_per_id(self):
        for change in ("sequence", "count", "field", "combined", "normalized", "cleared"):
            with self.subTest(change=change):
                job = self.store.create_job({"totalChapters": 8})["id"]
                self.store.save_chapter(job, 1, {"content": "木匣。"})
                seal = {"id": "fs_2_2", "clue": "封条", "quote": "封条压住门角。",
                        "keeper": "门房", "location": {"room": "门口"}}
                moved = {**seal, "keeper": "掌柜", "location": {"room": "房间"}}
                if change == "cleared":
                    moved = {**seal, "keeper": "", "location": "", "extra": None,
                             "owners": [], "evidence": {}}
                bronze = {"id": "fs_2_3", "clue": "铜钥匙"}
                silver = {"id": "fs_2_4", "clue": "银钥匙"}
                delta = {"foreshadowing": [seal, moved, bronze, silver]}
                self.store.save_chapter(job, 2, {"content": "封条压住门角。房间里有两把钥匙。",
                                                "verification": {"passed": True}}, facts_delta=delta)
                self.store.save_chapter(job, 5, {"content": "封条揭开。", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [{**moved, "status": "paid_off"}]})
                receipts = {number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)}
                facts = self.store.get_canonical_facts(job)
                facts["factReplayVersion"] = 18
                rows = facts["factHistory"][0]["delta"]["foreshadowing"]
                if change in ("sequence", "combined"):
                    rows[0], rows[1] = rows[1], rows[0]
                if change == "combined":
                    rows[3]["plantedChapter"] = 2
                if change == "count":
                    rows.insert(1, rows[0].copy())
                if change == "field":
                    rows[0]["location"]["room"] = "别处"
                if change == "normalized":
                    rows[0]["quote"] = " 封条压住门角. "
                if change == "cleared":
                    for field in ("keeper", "location", "extra", "owners", "evidence"):
                        del rows[1][field]
                        self.assertEqual(_clue_receipt_disagreements([rows[1]], [moved]), {seal["id"], None})
                        rows[1][field] = moved[field]
                    for field in ("keeper", "location", "extra", "owners", "evidence"):
                        del rows[1][field]
                self.store.update_job(job, {"canonicalFacts": facts})
                expected = set() if change == "normalized" else {2, 5}
                self.assertEqual(_audit_legacy_clue_ids(facts, chapters=self.store.get_chapters(job)), expected)
                self.store.commit_chapter_facts(job, 8, {})
                self.assertEqual(self.store.downstream_snapshot(job, 2)["staleChapters"], sorted(expected))
                if expected:
                    self.assertEqual({number: self.store.get_chapter(job, number)["verification"] for number in (2, 5)}, receipts)

    def test_legacy_shared_quote_preserves_independent_evidence_and_uses_the_active_name(self):
        for rename_chapter, rename_first in ((4, True), (5, True), (5, False), (None, False)):
            with self.subTest(rename_chapter=rename_chapter, rename_first=rename_first):
                job = self.store.create_job({"totalChapters": 6})["id"]
                quote = "封条下刻着七九三。"
                for number in (1, 2, 4, 5):
                    self.store.save_chapter(job, number, {"content": quote if number == 1 else f"第{number}章。"})
                first = {"id": "A", "clue": "封条", "plantedChapter": 1}
                second = {"id": "B", "clue": "封条", "plantedChapter": 2}
                evidence = {"quote": quote, "details": "三道刻痕"}
                overlay = {**first, **evidence, "relatedChapters": [1, 5]}
                current_a = {**first, "clue": "仓门徽记" if rename_chapter else "封条"}
                payoff = {**second, **evidence, "status": "paid_off", "payoffChapter": 5}
                events = [(1, [first]), (2, [second])]
                if rename_chapter == 4:
                    events.append((4, [current_a]))
                own_update = {**current_a, "details": "掌柜换了锁"}
                events.append((5, [own_update, payoff] if rename_first else [payoff, own_update]))
                self.store.update_job(job, {"canonicalFacts": {
                    "factReplayVersion": 11,
                    "factReplayBase": [{"kind": "foreshadowing", "key": None, "chapter": 1,
                                        "overlay": True, "record": overlay}],
                    "foreshadowing": [{**current_a, "quote": quote, "relatedChapters": [1, 5]}, payoff],
                    "factHistory": [{"chapter": number, "delta": {"foreshadowing": rows}} for number, rows in events],
                }})
                earlier, = self.store.chapter_review_context(job, 2)["factsBefore"]["foreshadowing"]
                self.assertEqual((earlier["clue"], earlier["quote"]), ("封条", quote))
                self.assertEqual(earlier["details"], evidence["details"] if rename_first else "")
                moved = self.store.commit_chapter_facts(job, 6, {})
                rows = {row["id"]: row for row in moved["foreshadowing"]}
                self.assertEqual((rows["A"]["clue"], rows["A"]["quote"], rows["A"]["details"]),
                                 (current_a["clue"], quote, "掌柜换了锁"))

    def test_rollback_marks_legacy_ambiguous_payoff_chapter_stale(self):
        job = self.store.create_job({"totalChapters": 6})["id"]
        plants = [{"id": identity, "clue": "封条", "plantedChapter": n} for n, identity in ((1, "A"), (2, "B"))]
        for plant in plants:
            self.store.save_chapter(job, plant["plantedChapter"], {"content": "发现封条。"},
                                    facts_delta={"foreshadowing": [plant]})
        delta = {"foreshadowing": [{"clue": "封条", "status": "paid_off"}]}
        self.store.save_chapter(job, 5, {"content": "回收封条。", "verification": {"passed": True, "factsDelta": delta}})
        self.store.update_job(job, lambda current: {"canonicalFacts": {**current["canonicalFacts"], "factHistory": [
            *current["canonicalFacts"]["factHistory"], {"chapter": 5, "delta": delta},
        ]}})
        self.assertFalse(self.store.get_chapter(job, 5).get("factsStale"))
        stage = self.store.delete_uncommitted_facts(job, 6, preserve_committed=True)
        self.assertEqual(stage["factHistory"][-1]["delta"], {"foreshadowing": []})
        self.assertTrue(self.store.get_chapter(job, 5)["factsStale"])
        self.assertTrue(self.store.get_job_record(job)["chapterIndex"]["5"]["factsStale"])
        self.assertNotIn("factsDelta", self.store.get_chapter(job, 5)["verification"])
        self.assertEqual(self.store.downstream_snapshot(job, 5)["staleChapters"], [5])

    def test_explicit_same_chapter_plant_and_payoff_is_distinct_from_ambiguous_updates(self):
        for update in ({"id": "C", "plantedChapter": 5, "payoffChapter": 5, "status": "paid_off"},
                       {"status": "reinforced"}, {"status": "abandoned"}):
            with self.subTest(update=update):
                job = self.store.create_job({"totalChapters": 5})["id"]
                for n, identity in ((1, "A"), (2, "B")):
                    self.store.save_chapter(job, n, {"content": "封条在这里。"}, facts_delta={"foreshadowing": [
                        {"id": identity, "clue": "封条", "plantedChapter": n},
                    ]})
                clue = {**update, "clue": "封条"}
                fifth = self.store.save_chapter(job, 5, {"content": "封条的来源已核对。"}, facts_delta={"foreshadowing": [clue]})
                facts = self.store.get_canonical_facts(job)
                states = {row["id"]: (row["status"], row.get("payoffChapter")) for row in facts["foreshadowing"]}
                expected = {"A": ("planted", None), "B": ("planted", None)}
                if "id" in update:
                    expected["C"] = ("paid_off", 5)
                self.assertEqual(states, expected)
                self.assertEqual(bool(fifth.get("factsStale")), "id" not in update)
                self.assertEqual(facts["factHistory"][-1]["delta"]["foreshadowing"], [clue] if "id" in update else [])

    def test_batch_title_edit_preserves_synchronized_verification_after_cross_chapter_cleanup(self):
        job = self.store.create_job({"totalChapters": 5})["id"]
        for number in range(1, 6):
            self.store.save_chapter(job, number, {"title": f"旧标题{number}", "content": f"正文{number}",
                                                  "verification": {"passed": True}}, facts_delta={})
        second = self.store.get_chapter(job, 2)
        self.store.save_chapter(job, 2, second, facts_delta={"foreshadowing": [
            {"clue": "封条", "id": "B", "plantedChapter": 2, "status": "paid_off", "payoffChapter": 5, "relatedChapters": [2, 5]},
        ]})
        self.assertEqual(self.store.get_chapter(job, 2)["verification"]["factsDelta"]["foreshadowing"][0]["status"], "paid_off")
        self.store.update_job(job, {"status": "completed"})
        chapters = self.store.get_chapters(job)
        self.store.apply_manuscript_revision(job, {"revisionId": "retitle-and-rewrite", "sourceVersion": manuscript_fingerprint(chapters),
                                                   "changes": [{**chapters[1], "title": "新标题"},
                                                               {**chapters[4], "content": "移除回收段落"}]})
        second = self.store.get_chapter(job, 2)
        fifth = self.store.get_chapter(job, 5)
        logged = self.store.get_canonical_facts(job)["factHistory"][1]["delta"]
        self.assertEqual((logged["foreshadowing"][0]["status"], logged["foreshadowing"][0]["relatedChapters"]), ("planted", [2]))
        self.assertEqual((second["title"], second["verification"]["factsDelta"]), ("新标题", logged))
        self.assertTrue(fifth["factsStale"])

    def test_low_level_fact_commit_and_rollbacks_synchronize_verified_chapter_metadata(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 1, {"content": "账房钥匙。", "verification": {"passed": True, "issues": []}},
                                facts_delta={"items": {"钥匙": {"owner": "甲"}}})
        replacement = {"items": {"钥匙": {"owner": "乙"}}}
        facts = self.store.commit_chapter_facts(job, 1, replacement)
        updated = self.store.get_chapter(job, 1)
        self.assertEqual(updated["verification"]["factsDelta"], facts["factHistory"][0]["delta"])
        self.assertEqual(updated["verification"]["factsDelta"], replacement)
        self.store.delete_uncommitted_facts(job, 1, preserve_committed=True)
        self.assertEqual(self.store.get_chapter(job, 1), updated)
        self.store.delete_uncommitted_facts(job, 1)
        self.assertEqual(self.store.get_canonical_facts(job)["factHistory"], [])
        self.assertEqual(self.store.get_chapter(job, 1)["verification"], {"passed": True, "issues": []})

    def test_recommitting_an_identical_log_repairs_the_chapter_verification(self):
        job = self.store.create_job()["id"]
        prior, latest = ({"items": {"钥匙": {"owner": name}}} for name in ("甲", "乙"))
        chapter = self.store.save_chapter(job, 1, {"content": "仓库钥匙。", "verification": {"passed": True}}, facts_delta=latest)
        with self.store._write() as db:
            self.store._write_chapter(db, job, {**chapter, "verification": {"passed": True, "factsDelta": prior}})
        self.store.commit_chapter_facts(job, 1, latest)
        repaired = self.store.get_chapter(job, 1)
        self.assertEqual(repaired["verification"], chapter["verification"])
        self.assertNotEqual(repaired["version"], chapter["version"])
        self.store.commit_chapter_facts(job, 1, latest)
        self.assertEqual(self.store.get_chapter(job, 1), repaired)

    def test_removed_drift_quote_does_not_replace_an_authors_disposition(self):
        for status in ("deferred", "dismissed"):
            with self.subTest(status=status):
                job = self.store.create_job({"totalChapters": 1})["id"]
                arc = {"arcIndex": 1, "startChapter": 1, "endChapter": 1}
                self.store.update_job(job, {"arcPlans": [arc]})
                quote = "账簿记载有八十元。"
                chapter = self.store.save_chapter(job, 1, {"content": quote}, facts_delta={})
                source, inputs = self.archive_inputs(job, arc, story_ledger=True)
                self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "记下账目", "driftChecks": [
                    {"chapter": 1, "kind": "value", "issue": "账目有误", "fixHint": "核对凭证", "quote": quote},
                ]}, **inputs))
                drift, = self.store.get_canonical_facts(job)["driftLedger"]
                manual = self.store.set_drift_status(job, drift["id"], status, "作者复查")
                self.store.save_chapter(job, 1, {**chapter, "content": "柜中没有账簿。"}, facts_delta={})
                self.assertEqual(self.store.get_canonical_facts(job)["driftLedger"], [{**manual, "evidenceStale": True}])
                source, inputs = self.archive_inputs(job, arc, story_ledger=True)
                self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "查找账簿"}, **inputs))
                self.assertEqual(self.store.get_canonical_facts(job)["driftLedger"], [{**manual, "evidenceStale": True}])

    def test_drift_writes_require_current_fact_generation_and_chapter_versions_even_with_same_archive_hash(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        arc = {"arcIndex": 1, "startChapter": 2, "endChapter": 3}
        self.store.update_job(job, {"arcPlans": [arc]})
        first = self.store.save_chapter(job, 1, {"content": "柜中有钥匙。"}, facts_delta={})
        second = self.store.save_chapter(job, 2, {"content": "发现账目的余额有误。"}, facts_delta={})
        self.store.save_chapter(job, 3, {"content": "封存账簿。"}, facts_delta={})
        source, inputs = self.archive_inputs(job, arc, story_ledger=True)
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "核账", "driftChecks": [{
            "chapter": 2, "kind": "value", "issue": "余额错误", "quote": second["content"],
        }]}, **inputs))
        old = self.store.job_detail(job, public=False)
        archive, = old["job"]["canonicalFacts"]["arcSummaries"]
        generation = archive["archiveGeneration"]
        versions = fact_input_versions(old["chapters"], float("inf"))
        self.store.commit_chapter_facts(job, 2, {"items": {"钥匙": {"owner": "甲"}}})
        current_versions = fact_input_versions(self.store.get_chapters(job), float("inf"))
        self.assertNotEqual(current_versions, versions)
        updated = self.store.get_chapter(job, 2)
        self.assertEqual(updated["verification"]["factsDelta"], {"items": {"钥匙": {"owner": "甲"}}})
        current_gen = self.store.get_job_record(job)["factsGeneration"]
        self.assertGreater(current_gen, old["job"]["factsGeneration"])

        def assert_rejected(facts_gen, input_versions):
            self.assertEqual(self.archive_inputs(job, arc, story_ledger=True), (source, inputs))
            receipt = {"expected_archive_generation": generation, "expected_facts_generation": facts_gen,
                       "expected_input_versions": input_versions}
            self.assertIsNone(self.store.save_drift_repair_draft(job, arc, source, 2, {"patches": []}, **receipt))
            self.assertIsNone(self.store.apply_arc_drift_repairs(
                job, arc, expected_source_hash=source, patched_chapters=[{**second, "content": "旧纠偏稿。"}],
                updated_facts_deltas={2: {}}, ledger_updates=[], drift_repair_state={"state": "done"}, **receipt,
            ))

        assert_rejected(old["job"]["factsGeneration"], current_versions)
        with self.store._write() as db:
            self.store._write_chapter(db, job, {**first, "updatedAt": "2030-01-01T00:00:00.000Z"})
        self.assertEqual(self.store.get_job_record(job)["factsGeneration"], current_gen)
        assert_rejected(current_gen, current_versions)
        self.assertEqual(self.store.get_chapter(job, 2), updated)
        self.assertIn("钥匙", self.store.get_canonical_facts(job)["items"])

    def test_archive_replacement_closes_only_automatic_deferrals(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        arc = {"arcIndex": 1, "startChapter": 2, "endChapter": 3}
        self.store.update_job(job, {"arcPlans": [arc]})
        self.store.save_chapter(job, 1, {"content": "账面仍有八十元。"}, facts_delta={})
        for number in (2, 3):
            self.store.save_chapter(job, number, {"content": f"船工翻阅编号{number}的账簿。"}, facts_delta={})
        source, inputs = self.archive_inputs(job, arc, story_ledger=True)
        drifts = [{"chapter": n, "kind": "value", "issue": "缺少余额来源", "fixHint": "核对账簿后补来源",
                   "quote": self.store.get_chapter(job, n)["content"]}
                  for n in (2, 3)]
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "核账", "driftChecks": drifts}, **inputs))
        facts = self.store.get_canonical_facts(job)
        automatic, human = sorted(facts["driftLedger"], key=lambda row: row["chapter"])
        human = self.store.set_drift_status(job, human["id"], "deferred", "作者复查")
        snapshot = self.store.job_detail(job, public=False)
        self.assertIsNotNone(self.store.apply_arc_drift_repairs(
            job, arc, expected_source_hash=source, expected_archive_generation=facts["arcSummaries"][0]["archiveGeneration"],
            expected_facts_generation=snapshot["job"]["factsGeneration"],
            expected_input_versions=fact_input_versions(snapshot["chapters"], float("inf")),
            patched_chapters=[], updated_facts_deltas={}, drift_repair_state={"state": "done"},
            ledger_updates=[{"id": automatic["id"], "status": "deferred", "reason": "repair_unavailable"}],
        ))
        self.store.commit_chapter_facts(job, 1, {"memory": {"ledgerBalances": [
            {"label": "账面", "value": "80元", "quote": "账面仍有八十元。"},
        ]}}, story_ledger=True)
        source, inputs = self.archive_inputs(job, arc, story_ledger=True)
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "确认余额"}, **inputs))
        automatic, kept = sorted(self.store.get_canonical_facts(job)["driftLedger"], key=lambda row: row["chapter"])
        self.assertEqual((automatic["status"], automatic["reason"]), ("dismissed", "archive_superseded"))
        self.assertEqual(kept, human)

    def test_replacing_plant_identity_invalidates_unidentified_payoff_even_without_a_plant_log(self):
        for has_plant_log in (False, True):
            with self.subTest(has_plant_log=has_plant_log):
                job = self.store.create_job()["id"]
                old = {"id": "old", "clue": "封条"}
                self.store.save_chapter(job, 2, {"content": "发现封条"}, facts_delta={"foreshadowing": [old]} if has_plant_log else None)
                self.store.save_chapter(job, 5, {"content": "查出封条来源"}, facts_delta={
                    "foreshadowing": [{"id": None, "clue": "封条", "status": "paid_off", "plantedChapter": 2}],
                })
                if has_plant_log:
                    legacy = self.store.get_canonical_facts(job)
                    self.assertEqual(legacy["foreshadowing"][0]["id"], "old")
                    legacy["foreshadowing"][0]["id"] = None  # An older fold could overwrite the materialized ID.
                    self.store.update_job(job, {"canonicalFacts": legacy})
                    self.store.save_chapter(job, 2, {"content": "发现另外一枚封条"}, facts_delta={
                        "foreshadowing": [{"id": "new", "clue": "封条"}],
                    })
                else:
                    self.store.commit_chapter_facts(job, 2, {})
                facts = self.store.get_canonical_facts(job)
                self.assertTrue(self.store.get_chapter(job, 5)["factsStale"])
                self.assertEqual([(row["id"], row["status"]) for row in facts["foreshadowing"]],
                                 [("new", "planted")] if has_plant_log else [])

    def test_reference_only_cleanup_updates_the_origin_chapter_verification(self):
        for pending, payoff in ((True, False), (False, False), (False, True)):
            with self.subTest(pending=pending, payoff=payoff):
                job = self.store.create_job()["id"]
                clue = {"id": "letter", "clue": "信封", "relatedChapters": [2, 5], "plantedChapter": 2}
                if payoff:
                    clue.update(status="paid_off", payoffChapter=5)
                self.store.save_chapter(job, 2, {"content": "发现信封", "verification": {"passed": True}},
                                        facts_delta={"foreshadowing": [clue]})
                self.store.save_chapter(job, 6, {"content": "后文"})
                if pending:
                    self.store.save_chapter(job, 5, {"content": "待审", "status": "needs_review"})
                else:
                    self.store.commit_chapter_facts(job, 5, {})
                facts = self.store.chapter_review_context(job, 6)["factsBefore"]
                self.assertEqual(facts["foreshadowing"][0]["relatedChapters"], [2])
                self.assertEqual(facts["foreshadowing"][0]["status"], "planted")
                logged = facts["factHistory"][0]["delta"]
                self.assertEqual(self.store.get_chapter(job, 2)["verification"]["factsDelta"], logged)

    def test_empty_secret_identifier_cannot_overwrite_stable_id(self):
        job = self.store.create_job()["id"]
        for number, identifier, wording, holder in ((1, "door", "暗门", "甲"), (2, None, "暗门", "乙"),
                                                     (3, " ", "暗门", "丙"), (4, "door", "账房有暗门", "丁")):
            self.store.commit_chapter_facts(job, number, {"secrets": [
                {"id": identifier, "secret": wording, "holders": [holder]},
            ]})
        secret, = self.store.get_canonical_facts(job)["secrets"]
        self.assertEqual((secret["id"], secret["secret"], secret["holders"]), ("door", "账房有暗门", ["甲", "乙", "丙", "丁"]))

    def test_rearchive_fences_drift_writes_even_when_source_hash_repeats(self):
        job = self.store.create_job({"totalChapters": 3})["id"]
        arc = {"arcIndex": 1, "startChapter": 2, "endChapter": 3, "arcTitle": "旧账"}
        self.store.update_job(job, {"arcPlans": [arc]})
        quote = "码头账面仍有八十元。"
        first = self.store.save_chapter(job, 1, {"content": quote}, facts_delta={})
        second = self.store.save_chapter(job, 2, {"content": "顾客再次翻查前日账目。"}, facts_delta={})
        third = self.store.save_chapter(job, 3, {"content": "船工发现账页并不完整。"}, facts_delta={})
        source = volume_source_hash([second, third])
        _, receipt = self.archive_inputs(job, arc, story_ledger=True)
        finding = lambda row: {"chapter": row["chapterNumber"], "kind": "value", "issue": "缺少账目来源",
                               "fixHint": "请核对账目", "quote": row["content"]}
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "旧归档", "driftChecks": [finding(second)]},
                                                   **receipt))
        old = self.store.get_canonical_facts(job)["arcSummaries"][0]
        self.store.save_chapter(job, 1, first, facts_delta={"memory": {"ledgerBalances": [
            {"label": "码头", "value": "80元", "quote": quote},
        ]}}, story_ledger=True)
        _, receipt = self.archive_inputs(job, arc, story_ledger=True)
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "新归档", "driftChecks": [finding(third)]},
                                                   **receipt))
        current = self.store.get_canonical_facts(job)["arcSummaries"][0]
        snapshot = self.store.job_detail(job, public=False)
        expected = {"expected_facts_generation": snapshot["job"]["factsGeneration"],
                    "expected_input_versions": fact_input_versions(snapshot["chapters"], float("inf"))}
        self.assertEqual(current["sourceHash"], old["sourceHash"])
        self.assertGreater(current["archiveGeneration"], old["archiveGeneration"])
        self.assertNotEqual(current["inputHash"], old["inputHash"])
        for generation in (None, old["archiveGeneration"]):
            self.assertIsNone(self.store.save_drift_repair_draft(job, arc, source, 2, {"patches": []},
                                                                expected_archive_generation=generation, **expected))
            self.assertIsNone(self.store.apply_arc_drift_repairs(
                job, arc, expected_source_hash=source, expected_archive_generation=generation,
                patched_chapters=[{**second, "content": "旧纠偏稿"}], updated_facts_deltas={},
                ledger_updates=[], drift_repair_state={"state": "done", "tries": 1},
                **expected,
            ))
        self.assertEqual(self.store.get_chapter(job, 2), second)
        self.assertEqual(self.store.get_canonical_facts(job)["arcSummaries"], [current])
        self.assertEqual(current["driftRepair"]["state"], "pending")
        archived_drifts = {row["chapter"]: row for row in self.store.get_canonical_facts(job)["driftLedger"]}
        self.assertEqual((archived_drifts[2]["status"], archived_drifts[2]["reason"]), ("dismissed", "archive_superseded"))
        self.assertEqual(archived_drifts[3]["detectedArchiveGeneration"], current["archiveGeneration"])
        human = self.store.set_drift_status(job, archived_drifts[3]["id"], "deferred")
        self.store.save_chapter(job, 1, first, facts_delta={})
        _, receipt = self.archive_inputs(job, arc, story_ledger=True)
        self.assertTrue(self.store.save_arc_summary(job, arc, source, {"mainline": "没有问题"}, **receipt))
        self.assertEqual(self.store.get_canonical_facts(job)["driftLedger"][1], human)

    def test_plant_rewrite_retains_verified_payoff_or_marks_it_dirty_if_removed(self):
        job = self.store.create_job()["id"]
        plant = {"id": "letter", "clue": "信封", "status": "planted"}
        self.store.save_chapter(job, 2, {"content": "埋下信封"}, facts_delta={"foreshadowing": [plant]})
        payoff = self.store.save_chapter(job, 5, {"content": "找到信封"}, facts_delta={
            "foreshadowing": [{**plant, "status": "paid_off", "plantedChapter": 2, "relatedChapters": [2, 5]}],
            "items": {"信封": {}},
        })
        self.store.save_chapter(job, 2, {"content": "改写埋伏笔"}, facts_delta={"foreshadowing": [{**plant, "clue": "旧信封"}]})
        facts = self.store.get_canonical_facts(job)
        self.assertEqual(self.store.get_chapter(job, 5), payoff)
        self.assertEqual(facts["foreshadowing"][0]["payoffChapter"], 5)
        self.assertEqual(facts["factHistory"][1]["delta"]["foreshadowing"][0]["status"], "paid_off")
        self.store.save_chapter(job, 2, {"content": "删去伏笔"}, facts_delta={})
        self.assertTrue(self.store.get_chapter(job, 5)["factsStale"])
        self.assertTrue(self.store.get_job_record(job)["chapterIndex"]["5"]["factsStale"])
        facts = self.store.get_canonical_facts(job)
        self.assertEqual(facts["foreshadowing"], [])
        self.assertIn("信封", facts["factHistory"][1]["delta"]["items"])

    def test_stable_secret_id_matches_previous_wording_before_subtracting_legacy_fields(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 1, {"content": "传开暗道"}, facts_delta={
            "secrets": [{"id": "door", "secret": "旧说法", "holders": ["甲"]}],
        })
        facts = self.store.get_canonical_facts(job)
        facts.pop("factReplayVersion")
        facts["secrets"][0].update(secret="新说法", holders=["甲", "乙"], updatedAtChapter=2)
        self.store.update_job(job, {"canonicalFacts": facts})
        self.store.save_chapter(job, 1, {"content": "删去旧事实"}, facts_delta={})
        secret, = self.store.get_canonical_facts(job)["secrets"]
        self.assertEqual((secret["id"], secret["secret"], secret["holders"]), ("door", "新说法", ["乙"]))
        self.assertNotIn("sourceChapter", secret)

    def test_first_pending_and_low_level_fact_rewrite_clear_earlier_payoff_links(self):
        for first_pending in (False, True):
            with self.subTest(first_pending=first_pending):
                job = self.store.create_job()["id"]
                self.store.commit_chapter_facts(job, 2, {"foreshadowing": [{
                    "id": "letter", "clue": "信封", "plantedChapter": 2, "status": "paid_off",
                    "payoffChapter": 5, "relatedChapters": [2, 5, 6],
                }]})
                self.store.save_chapter(job, 6, {"content": "后文"})
                if first_pending:
                    self.store.save_chapter(job, 5, {"content": "待审而未收束", "status": "needs_review"})
                else:
                    self.store.commit_chapter_facts(job, 5, {"items": {"信封": {}}})
                    self.store.commit_chapter_facts(job, 5, {})
                clue, = self.store.chapter_review_context(job, 6)["factsBefore"]["foreshadowing"]
                self.assertEqual((clue["status"], clue["payoffChapter"], clue["relatedChapters"]), ("planted", None, [2]))
                history = self.store.get_canonical_facts(job)["factHistory"]
                self.assertEqual(history[0]["delta"]["foreshadowing"][0]["relatedChapters"], [2, 6])

    def test_first_pending_chapter_removes_legacy_healing_event_even_after_reactivation(self):
        job_id = self.store.create_job()["id"]
        injury = {"id": "arm", "character": "甲", "description": "左臂受伤"}
        self.store.commit_chapter_facts(job_id, 1, {"injuries": [injury]})
        self.store.commit_chapter_facts(job_id, 7, {"injuries": [{**injury, "active": True}]})
        self.store.save_chapter(job_id, 6, {"content": "第六章"})
        facts = self.store.get_canonical_facts(job_id)
        facts["injuryReplayEvents"] = [{
            "chapter": 5, "injury": ["甲", "arm", 1],
            "patch": {"active": False, "healedChapter": 5, "updatedAtChapter": 5},
        }]
        self.store.update_job(job_id, {"canonicalFacts": facts})
        self.assertTrue(facts["injuries"][0]["active"])
        self.assertFalse(self.store.chapter_review_context(job_id, 6)["factsBefore"]["injuries"][0]["active"])
        pending = self.store.save_chapter(job_id, 5, {"content": "新稿待审", "status": "needs_review"})
        self.assertFalse(pending.get("factsStale"))
        after = self.store.chapter_review_context(job_id, 6)["factsBefore"]
        self.assertTrue(after["injuries"][0]["active"])
        self.assertEqual(after["injuryReplayEvents"], [])

    def test_manual_review_cas_keeps_read_versions_for_legacy_prefix_without_body_hash(self):
        job_id = self.store.create_job()["id"]
        first = self.store.save_chapter(job_id, 1, {"content": "旧版本，没有日志"})
        self.store.save_chapter(job_id, 2, {"content": "待复核"})
        snapshot = self.store.chapter_review_context(job_id, 2)
        self.assertIsNone(self.store.save_chapter(
            job_id, 2, snapshot["chapter"], expected_chapter=snapshot["chapter"].copy(),
            expected_facts_generation=snapshot["factsGeneration"], facts_delta={},
        ))
        with self.store._write() as db:
            self.store._write_chapter(db, job_id, {**first, "content": "旁路重写"})
        self.assertFalse(self.store.get_chapter(job_id, 1).get("factsStale"))
        self.assertEqual(self.store.get_job_record(job_id)["factsGeneration"], snapshot["factsGeneration"])
        self.assertIsNone(self.store.save_chapter(
            job_id, 2, {**snapshot["chapter"], "content": "旧上下文审校稿"}, expected_chapter=snapshot["chapter"].copy(),
            expected_facts_generation=snapshot["factsGeneration"], expected_input_versions=snapshot["inputVersions"],
            facts_delta={},
        ))
        self.assertEqual(self.store.get_chapter(job_id, 2)["content"], "待复核")

    def test_archives_cannot_save_dirty_manuscript_inside_range_even_without_cas_arguments(self):
        job_id = self.store.create_job({"totalChapters": 10})["id"]
        arc = {"arcIndex": 1, "startChapter": 1, "endChapter": 3, "arcTitle": "开篇"}
        self.store.update_job(job_id, {"arcPlans": [arc]})
        for number in range(1, 11):
            self.store.save_chapter(job_id, number, {"content": f"原稿第{number}章"}, facts_delta={})
        second = self.store.get_chapter(job_id, 2)
        self.store.save_chapter(job_id, 2, {**second, "content": "待复核新版", "status": "needs_review"})
        chapters = self.store.get_chapters(job_id)
        self.assertFalse(self.store.save_arc_summary(job_id, arc, volume_source_hash(chapters[:3]), {"mainline": "旧总结"}))
        self.assertFalse(self.store.save_volume_summary(job_id, 10, volume_source_hash(chapters), {"mainline": "旧总结"}))
        self.assertEqual(self.store.get_canonical_facts(job_id)["arcSummaries"], [])
        self.assertEqual(self.store.get_canonical_facts(job_id)["volumeSummaries"], [])

    def test_append_without_injuries_migrates_empty_legacy_injury_base(self):
        job_id = self.store.create_job()["id"]
        facts = self.store.get_canonical_facts(job_id)
        facts["injuryReplayBase"] = []
        self.store.update_job(job_id, {"canonicalFacts": facts})
        saved = self.store.commit_chapter_facts(job_id, 1, {"items": {"银锁": {"owner": "甲"}}})
        self.assertEqual((saved["injuries"], saved["injuryReplayEvents"]), ([], []))
        self.assertEqual(saved["items"]["银锁"]["owner"], "甲")

    def test_sparse_secret_baseline_keeps_stable_id_for_later_rephrasing(self):
        for version in (None, 4):
            with self.subTest(version=version):
                job_id = self.store.create_job()["id"]
                first = self.store.save_chapter(job_id, 1, {"content": "旧稿"}, facts_delta={
                    "secrets": [{"id": "door", "secret": "北门有暗道", "holders": ["甲"]}],
                })
                facts = self.store.get_canonical_facts(job_id)
                facts["secrets"][0].update(holders=["甲", "乙"], updatedAtChapter=2)
                facts["factReplayVersion"] = version
                if version == 4:
                    facts["factReplayBase"] = [{"chapter": 2, "kind": "secrets", "key": None, "record": {
                        "secret": "北门有暗道", "holders": ["乙"], "updatedAtChapter": 2,
                    }}]
                self.store.update_job(job_id, {"canonicalFacts": facts})
                self.store.save_chapter(job_id, 1, {**first, "content": "已删旧场景"}, facts_delta={})
                secret, = self.store.get_canonical_facts(job_id)["secrets"]
                self.assertEqual((secret["id"], secret["holders"]), ("door", ["乙"]))
                self.store.save_chapter(job_id, 3, {"content": "重述北门"}, facts_delta={
                    "secrets": [{"id": "door", "secret": "北门地板下是密道"}],
                })
                secret, = self.store.get_canonical_facts(job_id)["secrets"]
                self.assertEqual((secret["id"], secret["secret"], secret["holders"]), ("door", "北门地板下是密道", ["乙"]))

    def test_replacing_payoff_chapter_clears_links_in_retained_fact_journal(self):
        job_id = self.store.create_job()["id"]
        self.store.save_chapter(job_id, 2, {"content": "埋下信封"}, facts_delta={"foreshadowing": [{
            "id": "letter", "clue": "信封", "status": "paid_off", "plantedChapter": 2,
            "payoffChapter": 5, "relatedChapters": [2, 5, 6],
        }]})
        self.store.save_chapter(job_id, 5, {"content": "原有回收"}, facts_delta={})
        self.store.save_chapter(job_id, 5, {"content": "删除回收"}, facts_delta={})
        facts = Store(self.store.directory).get_canonical_facts(job_id)
        for row in (facts["foreshadowing"][0], facts["factHistory"][0]["delta"]["foreshadowing"][0]):
            self.assertEqual((row["status"], row["payoffChapter"], row["relatedChapters"]), ("planted", None, [2, 6]))

    def test_legacy_location_empty_entity_uses_character_alias(self):
        job_id = self.store.create_job()["id"]
        facts = self.store.commit_chapter_facts(job_id, 1, {"locations": [
            {"entity": "", "character": "甲", "location": "码头"},
        ]})
        self.assertEqual(facts["locations"]["甲"]["location"], "码头")

    def test_replacing_legacy_chapter_does_not_resurrect_merged_list_contributions(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 1, {"content": "旧稿"}, facts_delta={
            "characters": {"甲": {"traits": ["A"], "knownSecrets": ["旧事"]}},
        })
        facts = self.store.get_canonical_facts(job)
        actor = facts["characters"]["甲"]
        actor.update(traits=["A", "B"], knownSecrets=["旧事", "新事"], updatedAtChapter=2)
        facts.update(factReplayVersion=3, factReplayBase=[
            {"chapter": 2, "kind": "characters", "key": "甲", "record": dict(actor)},
        ])
        self.store.update_job(job, {"canonicalFacts": facts})
        self.store.save_chapter(job, 1, {"content": "重写稿"}, facts_delta={})
        actor = Store(self.store.directory).get_canonical_facts(job)["characters"]["甲"]
        self.assertEqual((actor["traits"], actor["knownSecrets"]), (["B"], ["新事"]))

    def test_legacy_materialized_healing_replays_on_its_own_chapter(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 1, {"content": "甲受伤了。"}, facts_delta={
            "injuries": [{"id": "shoulder", "character": "甲", "description": "左肩受伤"}],
        })
        for n in (3, 5, 6):
            self.store.save_chapter(job, n, {"content": f"第{n}章"})
        facts = self.store.get_canonical_facts(job)
        facts.pop("injuryReplayEvents")
        facts["injuries"][0].update(active=False, healedChapter=5, updatedAtChapter=5)
        self.store.update_job(job, {"canonicalFacts": facts})
        self.store.save_chapter(job, 3, {"content": "无关修改"}, facts_delta={})
        self.assertTrue(self.store.chapter_review_context(job, 5)["factsBefore"]["injuries"][0]["active"])
        at_six = self.store.chapter_review_context(job, 6)["factsBefore"]["injuries"][0]
        self.assertEqual((at_six["active"], at_six["healedChapter"]), (False, 5))
        self.store.save_chapter(job, 5, {"content": "本章并未痊愈"}, facts_delta={})
        self.assertTrue(self.store.get_canonical_facts(job)["injuries"][0]["active"])

    def test_first_pending_chapter_does_not_keep_a_journal_without_a_manuscript(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 2, {"content": "后续"})
        self.store.commit_chapter_facts(job, 1, {"items": {"旧钥匙": {"owner": "甲"}}})
        clean_prefix = self.store.chapter_review_context(job, 2)
        self.assertIn("旧钥匙", clean_prefix["factsBefore"]["items"])
        new = self.store.save_chapter(job, 1, {"content": "新稿待审", "status": "needs_review"},
                                      facts_delta={"items": {"未核验": {}}})
        self.assertNotIn("factsStale", new)
        after = self.store.chapter_review_context(job, 2)
        self.assertEqual(after["factsBefore"]["items"], {})
        self.assertGreater(after["factsGeneration"], clean_prefix["factsGeneration"])

    def test_new_chapter_rejects_an_out_of_band_prefix_edit_with_same_generation(self):
        job = self.store.create_job()["id"]
        first = self.store.save_chapter(job, 1, {"content": "原文"}, facts_delta={})
        before = self.store.job_detail(job, public=False)
        generation = before["job"]["factsGeneration"]
        with self.store._write() as db:
            self.store._write_chapter(db, job, {**first, "content": "旧客户端旁路修改"})
        self.assertEqual(self.store.get_job_record(job)["factsGeneration"], generation)
        self.assertTrue(self.store.get_chapter(job, 1)["factsStale"])
        for options in ({}, {"expected_input_versions": fact_input_versions(before["chapters"], 2)}):
            self.assertIsNone(self.store.save_verified_chapter(job, 2, {"content": "过时模型稿"}, {},
                                                               expected_facts_generation=generation, **options)["chapter"])
        self.assertIsNone(self.store.get_chapter(job, 2))

    def test_arc_plan_and_volume_fence_fact_only_edits_outside_target_range(self):
        job_id = self.store.create_job({"totalChapters": 22})["id"]
        first = self.store.save_chapter(job_id, 1, {"content": "旧事实证据"}, facts_delta={})
        for n in range(11, 21):
            self.store.save_chapter(job_id, n, {"content": f"第{n}章"})
        old = self.store.job_detail(job_id, public=False)
        generation = old["job"]["factsGeneration"]
        current_arc = {"arcIndex": 1, "startChapter": 21, "endChapter": 22, "arcTitle": "尾声"}
        outlines = [{"chapterNumber": n, "title": f"终局{n}"} for n in (21, 22)]
        self.store.save_chapter(job_id, 1, first, facts_delta={"items": {"新事实": {}}})
        new = self.store.job_detail(job_id, public=False)
        source = arc_context_version(new["job"]["canonicalFacts"], new["chapters"], 21)
        versions = fact_input_versions(old["chapters"], 21)
        self.assertFalse(self.store.save_arc_plan(job_id, current_arc, outlines, total=22, expected_context=source,
                                                   checkpoint={}, expected_facts_generation=generation,
                                                   expected_input_versions=versions))
        volume_hash = volume_source_hash([row for row in new["chapters"] if 11 <= row["chapterNumber"] <= 20])
        self.assertFalse(self.store.save_volume_summary(job_id, 20, volume_hash, {"mainline": "旧事实摘要"},
                                                        expected_facts_generation=generation, expected_input_versions=versions))
        self.assertTrue(self.store.save_volume_summary(job_id, 20, volume_hash, {"mainline": "最新摘要"},
                                                       expected_facts_generation=new["job"]["factsGeneration"],
                                                       expected_input_versions=fact_input_versions(new["chapters"], 21)))

    def test_legacy_clue_keeps_its_plant_but_drops_replaced_payoff_links(self):
        job = self.store.create_job()["id"]
        self.store.save_chapter(job, 2, {"content": "埋线"})
        self.store.save_chapter(job, 5, {"content": "旧回收"})
        facts = self.store.get_canonical_facts(job)
        facts["foreshadowing"] = [{
            "id": "clue", "clue": "铜门印记", "plantedChapter": 2, "sourceChapter": 2, "status": "paid_off",
            "payoffChapter": 5, "relatedChapters": [2, "5", 6],
        }]
        self.store.update_job(job, {"canonicalFacts": facts})
        self.store.save_chapter(job, 5, {"content": "新稿无回收"}, facts_delta={})
        clue, = Store(self.store.directory).get_canonical_facts(job)["foreshadowing"]
        self.assertEqual((clue["status"], clue["payoffChapter"], clue["relatedChapters"]), ("planted", None, [2, 6]))

    def test_text_save_replaces_facts_atomically_and_requires_a_clean_prefix(self):
        job_id = self.store.create_job()["id"]
        first = self.store.save_chapter(job_id, 1, {"content": "旧钥匙。", "status": "verified"},
                                        facts_delta={"items": {"旧钥匙": {"owner": "甲"}}})
        self.store.save_chapter(job_id, 2, {"content": "未来航标。", "status": "verified"},
                                facts_delta={"items": {"未来航标": {"owner": "乙"}}})
        review = self.store.chapter_review_context(job_id, 1)
        self.assertEqual(review["factsBefore"]["items"], {})
        context = self.store.downstream_snapshot(job_id, 1)
        with patch("novel_forge.storage._now", return_value=first["updatedAt"]):
            dirty = self.store.save_chapter(
                job_id, 1, {**first, "content": "新稿。", "factsStale": False,
                            "verification": {"passed": False, "issues": ["人工复核"], "factsDelta": {},
                                             "boundaryChanges": [{"id": "old"}]}},
                expected_chapter=first, expected_facts_generation=review["factsGeneration"],
                expected_input_versions=review["inputVersions"],
            )
        self.assertNotEqual(dirty["version"], first["version"])
        self.assertTrue(dirty["factsStale"])
        self.assertEqual(dirty["verification"], {"passed": False, "issues": ["人工复核"]})
        after = self.store.downstream_snapshot(job_id, 1)
        self.assertNotEqual(after["contextHash"], context["contextHash"])
        self.assertEqual(after["staleChapters"], [1])
        self.assertTrue(after["job"]["chapterIndex"]["1"]["factsStale"])
        self.assertEqual(list(after["facts"]["items"]), ["未来航标"])
        with self.assertRaises(StorageError) as raised:
            self.store.chapter_review_context(job_id, 2)
        self.assertEqual((raised.exception.status, raised.exception.code, raised.exception.details),
                         (409, "FACTS_STALE", {"staleChapters": [1]}))
        self.assertIsNone(self.store.save_chapter(job_id, 1, {**dirty, "verification": {"passed": True}},
                                                  facts_delta={}, expected_facts_generation=review["factsGeneration"]))
        recovered = self.store.chapter_review_context(job_id, 1)
        clean = self.store.save_chapter(job_id, 1, {**dirty, "verification": {"passed": True}},
                                        facts_delta={}, expected_chapter=dirty,
                                        expected_facts_generation=recovered["factsGeneration"],
                                        expected_input_versions=recovered["inputVersions"])
        self.assertNotIn("factsStale", clean)
        self.assertNotEqual(clean["version"], dirty["version"])
        prefix = self.store.chapter_review_context(job_id, 2)
        self.assertEqual(prefix["factsBefore"]["items"], {})
        self.assertEqual(prefix["factsBefore"]["factHistory"][0]["bodyHash"], sha256("新稿。".encode()).hexdigest())
        retitled = self.store.save_chapter(job_id, 1, {**clean, "title": "仅标题改动", "factsStale": True})
        self.assertNotIn("factsStale", retitled)
        self.assertEqual(self.store.get_job_record(job_id)["factsGeneration"], prefix["factsGeneration"])
        for call in (self.store.chapter_review_context, self.store.downstream_snapshot):
            with self.assertRaises(StorageError) as missing:
                call(job_id, 99)
            self.assertEqual((missing.exception.status, missing.exception.code), (404, "NOT_FOUND"))

    def test_body_hash_mismatch_and_first_needs_review_are_handled_separately(self):
        job_id = self.store.create_job()["id"]
        pending = self.store.save_chapter(job_id, 1, {"status": "needs_review", "content": "新稿"},
                                          facts_delta={"items": {"未核验": {}}})
        self.assertNotIn("factsStale", pending)
        self.assertEqual(self.store.get_canonical_facts(job_id)["factHistory"], [])
        accepted = self.store.save_chapter(job_id, 1, {**pending, "status": "verified", "verification": {
            "passed": True, "issues": [], "factsDelta": {"items": {"旧物": {}}}, "boundaryChanges": [{"id": "old"}],
        }}, facts_delta={"items": {"旧物": {}}})
        self.assertNotIn("factsStale", accepted)
        with self.store._write() as db:
            self.store._write_chapter(db, job_id, {**accepted, "content": "旧工具直接写入"})
        snapshot = self.store.chapter_review_context(job_id, 1)
        self.assertTrue(snapshot["chapter"]["factsStale"])
        self.assertIsNotNone(self.store.rebuild_chapter_facts(
            job_id, snapshot["chapter"], {}, expected_facts_generation=snapshot["factsGeneration"],
            expected_input_versions=snapshot["inputVersions"],
            long_memory=False, story_ledger=False,
        ))
        self.assertNotIn("factsStale", self.store.get_chapter(job_id, 1))
        self.assertEqual(self.store.get_chapter(job_id, 1)["verification"], {"passed": True, "issues": [], "factsDelta": {}})

    def test_manuscript_batch_removes_only_changed_fact_sources(self):
        job_id = self.store.create_job({"totalChapters": 3})["id"]
        for n in (1, 2, 3):
            self.store.save_chapter(job_id, n, {"title": f"章{n}", "content": SOURCE, "status": "verified",
                                                "verification": {"passed": True}},
                                    facts_delta={"items": {f"章{n}道具": {"owner": str(n)}}})
        def add_legacy(job):
            facts = job["canonicalFacts"]
            facts.pop("factReplayVersion", None)
            facts["items"].update({"章二遗留": {"sourceChapter": 2}, "无归属": {"owner": "甲"}})
            return {"status": "completed", "canonicalFacts": facts}

        job = self.store.update_job(job_id, add_legacy)
        before = self.store.get_chapters(job_id)
        changed = {**before[1], "content": "这是新正文。"}
        self.store.apply_manuscript_revision(job_id, {
            "revisionId": "applied", "sourceVersion": manuscript_fingerprint(before),
            "changes": [before[0], changed, {**before[2], "title": "改标题"}],
        })
        after = self.store.get_job_record(job_id)
        self.assertEqual(after["factsGeneration"], job["factsGeneration"] + 1)
        self.assertEqual(set(after["canonicalFacts"]["items"]), {"无归属", "章1道具", "章3道具"})
        self.assertEqual(self.store.get_chapter(job_id, 1), before[0])
        self.assertTrue(self.store.get_chapter(job_id, 2)["factsStale"])
        retitled = self.store.get_chapter(job_id, 3)
        self.assertEqual((retitled["status"], retitled["verification"]), ("verified", before[2]["verification"]))
        self.assertNotIn("factsStale", retitled)

    def test_legacy_injury_rollback_recovers_pre_healing_state(self):
        job_id = self.store.create_job()["id"]
        injury = {"character": "姚青", "id": "arm", "description": "左臂骨折"}
        self.store.commit_chapter_facts(job_id, 1, {"injuries": [injury]})
        saved = self.store.commit_chapter_facts(job_id, 5, {"injuries": [{**injury, "active": False}]})
        saved.pop("injuryReplayBase")
        for row in saved["factHistory"]:
            row.pop("injuryMergeVersion", None)
        saved["injuries"].append({"character": "甲", "description": "右腿受伤", "sourceChapter": 2, "id": "old"})
        self.store.update_job(job_id, {"canonicalFacts": saved})
        restored = Store(self.store.directory).delete_uncommitted_facts(job_id, 5)
        by_id = {row["id"]: row for row in restored["injuries"]}
        self.assertEqual(set(by_id), {"arm", "old"})
        self.assertTrue(by_id["arm"]["active"])
        self.assertIsNone(by_id["arm"]["healedChapter"])
        self.assertEqual(by_id["arm"]["updatedAtChapter"], 1)

    def test_unversioned_full_row_replay_base_migrates_before_replacement(self):
        job_id = self.store.create_job()["id"]
        facts = self.store.commit_chapter_facts(job_id, 1, {"items": {"钥匙": {"owner": "A"}}})
        item = facts["items"]["钥匙"]
        item.update(status="open", updatedAtChapter=5)
        facts.pop("factReplayVersion")
        facts["factReplayBase"] = [{"kind": "items", "chapter": 5, "key": "钥匙", "record": dict(item)}]
        self.store.update_job(job_id, {"canonicalFacts": facts})
        replaced = self.store.commit_chapter_facts(job_id, 1, {"items": {"钥匙": {"owner": "B"}}})
        self.assertEqual((replaced["items"]["钥匙"]["owner"], replaced["items"]["钥匙"]["status"]), ("B", "open"))
        self.assertNotIn("status", self.store.delete_uncommitted_facts(job_id, 5)["items"]["钥匙"])

    def test_sparse_snapshots_merge_only_unjournaled_fields_and_events(self):
        for legacy_chapter in (1, 5):
            with self.subTest(legacy_chapter=legacy_chapter):
                job_id = self.store.create_job()["id"]
                delta = {"characters": {"甲": {"role": "A"}}, "items": {"钥匙": {"owner": "A"}},
                         "locations": {"甲": {"location": "A"}}, "timeline": ["日志事件"]}
                saved = self.store.commit_chapter_facts(job_id, 1, delta)
                saved.pop("factReplayBase")
                for kind, key in (("characters", "甲"), ("items", "钥匙"), ("locations", "甲")):
                    saved[kind][key]["status"] = "open"
                    saved[kind][key]["sourceChapter" if kind == "locations" else "updatedAtChapter"] = legacy_chapter
                saved["timeline"].append({"event": "无日志事件", "sourceChapter": 1})
                self.store.update_job(job_id, {"canonicalFacts": saved})
                facts = self.store.commit_chapter_facts(job_id, 1, {
                    "characters": {"甲": {"role": "B"}}, "items": {"钥匙": {"owner": "B"}},
                    "locations": {"甲": {"location": "B"}}, "timeline": ["新事件"],
                })
                for kind, key, field in (("characters", "甲", "role"), ("items", "钥匙", "owner"),
                                         ("locations", "甲", "location")):
                    self.assertEqual((facts[kind][key][field], facts[kind][key]["status"]), ("B", "open"))
                self.assertEqual({row["event"] for row in facts["timeline"]}, {"新事件", "无日志事件"})

    def test_legacy_clue_rollback_uses_plant_and_payoff_chapters(self):
        job_id = self.store.create_job()["id"]
        clue = {"id": "door", "clue": "门锁", "plantedChapter": 2, "payoffChapter": 5, "status": "paid_off"}
        self.store.update_job(job_id, {"canonicalFacts": {"foreshadowing": [clue]}})
        for cutoff, state in ((6, "paid_off"), (5, "planted"), (2, None)):
            clues = self.store.delete_uncommitted_facts(job_id, cutoff)["foreshadowing"]
            self.assertEqual(len(clues), int(state is not None))
            if state:
                self.assertEqual((clues[0]["status"], clues[0]["plantedChapter"]), (state, 2))
                self.assertEqual(clues[0]["payoffChapter"], 5 if cutoff == 6 else None)

    def test_clue_replay_preserves_snapshot_fields_and_implicit_payoff(self):
        job_id = self.store.create_job()["id"]
        clue = {"clue": "门锁", "status": "paid_off", "details": "旧钥匙"}
        facts = self.store.commit_chapter_facts(job_id, 1, {"foreshadowing": [clue]}, long_memory=True)
        self.assertEqual(facts["foreshadowing"][0]["payoffChapter"], 1)
        facts["foreshadowing"][0]["keeper"] = "姚青"
        facts["factReplayVersion"] = 2
        self.store.update_job(job_id, {"canonicalFacts": facts})
        revised = self.store.commit_chapter_facts(job_id, 1, {"foreshadowing": [{**clue, "details": "新钥匙"}]})
        restored = Store(self.store.directory).delete_uncommitted_facts(job_id, 2)
        for result in (revised, restored):
            row, = result["foreshadowing"]
            self.assertEqual((row["details"], row["keeper"], row["status"], row["payoffChapter"]),
                             ("新钥匙", "姚青", "paid_off", 1))

    def test_rollback_preserves_legacy_clue_fields_across_first_logged_chapter(self):
        for planted, cutoff in ((1, 3), (4, 5)):
            with self.subTest(planted=planted, cutoff=cutoff):
                job_id = self.store.create_job()["id"]
                clue = {"clue": "门锁", "plantedChapter": planted, "relatedChapters": [2, 5],
                        "status": "paid_off", "payoffChapter": 5}
                saved = self.store.commit_chapter_facts(job_id, 2, {"foreshadowing": [clue]})
                saved.pop("factReplayBase")
                saved["foreshadowing"][0]["keeper"] = "姚青"
                self.store.update_job(job_id, {"canonicalFacts": saved})
                for _ in range(2):
                    result = self.store.delete_uncommitted_facts(job_id, cutoff)
                    base, = result["factReplayBase"]
                    self.assertEqual(base["chapter"], min(2, planted))
                    row, = result["foreshadowing"]
                    self.assertEqual((row.get("keeper"), row["plantedChapter"], row["relatedChapters"],
                                      row["status"], row["payoffChapter"]), ("姚青", planted, [2], "planted", None))

    def test_rollback_prunes_future_clue_references_from_retained_history(self):
        job_id = self.store.create_job()["id"]
        self.store.commit_chapter_facts(job_id, 1, {"foreshadowing": [
            {"clue": "门锁", "status": "paid_off", "payoffChapter": 5, "relatedChapters": [1, 5]},
            {"clue": "钟楼", "plantedChapter": 5}]})
        self.store.commit_chapter_facts(job_id, 2, {"foreshadowing": [{"clue": "钟楼", "details": "挂钟"}]})
        restored = self.store.delete_uncommitted_facts(job_id, 5)
        replayed = self.store.commit_chapter_facts(job_id, 2, {})
        for result in (restored, replayed):
            row, = result["foreshadowing"]
            self.assertEqual((row["clue"], row["payoffChapter"], row["status"], row["relatedChapters"]),
                             ("门锁", None, "planted", [1]))
            self.assertEqual(result["factHistory"][0]["delta"]["foreshadowing"][0]["relatedChapters"], [1])

    def test_timeline_retains_distinct_times_and_replaces_rewritten_chapter(self):
        job_id = self.store.create_job()["id"]
        def patrol(*times):
            return {"timeline": [{"event": "巡逻", "time": t} for t in times]}
        for times in (("早晨", "傍晚"), ("正午", "傍晚")):
            facts = self.store.commit_chapter_facts(job_id, 1, patrol(*times))
            self.assertEqual([row["dayOrTime"] for row in facts["timeline"]], list(times))

    def test_string_history_chapters_normalize_before_append_and_rollback(self):
        job_id = self.store.create_job()["id"]
        facts = self.store.commit_chapter_facts(job_id, 1, {"items": {"门锁": {"owner": "甲"}}})
        facts["factHistory"][0]["chapter"] = "1"
        facts["factHistory"].extend({"chapter": bad, "delta": {"timeline": ["无效"]}}
                                    for bad in (True, 0, "0", -1, "x", 2.5, None))
        self.store.update_job(job_id, {"canonicalFacts": facts})
        added = self.store.commit_chapter_facts(job_id, 2, {"items": {"门锁": {"owner": "乙"}}})
        self.assertEqual([row["chapter"] for row in added["factHistory"]], [1, 2])
        added["factHistory"][0]["chapter"] = "1"
        self.store.update_job(job_id, {"canonicalFacts": added})
        restored = self.store.delete_uncommitted_facts(job_id, 2)
        self.assertEqual(restored["items"]["门锁"]["owner"], "甲")
        self.assertIs(type(restored["factHistory"][0]["chapter"]), int)
        self.assertFalse(restored["timeline"])

    def test_secret_lists_normalize_in_snapshots_and_journals(self):
        job_id = self.store.create_job()["id"]
        for value in (23, "甲乙", None):
            row = {"secret": "旧账", "excludedCharacters": value, "holders": value, "revealedTo": value}
            self.store.update_job(job_id, {"canonicalFacts": {"secrets": [row]}})
            read = self.store.get_canonical_facts(job_id)["secrets"][0]
            written = self.store.commit_chapter_facts(job_id, 1, {"secrets": [row]})
            for entry in (read, written["secrets"][0], written["factHistory"][0]["delta"]["secrets"][0]):
                for field in ("excludedCharacters", "holders", "revealedTo"):
                    self.assertEqual(entry[field], [])
        facts = self.store.commit_chapter_facts(job_id, 2, {"secrets": [{
            "secret": "旧账", "excludedCharacters": ("甲", "乙", "丙", "丙", 23), "holders": ("甲",), "revealedTo": ["乙"]
        }]})
        self.assertEqual(facts["secrets"][0]["excludedCharacters"], ["丙"])

    def test_rollback_replays_items_and_locations_after_reopen(self):
        job_id = self.store.create_job()["id"]
        for number, status, place in ((1, "封存", "城门"), (3, "打开", "江边"), (7, "销毁", "山顶")):
            self.store.commit_chapter_facts(job_id, number, {
                "items": {"信封": {"status": status, **({"ashes": True} if number == 7 else {})}},
                "locations": {"姚青": place},
            })
        restored = Store(self.store.directory).delete_uncommitted_facts(job_id, 7)
        self.assertEqual(restored["items"]["信封"], {"name": "信封", "status": "打开", "sourceChapter": 1, "updatedAtChapter": 3})
        self.assertEqual(restored["locations"]["姚青"], {"entity": "姚青", "location": "江边", "sourceChapter": 3})

    def test_corrupt_or_unreadable_provider_config_aborts_save(self):
        path = self.store.config_path
        path.write_text('{"providers":', encoding="utf-8")
        original = path.read_bytes()
        with self.assertRaises(json.JSONDecodeError):
            self.store.save_provider_config({"provider": "openai", "model": "replacement"})
        with patch.object(Path, "read_text", side_effect=PermissionError("locked")), self.assertRaises(PermissionError):
            self.store.save_provider_config({"provider": "openai", "model": "replacement"})
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_secrets_are_filtered_on_read_and_commit(self):
        job_id = self.store.create_job()["id"]
        malformed = [{"secret": value} for value in (23, {"truth": 1}, [], " ")]
        self.store.update_job(job_id, {"canonicalFacts": {"secrets": malformed}})
        self.assertEqual(self.store.get_canonical_facts(job_id)["secrets"], [])
        saved = self.store.commit_chapter_facts(job_id, 1, {"secrets": [*malformed, {"secret": "门后有暗室"}]})
        self.assertEqual([row["secret"] for row in saved["secrets"]], ["门后有暗室"])
        self.assertEqual(saved["factHistory"][0]["delta"]["secrets"], [{"secret": "门后有暗室"}])

    def test_new_secret_holders_and_recipients_leave_exclusion_list(self):
        job_id = self.store.create_job()["id"]
        self.store.commit_chapter_facts(job_id, 1, {"secrets": [{"secret": "门后有暗室", "excludedCharacters": ["甲", "乙", "丙"]}]})
        saved = self.store.commit_chapter_facts(job_id, 3, {"secrets": [
            {"secret": "门后有暗室", "holders": ["乙"], "revealedTo": ["甲"]},
        ]})
        self.assertEqual(saved["secrets"][0]["excludedCharacters"], ["丙"])
        self.assertEqual(self.store.delete_uncommitted_facts(job_id, 3)["secrets"][0]["excludedCharacters"], ["甲", "乙", "丙"])


    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = Store(Path(directory))

    def test_arc_archive_validates_evidence_with_fail_soft_and_rejects_stale_sources(self):
        job_id = self.store.create_job({"totalChapters": 9})["id"]
        arcs = [{"arcIndex": index, "startChapter": start, "endChapter": end, "arcTitle": "行动", "arcGoal": "取证"}
                for index, start, end in ((1, 1, 3), (2, 4, 6))]
        self.assertEqual(self.store.get_canonical_facts(job_id)["arcSummaries"], [])
        self.store.update_job(job_id, {"arcPlans": arcs})
        story = "港口ＡＢ、换岗完毕。船工掀开暗门，交出了古铜刻印。"
        for chapter in range(1, 10):
            self.store.save_chapter(job_id, chapter, {"content": story, "status": "needs_review" if chapter == 2 else "verified"})
        first = self.store.get_chapters(job_id, start_chapter=1, end_chapter=3)
        second = self.store.get_chapters(job_id, start_chapter=4, end_chapter=6)
        source1, source2 = volume_source_hash(first), volume_source_hash(second)
        _, inputs1 = self.archive_inputs(job_id, arcs[0])
        raw = {
            "mainline": "门" * 290,
            "turningPoints": [{"chapter": n, "text": "变化"} for n in (1, 2, 3, 2, 7)],
            "usedBeats": [
                {"chapter": 2, "text": "实证换岗", "quote": "港口 AB,换岗完毕."},
                {"chapter": 2, "text": "编造机制", "quote": "根本没有这句"},
                {"chapter": 5, "text": "超出本单元", "quote": "船工掀开暗门"},
            ],
            "usedHooks": [{"chapter": 3, "text": "从实物带出新进展", "quote": "船工掀开暗门……古铜刻印"}],
            "villainStatus": "退" * 130,
        }
        self.assertTrue(self.store.save_arc_summary(job_id, arcs[0], source1, raw, **inputs1))
        summary = self.store.get_canonical_facts(job_id)["arcSummaries"][0]
        self.assertEqual(len(summary["mainline"]), 280)
        self.assertEqual(len(summary["turningPoints"]), 3)
        self.assertEqual(len(summary["villainStatus"]), 120)
        self.assertEqual(summary["needsReviewChapters"], [2])
        self.assertEqual([entry["text"] for entry in summary["usedBeats"]], ["实证换岗"])
        self.assertEqual(len(summary["usedHooks"]), 1)
        self.assertTrue(self.store.save_arc_summary(job_id, arcs[0], source1, {**raw, "mainline": "忽略重复请求"}, **inputs1))
        self.assertEqual(self.store.get_canonical_facts(job_id)["arcSummaries"], [summary])
        _, inputs2 = self.archive_inputs(job_id, arcs[1])
        self.assertTrue(self.store.save_arc_summary(job_id, arcs[1], source2, {"mainline": "第二单元对峙"}, **inputs2))
        rolled = self.store.delete_uncommitted_facts(job_id, 4)
        self.assertEqual(rolled["arcSummaries"], [summary])
        self.assertTrue(self.store.save_arc_summary(job_id, arcs[1], source2, {"mainline": "第二单元对峙"}, **inputs2))
        self.store.save_chapter(job_id, 2, {"content": "已被作者修改。"})
        self.assertFalse(self.store.save_arc_summary(job_id, arcs[0], source1, raw, **inputs1))
        self.assertEqual([row["arc"] for row in self.store.get_canonical_facts(job_id)["arcSummaries"]], [2])
        self.assertEqual(self.store.get_job_record(job_id)["arcPlans"], arcs)

        self.store.update_job(job_id, {"status": "completed"})
        chapters = self.store.get_chapters(job_id)
        self.store.apply_manuscript_revision(job_id, {
            "revisionId": "edit-archived-chapter", "sourceVersion": manuscript_fingerprint(chapters),
            "changes": [{"chapterNumber": 5, "title": "新章名", "content": "重写归档章节。"}],
        })
        self.assertEqual(self.store.get_canonical_facts(job_id)["arcSummaries"], [])

    def test_arc_plan_transaction_never_keeps_partial_outlines_or_stale_context(self):
        job_id = self.store.create_job({"totalChapters": 5})["id"]
        self.store.save_chapter(job_id, 1, {"title": "旧稿开场", "content": SOURCE})
        self.store.update_job(job_id, {"outlines": [{"chapterNumber": 1, "title": "旧稿开场"}]})
        arc = {"arcIndex": 1, "startChapter": 2, "endChapter": 5, "arcTitle": "港口", "arcGoal": "揭示"}
        outlines = [{"chapterNumber": n, "title": f"归档第{n}章"} for n in range(2, 6)]
        before = self.store.get_job_record(job_id)
        source = arc_context_version(self.store.get_canonical_facts(job_id), self.store.get_chapters(job_id), 2)
        checkpoint = {"stage": "chapter_writing", "nextChapter": 2, "nextOutlineChapter": 6}
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("""CREATE TRIGGER fixture_arc_abort BEFORE UPDATE ON jobs
                          BEGIN SELECT RAISE(ABORT, 'arc save failed'); END""")
        with self.assertRaisesRegex(sqlite3.IntegrityError, "arc save failed"):
            self.store.save_arc_plan(job_id, arc, outlines, total=5, expected_context=source, checkpoint=checkpoint)
        self.assertEqual(self.store.get_job_record(job_id), before)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("DROP TRIGGER fixture_arc_abort")
        self.store.save_chapter(job_id, 1, {"title": "旧稿开场", "content": SOURCE + "现在正文有变。"}, facts_delta={})
        self.assertFalse(self.store.save_arc_plan(job_id, arc, outlines, total=5, expected_context=source, checkpoint=checkpoint))
        source = arc_context_version(self.store.get_canonical_facts(job_id), self.store.get_chapters(job_id), 2)
        self.assertTrue(self.store.save_arc_plan(job_id, arc, outlines, total=5, expected_context=source, checkpoint=checkpoint))
        saved = self.store.get_job_record(job_id)
        self.assertEqual(saved["arcPlans"], [arc])
        self.assertEqual([row["chapterNumber"] for row in saved["outlines"]], [1, 2, 3, 4, 5])
        self.assertEqual(saved["checkpoint"]["nextOutlineChapter"], 6)
        self.assertFalse(self.store.save_arc_plan(job_id, arc, outlines, total=5, expected_context=source, checkpoint=checkpoint))

    def test_word_count_and_existing_config_formats(self):
        self.assertEqual(count_chinese_words(" 甲㐀。ABC_1, xy123 🚢１２ "), 4)
        self.store.config_path.write_text(json.dumps({
            "activeProvider": "openai", "unknown": {"keep": True}, "providers": {
                "openai": {"baseUrl": "https://custom.example/v1", "apiKey": "sk-example-test",
                           "model": "chosen", "manualModels": ["old"], "unknown": [1, 2]},
            },
        }), encoding="utf-8-sig")
        with patch.dict(os.environ, {"OPENAI_API_KEY": "only-use-at-official-endpoint"}):
            public = self.store.get_public_provider_config("openai")
            self.assertTrue(public["hasKey"])
            self.assertNotIn("apiKey", public)
            self.store.save_provider_config({"apiKey": public["maskedKey"], "model": "new"})
            self.assertEqual(self.store.get_provider_config("openai")["apiKey"], "sk-example-test")
            self.store.save_provider_config({"clearApiKey": True})
            self.assertFalse(self.store.get_public_provider_config("openai")["hasKey"])
            self.store.save_provider_config({"baseUrl": "https://api.openai.com/v1"})
            self.assertTrue(self.store.get_public_provider_config("openai")["hasKey"])
        saved = json.loads(self.store.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["unknown"], {"keep": True})
        self.assertEqual(saved["providers"]["openai"]["unknown"], [1, 2])
        self.assertEqual(saved["providers"]["openai"]["manualModels"], ["old"])
        self.assertEqual(saved["providers"]["openai"]["apiKey"], "")
        original = self.store.config_path.read_bytes()
        with patch("novel_forge.storage.os.replace", side_effect=OSError("fixture replace failure")):
            with self.assertRaisesRegex(OSError, "fixture replace failure"):
                self.store.save_provider_config({"model": "failed"})
        self.assertEqual(self.store.config_path.read_bytes(), original)
        self.assertEqual(list(self.store.directory.glob("config.json.tmp.*")), [])

    def test_concurrent_writes_share_latest_job_and_config(self):
        job_id = self.store.create_job({"totalChapters": 24})["id"]
        peers = [Store(self.store.directory) for _ in range(4)]

        def write(number):
            peer = peers[number % len(peers)]
            peer.update_job(job_id, lambda job: {"counter": job.get("counter", 0) + 1})
            peer.save_chapter(job_id, number, {"content": "夜航"})
            provider = "openai" if number % 2 else "gemini"
            peer.save_provider_config({"provider": provider, "model": f"model-{number}"})

        with ThreadPoolExecutor(max_workers=8) as executor:
            list(executor.map(write, range(1, 25)))
        job = self.store.get_job_record(job_id)
        self.assertEqual((job["counter"], job["completedChapters"], job["totalWords"]), (24, 24, 48))
        self.assertEqual([chapter["chapterNumber"] for chapter in self.store.get_chapters(job_id)], list(range(1, 25)))
        self.assertTrue(self.store.get_provider_config("openai")["model"].startswith("model-"))
        self.assertTrue(self.store.get_provider_config("gemini")["model"].startswith("model-"))

    def test_verified_write_rolls_back_both_payloads_and_needs_review_preserves_facts(self):
        job_id = self.store.create_job({"totalChapters": 2})["id"]
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("""CREATE TRIGGER fixture_abort BEFORE UPDATE ON jobs
                          BEGIN SELECT RAISE(ABORT, 'fixture abort'); END""")
        before = self.store.get_job_record(job_id)
        with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture abort"):
            self.store.save_verified_chapter(job_id, 1, {"content": SOURCE}, INITIAL_MEMORY, long_memory=True,
                                             meme_title="同一梗")
        self.assertIsNone(self.store.get_chapter(job_id, 1))
        self.assertEqual(self.store.get_job_record(job_id), before)
        with closing(sqlite3.connect(self.store.path)) as db:
            db.execute("DROP TRIGGER fixture_abort")

        self.store.save_verified_chapter(job_id, 1, {"content": SOURCE}, INITIAL_MEMORY, long_memory=True,
                                         meme_title="同一梗")
        before = self.store.get_canonical_facts(job_id)
        self.store.save_verified_chapter(job_id, 2, {"content": SOURCE, "status": "needs_review"},
                                         INITIAL_MEMORY, long_memory=True, meme_title="另一梗")
        self.store.save_verified_chapter(job_id, 2, {"content": SOURCE, "status": "needs_review"},
                                         INITIAL_MEMORY, long_memory=True, meme_title="另一梗")
        self.assertEqual(self.store.get_job_record(job_id)["completedChapters"], 2)
        self.assertEqual(self.store.get_job_record(job_id)["usedMemeTitles"], ["同一梗", "另一梗"])
        self.assertEqual(self.store.get_canonical_facts(job_id), before)
        self.assertEqual(self.store.save_checkpoint(job_id, {"stage": "writing"})["stage"], "writing")
        self.store.append_job_log(job_id, {"message": "已落库"})
        self.store.append_repair_log(job_id, {"chapterNumber": 2, "issues": ["待审"]})
        job = self.store.get_job_record(job_id)
        self.assertIn("savedAt", job["checkpoint"])
        self.assertEqual(job["logs"][-1]["message"], "已落库")
        self.assertEqual(job["repairLogs"][-1]["chapterNumber"], 2)

    def test_active_injury_merges_by_side_and_rollback_restores_legacy_baseline(self):
        job_id = self.store.create_job({"totalChapters": 20})["id"]
        left = {"id": "legacy-left", "character": "姚青", "description": "左前臂骨折", "active": True,
                "severity": "high", "sourceChapter": 3}
        later = {"id": "legacy-later", "character": "船医", "description": "胸口旧伤", "sourceChapter": 14}
        self.store.update_job(job_id, {"canonicalFacts": {"injuries": [left, later]}})

        def commit(number, *changes):
            self.store.save_verified_chapter(job_id, number, {"content": SOURCE}, {"injuries": list(changes)})
            return {entry["id"]: entry for entry in self.store.get_canonical_facts(job_id)["injuries"]}

        changed = commit(8, {"character": "姚青", "bodyPart": "左臂", "description": "左臂骨折已固定"},
                         {"id": "new-right", "character": "姚青", "description": "右臂重伤", "severity": "medium"})
        self.assertEqual(set(changed), {"legacy-left", "legacy-later", "new-right"})
        self.assertEqual((changed["legacy-left"]["sourceChapter"], changed["legacy-left"]["updatedAtChapter"]), (3, 8))
        self.assertEqual(changed["legacy-left"]["severity"], "high")
        healed = commit(12, {"character": "姚青", "bodyPart": "左臂", "active": False})
        self.assertFalse(healed["legacy-left"]["active"])
        self.assertTrue(healed["new-right"]["active"])
        self.assertEqual(healed["legacy-left"]["healedChapter"], 12)

        reopened = Store(self.store.directory)
        restored = reopened.delete_uncommitted_facts(job_id, 12)["injuries"]
        self.assertEqual({entry["id"]: entry for entry in restored},
                         {key: changed[key] for key in ("legacy-left", "new-right")})
        self.assertEqual(reopened.delete_uncommitted_facts(job_id, 8)["injuries"], [left])

    def test_replacing_a_chapter_delta_removes_its_previous_injury_update(self):
        job_id = self.store.create_job({"totalChapters": 4})["id"]
        chapter = {"content": SOURCE}
        first = {"character": "姚青", "description": "左肩脱臼", "severity": "medium"}
        original = self.store.save_verified_chapter(job_id, 1, chapter, {"injuries": [first]})["canonicalFacts"]["injuries"]
        self.store.save_verified_chapter(job_id, 3, chapter, {"injuries": [
            {"id": original[0]["id"], "character": "姚青", "active": False},
        ]})
        self.store.save_chapter(job_id, 3, {"content": SOURCE + "潮水再次涌来。"})
        self.assertEqual(self.store.get_canonical_facts(job_id)["injuries"], original)
        current = self.store.save_verified_chapter(job_id, 3, chapter, {})["canonicalFacts"]["injuries"]
        self.assertEqual(current, original)

    def test_memory_replay_and_archive_invalidation(self):
        job_id = self.store.create_job({"totalChapters": 20})["id"]
        self.store.update_job(job_id, lambda job: {"canonicalFacts": {
            key: value for key, value in job["canonicalFacts"].items()
            if key not in ("characterStates", "constraints", "commitments", "subplots", "volumeSummaries")
        }})
        self.assertEqual(self.store.get_canonical_facts(job_id)["characterStates"], {})
        for number in range(1, 21):
            self.store.save_chapter(job_id, number, {"content": SOURCE})
        raw = {"memory": {**INITIAL_MEMORY["memory"], "constraints": [
            *INITIAL_MEMORY["memory"]["constraints"], {"text": "虚构约束", "quote": "不存在"}, None,
        ]}}
        first = self.store.save_verified_chapter(job_id, 3, {"content": SOURCE}, raw, long_memory=True)["canonicalFacts"]
        self.assertEqual(len(first["constraints"]), 1)
        self.assertEqual(first["constraints"][0]["sourceChapter"], 3)
        self.store.commit_chapter_facts(job_id, 11, {"memory": {
            "characterStates": {"姚青": {"seen": True, "currentGoal": "准备离港", "quote": SOURCE}},
            "commitments": [{"id": first["commitments"][0]["id"], "status": "fulfilled", "quote": SOURCE}],
            "subplots": [{"id": first["subplots"][0]["id"], "status": "resolved", "quote": SOURCE}],
        }}, long_memory=True, chapter_text=SOURCE)
        chapters = self.store.get_chapters(job_id)
        original_hash = volume_source_hash(chapters[:10])
        self.assertTrue(self.store.save_volume_summary(job_id, 10, original_hash, {"mainline": "打开潮门"}))
        self.assertTrue(self.store.save_volume_summary(job_id, 20, volume_source_hash(chapters[10:]), {"mainline": "离港"}))
        earlier = self.store.get_canonical_facts(job_id)
        self.store.save_chapter(job_id, 3, {"content": SOURCE + "大雾升起。"})
        edited = self.store.get_canonical_facts(job_id)
        self.assertEqual(edited["factHistory"], earlier["factHistory"][1:])
        self.assertEqual([volume["volume"] for volume in edited["volumeSummaries"]], [2])
        self.assertFalse(self.store.save_volume_summary(job_id, 10, original_hash, {"mainline": "过期"}))
        self.store.save_verified_chapter(job_id, 3, {"content": SOURCE + "大雾升起。"}, raw, long_memory=True)
        latest = volume_source_hash(self.store.get_chapters(job_id)[:10])
        self.assertTrue(self.store.save_volume_summary(job_id, 10, latest, {"mainline": "雾中打开潮门"}))
        rolled_back = Store(self.store.directory).delete_uncommitted_facts(job_id, 11)
        self.assertEqual([entry["chapter"] for entry in rolled_back["factHistory"]], [3])
        self.assertEqual(rolled_back["characterStates"]["姚青"]["currentGoal"], "找回船灯")
        self.assertEqual(rolled_back["commitments"][0]["status"], "active")
        self.assertEqual(rolled_back["subplots"][0]["status"], "active")
        self.assertEqual([volume["volume"] for volume in rolled_back["volumeSummaries"]], [1])
        replaced = self.store.save_verified_chapter(job_id, 3, {"content": SOURCE},
                                                    {"memory": "invalid"}, long_memory=True)["canonicalFacts"]
        self.assertEqual(replaced["characterStates"], {})
        self.assertEqual(replaced["constraints"], [])

    def test_apply_revision_validates_fingerprint_and_is_atomic_and_idempotent(self):
        job_id = self.store.create_job({"totalChapters": 2})["id"]
        self.store.save_verified_chapter(job_id, 2, {"content": SOURCE}, INITIAL_MEMORY, long_memory=True)
        self.store.save_chapter(job_id, 1, {"content": SOURCE, "status": "needs_review", "verification": {"passed": False}})
        job = self.store.update_job(job_id, {"status": "completed", "evaluationReport": {"test": True}})
        before = self.store.get_chapters(job_id)
        self.assertEqual(revision_manuscript_state(job, before), "ready")
        self.assertEqual(revision_manuscript_state(job, before[1:]), "incomplete")
        patch_ = {"chapterNumber": 1, "title": "新标题", "content": "正文已润色。"}
        candidate = {"revisionId": "candidate", "sourceVersion": manuscript_fingerprint(before), "changes": [patch_]}
        for value, busy, error in [
            ({**candidate, "changes": [patch_, patch_]}, False, "REVISION_INVALID_CHAPTER"),
            ({**candidate, "sourceVersion": "stale"}, False, "REVISION_SOURCE_CHANGED"),
            (candidate, lambda _: True, "REVISION_JOB_BUSY"),
        ]:
            with self.assertRaises(StorageError) as caught:
                self.store.apply_manuscript_revision(job_id, value, busy)
            self.assertEqual(caught.exception.code, error)
            self.assertEqual(self.store.get_chapters(job_id), before)
        history = self.store.get_canonical_facts(job_id)["factHistory"]
        self.store.apply_manuscript_revision(job_id, candidate)
        chapter = self.store.get_chapter(job_id, 1)
        self.assertEqual((chapter["content"], chapter["status"], chapter["verification"]),
                         ("正文已润色。", "needs_review", {"passed": False}))
        applied = self.store.get_job_record(job_id)
        self.assertIsNone(applied["evaluationReport"])
        self.assertEqual(applied["canonicalFacts"]["factHistory"], history)
        self.store.apply_manuscript_revision(job_id, candidate)
        self.assertEqual(self.store.get_job_record(job_id), applied)

    def test_imported_manuscript_id_collision_keeps_original_manuscript(self):
        parsed = {"inferredTitle": "导入的作品", "totalWords": 4, "chapters": [{"chapterNumber": 1, "content": "导入正文"}]}
        with (patch("novel_forge.storage._now", return_value="2026-01-01T00:00:00.000Z"),
              patch("novel_forge.storage.secrets.token_hex", return_value="aaaaaa")):
            job = self.store.create_job({"title": "已有作品"})
            self.store.save_chapter(job["id"], 1, {"content": SOURCE})
            before = self.store.job_detail(job["id"])
            with self.assertRaises(StorageError) as caught:
                self.store.create_imported_manuscript(parsed)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, "JOB_ALREADY_EXISTS"))
        self.assertEqual(self.store.job_detail(job["id"]), before)

    def test_legacy_import_skips_chapters_of_existing_job(self):
        job_id = self.store.create_job({"id": "existing"})["id"]
        self.store.save_chapter(job_id, 1, {"content": SOURCE})
        before = self.store.job_detail(job_id)
        legacy = self.store.directory / "jobs"
        directory = legacy / job_id / "chapters"
        directory.mkdir(parents=True)
        (legacy / "existing.json").write_text(json.dumps({"id": job_id, "title": "其他作品"}), encoding="utf-8")
        (directory / "2.json").write_text(json.dumps({"chapterNumber": 2, "content": "别书的第二章"}), encoding="utf-8")
        with self.store._write() as db:
            db.execute("DELETE FROM metadata WHERE key='legacy_imported'")
        self.assertEqual(Store(self.store.directory).job_detail(job_id), before)

    def test_legacy_json_import_preserves_camel_case_and_runs_once(self):
        legacy = self.store.directory / "legacy"
        directory = legacy / "jobs" / "existing" / "chapters"
        directory.mkdir(parents=True)
        job = {"id": "existing", "title": "原稿", "updatedAt": "2026-01-01T00:00:00.000Z",
               "llmConfig": {"provider": "openai", "apiKey": "sk-private-legacy"}, "unknown": {"k": True}}
        chapter = {"chapterNumber": 1, "title": "雾港", "content": SOURCE, "status": "completed"}
        job_file = legacy / "jobs" / "existing.json"
        job_file.write_text(json.dumps(job), encoding="utf-8")
        (directory / "1.json").write_text(json.dumps(chapter), encoding="utf-8")
        store = Store(legacy)
        self.assertEqual(store.get_job_record("existing"), {**job, "factsGeneration": 0})
        self.assertEqual(store.get_chapter("existing", 1), {**chapter, "version": chapter_version(chapter)})
        self.assertEqual(store.get_job("existing")["llmConfig"]["apiKey"], "sk-p****gacy")
        job_file.write_text(json.dumps({**job, "title": "重复旧档"}), encoding="utf-8")
        self.assertEqual(Store(legacy).get_job_record("existing"), {**job, "factsGeneration": 0})

    def test_opens_legacy_database_and_preserves_fingerprints(self):
        fixture = json.loads(FIXTURE.read_text(encoding="utf-8"))
        job = fixture["job"]
        legacy_id = job["id"]
        with closing(sqlite3.connect(self.store.path)) as db, db:
            db.execute("INSERT INTO jobs VALUES (?, ?)", (legacy_id, json.dumps(job)))
            db.executemany("INSERT INTO chapters VALUES (?, ?, ?)", [
                (legacy_id, row["chapterNumber"], json.dumps(row)) for row in fixture["chapters"]
            ])
        reopened = Store(self.store.directory)
        rows = reopened.get_chapters(legacy_id)
        self.assertEqual(reopened.get_job_record(legacy_id)["title"], fixture["title"])
        self.assertEqual(reopened.get_job_record(legacy_id)["completedChapters"], 2)
        self.assertEqual(rows, [{**row, "version": chapter_version(row)} for row in fixture["chapters"]])
        self.assertEqual(rows[1]["status"], "needs_review")
        self.assertEqual(manuscript_fingerprint(rows[:1]), fixture["fingerprint"])
        self.assertEqual(volume_source_hash(rows[:1]), fixture["archiveHash"])
        facts = reopened.get_canonical_facts(legacy_id)
        self.assertEqual([entry["chapter"] for entry in facts["factHistory"]], [1])

        reopened.save_verified_chapter(legacy_id, 3, {**rows[0], "status": "needs_review"}, INITIAL_MEMORY, long_memory=True)
        self.assertEqual(reopened.get_job_record(legacy_id)["completedChapters"], 3)
        self.assertEqual(reopened.get_canonical_facts(legacy_id), facts)
