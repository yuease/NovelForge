"""Incremental CNMeme Wiki cache and evidence-based meme admission."""

import asyncio
import json
import math
import os
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from threading import Event
from types import MappingProxyType
from urllib.parse import quote
from uuid import uuid4

import httpx

from .feed_transport import PUBLIC_FEEDS, feed_source_key
from .http_bounds import BodyTooLarge, InvalidBodyEncoding
from .storage import _atomic_write_json


CNMEME_BASE_URL = "https://cnmeme.wiki"
CNMEME_USER_AGENT = "CNMemeWikiPlugin/1.0"
_CNMEME_PAGE_LIMIT = 30
DEFAULT_OVERLAP_MS = 30 * 60 * 1000
DEFAULT_AUTO_SYNC_MS = 6 * 60 * 60 * 1000
DEFAULT_MAX_AGE_DAYS = 7
ARCHIVE_PATH_ENV = "NOVEL_FORGE_MEME_ARCHIVE_SQLITE"
_ARCHIVED_BUILT_AT = "2026-11-05T12:48:06+08:00"
_ARCHIVE_REASON = "冷启动历史档案（2026-11-05 已收录老梗）"
_DAY_MS = 86_400_000
_URLS = re.compile(r"""https?://[^\s"'<>)\]]+""", re.I)
_ISO_DATE = re.compile(
    r"\b(20[0-9]{2})[-/]([0-9]{1,2})[-/]([0-9]{1,2})"
    r"(?:[T\s]([0-9]{1,2}):([0-9]{2})(?::([0-9]{2}))?(Z|[+-][0-9]{2}:?[0-9]{2})?)?\b",
    re.ASCII,
)
_CN_DATE = re.compile(r"(20[0-9]{2})\s*年\s*([0-9]{1,2})\s*月\s*([0-9]{1,2})\s*日")
_TERM_PUNCTUATION = re.compile(r"""[\s\-_·.,，。！？!?:：'"“”‘’()（）\[\]【】]+""")


def _record(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _strings(values):
    return [value for value in _list(values) if isinstance(value, str) and value]


def _unique(values):
    return list(dict.fromkeys(value for value in values if value))


def _timestamp_ms(value):
    if value is None or value == "":
        return None
    try:
        if type(value) in (int, float):
            return value if math.isfinite(value) and -62_135_596_800_000 <= value <= 253_402_300_799_999 else None
        if isinstance(value, datetime):
            parsed = value
        elif isinstance(value, date):
            parsed = datetime(value.year, value.month, value.day, tzinfo=timezone.utc)
        else:
            text = str(value).strip().replace("/", "-")
            parsed = datetime.fromisoformat(text)
            if len(text) == 10:
                parsed = parsed.replace(tzinfo=timezone.utc)
        return int(parsed.timestamp() * 1000)
    except (ValueError, OSError, OverflowError):
        return None


def _now_ms(now):
    specified = _timestamp_ms(now)
    return int(datetime.now(timezone.utc).timestamp() * 1000) if specified is None else specified


def _iso(milliseconds):
    return datetime.fromtimestamp(milliseconds / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def extract_provenance_from_text(text=""):
    text = str(text or "")
    urls = _unique(match[0].rstrip(".,;!?") for match in _URLS.finditer(text))
    dates = []
    for match in _ISO_DATE.finditer(text):
        year, month, day, hours, minutes, seconds, zone = match.groups()
        value = f"{year}-{int(month):02d}-{int(day):02d}"
        if hours is not None:
            value += f"T{int(hours):02d}:{minutes}:{seconds or '00'}{zone or ''}"
        stamp = _timestamp_ms(value)
        if stamp is not None:
            dates.append(stamp)
    for match in _CN_DATE.finditer(text):
        year, month, day = match.groups()
        stamp = _timestamp_ms(f"{year}-{int(month):02d}-{int(day):02d}")
        if stamp is not None:
            dates.append(stamp)
    return {"urls": urls, "dates": dates}


def _normalize_term(text):
    return _TERM_PUNCTUATION.sub("", str(text or "").lower()).strip()


def _independent_creators(records):
    """Link reposts and sources, and count credited original creators only once."""
    parents = {}

    def root(key):
        parents.setdefault(key, key)
        while parents[key] != key:
            parents[key] = parents[parents[key]]
            key = parents[key]
        return key

    credited = set()
    for entry in records:
        material = entry.get("sourceMaterialId")
        repost = entry.get("repostOf")
        if repost:
            reference = ("source", str(repost))
            if material:
                parents[root(("source", str(material)))] = root(reference)
            continue
        creator = _normalize_term(entry.get("creator"))
        if not creator or entry.get("isRepost"):
            continue
        key = ("creator", creator)
        credited.add(key)
        if material:
            parents[root(("source", str(material)))] = root(key)
    return len({root(key) for key in credited})


def _source_evidence(entry):
    spread = [item for item in _list(entry.get("spreadRecords")) if isinstance(item, dict)]
    hot = [item for item in _list(entry.get("hotListRecords")) if isinstance(item, dict)]
    video = _record(entry.get("sourceVideo") or entry.get("source_video"))
    dates = [_timestamp_ms(entry.get("sourceEarliestSpreadAt", entry.get("earliestSpreadAt"))),
             _timestamp_ms(video.get("published_at"))]
    urls = _strings(entry.get("heatEvidenceUrls"))
    if video.get("bvid"):
        urls.append(f"https://www.bilibili.com/video/{video['bvid']}")
    for item in (*spread, *hot):
        dates.append(_timestamp_ms(item.get("publishedAt") or item.get("published_at") or item.get("date")))
        if isinstance(item.get("url"), str):
            urls.append(item["url"])
    for field in ("summary", "contentHtml", "content_html", "originText"):
        provenance = extract_provenance_from_text(entry.get(field))
        dates.extend(provenance["dates"])
        urls.extend(provenance["urls"])
    earliest = min((stamp for stamp in dates if stamp is not None), default=None)
    includes_hot_records = bool(hot) or any(item.get("isHotList") or item.get("type") == "hot_list" for item in spread)
    raw_hot = entry.get("sourceHasHotListRecord", bool(entry.get("hasHotListRecord")) and not includes_hot_records)
    return {"sourceEarliestSpreadAt": _iso(earliest) if earliest is not None else None,
            "sourceHasHotListRecord": bool(raw_hot), "heatEvidenceUrls": _unique(urls)}


def _video_spread_record(video, spread):
    bvid = video.get("bvid")
    creator = video.get("creator_name")
    published = video.get("published_at")
    has_creator = isinstance(creator, str) and bool(creator.strip())
    if not (bvid or has_creator or _timestamp_ms(published) is not None):
        return None
    if bvid and any(item.get("sourceMaterialId") == bvid or str(bvid) in str(item.get("url") or "") for item in spread):
        return None
    record = {"creator": creator, "url": f"https://www.bilibili.com/video/{bvid}" if bvid else "",
              "publishedAt": published, "sourceMaterialId": bvid}
    return record if record not in spread else None


def evaluate_meme_admission(entry, *, now=None, max_age_days=DEFAULT_MAX_AGE_DAYS):
    now_ms = _now_ms(now)
    max_age = max_age_days * _DAY_MS
    evidence = _strings(entry.get("heatEvidenceUrls"))
    spread = [item for item in _list(entry.get("spreadRecords")) if isinstance(item, dict)]
    hot = [item for item in _list(entry.get("hotListRecords")) if isinstance(item, dict)]
    if video := _video_spread_record(_record(entry.get("sourceVideo")), spread):
        spread.append(video)
    times = []
    earliest_saved = _timestamp_ms(entry.get("sourceEarliestSpreadAt", entry.get("earliestSpreadAt")))
    if earliest_saved is not None and earliest_saved <= now_ms:
        times.append(earliest_saved)
    has_hot_list = bool(entry.get("sourceHasHotListRecord", entry.get("hasHotListRecord")))
    sources = []
    for item, dedicated_hot_list in [(item, False) for item in spread] + [(item, True) for item in hot]:
        if isinstance(item.get("url"), str):
            evidence.append(item["url"])
        stamp = _timestamp_ms(item.get("publishedAt") or item.get("published_at") or item.get("date"))
        if stamp is not None and stamp > now_ms:
            continue
        if stamp is not None:
            times.append(stamp)
        if dedicated_hot_list or item.get("isHotList") or item.get("type") == "hot_list":
            if stamp is None or now_ms - stamp <= max_age:
                has_hot_list = True
        else:
            sources.append(item)
    for provenance in (entry.get("summary"), entry.get("contentHtml") or entry.get("content_html")):
        extracted = extract_provenance_from_text(provenance)
        evidence.extend(extracted["urls"])
        times.extend(stamp for stamp in extracted["dates"] if stamp <= now_ms)

    earliest = min(times) if times else None
    earliest_iso = _iso(earliest) if earliest is not None else None
    creators = _independent_creators(sources)
    was_active = entry.get("status") == "active" or bool(entry.get("wasActive"))
    result = {"earliestSpreadAt": earliest_iso, "independentCreatorsCount": creators,
              "hasHotListRecord": has_hot_list, "heatEvidenceUrls": _unique(evidence),
              "verifiedAt": entry.get("verifiedAt"), "wasActive": was_active}
    if entry.get("historicalArchive") is True:
        return {**result, "status": "rejected_old", "statusReason": entry.get("statusReason") or _ARCHIVE_REASON,
                "earliestSpreadAt": earliest_iso or entry.get("archivedBuiltAt") or _ARCHIVED_BUILT_AT,
                "independentCreatorsCount": 0, "hasHotListRecord": False, "wasActive": False}
    if earliest is None:
        return {**result, "status": "pending_verification", "verifiedAt": None,
                "statusReason": "缺少可核实的公开最早传播时间（不使用词条编辑时间 updated_at），暂置待核验。"}
    if now_ms - earliest > max_age:
        reason = (f"已超过 {max_age_days} 天，已自动淘汰。" if was_active
                  else f"距今已超过 {max_age_days} 天，老梗不予入库。")
        return {**result, "status": "expired" if was_active else "rejected_old",
                "statusReason": f"最早传播时间（{earliest_iso[:10]}）{reason}"}
    if not has_hot_list and creators < 2:
        return {**result, "status": "pending_verification", "verifiedAt": None,
                "statusReason": f"满足 {max_age_days} 天内传播要求，但独立创作者数({creators})不足2且无热榜记录，暂置待核验。"}
    hot_note = "，含热榜记录" if has_hot_list else ""
    return {**result, "status": "active", "verifiedAt": entry.get("verifiedAt") or _iso(now_ms), "wasActive": True,
            "statusReason": f"已核验：{max_age_days}天内新梗（最早传播 {earliest_iso[:10]}），独立创作者 {creators} 位{hot_note}。"}


class _JsonCache:
    """One owner per cache file. Keep readers on the last durable snapshot."""

    def __init__(self, path, empty, validate, *, serialize=None):
        self.path = Path(path)
        self.lock = asyncio.Lock()
        self._empty = empty
        self._validate = validate
        self._serialize = serialize
        self.snapshot = None

    def _read(self):
        try:
            return self._validate(json.loads(self.path.read_text(encoding="utf-8-sig")))
        except (OSError, ValueError, RecursionError):
            return None

    async def load(self):
        if self.snapshot is None:
            async with self.lock:
                if self.snapshot is None:
                    saved = await asyncio.to_thread(self._read)
                    self.snapshot = saved if saved is not None else self._empty()
        return self.snapshot

    def _stage(self, path, snapshot):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(path, self._serialize(snapshot) if self._serialize else snapshot)

    async def save(self, snapshot, *, deadline=None):
        staged = self.path.with_name(f"{self.path.name}.stage.{uuid4().hex}")
        pending = asyncio.create_task(asyncio.to_thread(self._stage, staged, snapshot))
        try:
            await asyncio.shield(pending)
            async with self.lock:
                if deadline is not None and asyncio.get_running_loop().time() >= deadline:
                    raise TimeoutError()
                os.replace(staged, self.path)
                self.snapshot = snapshot
        except asyncio.CancelledError:
            def discard(finished):
                if not finished.cancelled():
                    finished.exception()
                staged.unlink(missing_ok=True)
            pending.add_done_callback(discard)
            raise
        except Exception:
            staged.unlink(missing_ok=True)
            raise


def _empty_store():
    return {
        "syncMeta": {
            "lastSuccessAt": None, "lastAttemptAt": None, "lastSyncedUpdatedAt": None, "overlapMs": DEFAULT_OVERLAP_MS,
            "autoRefreshIntervalMs": DEFAULT_AUTO_SYNC_MS, "usingCache": False, "lastError": None, "retryCount": 0,
            "lastSyncAdded": 0, "lastSyncUpdated": 0, "totalEntries": 0,
            "sourceKey": None, "sourceWatermarks": {}, "pendingScan": None,
        },
        "entries": {},
    }


def _stored_memes(saved):
    if not isinstance(saved, dict) or not isinstance(saved.get("entries"), dict):
        return None
    return _committed_snapshot({
        "syncMeta": {**_empty_store()["syncMeta"], **_record(saved.get("syncMeta"))},
        "entries": {slug: {**entry, **_source_evidence(entry)} for slug, entry in saved["entries"].items()
                    if isinstance(entry, dict)},
    })


def _terms(entry):
    return _unique(_normalize_term(item) for item in [entry.get("title"), *_strings(entry.get("aliases"))])


def _meme_url(slug):
    return f"{CNMEME_BASE_URL}/wiki/{quote(slug, safe='')}"


def _merge_entry(existing, incoming, detail, attempt_at):
    old = existing or {}
    detail = detail or {}
    merged = {**incoming, **detail}
    slug = old.get("slug") or merged.get("slug") or incoming["slug"]
    title = old.get("title") or merged.get("title") or slug
    aliases = _unique([*_strings(old.get("aliases")), *_strings(merged.get("aliases")),
                       merged.get("title") if merged.get("title") != old.get("title") else None])

    def provided(*keys, default=None):
        return next((merged[key] for key in keys if merged.get(key) is not None), default)

    def records(key):
        unique = {}
        items = [item for entry in (old, incoming, detail) for item in _list(entry.get(key)) if isinstance(item, dict)]
        if key == "spreadRecords":
            for entry in (old, incoming, detail):
                video = _record(entry.get("source_video") or entry.get("sourceVideo"))
                if record := _video_spread_record(video, items):
                    items.append(record)
        for item in items:
            unique.setdefault(json.dumps(item, ensure_ascii=False, sort_keys=True, separators=(",", ":")), item)
        return list(unique.values())

    evidence = [_source_evidence(old), *(_source_evidence({
        **entry, "sourceHasHotListRecord": entry.get("sourceHasHotListRecord", entry.get("hasHotListRecord")),
    }) for entry in (incoming, detail))]
    dates = [stamp for row in evidence if (stamp := row["sourceEarliestSpreadAt"]) is not None]
    return {
        "slug": slug, "title": title, "summary": merged.get("summary") or old.get("summary") or "",
        "tags": _unique([*_strings(old.get("tags")), *_strings(merged.get("tags"))]), "aliases": aliases,
        "mergedSlugs": _unique([*(_strings(old.get("mergedSlugs")) or [slug]), merged.get("slug"), incoming["slug"]]),
        "sourceUrl": _meme_url(slug), "updatedAt": merged.get("updated_at") or merged.get("updatedAt") or old.get("updatedAt") or attempt_at,
        "sourceVideo": provided("source_video", "sourceVideo", default=old.get("sourceVideo")),
        "contentHtml": provided("content_html", "contentHtml", default=old.get("contentHtml", "")),
        "detailFetchedAt": attempt_at if detail else old.get("detailFetchedAt"),
        "spreadRecords": records("spreadRecords"), "hotListRecords": records("hotListRecords"),
        "sourceEarliestSpreadAt": min(dates, key=_timestamp_ms) if dates else None,
        "heatEvidenceUrls": _unique(url for row in evidence for url in row["heatEvidenceUrls"]),
        "sourceHasHotListRecord": any(row["sourceHasHotListRecord"] for row in evidence),
        "verifiedAt": old.get("verifiedAt"), "status": old.get("status") or "pending_verification",
        "statusReason": old.get("statusReason") or "",
        "wasActive": bool(old.get("wasActive") or old.get("status") == "active"),
        "historicalArchive": bool(old.get("historicalArchive") or merged.get("historicalArchive")),
        "archivedBuiltAt": old.get("archivedBuiltAt") or merged.get("archivedBuiltAt"),
        **{field: provided(field, default=old.get(field, "")) for field in ("usageText", "originText", "otherText")},
    }


def _reverify(entries, now, max_age_days=DEFAULT_MAX_AGE_DAYS, *, checkpoint, preserve_verified_at=False):
    verified = {}
    for slug, entry in entries.items():
        checkpoint()
        result = evaluate_meme_admission(entry, now=now, max_age_days=max_age_days)
        if preserve_verified_at and entry.get("verifiedAt"):
            result["verifiedAt"] = entry["verifiedAt"]
        verified[slug] = {**entry, **result}
    return verified


def _snapshot_view(saved, now, max_age_days, *, checkpoint):
    return deepcopy({**saved, "entries": _reverify(saved["entries"], now, max_age_days, checkpoint=checkpoint)})


async def _cache_work(function, *args, deadline=None, **kwargs):
    cancelled = Event()
    expires = None if deadline is None else time.monotonic() + _remaining(deadline)

    def checkpoint():
        if cancelled.is_set() or (expires is not None and time.monotonic() >= expires):
            raise TimeoutError()

    try:
        return await asyncio.to_thread(function, *args, checkpoint=checkpoint, **kwargs)
    finally:
        cancelled.set()


class _MemeFetchError(RuntimeError):
    pass


class _MemeSyncUnresumable(RuntimeError):
    code = "MEME_SYNC_UNRESUMABLE"

    def __init__(self):
        super().__init__("上游未能在同一页返回锚点和新条目，无法安全续传梗库同步。")


class SyncOptionsError(RuntimeError):
    status = 400
    code = "INVALID_SYNC_OPTIONS"


class MemeSyncBusy(RuntimeError):
    status = 409
    code = "MEME_SYNC_BUSY"

    def __init__(self):
        super().__init__("梗库正在同步或导入，请稍后再试。")


def sync_integer(name, value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise SyncOptionsError(f"{name} must be an integer between {low} and {high}.")


def validate_custom_items(items):
    if items is not None and (not isinstance(items, list) or len(items) > 500):
        raise SyncOptionsError("customItems must be an array of at most 500 items.")


def _remaining(deadline):
    remaining = deadline - asyncio.get_running_loop().time()
    if remaining <= 0:
        raise TimeoutError()
    return remaining


async def _fetch_page(fetch, url, *, max_retries, backoff_base_ms, retries, deadline):
    for attempt in range(max_retries + 1):
        _remaining(deadline)
        retry_after = None
        try:
            response = await fetch(url, headers={"User-Agent": CNMEME_USER_AGENT, "Accept": "application/json"})
            if response.is_success:
                return response.json()
            error = _MemeFetchError(f"CNMemeWiki HTTP {response.status_code}")
            retryable = response.status_code == 429 or response.status_code >= 500
            retry_after = response.headers.get("Retry-After")
        except httpx.RequestError as exc:
            error = _MemeFetchError(f"CNMemeWiki 请求失败：{type(exc).__name__}")
            retryable = True
        if not retryable or attempt >= max_retries:
            raise error
        delay = min(backoff_base_ms * 2**attempt, 5000) / 1000
        if retry_after:
            try:
                try:
                    seconds = float(retry_after)
                except ValueError:
                    seconds = parsedate_to_datetime(retry_after).timestamp() - datetime.now(timezone.utc).timestamp()
                if math.isfinite(seconds) and backoff_base_ms:
                    delay = min(5, max(0, seconds))
            except (ValueError, TypeError, OverflowError):
                pass
        retries[0] += 1
        await asyncio.sleep(min(delay, _remaining(deadline)))


def _aliases_for(entries):
    aliases, slugs = {}, {}
    for slug, entry in entries.items():
        for term in _terms(entry):
            aliases.setdefault(term, slug)
        for alias in _strings(entry.get("mergedSlugs")):
            slugs.setdefault(alias, slug)
    return aliases, slugs


def _updated_ms(entry):
    return _timestamp_ms(entry.get("updated_at") or entry.get("updatedAt"))


def _public_values(snapshot, *, checkpoint):
    entries = snapshot["entries"]
    items = []
    for entry in entries.values():
        checkpoint()
        items.append(deepcopy(entry))
    return {"syncMeta": deepcopy(snapshot["syncMeta"]), "items": items, "counts": _counts(entries, checkpoint=checkpoint)}


def _counts(entries, *, checkpoint=None):
    counts = dict.fromkeys(("all", "active", "pending_verification", "rejected_old", "expired"), 0)
    counts["all"] = len(entries)
    for entry in entries.values():
        if checkpoint is not None:
            checkpoint()
        status = entry.get("status")
        if isinstance(status, str) and status in counts and status != "all":
            counts[status] += 1
    return counts


def _freeze_json(value):
    if isinstance(value, dict):
        return MappingProxyType({key: _freeze_json(item) for key, item in value.items()})
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_json(item) for item in value)
    return value


@dataclass(frozen=True)
class _CommittedMemes:
    record: dict
    items: tuple
    counts: MappingProxyType
    meta: MappingProxyType


def _committed_snapshot(record, *, checkpoint=None):
    entries = record["entries"]
    items = []
    for entry in entries.values():
        if checkpoint is not None:
            checkpoint()
        items.append(_freeze_json(entry))
    return _CommittedMemes(record, tuple(items), MappingProxyType(_counts(entries, checkpoint=checkpoint)),
                           _freeze_json(record["syncMeta"]))


_EMPTY_MEMES = _committed_snapshot(_empty_store())


def _anchor(item):
    row = _record(item)
    return row.get("slug"), row.get("updated_at") or row.get("updatedAt")


@dataclass
class _ScanPageResult:
    items: list
    completed: bool
    next_offset: int
    boundary_anchor: tuple
    max_seen: int | None


def _parse_list_field(raw):
    if isinstance(raw, list):
        values = raw
    elif not raw:
        return []
    else:
        text = str(raw).strip()
        if text.startswith("["):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    return _parse_list_field(parsed)
            except ValueError:
                pass
        values = re.split(r"[,，、|;；\n]+", text)
    return [value for item in values if (value := str(item).strip())]


def _import_archive(path, existing):
    archive_date = _ARCHIVED_BUILT_AT
    imported = skipped = 0
    entries = dict(existing)
    with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        try:
            built = db.execute("SELECT value FROM meta WHERE key = ?", ("built_at",)).fetchone()
            if built and built["value"]:
                stamp = str(built["value"]).strip()
                if stamp:
                    archive_date = stamp if "T" in stamp else stamp.replace(" ", "T", 1) + "+08:00"
        except sqlite3.OperationalError:
            pass
        rows = db.execute("SELECT title, slug, tags, usage, origin, other, summary, aliases FROM memes")
        for row in rows:
            slug = str(row["slug"] or "").strip()
            if not slug:
                continue
            if slug in entries and entries[slug].get("historicalArchive") is not True:
                skipped += 1
                continue
            origin = str(row["origin"] or "").strip()
            evidence = extract_provenance_from_text(origin)
            earliest = _iso(min(evidence["dates"])) if evidence["dates"] else archive_date
            entry = {
                "slug": slug, "title": str(row["title"] or slug).strip(), "summary": str(row["summary"] or "").strip(),
                "tags": _parse_list_field(row["tags"]), "aliases": _parse_list_field(row["aliases"]),
                "mergedSlugs": [slug], "sourceUrl": _meme_url(slug), "updatedAt": archive_date, "sourceVideo": None,
                "contentHtml": "", "detailFetchedAt": None, "spreadRecords": [], "hotListRecords": [],
                "earliestSpreadAt": earliest, "heatEvidenceUrls": evidence["urls"],
                "independentCreatorsCount": 0, "hasHotListRecord": False, "verifiedAt": None, "status": "rejected_old",
                "statusReason": _ARCHIVE_REASON, "wasActive": False, "historicalArchive": True,
                "archivedBuiltAt": archive_date, "usageText": str(row["usage"] or "").strip(),
                "originText": origin, "otherText": str(row["other"] or "").strip(),
            }
            prior = entries.get(slug, {})
            merged = _merge_entry(prior, entry, None, archive_date)
            entries[slug] = {**merged, **evaluate_meme_admission(merged, now=archive_date)}
            imported += 1
    return entries, imported, skipped, archive_date


class MemeStore:
    def __init__(self, data_dir, *, client=None, feed_policy=None, sync_budget=60):
        self._cache = _JsonCache(Path(data_dir) / "memes_store.json", lambda: _EMPTY_MEMES, _stored_memes,
                                 serialize=lambda snapshot: snapshot.record)
        self._writing = False
        # PipelineRuntime may pass a model client. Feeds use their own transport.
        self.feed_policy = feed_policy or PUBLIC_FEEDS
        self.sync_budget = sync_budget

    async def warm_cache(self):
        await self._cache.load()

    @contextmanager
    def _writer(self):
        if self._writing:
            raise MemeSyncBusy()
        self._writing = True
        try:
            yield
        finally:
            self._writing = False

    async def sync_memes(self, *, base_url=CNMEME_BASE_URL, now=None, overlap_ms=DEFAULT_OVERLAP_MS,
                         max_pages=10, limit=30, verify_details=True, custom_items=None, simulate_failure=False,
                         backoff_base_ms=150, max_retries=3, client=None):
        sync_integer("overlapMs", overlap_ms, 0, 7 * _DAY_MS)
        sync_integer("maxPages", max_pages, 1, 50)
        sync_integer("limit", limit, 1, 500)
        sync_integer("backoffBaseMs", backoff_base_ms, 0, 2000)
        sync_integer("maxRetries", max_retries, 0, 5)
        validate_custom_items(custom_items)
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.sync_budget
        attempt = _now_ms(now)
        meta = {"lastAttemptAt": _iso(attempt)}
        retry = {"max_retries": max_retries, "backoff_base_ms": backoff_base_ms, "retries": [0], "deadline": deadline}

        with self._writer():
            try:
                async with asyncio.timeout_at(deadline):
                    committed = await self._cache.load()
                    original = committed.record
                    _remaining(deadline)
                    try:
                        if simulate_failure:
                            raise _MemeFetchError("Simulated CNMemeWiki sync failure")
                        source = None
                        last_success = meta["lastAttemptAt"]
                        if custom_items is None:
                            source_key = feed_source_key(base_url)
                            source = base_url.rstrip("/")
                            pages, scan_meta = await self._scan(
                                self.feed_policy.get, source, source_key, original["syncMeta"], max_pages, limit, overlap_ms, retry,
                            )
                            meta.update(scan_meta)
                            if scan_meta["pendingScan"] is not None:
                                last_success = original["syncMeta"]["lastSuccessAt"]
                        else:
                            pages = custom_items
                        entries, added, updated = await self._collect(
                            dict(original["entries"]), pages, self.feed_policy.get, source,
                            verify_details, retry, attempt,
                        )
                        verified = await _cache_work(_reverify, entries, attempt, deadline=deadline, preserve_verified_at=True)
                        successful = {"entries": verified, "syncMeta": {
                            **original["syncMeta"], **meta, "lastSuccessAt": last_success,
                            "usingCache": False, "lastError": None, "retryCount": retry["retries"][0],
                            "lastSyncAdded": added, "lastSyncUpdated": updated, "totalEntries": len(verified),
                        }}
                        public = await _cache_work(_public_values, successful, deadline=deadline)
                        ready = await _cache_work(_committed_snapshot, successful, deadline=deadline)
                        await self._cache.save(ready, deadline=deadline)
                        return {"ok": True, **public}
                    except TimeoutError:
                        raise
                    except (ValueError, OSError, RecursionError,
                            _MemeFetchError, httpx.HTTPError, BodyTooLarge, InvalidBodyEncoding) as error:
                        message = str(error) if isinstance(error, (_MemeFetchError, BodyTooLarge, InvalidBodyEncoding)) else (
                            f"CNMemeWiki 同步失败（{type(error).__name__}）。"
                        )
                        failure = self._failure_fields(committed, meta["lastAttemptAt"], message, retry["retries"][0])
                        failed_meta = {**original["syncMeta"], **failure}
                        failed = {"entries": original["entries"], "syncMeta": failed_meta}
                        views = await _cache_work(_reverify, original["entries"], attempt, deadline=deadline)
                        public = await _cache_work(_public_values, {
                            **failed, "entries": views,
                        }, deadline=deadline)
                        try:
                            ready = replace(committed, record=failed, meta=MappingProxyType({**committed.meta, **failure}))
                            await self._cache.save(ready, deadline=deadline)
                        except TimeoutError:
                            raise
                        except OSError:
                            pass
                        return {"ok": False, "usingCache": failed_meta["usingCache"], "error": message, **public}
            except TimeoutError:
                return self._committed_failure("MEME_SYNC_TIMEOUT", "梗库同步超过总时间限制。",
                                               meta["lastAttemptAt"], retry["retries"][0])
            except _MemeSyncUnresumable as error:
                return self._committed_failure(error.code, str(error), meta["lastAttemptAt"], retry["retries"][0])

    def _committed_failure(self, code, message, attempt_at, retries):
        committed = self._cache.snapshot
        response = {"ok": False, "code": code, "error": message}
        if committed is None:
            return {**response, "cacheState": "unloaded", "usingCache": None, "items": (), "counts": None,
                    "syncMeta": {"lastAttemptAt": attempt_at, "lastError": message, "retryCount": retries,
                                 "usingCache": None, "totalEntries": None}}
        failure = self._failure_fields(committed, attempt_at, message, retries)
        return {**response, "usingCache": failure["usingCache"], "syncMeta": {**committed.meta, **failure},
                "items": committed.items, "counts": committed.counts}

    @staticmethod
    def _failure_fields(committed, attempt_at, message, retries):
        return {"lastAttemptAt": attempt_at, "lastError": message, "usingCache": bool(committed.items),
                "totalEntries": len(committed.items), "retryCount": retries}

    @staticmethod
    async def _collect(entries, items, fetch, root, verify_details, retry, attempt):
        added = updated = 0
        attempt_at = _iso(attempt)
        aliases, slugs = await asyncio.to_thread(_aliases_for, entries)
        for item in items:
            _remaining(retry["deadline"])
            if not isinstance(item, dict) or not isinstance(item.get("slug"), str) or not item["slug"]:
                continue
            slug = item["slug"]
            canonical = slug if slug in entries else slugs.get(slug) or next(
                (aliases[term] for term in _terms(item) if term in aliases), None,
            )
            existing = entries.get(canonical)
            detail = None
            if verify_details and root is not None and (
                not existing or not existing.get("detailFetchedAt")
                or not existing.get("sourceEarliestSpreadAt") and not _record(item.get("source_video")).get("published_at")
                or existing.get("updatedAt") != (item.get("updated_at") or item.get("updatedAt"))
            ):
                detail_url = f"{root}/api/v1/public/memes/{quote(slug, safe='')}"
                try:
                    detail_response = await _fetch_page(
                        fetch, detail_url, **{**retry, "max_retries": min(1, retry["max_retries"])},
                    )
                    detail = _record(_record(detail_response).get("item"))
                except (ValueError, RecursionError, _MemeFetchError, BodyTooLarge, InvalidBodyEncoding):
                    pass
            merged = await asyncio.to_thread(_merge_entry, existing, item, detail, attempt_at)
            entries[merged["slug"]] = merged
            for term in _terms(merged):
                aliases.setdefault(term, merged["slug"])
            for alias in merged["mergedSlugs"]:
                slugs.setdefault(alias, merged["slug"])
            if existing is None:
                added += 1
            else:
                updated += 1
        return entries, added, updated

    @classmethod
    async def _scan(cls, fetch, root, source_key, meta, max_pages, limit, overlap, options):
        watermarks = dict(_record(meta.get("sourceWatermarks")))
        base = _timestamp_ms(watermarks.get(source_key))
        cutoff = None if base is None else base - overlap
        identity = {"sourceKey": source_key, "pageSize": limit, "overlapMs": overlap, "baseWatermark": base, "cutoff": cutoff}
        pending = _record(meta.get("pendingScan"))
        if any(pending.get(key) != val for key, val in identity.items()):
            pending = {}
        upstream_limit = _CNMEME_PAGE_LIMIT if source_key == CNMEME_BASE_URL else 500
        result = await cls._list_pages(fetch, root, max_pages, limit, upstream_limit, cutoff, pending, options)
        if result.completed:
            if result.max_seen is not None:
                base = result.max_seen if base is None else max(base, result.max_seen)
                watermarks[source_key] = _iso(base)
            pending = None
        else:
            slug, updated_at = result.boundary_anchor
            pending = {**identity, "nextOffset": result.next_offset, "anchorSlug": slug,
                       "anchorUpdatedAt": updated_at, "maxSeen": result.max_seen}
        return result.items, {"sourceKey": source_key, "sourceWatermarks": watermarks, "pendingScan": pending,
                              "overlapMs": overlap, "lastSyncedUpdatedAt": _iso(base) if base is not None else None}

    @staticmethod
    async def _list_page(fetch, root, offset, limit, options):
        endpoint = f"{root}/api/v1/public/memes?q=&tag=&limit={limit}&offset={offset}"
        payload = await _fetch_page(fetch, endpoint, **options)
        if not isinstance(payload, dict) or not isinstance(payload.get("items"), list):
            raise _MemeFetchError("CNMemeWiki 列表格式不正确")
        return payload

    @classmethod
    async def _resume_page(cls, fetch, root, offset, limit, anchor, options):
        # Keep the boundary and new rows together. CNMemeWiki v1 only exposes offsets.
        page = await cls._list_page(fetch, root, offset - 1, limit, options)
        rows, has_more = page["items"], page.get("has_more")
        if not rows or _anchor(rows[0]) != anchor:
            return None
        if len(rows) > 1 or has_more is False:
            return rows[1:], has_more
        if has_more is True:
            raise _MemeSyncUnresumable()

        # With no tail marker, confirm an empty lookahead and recheck its boundary.
        tail = await cls._list_page(fetch, root, offset, 1, options)
        page = await cls._list_page(fetch, root, offset - 1, limit, options)
        rows, has_more = page["items"], page.get("has_more")
        if not rows or _anchor(rows[0]) != anchor:
            return None
        if len(rows) > 1 or has_more is False:
            return rows[1:], has_more
        if not tail["items"] and tail.get("has_more") is not True and has_more is not True:
            return [], False
        raise _MemeSyncUnresumable()

    @classmethod
    async def _list_pages(cls, fetch, root, max_pages, limit, upstream_limit, cutoff, pending, options):
        offset = pending.get("nextOffset")
        if type(offset) is int and offset > 0:
            anchor = (pending.get("anchorSlug"), pending.get("anchorUpdatedAt"))
            result = _ScanPageResult([], False, offset, anchor, _timestamp_ms(pending.get("maxSeen")))
        else:
            result = _ScanPageResult([], False, 0, (None, None), None)

        for _ in range(max_pages):
            page = None
            if result.next_offset:
                page = await cls._resume_page(
                    fetch, root, result.next_offset, min(limit + 1, upstream_limit), result.boundary_anchor, options,
                )
                if page is None:
                    result = _ScanPageResult([], False, 0, (None, None), None)
            if page is None:
                payload = await cls._list_page(fetch, root, 0, min(limit, upstream_limit), options)
                page = payload["items"], payload.get("has_more")
            rows, has_more = page
            if not rows:
                result.completed = True
                break
            result.next_offset += len(rows)
            result.boundary_anchor = _anchor(rows[-1])
            for item in rows:
                if not isinstance(item, dict):
                    continue
                stamp = _updated_ms(item)
                if cutoff is not None and stamp is not None and stamp < cutoff:
                    result.completed = True
                    break
                if stamp is not None:
                    result.max_seen = stamp if result.max_seen is None else max(result.max_seen, stamp)
                result.items.append(item)
            if result.completed or has_more is False:
                result.completed = True
                break
        return result

    async def reverify_cached_memes(self, *, now=None, max_age_days=DEFAULT_MAX_AGE_DAYS):
        saved = await self._cache.load()
        return await _cache_work(_snapshot_view, saved.record, _now_ms(now), max_age_days)

    async def get_memes(self, *, status="", q="", tag="", now=None, limit=None, offset=0):
        saved = await self.reverify_cached_memes(now=now)
        query = str(q or "").strip().lower()
        tag = str(tag or "").strip().lower()
        matches = []
        for entry in saved["entries"].values():
            if status and status != "all" and entry.get("status") != status:
                continue
            tags = _strings(entry.get("tags"))
            if tag and not any(tag in value.lower() for value in tags):
                continue
            search = [entry.get("title"), entry.get("summary"), *_strings(entry.get("aliases")), *tags]
            if query and not any(isinstance(value, str) and query in value.lower() for value in search):
                continue
            matches.append(entry)
        matches.sort(key=lambda item: _updated_ms(item) or 0, reverse=True)
        start = max(0, int(offset or 0))
        end = start + int(limit) if limit is not None and int(limit) > 0 else None
        return {"syncMeta": saved["syncMeta"], "items": matches[start:end], "total": len(matches),
                "counts": _counts(saved["entries"])}

    async def import_memes_from_sqlite(self, sqlite_path=None, *, now=None):
        with self._writer():
            sqlite_path = sqlite_path or os.environ.get(ARCHIVE_PATH_ENV)
            if not sqlite_path:
                raise ValueError(f"请提供历史热梗 SQLite 路径或设置 {ARCHIVE_PATH_ENV}")
            saved = (await self._cache.load()).record
            entries, imported, skipped, archive_date = await asyncio.to_thread(_import_archive, sqlite_path, saved["entries"])
            views = await _cache_work(_reverify, entries, _now_ms(now))
            ready = await _cache_work(_committed_snapshot, {
                "entries": entries, "syncMeta": {**saved["syncMeta"], "totalEntries": len(entries)},
            })
            await self._cache.save(ready)
            return {"imported": imported, "skippedNonArchive": skipped, "totalEntries": len(entries),
                    "activeCount": _counts(views)["active"], "archivedBuiltAt": archive_date,
                    "importedAt": _iso(_now_ms(now))}

    async def get_active_memes(self, *, now=None):
        saved = await self.reverify_cached_memes(now=now)
        return sorted((entry for entry in saved["entries"].values() if entry["status"] == "active"),
                      key=lambda entry: _updated_ms(entry) or 0, reverse=True)

    async def get_meme_inspiration_samples(self, *, genre="", meme_source_mode="active_only", limit=4, now=None):
        saved = await self.reverify_cached_memes(now=now)
        active = sorted((entry for entry in saved["entries"].values() if entry["status"] == "active"),
                        key=lambda entry: _updated_ms(entry) or 0, reverse=True)
        if active:
            return [{
                "title": item.get("title"), "summary": item.get("summary") or "", "tags": _strings(item.get("tags")),
                "sourceUrl": item.get("sourceUrl") or "", "isArchivePattern": False,
            } for item in active[:limit]]
        if meme_source_mode != "include_archive_elements" or limit <= 0:
            return []
        keywords = ("反差", "黑色幽默", "沟通错位", "句式模板", "打脸", "反转", "吐槽", "谐音", "热梗")
        genre = str(genre or "").strip()
        ranked = []
        for entry in saved["entries"].values():
            if entry.get("historicalArchive") is not True:
                continue
            tags = _strings(entry.get("tags"))
            summary = str(entry.get("summary") or entry.get("usageText") or "").strip()
            if not summary:
                continue
            score = 2 * sum(word in summary or any(word in tag for tag in tags) for word in keywords)
            if genre and any(tag in genre or genre[:2] in tag for tag in tags):
                score += 3
            if score:
                ranked.append((score, {
                    "title": entry.get("title"), "summary": summary[:140], "tags": tags[:5],
                    "sourceUrl": entry.get("sourceUrl") or "", "isArchivePattern": True,
                }))
            if len(ranked) >= limit * 10:
                break
        return [entry for _, entry in sorted(ranked, key=lambda item: item[0], reverse=True)[:limit]]
