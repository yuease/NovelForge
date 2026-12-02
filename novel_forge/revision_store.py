"""Durable snapshots and isolated work products for manuscript revision."""

import json
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from uuid import uuid4

from .revision_checks import compact_json


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class RevisionStore:
    def __init__(self, path):
        self.path = path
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
            db.execute(
                """UPDATE revision_runs SET status='paused'
                   WHERE status='running' AND json_extract(metadata, '$.workflowVersion')=2"""
            )

    def connect(self):
        db = sqlite3.connect(self.path, timeout=8)
        db.execute("PRAGMA foreign_keys=ON")
        return db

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
            db.execute("INSERT INTO revision_runs VALUES(?, ?, ?, 'paused', ?, ?)",
                       (run_id, job_id, timestamp(), compact_json(snapshot), compact_json(metadata)))
            db.executemany("INSERT INTO revision_units VALUES (?, ?, ?, ?)",
                           [(run_id, kind, str(slot), compact_json(value)) for kind, slot, value in products])
            if request_id:
                db.execute("INSERT INTO targeted_requests VALUES (?, ?, ?)", (job_id, request_id, run_id))
        return run_id

    def get(self, run_id):
        with closing(self.connect()) as db:
            row = db.execute("SELECT job_id,status,metadata FROM revision_runs WHERE id=?", (run_id,)).fetchone()
            if row is None:
                return None
            metadata = json.loads(row[2])
            turn = metadata.get("candidateTurn")
            if metadata.get("workflowVersion") == 2 and turn is not None and not metadata.get("candidateHash"):
                result = db.execute(
                    """SELECT json_extract(payload, '$.candidateHash') FROM revision_units
                       WHERE run_id=? AND kind='v2-result' AND slot=?""", (run_id, str(turn)),
                ).fetchone()
                if result:
                    metadata["candidateHash"] = result[0]
        return {"id": run_id, "jobId": row[0], "status": row[1], **metadata}

    def latest(self, job_id):
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT id FROM revision_runs WHERE job_id=? ORDER BY created_at DESC, rowid DESC LIMIT 1", (job_id,)
            ).fetchone()
        return self.get(row[0]) if row else None

    def latest_archive(self, job_id):
        with closing(self.connect()) as db:
            row = db.execute(
                """SELECT id FROM revision_runs
                   WHERE job_id=? AND COALESCE(json_extract(metadata, '$.workflowVersion'), 1)=1
                   ORDER BY created_at DESC, rowid DESC LIMIT 1""",
                (job_id,),
            ).fetchone()
        return self.get(row[0]) if row else None

    def record_failure(self, run_id, message, diagnostic, *, code, http_status=None, details=None):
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
        self.commit_revision(run_id, products=products, status="error", error=message, pauseRequested=False,
                             failureEvent=event_id)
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

    def update(self, run_id, status=None, **patch):
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT status,metadata FROM revision_runs WHERE id=?", (run_id,)).fetchone()
            data = {**json.loads(row[1]), **patch, "updatedAt": timestamp()}
            db.execute("UPDATE revision_runs SET status=?,metadata=? WHERE id=?",
                       (status or row[0], compact_json(data), run_id))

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
        with closing(self.connect()) as db, db:
            self._write_products(db, run_id, products)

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

    def commit_revision(self, run_id, *, expected=None, products=(), status=None, **patch):
        """Publish products and their workflow state together, rejecting old inputs."""
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            old_status, metadata = db.execute(
                "SELECT status,metadata FROM revision_runs WHERE id=?", (run_id,),
            ).fetchone()
            current = json.loads(metadata)
            if expected and any(current.get(key) != value for key, value in expected.items()):
                return False
            self._write_products(db, run_id, products)
            current.update(patch, updatedAt=timestamp())
            db.execute("UPDATE revision_runs SET status=?,metadata=? WHERE id=?",
                       (status or old_status, compact_json(current), run_id))
        return True
