"""Read-only projections of revision checkpoints and live batch activity."""

import json
from collections import Counter, OrderedDict, defaultdict
from contextlib import closing
from difflib import SequenceMatcher
from threading import Event, Lock

from .revision_store import FINAL_STATUSES, STAGE_LABELS, STAGE_NODES, phase_signature
from .workflow import WorkerError


VIS_DATA_VERSION = 2
NODES = ("prepare", "audit", "ledger", "edit", "hard", "review", "repair", "finish")
EDGES = (
    ("start", "prepare"), ("prepare", "audit"), ("audit", "ledger"), ("ledger", "edit"),
    ("edit", "hard"), ("hard", "review"), ("hard", "repair"), ("hard", "finish"),
    ("review", "ledger"), ("review", "repair"), ("review", "finish"),
    ("repair", "edit"), ("repair", "finish"),
)
DIFF_INPUT_LIMIT = 4096
EXCERPT_LIMIT = 240
DETAIL_LIMIT = 50


def _by_number(rows):
    return {row["chapterNumber"]: row for row in rows if isinstance(row, dict) and type(row.get("chapterNumber")) is int}


def _index(rows, *, global_scope=False):
    by_chapter = defaultdict(list)
    for row in rows:
        numbers = row.get("chapters") or ([row["chapter"]] if row.get("chapter") is not None else [])
        if not numbers and global_scope:
            by_chapter[None].append(row)
        for number in numbers:
            by_chapter[number].append(row)
    return by_chapter


def _inferred_graph(record, products, node):
    work = record.get("work") or {}
    amendments = record.get("autoAmendments", 0)
    attempt = work.get("attempt", 0)
    edges = Counter()
    main = not (record.get("targeted") and record.get("cycleBaseTurn") is None)
    if products.get(("v2-map", "all")) or node != "prepare":
        edges["start->prepare"] = 1
    if main and (record.get("ledgerVersion") or node in ("audit", "ledger")):
        edges["prepare->audit"] = 1
    if main and record.get("ledgerVersion"):
        edges["audit->ledger"] = 1
    if amendments:
        ledger_updates = max(0, record.get("ledgerVersion", 0) - 1)
        completed = min(amendments, ledger_updates)
        edges["review->ledger"] = completed + int((record.get("ledgerIntent") or {}).get("kind") == "semantic_delta")
        edges["ledger->edit"] = amendments + int(completed == amendments and node in ("edit", "hard", "review", "finish"))
        edges["edit->hard"] = amendments + int(node in ("hard", "review", "finish") and completed == amendments)
        edges["hard->review"] = amendments + int(node == "review" and completed == amendments)
    else:
        if record.get("ledgerVersion") and node in ("edit", "hard", "review", "finish") and main:
            edges["ledger->edit"] = 1
        if products.get(("v2-draft", "all")) and node in ("hard", "review", "finish"):
            edges["edit->hard"] = 1
        if node == "review" or products.get(("v2-semantic-status", str(work.get("turn", 0)))):
            edges["hard->review"] = 1
    if attempt:
        # The attempt is reserved in repair_v2 before the next edit starts.
        edges["repair->edit"] = max(0, attempt - int(node in ("hard", "review") and not record.get("editProgress")))
    nodes = Counter()
    for key, visits in edges.items():
        _, target = key.split("->")
        nodes[target] += visits
    nodes["repair"] = max(nodes["repair"], attempt)
    nodes[node] = max(nodes[node], 1)
    return nodes, edges


def _graph_and_timeline(record, products):
    node = STAGE_NODES.get(record.get("stage"), record.get("stage")) or "prepare"
    telemetry = products.get(("v2-telemetry", "all")) or {}
    quality = telemetry.get("countQuality", "exact") if telemetry else "inferred"
    counts = Counter(telemetry.get("nodeVisits", {}))
    traversals = Counter(telemetry.get("edgeVisits", {}))
    events = telemetry.get("events", [])
    total = telemetry.get("totalEvents", 0)
    if quality == "inferred":
        lower_nodes, lower_edges = _inferred_graph(record, products, node)
        counts |= lower_nodes
        traversals |= lower_edges
        if not events:
            checkpoint = {"type": "checkpoint", "node": node, "stage": record.get("stage"),
                          "at": record.get("updatedAt") or record.get("createdAt"), "progressSeq": record["progressSeq"],
                          **{key: record["passInfo"][key] for key in ("turn", "attempt", "ledgerVersion", "loopKind")}}
            loops = record["passInfo"]["autoAmendments"]
            events = [{**checkpoint, "type": "semantic_delta", "node": "ledger", "stage": "ledger", "at": None,
                       "ledgerVersion": max(1, record["passInfo"]["ledgerVersion"] - loops + index)}
                      for index in range(min(loops, 79))]
            events.append(checkpoint)
            total = len(events)
    nodes = [{"id": name, "label": STAGE_LABELS[name], "visits": counts[name]} for name in NODES]
    keys = dict.fromkeys([*(f"{start}->{end}" for start, end in EDGES), *traversals])
    edges = [{"id": key, "from": start, "to": end, "visits": traversals[key]}
             for key in keys for start, end in [key.split("->")]]
    return (
        {"activeNode": node if record["status"] == "running" else None,
         "activeEdge": telemetry.get("lastEdge") if record["status"] == "running" else None,
         "lastNode": telemetry.get("lastNode") or (node if counts[node] else None),
         "lastEdge": telemetry.get("lastEdge"),
         "errorNode": node if record["status"] == "error" else None,
         "countQuality": quality, "nodes": nodes, "edges": edges},
        {"countQuality": quality, "truncated": bool(telemetry.get("truncated")), "totalEvents": total, "events": events},
    )


def _validation_entry(row):
    result = {}
    for key in ("stage", "id", "chapter", "field", "patchIndex", "reason", "anchor"):
        value = row.get(key)
        if type(value) is int or isinstance(value, str):
            result[key] = value[:EXCERPT_LIMIT] if isinstance(value, str) else value
    for key in ("chapters", "issueIds", "repairIds"):
        if isinstance(row.get(key), list):
            result[key] = [item[:EXCERPT_LIMIT] if isinstance(item, str) else item for item in row[key]
                           if type(item) is int or isinstance(item, str)]
    return result


def _clip_change(row):
    return {key: value[:EXCERPT_LIMIT] if isinstance(value, str) else value
            for key, value in row.items() if key in ("chapter", "field", "reason", "before", "after")}


def _excerpt_fields(row, short, long=()):
    result = {}
    for key in (*short, *long):
        value = row.get(key)
        if isinstance(value, str):
            result[key] = value[:650 if key in long else EXCERPT_LIMIT]
        elif type(value) in (int, bool) or key == "chapter" and value is None and key in row:
            result[key] = value
    return result


def _passage(row):
    return _excerpt_fields(row, ("chapter", "field", "quote", "sourceId", "ruleId", "decision", "authorQuote"))


def _excerpt_list(row, key, limit, project):
    values = row.get(key)
    return [project(value) for value in values[:limit] if isinstance(value, dict)] if isinstance(values, list) else []


def _chapter_scope(row, key):
    values = row.get(key)
    return [n for n in values[:DETAIL_LIMIT] if type(n) is int] if isinstance(values, list) else []


def _finding(row):
    result = _excerpt_fields(row, ("id", "chapter", "field", "priority", "quote", "origin", "pendingVerification"),
                             ("problem", "reason"))
    if isinstance(repair := row.get("repair"), dict):
        result["repair"] = {**_excerpt_fields(repair, ("id",), ("fix",)),
                            "basis": _excerpt_list(repair, "basis", 4, _passage),
                            "affectedChapters": _chapter_scope(repair, "affectedChapters")}
        if isinstance(target := repair.get("target"), dict):
            result["repair"]["target"] = _passage(target)
    return result


def _decision(row):
    return {**_excerpt_fields(row, ("id", "chapter", "decision", "priority", "category", "field", "quote", "match"),
                              ("problem", "reason", "suggestion")),
            "chapters": _chapter_scope(row, "chapters"),
            "evidence": _excerpt_list(row, "evidence", 8, _passage)}


def _repair_review(row):
    result = _excerpt_fields(row, ("id", "chapter", "priority", "status", "quote"), ("problem", "reason"))
    if isinstance(proof := row.get("proof"), dict):
        result["proof"] = _passage(proof)
    return result


def _diff(before, after):
    hunks = []
    truncated = False

    def append(kind, old, new, start=0, end=0):
        nonlocal truncated
        truncated |= len(old) > EXCERPT_LIMIT or len(new) > EXCERPT_LIMIT
        hunks.append({"kind": kind, "before": old[:EXCERPT_LIMIT], "after": new[:EXCERPT_LIMIT],
                      "beforeStart": start, "afterStart": end})

    if before["title"] != after["title"]:
        append("title", before["title"], after["title"])
    old, new = before["content"], after["content"]
    if old != new:
        if max(len(old), len(new)) <= DIFF_INPUT_LIMIT:
            matcher = SequenceMatcher(None, old, new)
            for kind, i, j, k, l in matcher.get_opcodes():
                if kind != "equal":
                    append(kind, old[i:j], new[k:l], i, k)
        else:
            # A linear common prefix locates the change even beyond the scan cap.
            i = next((i for i, (left, right) in enumerate(zip(old, new)) if left != right), min(len(old), len(new)))
            suffix = next((j for j, (left, right) in enumerate(zip(reversed(old), reversed(new)))
                           if j >= min(len(old), len(new)) - i or left != right), min(len(old), len(new)) - i)
            old_end, new_end = len(old) - suffix, len(new) - suffix
            kind = "insert" if i == old_end else "delete" if i == new_end else "replace"
            truncated |= max(old_end - i, new_end - i) > DIFF_INPUT_LIMIT
            append(kind, old[i:min(old_end, i + EXCERPT_LIMIT + 1)],
                   new[i:min(new_end, i + EXCERPT_LIMIT + 1)], i, i)
    return {"truncated": truncated or len(hunks) > 8, "totalHunks": len(hunks), "hunks": hunks[:8]}


class RevisionVisualBuilder:
    def __init__(self, revisions):
        self.revisions = revisions
        self.store = revisions.store
        self._cache = OrderedDict()
        self._in_flight = {}
        self._lock = Lock()

    def _record(self, db, job, run):
        # Use the workflow's ownership and version checks and the same read
        # transaction for the cache key and all products on a cache miss.
        record = self.revisions.require(job, run, db=db)
        if record.get("workflowVersion") != 2:
            raise WorkerError("旧版修订已退役。", 409, "REVISION_V1_RETIRED")
        return record

    def _live(self, record):
        seq, units = self.revisions.live_units(record["id"], record["ownerEpoch"])
        known = record["status"] == "running" and record["ownerId"] == self.revisions.owner_id
        return {"liveSeq": seq, "activeKnown": known, "activeUnits": units if known else []}

    def visual(self, job, run):
        while True:
            with closing(self.store.read_only()) as db:
                db.execute("BEGIN")
                record = self._record(db, job, run)
                key = (run, record.get("updatedAt"), record["progressSeq"], VIS_DATA_VERSION)
                with self._lock:
                    if key in self._cache:
                        baseline = self._cache[key]
                        self._cache.move_to_end(key)
                        break
                    pending = self._in_flight.get(key)
                    if pending is None:
                        self._in_flight[key] = Event()
                if pending is None:
                    try:
                        baseline = self._project(db, record)
                        with self._lock:
                            self._cache[key] = baseline
                            if len(self._cache) > 16:
                                self._cache.popitem(last=False)
                    finally:
                        with self._lock:
                            self._in_flight.pop(key).set()
                    break
            # A waiting request does not hold the lock or pin a SQLite snapshot.
            pending.wait()
        return {**baseline, **self._live(record)}

    def chapter(self, job, run, number):
        with closing(self.store.read_only()) as db:
            db.execute("BEGIN")
            record = self._record(db, job, run)
            if number < 1 or number > (1 << 63) - 1:
                raise WorkerError("找不到这一章。", 404, "REVISION_CHAPTER_NOT_FOUND")
            detail = self._project(db, record, chapter_number=number)
        detail["active"] = any(number in unit["chapters"] for unit in self._live(record)["activeUnits"])
        return detail

    @staticmethod
    def _products(db, record, chapter_number):
        run = record["id"]
        work = record.get("work") or {}
        turn = str(work.get("turn", 0))
        cycle = record.get("cycleBaseTurn")
        version = str(record.get("ledgerVersion", 0))
        keys = [
            ("v2-map", "all"), ("v2-draft", "all"), ("v2-base", "all"),
            ("v2-ledger", version), ("v2-semantic-status", turn), ("v2-findings", "all"),
            ("v2-telemetry", "all"), ("v2-result", turn),
            ("v2-restored", "all" if cycle is None else f"cycle-{cycle}"),
        ]
        if cycle is not None and str(cycle) != turn:
            keys.append(("v2-result", str(cycle)))
        keys.extend((kind, slot) for n in range(work.get("attempt", 0) + 1)
                    for kind, slot in (("v2-changes", f"v2-edit-{turn}-{n}"), ("v2-repair-review", f"{turn}-{n}"),
                                       ("v2-validation-edit", f"v2-edit-{turn}-{n}")))
        result = {}
        for kind, slot in keys:
            if kind in ("v2-draft", "v2-base") and chapter_number is not None:
                row = db.execute("""
                    SELECT j.value FROM revision_units u
                    LEFT JOIN json_each(u.payload) j
                      ON CASE WHEN j.type='object' THEN json_extract(j.value, '$.chapterNumber') END = ?
                    WHERE u.run_id=? AND u.kind=? AND u.slot=?
                    ORDER BY j.key DESC LIMIT 1
                """, (chapter_number, run, kind, slot)).fetchone()
                if row:
                    result[kind, slot] = [json.loads(row[0])] if row[0] is not None else []
            elif kind == "v2-result" and chapter_number is not None:
                row = db.execute("""
                    SELECT json_remove(u.payload, '$.candidate'), json_type(u.payload, '$.candidate'), j.value
                    FROM revision_units u
                    LEFT JOIN json_each(u.payload, '$.candidate') j
                      ON CASE WHEN j.type='object' THEN json_extract(j.value, '$.chapterNumber') END = ?
                    WHERE u.run_id=? AND u.kind=? AND u.slot=?
                    ORDER BY j.key DESC LIMIT 1
                """, (chapter_number, run, kind, slot)).fetchone()
                if row:
                    result[kind, slot] = json.loads(row[0])
                    if row[1] == "array":
                        result[kind, slot]["candidate"] = [json.loads(row[2])] if row[2] is not None else []
            else:
                row = db.execute("SELECT payload FROM revision_units WHERE run_id=? AND kind=? AND slot=?",
                                 (run, kind, slot)).fetchone()
                if row:
                    result[kind, slot] = json.loads(row[0])
        return result

    @staticmethod
    def _receipt_batches(db, run, kinds, batches):
        mapped = {row["id"]: row["chapters"] for row in batches}
        slots = ",".join("?" for _ in kinds)
        rows = db.execute(f"""
            SELECT rowid, slot, json_extract(payload, '$.chapters'), json_extract(payload, '$.ledgerVersion')
            FROM revision_units WHERE run_id=? AND kind IN ({slots})
        """, (run, *kinds))
        for order, slot, chapters, version in rows:
            if chapters is not None:
                batch = json.loads(chapters)
            else:
                base = slot.removeprefix("batch:").split(":ledger-")[0]
                batch = mapped.get(base, [])
            yield order, slot, version, batch

    def _legacy_edit_orders(self, db, run, buckets, mapping):
        orders = {}
        for order, _, _, chapters in self._receipt_batches(db, run, buckets, mapping):
            for n in chapters:
                orders[n] = max(orders.get(n, 0), order)
        # Old edit receipts may lack both explicit scope and a matching map slot.
        slots = ",".join("?" for _ in buckets)
        for n, order in db.execute(f"""
            SELECT json_extract(j.value, '$.chapterNumber'), MAX(u.rowid)
            FROM revision_units u, json_each(u.payload, '$.result.changed') j
            WHERE u.run_id=? AND u.kind IN ({slots}) AND j.type='object'
            GROUP BY 1
        """, (run, *buckets)):
            orders[n] = max(orders.get(n, 0), order)
        return orders

    def _reviewed_chapters(self, db, record, products, mapping, published, buckets):
        if record["stageBar"]["node"] not in ("review", "finish") and not published:
            return set()
        telemetry = products.get(("v2-telemetry", "all")) or {}
        if (review_pass := telemetry.get("reviewPass")) is not None:
            if review_pass.get("signature") == phase_signature(record, "review"):
                return set(review_pass["chapters"])
            return set()
        work = record.get("work") or {}
        turn = work.get("turn", 0)
        semantic = products.get(("v2-semantic-status", str(turn))) or {}
        aggregated = (semantic.get("attempt"), semantic.get("ledgerVersion")) == (
            work.get("attempt", 0), record.get("ledgerVersion"),
        )
        if not aggregated and (published or record["status"] not in ("running", "paused")
                               or record["stageBar"]["node"] != "review"):
            return set()
        run = record["id"]
        draft_order = 0
        edits = {}
        if not aggregated:
            draft = db.execute("SELECT rowid FROM revision_units WHERE run_id=? AND kind='v2-draft' AND slot='all'",
                               (run,)).fetchone()
            if turn and record["stage"] == "hotcheck" and draft is None:
                return set()
            draft_order = draft[0] if draft else 0
            edits = self._legacy_edit_orders(db, run, buckets, mapping)
        review = set()
        for order, slot, version, batch in self._receipt_batches(db, run, ("v2-soft",), mapping):
            if slot.startswith("join:") or version not in (None, record.get("ledgerVersion")):
                continue
            if order >= draft_order and all(edits.get(n, 0) <= order for n in batch):
                review.update(batch)
        if published:
            result = products[("v2-result", str(turn))]
            review.update(n for row in result.get("outcomes", []) if row.get("status") == "fixed"
                          for n in (row.get("chapters") or [row.get("chapter")]) if n is not None)
        return review

    def _project(self, db, record, chapter_number=None):
        run = record["id"]
        work = record.get("work") or {}
        turn, attempt = work.get("turn", 0), work.get("attempt", 0)
        products = self._products(db, record, chapter_number)

        def product(kind, slot="all", default=None):
            return products.get((kind, str(slot))) or default

        cycle = record.get("cycleBaseTurn")
        if cycle is None:
            if chapter_number is None:
                row = db.execute("SELECT json_extract(snapshot, '$.chapters') FROM revision_runs WHERE id=?", (run,)).fetchone()
                rows = json.loads(row[0]) if row and row[0] is not None else []
            else:
                # json_each exposes primitive strings as SQL text. Only objects contain chapter numbers.
                rows = [json.loads(value) for value, in db.execute("""
                    SELECT j.value FROM revision_runs r, json_each(r.snapshot, '$.chapters') j
                    WHERE r.id=? AND CASE WHEN j.type='object' THEN json_extract(j.value, '$.chapterNumber') END = ?
                    ORDER BY j.key
                """, (run, chapter_number)) if value is not None]
            original = _by_number(rows or [])
        else:
            original = _by_number(product("v2-result", cycle, {}).get("candidate") or [])
        if chapter_number is not None and chapter_number not in original:
            raise WorkerError("找不到这一章。", 404, "REVISION_CHAPTER_NOT_FOUND")
        restored = product("v2-restored", "all" if cycle is None else f"cycle-{cycle}", {})
        for number, fields in restored.items():
            if int(number) in original:
                original[int(number)] = {**original[int(number)], **{field: item["text"] for field, item in fields.items()}}

        result = product("v2-result", turn, {})
        published = record.get("candidateTurn") == turn and record["status"] in (*FINAL_STATUSES, "waiting_source", "archived")
        published = published and isinstance(result.get("candidate"), list)
        mapping = product("v2-map", default={})
        buckets = [f"v2-edit-{turn}-{n}" for n in range(attempt + 1)]
        current_bucket = buckets[-1]
        audit = {n for *_, batch in self._receipt_batches(db, run, ("v2-audit",), mapping.get("audit", [])) for n in batch}
        edits = {n for *_, batch in self._receipt_batches(db, run, (current_bucket,), mapping.get("edit", [])) for n in batch}
        node = record["stageBar"]["node"]
        draft = product("v2-draft")
        base = products.get(("v2-base", "all"))
        # A new turn can inherit a draft from its parent until its first edit aggregation.
        use_draft = node in ("hard", "review", "finish") or base is None
        current = _by_number(result["candidate"] if published else (draft if use_draft else base) or [])
        if not published and node == "edit":
            for row, in db.execute("""
                SELECT j.value FROM revision_units u, json_each(u.payload, '$.result.changed') j
                WHERE u.run_id=? AND u.kind=? AND j.type='object'
                  AND (? IS NULL OR CASE WHEN j.type='object' THEN json_extract(j.value,'$.chapterNumber') END = ?)
                ORDER BY u.rowid
            """, (run, current_bucket, chapter_number, chapter_number)):
                item = json.loads(row)
                current[item["chapterNumber"]] = item
        review = self._reviewed_chapters(db, record, products, mapping.get("edit", []), published, buckets)

        ledger = product("v2-ledger", record["passInfo"]["ledgerVersion"], {})
        changes = _index(result.get("changes", []) if published else
                         [row for slot in buckets for row in product("v2-changes", slot, [])])
        findings = _index(result.get("findings", []) if published else product("v2-findings", default=[]))
        repairs = _index(result.get("repairReviews", []) if published else
                         [row for n in range(attempt + 1) for row in product("v2-repair-review", f"{turn}-{n}", [])])
        pending = _index(result.get("validationPending", []) if published else
                         [{"stage": "edit", **row} for slot in buckets for row in product("v2-validation-edit", slot, [])],
                         global_scope=True)
        defects = _index(record.get("sourceDefects", mapping.get("preflight", {}).get("defects", [])))
        blocked = set(record.get("blockedChapters") or [])
        targets = work.get("targets")
        targets = set(targets) if targets is not None else None
        volumes = mapping.get("volumes") or [
            {"number": v["number"], "chapters": list(range(v["start"], v["end"] + 1))} for v in record.get("volumes", [])
        ]
        if not volumes:
            size = record.get("volumeSize") or 20
            volumes = [{"number": i // size + 1, "chapters": list(range(i + 1, min(i + size, record["chapterCount"]) + 1))}
                       for i in range(0, record["chapterCount"], size)]
        by_volume = {n: volume["number"] for volume in volumes for n in volume["chapters"]}

        def chapter_row(n):
            before = original[n]
            after = current.get(n, before)
            changed = before["title"] != after["title"] or before["content"] != after["content"]
            targeted = targets is None or n in targets
            state = ("source_defect" if n in defects or n in blocked else
                     "needs_review" if n in pending or n in findings else
                     "reviewed" if n in review else "changed" if changed else
                     "edited" if n in edits else "audited" if n in audit else "pending")
            return {"chapter": n, "volume": by_volume.get(n), "state": state, "targeted": targeted,
                    "changed": changed, "changeCount": len(changes.get(n, [])), "findingCount": len(findings.get(n, [])),
                    "titleChanged": before["title"] != after["title"],
                    "beforeChars": len(before["content"]), "afterChars": len(after["content"])}

        if chapter_number is not None:
            n = chapter_number
            chapter = chapter_row(n)
            before, after = original[n], current.get(n, original[n])
            decisions = _index(ledger.get("decisions", []), global_scope=True)
            detail_fields = ("chapter", "volume", "state", "targeted", "changed", "titleChanged", "beforeChars", "afterChars")
            return {"runId": run, "jobId": record["jobId"], **{key: chapter[key] for key in detail_fields},
                    "turn": turn, "attempt": attempt,
                    "ledgerVersion": record["passInfo"]["ledgerVersion"], "progressSeq": record["progressSeq"],
                    "originalTitle": before["title"], "currentTitle": after["title"],
                    "charDelta": chapter["afterChars"] - chapter["beforeChars"],
                    "diffBasis": "previous_candidate" if cycle is not None else "effective_source" if restored else "snapshot",
                    "decisions": [_decision(row) for row in [*decisions.get(n, []), *decisions.get(None, [])][:DETAIL_LIMIT]],
                    "changes": [_clip_change(row) for row in changes.get(n, [])],
                    "findings": [_finding(row) for row in findings.get(n, [])[:DETAIL_LIMIT]],
                    "repairReviews": [_repair_review(row) for row in repairs.get(n, [])[:DETAIL_LIMIT]],
                    "sourceDefects": defects.get(n, []),
                    "validationPending": [_validation_entry(row) for row in [*pending.get(n, []), *pending.get(None, [])]],
                    "diffPreview": _diff(before, after)}

        chapters = [chapter_row(n) for n in sorted(original)]
        by_chapter = {row["chapter"]: row for row in chapters}

        def stats(rows):
            return {"chapterCount": len(rows), "changedCount": sum(row["changed"] for row in rows),
                    "targetedCount": sum(row["targeted"] for row in rows),
                    "findingCount": sum(row["findingCount"] for row in rows),
                    "stateCounts": dict(Counter(row["state"] for row in rows))}

        volume_rows = [{"number": row["number"], "start": row["chapters"][0], "end": row["chapters"][-1],
                        **stats([by_chapter[n] for n in row["chapters"] if n in by_chapter])}
                       for row in volumes if row["chapters"]]
        graph, timeline = _graph_and_timeline(record, products)
        return {"runId": run, "workflowVersion": 2, "graph": graph, "timeline": timeline,
                "summary": stats(chapters), "volumes": volume_rows, "chapters": chapters,
                **{key: record.get(key) for key in ("jobId", "status", "stage", "updatedAt", "progressSeq", "ownerEpoch",
                                                   "overallProgress", "stageBar", "passInfo")}}
