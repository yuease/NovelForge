"""Durable snapshots and isolated work products for manuscript revision."""

import json
import os
import sqlite3
import threading
import weakref
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from .revision_checks import compact_json
from .storage import FileLockBusy, StorageError, exclusive_file_lock


_book_locks = weakref.WeakValueDictionary()
_book_locks_guard = threading.Lock()
_ownership_fields = ("status", "ownerId", "ownerEpoch")
FINAL_STATUSES = ("ready", "needs_review", "applied")
STAGE_NODES = {"repair": "edit", "hotfix": "edit", "recheck": "review", "hotcheck": "review"}
STAGE_LABELS = {
    "prepare": "准备原稿", "audit": "原稿审计", "ledger": "锁定台账", "edit": "分卷改写",
    "hard": "脚本硬检", "review": "逐批独立验收", "repair": "自动返修", "recheck": "返修复检",
    "hotfix": "定向热修", "hotcheck": "定向验收", "finish": "合稿交付",
}
MAIN_WEIGHTS = {
    "prepare": (0, 3), "audit": (3, 20), "ledger": (20, 32), "edit": (32, 72),
    "hard": (72, 78), "review": (78, 94), "finish": (94, 99),
}
HOTFIX_WEIGHTS = {
    "prepare": (0, 5), "ledger": (5, 18), "edit": (18, 58), "hotfix": (18, 58),
    "hard": (58, 66), "review": (66, 94), "hotcheck": (66, 94), "repair": (94, 98),
    "recheck": (94, 98), "finish": (98, 99),
}


def progress_fields(record, status, *, previous=None, reset=False, inferred=0, advance=False):
    work = record.get("work") or {}
    turn = work.get("turn", 0)
    stage = record.get("stage") or "prepare"
    done, total = record.get("done") or 0, record.get("total") or 0
    previous = record if previous is None else previous
    high = max(previous.get("overallHighWater", previous.get("overallProgress", 0)), inferred)
    intent = record.get("ledgerIntent") or {}
    amendments = record.get("autoAmendments", 0)
    attempt = work.get("attempt", 0)
    loop = record.get("progressLoop")
    if not loop:
        loop = ("restore" if record.get("sourceEpoch") else "semantic_delta" if amendments else
                "auto_repair" if attempt else "evaluation_round" if work.get("roundType") == "evaluation" else
                "manual_repair" if turn else "author_decision" if record.get("authorAnswers") else "none")
    weights = HOTFIX_WEIGHTS if turn and work.get("roundType") != "evaluation" else MAIN_WEIGHTS
    low, upper = weights.get(stage, (max(80, min(high, 97)), 97))
    raw = low + (upper - low) * min(max(done, 0), total) // max(total, 1)
    if weights is MAIN_WEIGHTS and stage not in weights and previous.get("stage") == stage:
        # Hold the start of this pass steady while its batches are committed.
        low = record.get("progressStageFloor", low)
        raw = low + (upper - low) * min(max(done, 0), total) // max(total, 1)
    elif weights is MAIN_WEIGHTS and stage not in weights:
        low = max(80, min(high, 97))
    state = {"running": "running", "paused": "paused", "error": "error",
             "waiting_author": "waiting", "waiting_source": "waiting"}.get(status, "pending")
    if reset:
        high = 0
    elif status in FINAL_STATUSES and record.get("candidateTurn") == turn:
        high, state = 100, "completed"
    elif status == "waiting_source":
        high = min(99, max(95, high))
    elif status == "running" or ("overallHighWater" not in previous and "overallProgress" not in previous):
        high = max(high, raw)
    if state == "running" and total > 0 and done >= total:
        state = "completed"
    node = STAGE_NODES.get(stage, stage)
    pass_info = {
        "turn": turn, "attempt": attempt, "ledgerVersion": record.get("ledgerVersion", 0),
        "autoAmendments": amendments, "loopKind": loop,
        "loopReason": intent.get("reason") or {
            "semantic_delta": "审校发现跨章联动", "auto_repair": "发现需要返修的问题",
            "manual_repair": "作者发起定向返修", "evaluation_round": "按新一轮评估继续修订",
            "restore": "可靠原文补齐", "author_decision": "作者确认待定口径",
        }.get(loop),
        "stagePass": 1 if reset else record.get("progressStagePass", 1),
        "reviewScope": record.get("reviewScope") or ("incremental" if work.get("targets") is not None else "full"),
        "affectedCount": len(record.get("affectedChapters") or work.get("targets") or []),
    }
    return {
        "progressSeq": previous.get("progressSeq", 0) + int(advance),
        "overallTurn": turn, "overallHighWater": high, "overallProgress": high,
        "progressStageFloor": low, "passInfo": pass_info,
        "stageBar": {"stage": stage, "node": node, "label": STAGE_LABELS.get(stage, stage),
                     "done": done, "total": total, "unit": "step" if stage in ("prepare", "hard", "finish") or
                     (stage == "ledger" and total == 1) else "batch", "status": state},
    }


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def legacy_high_water(db, run_id, record):
    work = record.get("work") or {}
    turn = work.get("turn", 0)
    hotfix = turn and work.get("roundType") != "evaluation"
    if "overallHighWater" in record:
        return record["overallHighWater"]
    floor = 0
    if record.get("candidateTurn") == turn:
        if record.get("sourceDefects") or record.get("sourceEpoch"):
            floor = 95
        elif record.get("stage") == "finish" and record.get("hasCandidate"):
            floor = 100
    if record.get("autoAmendments") or work.get("attempt"):
        floor = max(floor, 94 if record.get("autoAmendments") else (58 if hotfix else 78))
    rows = db.execute("""
        SELECT kind FROM revision_units WHERE run_id=? AND
          ((kind='v2-semantic-status' AND slot=? AND
            json_extract(payload,'$.ledgerVersion')=?) OR
           (kind='v2-hard' AND slot='all') OR kind=?)
        GROUP BY kind
    """, (run_id, str(turn), record.get("ledgerVersion"), f"v2-edit-{turn}-{work.get('attempt', 0)}"))
    kinds = {row[0] for row in rows}
    if "v2-semantic-status" in kinds:
        floor = max(floor, 94)
    node = STAGE_NODES.get(record.get("stage"), record.get("stage"))
    if not turn and "v2-hard" in kinds:
        floor = max(floor, 78)
    if not turn and "v2-edit-0-0" in kinds:
        floor = max(floor, 32)
    if record.get("ledgerVersion") and node not in ("prepare", "audit", "ledger"):
        floor = max(floor, 18 if hotfix else 32)
    return floor


def phase_signature(record, node, *inputs):
    work = record.get("work") or {}
    return sha256(compact_json([
        node, work.get("turn", 0), record.get("sourceEpoch", 0),
        work.get("attempt", 0) if node in ("edit", "hard", "review", "repair", "finish") else None,
        record.get("ledgerVersion", 0) if node in ("edit", "hard", "review", "repair", "finish") else None,
        *inputs,
    ]).encode("utf-8")).hexdigest()


class RevisionBusinessConflict(RuntimeError):
    pass


class RevisionStore:
    def __init__(self, path):
        self.path = Path(path).resolve()
        with closing(self.connect()) as db, db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript("""
                CREATE TABLE IF NOT EXISTS revision_runs (
                    id TEXT PRIMARY KEY, job_id TEXT NOT NULL,
                    created_at TEXT NOT NULL, status TEXT NOT NULL,
                    snapshot TEXT NOT NULL, metadata TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS revision_jobs ON revision_runs(job_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS targeted_requests (
                    job_id TEXT NOT NULL, request_id TEXT NOT NULL, run_id TEXT NOT NULL REFERENCES revision_runs(id),
                    PRIMARY KEY(job_id, request_id)
                );
                CREATE TABLE IF NOT EXISTS revision_units (
                    run_id TEXT NOT NULL REFERENCES revision_runs(id),
                    kind TEXT NOT NULL, slot TEXT NOT NULL, payload TEXT NOT NULL,
                    PRIMARY KEY(run_id, kind, slot)
                );
            """)

    @contextmanager
    def book_lock(self, job_id):
        key = sha256(compact_json([os.path.normcase(str(self.path)), job_id]).encode("utf-8")).hexdigest()
        with _book_locks_guard:
            local = _book_locks.get(key) or threading.Lock()
            _book_locks[key] = local
        if not local.acquire(blocking=False):
            raise FileLockBusy(job_id)
        try:
            with exclusive_file_lock(self.path.with_name(f".revision-{key}.lock")):
                yield
        finally:
            local.release()

    def recover_interrupted_runs(self) -> int:
        with closing(self.connect()) as db:
            jobs = db.execute(
                "SELECT DISTINCT job_id FROM revision_runs WHERE status='running' "
                "AND json_extract(metadata, '$.workflowVersion')=2"
            ).fetchall()
        count = 0
        for job_id, in jobs:
            try:
                with self.book_lock(job_id), closing(self.connect()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    rows = db.execute(
                        "SELECT id, metadata FROM revision_runs WHERE job_id=? AND status='running' "
                        "AND json_extract(metadata, '$.workflowVersion')=2", (job_id,),
                    ).fetchall()
                    for run_id, raw in rows:
                        record = json.loads(raw)
                        previous = {**record}
                        record.update(ownerId=None, ownerEpoch=record.get("ownerEpoch", 0) + 1,
                                      pauseRequested=False, updatedAt=timestamp())
                        self._advance(db, run_id, previous, "running", record, "paused")
                        count += db.execute(
                            "UPDATE revision_runs SET status='paused', metadata=? WHERE id=? AND status='running'",
                            (compact_json(record), run_id),
                        ).rowcount
            except FileLockBusy:
                continue
        return count

    def claim_run(self, run_id, *, expected_status, expected_epoch, owner_id, products=(), expected=None, **settings):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT job_id,status,metadata FROM revision_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                raise StorageError("修订任务归属已变化。", 409, "REVISION_OWNER_CONFLICT")
            job_id, status, raw = row
            current = json.loads(raw)
            epoch = current.get("ownerEpoch", 0)
            busy = db.execute(
                "SELECT 1 FROM revision_runs WHERE job_id=? AND id!=? AND status='running' "
                "AND json_extract(metadata, '$.workflowVersion')=2 LIMIT 1", (job_id, run_id),
            ).fetchone()
            if (current.get("workflowVersion") != 2 or status != expected_status or status == "running"
                    or epoch != expected_epoch or busy or not owner_id
                    or any(current.get(key) != value for key, value in (expected or {}).items())):
                raise StorageError("修订任务归属已变化。", 409, "REVISION_OWNER_CONFLICT")
            epoch += 1
            previous = {**current}
            current.update(settings, ownerId=owner_id, ownerEpoch=epoch, updatedAt=timestamp())
            self._advance(db, run_id, previous, status, current, "running")
            self._write_products(db, run_id, products)
            db.execute("UPDATE revision_runs SET status='running',metadata=? WHERE id=?", (compact_json(current), run_id))
        return owner_id, epoch

    def connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def read_only(self):
        return sqlite3.connect(f"{self.path.as_uri()}?mode=ro", timeout=8, uri=True)

    def targeted_request(self, job_id, request_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT run_id FROM targeted_requests WHERE job_id=? AND request_id=?",
                             (job_id, request_id)).fetchone()
        return row[0] if row else None

    @staticmethod
    def _legacy_targeted_matches(db, job_id, *, run_id=None, source, plan, since):
        rows = db.execute("""
            SELECT r.id, r.metadata, u.payload FROM revision_runs r
            LEFT JOIN revision_units u ON u.run_id=r.id AND u.kind='v2-hotfix' AND u.slot='1'
            WHERE r.job_id=? AND (
                json_extract(r.metadata, '$.targeted')=1
                OR (u.run_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1 FROM revision_units r0 WHERE r0.run_id=r.id AND r0.kind='v2-result' AND r0.slot='0'
                ))
            )
              AND NOT EXISTS (SELECT 1 FROM targeted_requests t WHERE t.run_id=r.id)
              AND ((? IS NOT NULL AND r.id=?) OR (? IS NULL AND (? IS NULL OR julianday(r.created_at)>=julianday(?))))
            """, (job_id, run_id, run_id, run_id, since, since))
        matches, uncertain = set(), set()
        for key, metadata, product in rows:
            if run_id == key:
                matches.add(key)
                continue
            record = json.loads(metadata)
            directive = json.loads(product) if product else {}
            work = record.get("work") or {}
            amendment = dict(directive.get("amendment") or {})
            amendment.pop("chapters", None)
            if ((source is not None and record.get("sourceVersion") != source) or directive.get("note") != plan.get("note")
                    or amendment != (plan.get("amendment") or {})):
                continue
            if work.get("turn") != 1 or work.get("attempt") != 0:
                # Repair rounds replace work.targets, so they no longer identify the original scope.
                uncertain.add(key)
            elif (work.get("targets") == plan.get("chapters")
                    and work.get("reviewChapters", []) == plan.get("reviewChapters", [])):
                matches.add(key)
        return matches, uncertain

    def has_unclaimed_targeted_run(self, job_id, *, source, plan, since, dispatched_orders):
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            matches, uncertain = self._legacy_targeted_matches(db, job_id, source=source, plan=plan, since=since)
            unclaimed = matches | uncertain
            if not unclaimed:
                return False
            bound = {row[0] for row in db.execute("SELECT request_id FROM targeted_requests WHERE job_id=?", (job_id,))}
            for request_id, order in dispatched_orders:
                if request_id in bound:
                    continue
                owned, ambiguous = self._legacy_targeted_matches(db, job_id, **order)
                if len(owned) == 1 and not ambiguous:
                    unclaimed -= owned
            return bool(unclaimed)

    def recover_targeted_request(self, job_id, request_id, *, run_id, source, plan, since):
        """Bind an old desk order only when its original run can be identified."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT run_id FROM targeted_requests WHERE job_id=? AND request_id=?",
                                  (job_id, request_id)).fetchone()
            if existing:
                return existing[0]
            if not run_id and not source:
                return None
            matches, uncertain = self._legacy_targeted_matches(db, job_id, run_id=run_id, source=source, plan=plan, since=since)
            if len(matches) == 1 and not uncertain:
                match, = matches
                db.execute("INSERT INTO targeted_requests VALUES (?, ?, ?)", (job_id, request_id, match))
                return match
            return None

    def has_other_running(self, job_id, run_id):
        with closing(self.connect()) as db:
            return db.execute(
                """SELECT 1 FROM revision_runs WHERE job_id=? AND id!=? AND status='running'
                   AND json_extract(metadata, '$.workflowVersion')=2 LIMIT 1""",
                (job_id, run_id),
            ).fetchone() is not None

    def create(self, run_id, job_id, snapshot, metadata, *, products=(), request_id=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            if request_id:
                existing = db.execute("SELECT run_id FROM targeted_requests WHERE job_id=? AND request_id=?",
                                      (job_id, request_id)).fetchone()
                if existing:
                    return existing[0]
            if metadata.get("workflowVersion") == 2:
                metadata = {**metadata, "updatedAt": metadata.get("updatedAt") or timestamp()}
                metadata.update(progress_fields(metadata, "paused", reset=True, advance=True))
            db.execute("INSERT INTO revision_runs VALUES(?, ?, ?, 'paused', ?, ?)",
                       (run_id, job_id, timestamp(), compact_json(snapshot), compact_json(metadata)))
            db.executemany("INSERT INTO revision_units VALUES (?, ?, ?, ?)",
                           [(run_id, kind, str(slot), compact_json(value)) for kind, slot, value in products])
            if request_id:
                db.execute("INSERT INTO targeted_requests VALUES (?, ?, ?)", (job_id, request_id, run_id))
            if metadata.get("workflowVersion") == 2:
                self._write_products(db, run_id, [("v2-telemetry", "all", {
                    "nodeVisits": {}, "edgeVisits": {}, "passSignatures": {}, "events": [],
                    "truncated": False, "totalEvents": 0,
                })])
        return run_id

    def get(self, run_id):
        with closing(self.read_only()) as db:
            db.execute("BEGIN")
            return self.read_record(db, run_id)

    @staticmethod
    def read_record(db, run_id, *, include_candidate_hash=True):
        row = db.execute("SELECT job_id,status,metadata,created_at FROM revision_runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            return None
        metadata = json.loads(row[2])
        turn = metadata.get("candidateTurn")
        if metadata.get("workflowVersion") == 2:
            metadata.setdefault("updatedAt", row[3])
            if include_candidate_hash and turn is not None and not metadata.get("candidateHash"):
                result = db.execute(
                    """SELECT json_extract(payload, '$.candidateHash') FROM revision_units
                       WHERE run_id=? AND kind='v2-result' AND slot=?""", (run_id, str(turn)),
                ).fetchone()
                if result:
                    metadata["candidateHash"] = result[0]
            if not {"progressSeq", "overallProgress", "passInfo", "stageBar"}.issubset(metadata):
                metadata.update(progress_fields(metadata, row[1], inferred=legacy_high_water(db, run_id, metadata)))
        return {"ownerId": None, "ownerEpoch": 0, **metadata, "id": run_id, "jobId": row[0], "status": row[1]}

    def latest(self, job_id):
        with closing(self.read_only()) as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT id FROM revision_runs WHERE job_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (job_id,)
            ).fetchone()
            return self.read_record(db, row[0]) if row else None

    def latest_archive(self, job_id):
        with closing(self.read_only()) as db:
            db.execute("BEGIN")
            row = db.execute(
                """SELECT id FROM revision_runs
                   WHERE job_id=? AND COALESCE(json_extract(metadata, '$.workflowVersion'), 1)=1
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
            return self.read_record(db, row[0]) if row else None

    def record_failure(self, run_id, message, diagnostic, *, code, http_status=None, details=None, expected=None):
        record = self.get(run_id)
        products = []
        event_id = None
        if not record.get("isMock"):
            event = {
                "stage": record.get("stage"), "done": record.get("done"), "total": record.get("total"),
                "ledgerVersion": record.get("ledgerVersion"), "candidateTurn": record.get("candidateTurn"),
                "message": diagnostic, "code": code, "httpStatus": http_status, "occurredAt": timestamp(),
                "details": details or {}, "afterRecovery": bool(record.get("recovery")),
            }
            event_id = uuid4().hex
            products.append(("editor-failure", event_id, event))
        if self.commit_revision(run_id, expected=expected, products=products, status="error", error=message, errorCode=code,
                                pauseRequested=False, failureEvent=event_id):
            return record["jobId"]

    def backfill_editor_failures(self):
        """Queue each book's current failed run once, including failures from before this release."""
        with closing(self.connect()) as db, db:
            db.execute("""
                INSERT OR IGNORE INTO revision_units(run_id, kind, slot, payload)
                SELECT r.id, 'editor-failure', 'legacy', json_object(
                    'stage', json_extract(r.metadata, '$.stage'), 'done', json_extract(r.metadata, '$.done'),
                    'total', json_extract(r.metadata, '$.total'), 'ledgerVersion', json_extract(r.metadata, '$.ledgerVersion'),
                    'candidateTurn', json_extract(r.metadata, '$.candidateTurn'),
                    'message', CASE WHEN json_extract(r.metadata, '$.error') LIKE '资金台账%'
                                    THEN json_extract(r.metadata, '$.error')
                                    ELSE '请查看修订面板中的原始报错。' END,
                    'occurredAt', json_extract(r.metadata, '$.updatedAt')
                )
                FROM revision_runs r
                WHERE r.status='error' AND json_extract(r.metadata, '$.workflowVersion')=2
                  AND COALESCE(json_extract(r.metadata, '$.isMock'), 0)=0
                  AND r.id=(SELECT latest.id FROM revision_runs latest WHERE latest.job_id=r.job_id
                            ORDER BY latest.created_at DESC, latest.rowid DESC LIMIT 1)
                  AND NOT EXISTS (SELECT 1 FROM revision_units u WHERE u.run_id=r.id AND u.kind='editor-failure')
                """)
        return self.pending_editor_failures()

    def pending_editor_failures(self, job_id=None):
        with closing(self.connect()) as db:
            rows = db.execute("""
                SELECT r.job_id, u.run_id, u.slot, u.payload
                FROM revision_units u JOIN revision_runs r ON r.id=u.run_id
                WHERE u.kind='editor-failure' AND json_extract(u.payload, '$.delivered') IS NULL
                  AND (? IS NULL OR r.job_id=?)
                ORDER BY u.rowid
                """, (job_id, job_id)).fetchall()
        return [(job, run, slot, json.loads(payload)) for job, run, slot, payload in rows]

    def latest_editor_failure(self, run_id):
        with closing(self.connect()) as db:
            row = db.execute("""
                SELECT slot, payload FROM revision_units WHERE run_id=? AND kind='editor-failure'
                ORDER BY json_extract(payload, '$.occurredAt') DESC, rowid DESC LIMIT 1
                """, (run_id,)).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    def update(self, run_id, status=None, *, expected=None, **patch):
        if not self.commit_revision(run_id, expected=expected, status=status, **patch):
            raise StorageError("修订任务归属已变化。", 409, "REVISION_OWNER_CONFLICT")

    def snapshot(self, run_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT snapshot FROM revision_runs WHERE id=?", (run_id,)).fetchone()
        return json.loads(row[0])

    def load(self, run_id, kind, slot):
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload FROM revision_units WHERE run_id=? AND kind=? AND slot=?", (run_id, kind, slot)
            ).fetchone()
        return json.loads(row[0]) if row else None

    def save(self, run_id, kind, slot, value):
        self.save_products(run_id, [(kind, slot, value)])

    def save_products(self, run_id, products):
        products = list(products)
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT status,metadata FROM revision_runs WHERE id=?", (run_id,)).fetchone()
            if row and row[0] == "running" and json.loads(row[1]).get("workflowVersion") == 2:
                for kind, _, _ in products:
                    prefix = "candidate-evaluation-history-"
                    if kind != "candidate-evaluation" and not (kind.startswith(prefix) and kind[len(prefix):].isdecimal()):
                        raise StorageError("运行中的修订产物需要当前任务归属。", 409, "REVISION_OWNER_CONFLICT")
            self._write_products(db, run_id, products)

    def save_candidate_evaluation(self, run_id, turn, state, *, expected, history=None):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("""
                SELECT json_extract(payload, '$.evaluationGeneration'), json_extract(payload, '$.progressSeq')
                FROM revision_units WHERE run_id=? AND kind='candidate-evaluation' AND slot=?
            """, (run_id, str(turn))).fetchone()
            actual = tuple(value or 0 for value in row) if row else None
            if actual != expected:
                return False
            products = [("candidate-evaluation", turn, state)]
            if history and history.get("report"):
                products.append((f"candidate-evaluation-history-{turn}", uuid4().hex, history))
            self._write_products(db, run_id, products)
            return True

    def mark_editor_failure_delivered(self, run_id, slot, diagnosis_id):
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT payload FROM revision_units WHERE run_id=? AND kind='editor-failure' AND slot=?",
                (run_id, str(slot)),
            ).fetchone()
            if row:
                event = json.loads(row[0])
                if event.get("diagnosisId") == diagnosis_id and event.get("delivered") is None:
                    self._write_products(db, run_id, [("editor-failure", slot, {**event, "delivered": True})])

    @staticmethod
    def _write_products(db, run_id, products):
        db.executemany("INSERT OR REPLACE INTO revision_units VALUES (?, ?, ?, ?)",
                       [(run_id, kind, str(slot), compact_json(value)) for kind, slot, value in products])

    def count(self, run_id, kind):
        with closing(self.connect()) as db:
            return db.execute("SELECT COUNT(*) FROM revision_units WHERE run_id=? AND kind=?", (run_id, kind)).fetchone()[0]

    def products(self, run_id, kind):
        with closing(self.connect()) as db:
            rows = db.execute("SELECT payload FROM revision_units WHERE run_id=? AND kind=?", (run_id, kind)).fetchall()
        return [json.loads(row[0]) for row in rows]

    def commit_revision(self, run_id, *, expected=None, products=(), status=None, telemetry=(), **patch):
        """Publish products and their workflow state together, rejecting old inputs."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT status,metadata FROM revision_runs WHERE id=?", (run_id,),
            ).fetchone()
            if row is None:
                return False
            old_status, metadata = row
            current = json.loads(metadata)
            v2 = current.get("workflowVersion") == 2
            view = {"ownerId": None, "ownerEpoch": 0, **current, "status": old_status}
            expected = expected or {}
            owned = False
            if v2 and old_status == "running":
                owned = bool(view["ownerId"]) and all(
                    key in expected and expected[key] == view[key] for key in _ownership_fields
                )
                if not owned:
                    return False
            if v2 and status == "running" and old_status != "running":
                return False
            if any(key in patch for key in _ownership_fields) or any(view.get(key) != value for key, value in expected.items()):
                if owned:
                    raise RevisionBusinessConflict("原文、台账或返修批次版本已变化，请继续当前断点。")
                return False
            previous = {**current}
            current.update(patch, updatedAt=timestamp())
            if v2 and old_status == "running" and status not in (None, "running"):
                current["ownerId"] = None
            if v2:
                self._advance(db, run_id, previous, old_status, current, status or old_status, telemetry)
            self._write_products(db, run_id, products)
            db.execute("UPDATE revision_runs SET status=?,metadata=? WHERE id=?",
                       (status or old_status, compact_json(current), run_id))
        return True

    def _advance(self, db, run_id, previous, old_status, current, status, marks=()):
        old_work, work = previous.get("work") or {}, current.get("work") or {}
        turn = work.get("turn", 0)
        new_turn = turn != old_work.get("turn", 0)
        reset = new_turn and status == "running"
        if reset:
            current.update(stage="prepare", done=0, total=1, progressStagePass=1,
                           progressLoop="evaluation_round" if work.get("roundType") == "evaluation" else "manual_repair")
        elif current.get("sourceEpoch", 0) != previous.get("sourceEpoch", 0):
            current["progressLoop"] = "restore"
        elif current.get("autoAmendments", 0) > previous.get("autoAmendments", 0):
            current["progressLoop"] = "semantic_delta"
        elif work.get("attempt", 0) > old_work.get("attempt", 0):
            current["progressLoop"] = "auto_repair"
        elif old_status == "waiting_author" and status == "running":
            current["progressLoop"] = "author_decision"

        inferred = 0
        if "overallHighWater" not in previous:
            inferred = progress_fields(previous, old_status, inferred=legacy_high_water(db, run_id, previous))["overallProgress"]
        current.update(progress_fields(current, status, previous=previous, reset=reset, inferred=inferred, advance=True))
        self._record_telemetry(db, run_id, previous, old_status, current, status, marks, new_turn)

    def _record_telemetry(self, db, run_id, previous, old_status, record, status, marks, new_turn):
        if (not marks and status == old_status and not new_turn and
                all(record.get(key) == previous.get(key) for key in ("ledgerVersion", "sourceEpoch", "autoAmendments"))):
            return
        row = db.execute("SELECT payload FROM revision_units WHERE run_id=? AND kind='v2-telemetry' AND slot='all'",
                         (run_id,)).fetchone()
        telemetry = json.loads(row[0]) if row else {
            "nodeVisits": {}, "edgeVisits": {}, "passSignatures": {}, "events": [], "totalEvents": 0,
            "countQuality": "inferred",
        }
        events = telemetry["events"]
        previous_length = len(events)

        def event(kind, node):
            events.append({"type": kind, "node": node, "stage": record.get("stage"),
                           "at": record["updatedAt"], "progressSeq": record["progressSeq"],
                           **{key: record["passInfo"][key] for key in ("turn", "attempt", "ledgerVersion", "loopKind")}})

        if new_turn:
            telemetry.pop("lastNode", None)
            telemetry.pop("lastEdge", None)
        for kind, node, signature, *coverage in marks:
            if kind == "review_snapshot":
                telemetry["reviewPass"] = {"signature": signature, "chapters": sorted(set(coverage[0]))}
                continue
            if kind == "review_batch":
                review = telemetry.get("reviewPass") or {}
                if review.get("signature") == signature:
                    review["chapters"] = sorted(set(review["chapters"]).union(coverage[0]))
                continue
            passes = telemetry["passSignatures"]
            current = passes.get(node) or {}
            same = current.get("signature") == signature
            if kind == "start" and not same:
                visits = telemetry["nodeVisits"]
                visits[node] = visits.get(node, 0) + 1
                edge = f"{telemetry.get('lastNode', 'start')}->{node}"
                edges = telemetry["edgeVisits"]
                edges[edge] = edges.get(edge, 0) + 1
                telemetry["lastNode"] = node
                telemetry["lastEdge"] = edge
                passes[node] = {"signature": signature, "turn": record["overallTurn"],
                                "count": (current.get("count", 0) if current.get("turn") == record["overallTurn"] else 0) + 1,
                                "completed": False}
                event("stage_started", node)
            elif kind == "complete" and same and not current.get("completed"):
                current["completed"] = True
                event("stage_completed", node)
            if node == record["stageBar"]["node"] and node in passes:
                record["progressStagePass"] = passes[node]["count"]
                record["passInfo"]["stagePass"] = passes[node]["count"]

        node = record["stageBar"]["node"]
        for field, kind in (("ledgerVersion", "ledger_upgraded"), ("sourceEpoch", "source_restored"),
                            ("autoAmendments", "semantic_delta")):
            if record.get(field, 0) > previous.get(field, 0):
                event(kind, node)
        if (record.get("work") or {}).get("attempt", 0) > (previous.get("work") or {}).get("attempt", 0):
            event("auto_repair", "repair")
        if status != old_status:
            kind = {"paused": "paused", "error": "error", "waiting_author": "waiting_author",
                    "waiting_source": "waiting_source", "applied": "applied", "archived": "archived",
                    "ready": "candidate_published", "needs_review": "candidate_published"}.get(status)
            if status == "running":
                kind = "turn_started" if new_turn or not previous.get("ownerEpoch") else "resumed"
            if kind:
                event(kind, node)
        telemetry["totalEvents"] += len(events) - previous_length
        telemetry["events"] = events[-80:]
        telemetry["truncated"] = telemetry["totalEvents"] > 80
        self._write_products(db, run_id, [("v2-telemetry", "all", telemetry)])
