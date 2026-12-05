import json
import threading
import unittest
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from novel_forge.app import create_app
from novel_forge.revision import RunOwner, _run_owner
from novel_forge.revision_checks import compact_json, partition, windows
from novel_forge.revision_store import timestamp
from novel_forge.revision_v2_checks import hard_review
from novel_forge.revision_visual import DETAIL_LIMIT, EXCERPT_LIMIT, _diff


class RevisionVisualTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.app = create_app(self.directory)
        self.client = self.enterContext(TestClient(self.app))
        self.runtime = self.app.state.revisions
        self.store = self.runtime.store
        self.url = "/api/jobs/book/revisions/run"

    def create(self, count, *, run="run", version=2, body="原稿正文。"):
        rows = [{"chapterNumber": n, "title": f"第{n}章", "content": body} for n in range(1, count + 1)]
        self.store.create(run, "book", {"title": "小说", "chapters": rows, "report": {}},
                          {"workflowVersion": version, "chapterCount": count, "volumeSize": 20,
                           "stage": "prepare", "done": 0, "total": 1, "createdAt": timestamp()})
        return rows

    def database_state(self):
        with closing(self.store.read_only()) as db:
            logical = tuple(db.iterdump())
        paths = (self.store.path, self.store.path.with_suffix(".sqlite3-wal"))
        return logical, tuple(path.read_bytes() if path.exists() else None for path in paths)

    def test_running_legacy_two_semantic_loops_read_only_then_first_write_seeds_high_water(self):
        rows = self.create(100)
        volumes = partition(rows, 20)
        by_number = {row["chapterNumber"]: row for row in rows}
        batches = windows(volumes, by_number, max_chars=15000, max_chapters=3)
        draft = [{**row, "content": "第7章改动。"} if row["chapterNumber"] == 7 else row for row in rows]
        work = {"turn": 0, "attempt": 0, "targets": [6, 7, 8], "feedback": []}
        self.store.save_products("run", [
            ("v2-map", "all", {"volumes": volumes, "audit": batches, "edit": batches}),
            ("v2-ledger", 3, {"decisions": []}), ("v2-draft", "all", draft),
            ("v2-audit", batches[0]["id"], {"result": {}}),
            ("v2-edit-0-0", "3:ledger-3", {"result": {"changed": [draft[6]]}, "ledgerVersion": 3}),
        ])
        with closing(self.store.connect()) as db, db:
            row, = db.execute("SELECT metadata FROM revision_runs WHERE id='run'").fetchone()
            metadata = json.loads(row)
            for key in ("progressSeq", "overallTurn", "overallHighWater", "overallProgress", "passInfo", "stageBar"):
                del metadata[key]
            metadata.update(ownerId="external", ownerEpoch=4, work=work, stage="edit", done=1, total=2,
                            autoAmendments=2, ledgerVersion=3, affectedChapters=[6, 7, 8], reviewScope="incremental")
            db.execute("UPDATE revision_runs SET status='running',metadata=? WHERE id='run'", (compact_json(metadata),))
            db.execute("DELETE FROM revision_units WHERE kind='v2-telemetry'")

        before = self.database_state()
        visual = self.client.get(self.url + "/visual").json()
        revision = self.client.get("/api/jobs/book/revisions").json()["revision"]
        self.assertEqual(self.database_state(), before)
        self.assertEqual(visual["graph"]["countQuality"], "inferred")
        self.assertEqual(visual["timeline"]["countQuality"], "inferred")
        self.assertFalse(visual["activeKnown"])
        self.assertEqual({row["id"]: row["visits"] for row in visual["graph"]["edges"]}["review->ledger"], 2)
        self.assertEqual(visual["progressSeq"], 0)
        self.assertEqual(visual["overallProgress"], 94)
        for key in ("progressSeq", "overallProgress", "passInfo", "stageBar"):
            self.assertEqual(visual[key], revision[key])
        self.assertEqual([row["chapter"] for row in visual["chapters"]], list(range(1, 101)))
        self.assertEqual([row["chapterCount"] for row in visual["volumes"]], [20] * 5)
        self.assertEqual(visual["volumes"][0]["changedCount"], 1)
        self.assertEqual(visual["chapters"][6]["state"], "changed")
        self.assertNotIn("原稿正文", json.dumps(visual, ensure_ascii=False))
        fence = {"status": "running", "ownerEpoch": 4, "ownerId": "external"}
        self.assertTrue(self.store.commit_revision("run", expected=fence, stage="ledger", done=0, total=1))
        self.assertEqual(self.store.get("run")["overallProgress"], 94)
        self.assertEqual(self.store.get("run")["progressSeq"], 1)

    def test_chapter_title_bounded_body_and_validation_allowlist(self):
        rows = self.create(2, body="前" * 12000 + "旧" * 5000 + "后" * 12000)
        candidate = [{**rows[0], "title": "新的标题", "content": rows[0]["content"].replace("旧", "改")}, rows[1]]
        pending = {"stage": "edit", "id": "VP-1", "chapter": 1, "reason": "待复核",
                   "sourceText": "PRIVATE SOURCE", "proposedText": "PRIVATE PROPOSAL",
                   "nested": {"sourceText": "PRIVATE NESTED"}, "issueIds": ["R001", {"sourceText": "PRIVATE ITEM"}]}
        self.store.commit_revision("run", status="needs_review", stage="finish", hasCandidate=True, candidateTurn=0,
                                   products=[("v2-result", 0, {"candidate": candidate, "validationPending": [pending]})])
        detail = self.client.get(self.url + "/chapters/1").json()
        self.assertEqual(detail["originalTitle"], "第1章")
        self.assertEqual(detail["currentTitle"], "新的标题")
        self.assertEqual(detail["validationPending"],
                         [{"stage": "edit", "id": "VP-1", "chapter": 1, "reason": "待复核", "issueIds": ["R001"]}])
        self.assertTrue(detail["diffPreview"]["truncated"])
        self.assertEqual([hunk["kind"] for hunk in detail["diffPreview"]["hunks"]], ["title", "replace"])
        self.assertEqual(detail["diffPreview"]["hunks"][1]["beforeStart"], 12000)
        self.assertTrue(all(len(hunk[side]) <= 240 for hunk in detail["diffPreview"]["hunks"] for side in ("before", "after")))
        for path in (self.url + "/chapters/3", self.url + "/chapters/0",
                     self.url.replace("/book/", "/else/") + "/chapters/1",
                     self.url.replace("/book/", "/else/") + "/visual"):
            self.assertEqual(self.client.get(path).status_code, 404)
        self.create(1, run="archived", version=1)
        for path in ("/visual", "/chapters/1"):
            response = self.client.get(self.url.replace("/run", "/archived") + path)
            self.assertEqual(response.status_code, 409)
            self.assertEqual(response.json()["code"], "REVISION_V1_RETIRED")

    def test_small_diff_distinguishes_operations_and_limits_hunks(self):
        before = {"title": "旧题", "content": "a-x-b-c-d-e-f-g-h-i-j-k-l-m-n-o"}
        after = {"title": "新题", "content": "a-b-Y-c-D-E-F-G-H-I-J-K-L-M-N-O"}
        preview = _diff(before, after)
        kinds = Counter(row["kind"] for row in preview["hunks"])
        self.assertTrue({"title", "delete", "insert", "replace"}.issubset(kinds))
        self.assertGreater(preview["totalHunks"], 8)
        self.assertEqual(len(preview["hunks"]), 8)

    def test_unsorted_sparse_chapters_use_chapter_number_in_all_products(self):
        first = {"chapterNumber": 1, "title": "第一章", "content": "第一章原文"}
        second = {"chapterNumber": 2, "title": "第二章", "content": "第二章原文"}
        edited = {**second, "title": "第二章新标题"}
        self.store.create("run", "book", {"chapters": [second, None, first]}, {
            "workflowVersion": 2, "chapterCount": 3, "stage": "prepare",
        })

        def check(second_changed):
            visual = self.client.get(self.url + "/visual").json()
            self.assertEqual([row["chapter"] for row in visual["chapters"]], [1, 2])
            for row in visual["chapters"]:
                detail = self.client.get(f"{self.url}/chapters/{row['chapter']}").json()
                for key in ("changed", "titleChanged", "state"):
                    self.assertEqual(detail[key], row[key])
                self.assertEqual(detail["changed"], row["chapter"] == 2 and second_changed)
            self.assertEqual(self.client.get(self.url + "/chapters/3").status_code, 404)

        self.store.update("run", stage="edit")
        self.store.commit_revision("run", products=[("v2-draft", "all", [None, edited])])
        check(True)
        self.store.commit_revision("run", products=[("v2-base", "all", [None, first])])
        check(False)
        self.store.commit_revision("run", products=[("v2-base", "all", [None, edited])])
        check(True)
        self.store.commit_revision("run", status="ready", stage="finish", candidateTurn=0,
                                   products=[("v2-result", 0, {"candidate": [edited, None]})])
        check(True)

        self.store.commit_revision("run", status="ready", stage="finish", candidateTurn=1, cycleBaseTurn=0,
                                   work={"turn": 1, "attempt": 0},
                                   products=[("v2-result", 0, {"candidate": [edited, None, first]}),
                                             ("v2-result", 1, {"candidate": [None, first, second]})])
        check(True)
        detail = self.client.get(self.url + "/chapters/2").json()
        self.assertEqual((detail["originalTitle"], detail["currentTitle"], detail["diffBasis"]),
                         (edited["title"], second["title"], "previous_candidate"))
        self.store.commit_revision("run", products=[("v2-result", 0, {"candidate": [None, edited]})])
        self.assertEqual(self.client.get(self.url + "/chapters/1").status_code, 404)
        visual = self.client.get(self.url + "/visual").json()
        self.assertEqual([row["chapter"] for row in visual["chapters"]], [2])
        self.store.commit_revision("run", products=[("v2-result", 0, {"candidate": [None, {**first, "chapterNumber": 4}]})])
        visual = self.client.get(self.url + "/visual").json()
        detail = self.client.get(self.url + "/chapters/4")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(visual["chapters"][0]["state"], detail.json()["state"])

    def test_long_hard_findings_and_nested_review_evidence_are_bounded(self):
        body = "甲" * 50_000
        rows = self.create(2, body=body)
        chapters = {row["chapterNumber"]: row for row in rows}
        ledger = {"checks": [], "decisions": [], "rules": [], "financialFlows": []}
        findings = hard_review(chapters, chapters, ledger)
        self.assertTrue(any(len(row["quote"]) == 50_000 for row in findings))
        private = {"chapter": 2, "quote": body, "sourceText": "PRIVATE"}
        decision = {**private, "id": "R1", "decision": "adapt", "reason": body, "chapters": [2], "evidence": [private]}
        review = {**private, "id": "RF1", "status": "fixed", "problem": body, "proof": private}
        ledger["decisions"] = [decision] * (DETAIL_LIMIT + 1)
        self.store.commit_revision("run", status="ready", stage="finish", candidateTurn=0, ledgerVersion=1, products=[
            ("v2-ledger", 1, ledger),
            ("v2-result", 0, {"candidate": rows, "findings": findings, "repairReviews": [review] * (DETAIL_LIMIT + 1)}),
        ])
        response = self.client.get(self.url + "/chapters/2")
        self.assertEqual(response.status_code, 200)
        detail = response.json()
        self.assertTrue(all(len(row["quote"]) <= EXCERPT_LIMIT for row in detail["findings"]))
        self.assertEqual(len(detail["decisions"]), DETAIL_LIMIT)
        self.assertEqual(len(detail["repairReviews"]), DETAIL_LIMIT)
        self.assertEqual(len(detail["decisions"][0]["reason"]), 650)
        self.assertEqual(len(detail["decisions"][0]["evidence"][0]["quote"]), EXCERPT_LIMIT)
        self.assertEqual(len(detail["repairReviews"][0]["proof"]["quote"]), EXCERPT_LIMIT)
        self.assertNotIn("PRIVATE", response.text)
        self.assertLess(len(response.content), 400_000)

    def test_legacy_hotcheck_ignores_old_review_receipt_without_current_aggregate(self):
        rows = self.create(2)
        self.store.commit_revision("run", stage="hotcheck", ledgerVersion=1, work={"turn": 1, "targets": [1]},
                                   products=[("v2-soft", "batch:1", {"chapters": [1], "ledgerVersion": 1}),
                                             ("v2-draft", "all", [{**rows[0], "title": "新标题"}, rows[1]])])
        matrix = self.client.get(self.url + "/visual").json()["chapters"]
        self.assertEqual(matrix[0]["state"], "changed")
        self.assertEqual(self.client.get(self.url + "/chapters/1").json()["state"], "changed")

    def test_legacy_review_excludes_receipt_older_than_an_edit_reverting_to_original(self):
        rows = self.create(2)
        self.store.commit_revision("run", stage="review", ledgerVersion=1, products=[
            ("v2-soft", "batch:1", {"chapters": [1], "ledgerVersion": 1}),
            ("v2-edit-0-0", "1", {"chapters": [1], "result": {"changed": [rows[0]]}}),
            ("v2-draft", "all", rows),
        ])
        before = self.client.get(self.url + "/visual").json()["chapters"][0]
        self.assertFalse(before["changed"])
        self.assertEqual(before["state"], "edited")
        self.store.commit_revision("run", products=[("v2-soft", "batch:1", {"chapters": [1], "ledgerVersion": 1})])
        after = self.client.get(self.url + "/visual").json()["chapters"][0]
        self.assertEqual(after["state"], "reviewed")

    def test_legacy_publish_after_hard_block_does_not_reuse_a_previous_attempts_review(self):
        rows = self.create(2)
        old_review = {"chapters": [1, 2], "ledgerVersion": 1}
        old_outcome = {"chapter": 2, "status": "fixed"}
        self.store.commit_revision("run", products=[
            ("v2-soft", "batch:1", old_review),
            ("v2-semantic-status", 0, {"attempt": 0, "ledgerVersion": 1, "outcomes": [old_outcome]}),
        ])
        draft = [{**row, "content": f"{row['content']} 返修稿。"} for row in rows]
        blocker = {"chapter": 1, "priority": "P0", "problem": "硬检阻断", "quote": ""}
        self.store.commit_revision(
            "run", status="needs_review", stage="finish", candidateTurn=0, ledgerVersion=1,
            work={"turn": 0, "attempt": 2}, products=[
                ("v2-edit-0-2", "1", {"chapters": [1, 2], "result": {"changed": draft}}),
                ("v2-draft", "all", draft),
                ("v2-hard", "all", [blocker]),
                ("v2-result", 0, {"candidate": draft, "blocking": [blocker], "findings": [blocker],
                                  "outcomes": [old_outcome]}),
            ],
        )
        matrix = self.client.get(self.url + "/visual").json()["chapters"]
        self.assertEqual([row["state"] for row in matrix], ["needs_review", "changed"])
        self.assertEqual(self.client.get(self.url + "/chapters/2").json()["state"], "changed")

    def test_legacy_recheck_rejects_whole_batch_after_draft_or_earlier_attempt_edit(self):
        for newer in ("draft", "edit"):
            with self.subTest(newer=newer):
                run = f"run-{newer}"
                url = self.url.replace("/run", f"/{run}")
                rows = self.create(2, run=run)
                draft = [{**rows[0], "content": "只有第一章返修。"}, rows[1]]
                review = ("v2-soft", "batch:1", {"chapters": [1, 2], "ledgerVersion": 1})
                old_review = ("v2-semantic-status", 0, {"attempt": 0, "ledgerVersion": 1})
                draft_product = ("v2-draft", "all", draft)
                edit = ("v2-edit-0-1", "1", {"result": {"changed": [draft[0]]}})
                products = [review, old_review, draft_product] if newer == "draft" else [
                    old_review, draft_product, review, edit,
                ]
                owner, epoch = self.store.claim_run(run, expected_status="paused", expected_epoch=0,
                                                    owner_id=self.runtime.owner_id)
                fence = {"status": "running", "ownerId": owner, "ownerEpoch": epoch}
                self.assertTrue(self.store.commit_revision(run, expected=fence, stage="recheck", ledgerVersion=1,
                                                          work={"turn": 0, "attempt": 2}, products=products))
                visual = self.client.get(url + "/visual").json()
                self.assertEqual(visual["status"], "running")
                self.assertEqual([row["state"] for row in visual["chapters"]], ["changed", "pending"])
                self.assertEqual(self.client.get(url + "/chapters/2").json()["state"], "pending")
                self.assertTrue(self.store.commit_revision(run, expected=fence, products=[review]))
                visual = self.client.get(url + "/visual").json()
                self.assertEqual([row["state"] for row in visual["chapters"]], ["reviewed", "reviewed"])
                self.assertTrue(self.store.commit_revision(run, expected=fence, status="paused"))

    def test_chapter_number_above_sqlite_signed_integer_range_returns_not_found(self):
        self.create(2)
        response = self.client.get(self.url + "/chapters/9223372036854775808")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["code"], "REVISION_CHAPTER_NOT_FOUND")

    def test_warm_read_reuses_large_projection_while_live_updates_cross_threads(self):
        self.create(300, body="ORIGINAL " * 800)
        owner_id, epoch = self.store.claim_run("run", expected_status="paused", expected_epoch=0,
                                               owner_id=self.runtime.owner_id)
        builder = self.app.state.revision_visual
        before = self.client.get(self.url + "/visual").json()
        entered, release = threading.Event(), threading.Event()

        def work():
            context = _run_owner.set(RunOwner("run", owner_id, epoch))
            try:
                with (self.runtime.active_unit("run", "edit", "1", [1, 2]),
                      self.runtime.active_unit("run", "recheck", "join:20", [20, 21])):
                    entered.set()
                    release.wait(5)
            finally:
                _run_owner.reset(context)

        with patch.object(builder, "_project", wraps=builder._project) as build, ThreadPoolExecutor(2) as pool:
            worker = pool.submit(work)
            try:
                self.assertTrue(entered.wait(5))
                during = list(pool.map(lambda _: self.client.get(self.url + "/visual").json(), range(3)))
                self.assertEqual([entry["activeUnits"][0]["chapters"] for entry in during], [[1, 2]] * 3)
                self.assertEqual([entry["kind"] for entry in during[0]["activeUnits"]], ["edit", "join"])
                self.assertTrue(all(entry["activeKnown"] for entry in during))
                self.assertGreater(during[0]["liveSeq"], before["liveSeq"])
                self.assertEqual(during[0]["progressSeq"], before["progressSeq"])
            finally:
                release.set()
            worker.result(timeout=5)
            after = self.client.get(self.url + "/visual").json()
            self.assertGreater(after["liveSeq"], during[0]["liveSeq"])
            self.assertEqual(after["activeUnits"], [])
            build.assert_not_called()
        self.assertEqual(len(after["chapters"]), 300)

    def test_cold_build_coalesces_per_key_and_releases_waiters_on_failure(self):
        self.create(1, run="hot")
        builder = self.app.state.revision_visual
        builder.visual("book", "hot")
        for fails in (False, True):
            with self.subTest(fails=fails):
                run = f"cold-{fails}"
                self.create(1, run=run)
                entered, release, second_read = threading.Event(), threading.Event(), threading.Event()
                project, record = builder._project, builder._record
                calls, reads = [], []

                def slow_project(db, current, **kwargs):
                    calls.append(current["id"])
                    if len(calls) == 1:
                        entered.set()
                        release.wait(5)
                        if fails:
                            raise RuntimeError("projection failed")
                    return project(db, current, **kwargs)

                def track_record(db, job, key):
                    current = record(db, job, key)
                    if key == run:
                        reads.append(key)
                        if len(reads) == 2:
                            second_read.set()
                    return current

                with (patch.object(builder, "_project", side_effect=slow_project),
                      patch.object(builder, "_record", side_effect=track_record), ThreadPoolExecutor(3) as pool):
                    first = pool.submit(builder.visual, "book", run)
                    try:
                        self.assertTrue(entered.wait(3))
                        waiter = pool.submit(builder.visual, "book", run)
                        self.assertTrue(second_read.wait(3))
                        hot = pool.submit(builder.visual, "book", "hot")
                        self.assertEqual(hot.result(timeout=2)["runId"], "hot")
                        self.assertFalse(waiter.done())
                    finally:
                        release.set()
                    if fails:
                        with self.assertRaisesRegex(RuntimeError, "projection failed"):
                            first.result(timeout=3)
                    else:
                        self.assertEqual(first.result(timeout=3)["runId"], run)
                    self.assertEqual(waiter.result(timeout=3)["runId"], run)
                self.assertEqual(calls, [run] * (2 if fails else 1))
                self.assertEqual(builder._in_flight, {})

    def test_lru_and_timeline_are_bounded(self):
        for n in range(17):
            self.create(1, run=str(n))
            self.app.state.revision_visual.visual("book", str(n))
        cache = self.app.state.revision_visual._cache
        self.assertEqual(len(cache), 16)
        self.assertNotIn("0", {key[0] for key in cache})
        for n in range(85):
            self.store.commit_revision("16", telemetry=[("start", "audit", str(n)), ("complete", "audit", str(n))])
        timeline = self.app.state.revision_visual.visual("book", "16")["timeline"]
        self.assertEqual((timeline["totalEvents"], len(timeline["events"]), timeline["truncated"]), (170, 80, True))
