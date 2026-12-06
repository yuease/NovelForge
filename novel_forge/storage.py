import errno
import hashlib
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import threading
import weakref
from bisect import bisect_left
from contextlib import closing, contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile

from .arc_planning import legacy_outline_placeholder, prior_arc_summaries, saved_arc_plans
from .book_plan import collect_boundary_state
from .long_memory import (
    drift_id, drift_ledger, empty_long_memory, merge_drift_entries, normalize_arc_summary, normalize_memory_delta,
    normalize_volume_summary, replay_long_memory, unresolved_drifts,
)
from .openai_siwc import PROVIDER as SIWC, RESOURCE as SIWC_RESOURCE
from .prompt_budget import normalize_budget_profile, normalize_stage_budgets
from .providers import (
    PROVIDERS, ProviderCatalogError, get_provider_definition, is_masked_api_key, mask_api_key,
    normalize_model_ids, provider_requires_key, same_endpoint_origin,
)
from .text_evidence import locate_quote, normalize_quote
from .thinking_policy import normalize_stage_thinking

log = logging.getLogger(__name__)
_UNSET = object()

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS chapters (
    job_id TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    number INTEGER NOT NULL,
    payload TEXT NOT NULL,
    PRIMARY KEY (job_id, number)
);
CREATE TABLE IF NOT EXISTS metadata (key TEXT PRIMARY KEY);
"""

_config_locks = weakref.WeakValueDictionary()
_config_locks_guard = threading.Lock()
_CJK = re.compile(r"[\u4e00-\u9fff\u3400-\u4dbf]")
_ASCII_WORD = re.compile(r"[a-zA-Z0-9_]+")
_SURROGATE = re.compile(r"[\ud800-\udfff]")
_COMMITTED = frozenset(("completed", "verified", "repaired", "needs_review"))
_COMPLETION_PLACEHOLDERS = re.compile(r"【待补充|\[TODO\]|TBD|placeholder", re.I)


class StorageError(RuntimeError):
    def __init__(self, message, status=409, code="STORAGE_ERROR", details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.details = details


def _now():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _json(value, *, indent=None):
    result = json.dumps(value, ensure_ascii=False, allow_nan=False, indent=indent,
                        separators=(",", ":") if indent is None else None)
    return _SURROGATE.sub(lambda match: f"\\u{ord(match[0]):04x}", result)


def _atomic_write_json(path, value):
    payload = _json(value, indent=2)
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f"{path.name}.tmp.", delete=False,
                                mode="w", encoding="utf-8", newline="\n") as handle:
            temporary = Path(handle.name)
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _provider_defaults(provider):
    metadata = get_provider_definition(provider) or {}
    preset = metadata.get("models") or [""]
    model = "gemini-3.8-flash" if provider == "vertex" else preset[0]
    return metadata.get("baseUrl", ""), model, "disabled"


def _env_api_key(provider, base_url, saved):
    if saved.get("useEnvironmentKey") is False:
        return ""
    metadata = get_provider_definition(provider) or {}
    variable = metadata.get("env")
    origin = metadata.get("baseUrl")
    if provider == "openai-compatible":
        origin = os.getenv("OPENAI_COMPATIBLE_BASE_URL", "").strip() or saved.get("envKeyOrigin")
    if variable and same_endpoint_origin(base_url, origin):
        return os.environ.get(variable, "")
    return ""


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _provider_config(store, provider=None):
    provider = str(provider or store.get("activeProvider") or "deepseek").lower()
    default_url, default_model, thinking = _provider_defaults(provider)
    saved = _dict(_dict(store.get("providers")).get(provider))
    base_url = saved["baseUrl"] if saved.get("baseUrl") is not None else default_url
    manual = normalize_model_ids(saved.get("manualModels"))
    discovered = normalize_model_ids(saved.get("discoveredModels"))
    if discovered and default_model not in discovered:
        default_model = discovered[0]
    return {
        "provider": provider, "baseUrl": base_url, "model": saved.get("model") or default_model or (manual[0] if manual else ""),
        "savedModel": saved.get("model") or "", "manualModels": manual, "discoveredModels": discovered,
        "thinkingMode": saved.get("thinkingMode") or thinking,
        "apiKey": saved.get("apiKey") or _env_api_key(provider, base_url, saved),
        "explicitlyConfigured": bool(saved.get("baseUrl")),
    }


def _public_provider(config):
    return {key: config[key] for key in ("provider", "baseUrl", "model", "thinkingMode")} | {
        "hasKey": bool(config["apiKey"]), "maskedKey": mask_api_key(config["apiKey"]),
    }


def count_chinese_words(text=""):
    if not text:
        return 0
    return len(_CJK.findall(text)) + len(_ASCII_WORD.findall(_CJK.sub(" ", text)))


def _number(value, default=0):
    try:
        number = float(value if value is not None and value != "" else 0)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    except (TypeError, ValueError, OverflowError):
        pass
    return default


def _first_non_null(*values):
    return next((value for value in values if value is not None), None)


def _is_committed(chapter):
    return (chapter or {}).get("status") in _COMMITTED


def completion_chapters_valid(chapters, total):
    return type(total) is int and total > 0 and [row["chapterNumber"] for row in chapters] == list(range(1, total + 1)) and all(
        _is_committed(row) and (row.get("content") or "").strip() and not _COMPLETION_PLACEHOLDERS.search(row["content"])
        for row in chapters
    )


def manuscript_fingerprint(chapters):
    version = []
    for chapter in chapters:
        number = chapter.get("chapterNumber")
        if isinstance(number, float):
            number = _number(number, None)
        version.append([number, chapter.get("title"), chapter.get("content")])
    return hashlib.sha256(_json(version).encode("utf-8")).hexdigest()


def volume_source_hash(chapters):
    return manuscript_fingerprint([
        {**chapter, "content": _json([chapter.get("content"), chapter.get("summary") or "",
                                     *(["needs_review"] if chapter.get("status") == "needs_review" else [])])}
        for chapter in chapters
    ])


def arc_context_version(facts, preceding, before, *, boundary_state=()):
    return (
        tuple((row.get("arc"), row["startChapter"], row["endChapter"], row.get("sourceHash"))
              for row in prior_arc_summaries(facts, before)),
        tuple((row.get("endChapter"), row.get("sourceHash")) for row in _list(facts.get("volumeSummaries"))
              if isinstance(row, dict) and _number(row.get("endChapter"), math.inf) < before),
        volume_source_hash(preceding[-5:]),
        *([_json(list(boundary_state))] if boundary_state else []),
        _json(unresolved_drifts(facts, before_chapter=before)),
    )


def revision_manuscript_state(job, chapters, active=False):
    if active or job.get("evaluationStatus") == "running" or job.get("status") not in ("completed", "failed"):
        return "busy"
    expected = _number(job.get("totalChapters"))
    if expected < 1 or len(chapters) != expected or any(
        type(chapter.get("chapterNumber")) not in (int, float) or chapter["chapterNumber"] != index or
        (chapter.get("status") is not None and not _is_committed(chapter))
        for index, chapter in enumerate(chapters, 1)
    ):
        return "incomplete"
    return "ready"


def _archive_touches(archive, chapters):
    row = _dict(archive)
    start, end = _number(row.get("startChapter")), _number(row.get("endChapter"))
    return any(start <= chapter <= end for chapter in chapters)


def _invalidate_archives(facts, chapters):
    return {
        **facts, **{kind: [row for row in _list(facts.get(kind)) if not _archive_touches(row, chapters)]
                   for kind in ("volumeSummaries", "arcSummaries") if kind in facts},
    }


def _refresh_audit_arc(archive, chapters, revised):
    rows = [row for row in chapters if archive["startChapter"] <= row["chapterNumber"] <= archive["endChapter"]]
    if volume_source_hash(rows) != archive.get("sourceHash"):
        return None
    number = revised["chapterNumber"]
    rows = [revised if row["chapterNumber"] == number else row for row in rows]
    source = normalize_quote(revised["content"])
    refreshed = {**archive, "sourceHash": volume_source_hash(rows)}
    review = [row["chapterNumber"] for row in rows if row.get("status") == "needs_review"]
    if review:
        refreshed["needsReviewChapters"] = review
    else:
        refreshed.pop("needsReviewChapters", None)
    for field in ("usedBeats", "usedHooks", "driftChecks"):
        if field in refreshed:
            refreshed[field] = [
                row for row in refreshed[field] if row["chapter"] != number or locate_quote(row["quote"], source)
            ]
    return refreshed


def _refresh_drift_ledger(facts, changed_chapters_map):
    ledger = drift_ledger(facts)
    if not ledger:
        return facts
    sources = {number: normalize_quote(chapter["content"]) for number, chapter in changed_chapters_map.items()}
    refreshed = []
    for row in ledger:
        source = sources.get(row["chapter"])
        if source is not None:
            grounded = isinstance(row.get("quote"), str) and locate_quote(row["quote"], source)
            if _is_human_drift(row):
                if not grounded:
                    row = {**row, "evidenceStale": True}
                elif row.get("evidenceStale"):
                    row = {key: value for key, value in row.items() if key != "evidenceStale"}
            elif not grounded and row["status"] in ("open", "deferred"):
                row = {**row, "status": "dismissed", "reason": "source_changed"}
        refreshed.append(row)
    return {**facts, "driftLedger": refreshed}


def _is_human_drift(row):
    return _dict(row.get("resolution")).get("by") == "human" or row.get("reason") == "human"


def _job_record(data, config, now):
    target = _number(data.get("targetWords")) or 30000
    words = _number(data.get("wordsPerChapter")) or 2000
    total = _number(data.get("totalChapters")) or max(1, math.floor(target / words + 0.5))
    raw = _dict(data.get("llmConfig"))
    provider = config["provider"]
    saved = raw.get("useSavedConnection") is True
    base_url = "" if saved else str(_first_non_null(raw.get("baseUrl"), data.get("baseUrl"), "")).strip()
    model = str(_first_non_null(raw.get("model"), data.get("model"), "")).strip()
    if not model or (provider != "mock" and model == "mock-novel-v1"):
        model = "mock-novel-v1" if provider == "mock" else config["model"]
    retries = raw.get("maxRetries") if "maxRetries" in raw else data.get("maxRetries", 5)
    requested_thinking = _first_non_null(raw.get("thinkingMode"), data.get("thinkingMode"))
    explicit_thinking = requested_thinking in ("enabled", "disabled", "auto")
    llm = {
        "provider": provider, "baseUrl": base_url or ("" if provider == "mock" else config["baseUrl"]),
        **({"useSavedConnection": True} if saved else {"apiKey": _first_non_null(raw.get("apiKey"), data.get("apiKey"), "")}),
        "model": model, "thinkingMode": requested_thinking if explicit_thinking else "disabled",
        "thinkingModeSource": ("auto" if requested_thinking == "auto" else "user") if explicit_thinking else "default",
        "temperature": _first_non_null(raw.get("temperature"), data.get("temperature"), 0.7),
        "timeoutMs": _number(_first_non_null(raw.get("timeoutMs"), data.get("timeoutMs"), 300000)) or 300000,
        "maxRetries": _number(retries, None),
    }
    fast = raw.get("fastModel")
    if isinstance(fast, str) and fast.strip():
        llm["fastModel"] = fast.strip()
    if raw.get("lightModel"):
        llm["lightModel"] = str(raw["lightModel"]).strip()
    if isinstance(raw.get("autoResumeOnRateLimit"), bool):
        llm["autoResumeOnRateLimit"] = raw["autoResumeOnRateLimit"]
    budget_profile = normalize_budget_profile(_first_non_null(raw.get("budgetProfile"), data.get("budgetProfile")))
    if budget_profile:
        llm["budgetProfile"] = budget_profile
    stage_budgets = normalize_stage_budgets(_first_non_null(raw.get("stageBudgets"), data.get("stageBudgets")))
    if stage_budgets:
        llm["stageBudgets"] = stage_budgets
    stage_thinking = normalize_stage_thinking(_first_non_null(raw.get("stageThinking"), data.get("stageThinking")))
    if stage_thinking:
        llm["stageThinking"] = stage_thinking

    topic = data.get("topicPackage")
    meme_level = data.get("memeLevel")
    job = {
        "id": data.get("id") or f"job_{int(datetime.fromisoformat(now).timestamp() * 1000)}_{secrets.token_hex(3)}",
        "title": data.get("title") or "未命名小说项目", "premise": data.get("premise") or "",
        "genre": data.get("genre") or "都市爽文", "pov": data.get("pov") or "第三人称限知",
        "targetWords": target, "wordsPerChapter": words, "totalChapters": total,
        "completedChapters": 0, "totalWords": 0, "status": data.get("status") or "pending",
        "stage": data.get("stage") or "init", "progress": 0, "llmConfig": llm,
        "topicPackage": topic, "inspirationMode": data.get("inspirationMode") or _dict(topic).get("inspirationMode")
        or ("user_premise" if data.get("premise") else "auto"),
        "testScenario": data.get("testScenario"), "hotspotContext": data.get("hotspotContext"),
        "styleGuide": data.get("styleGuide") or "", "memeLevel": meme_level if meme_level in ("none", "light", "rich") else "none",
        "memeSourceMode": "include_archive_elements" if data.get("memeSourceMode") == "include_archive_elements" else "active_only",
        "maxRepairRetries": _number(data.get("maxRepairRetries", 2), None),
        "enableDeAi": data.get("enableDeAi") is not False,
        "autoResumeOnRateLimit": data.get("autoResumeOnRateLimit", raw.get("autoResumeOnRateLimit")) is not False,
        "autoRetryState": None, "enableEvaluation": bool(data.get("enableEvaluation")), "evalConfig": data.get("evalConfig"),
        "bookPlan": None, "outlines": [], "chapterIndex": {}, "canonicalFacts": _empty_facts(), "factsGeneration": 0,
        "checkpoint": None,
        "tokenUsage": {"promptTokens": 0, "completionTokens": 0, "totalTokens": 0},
        "stageStats": data.get("stageStats") or {}, "logs": [], "repairLogs": [], "auditReport": None,
        "evaluationStatus": None, "evaluationProgress": "", "evaluationReport": None, "error": None,
        "createdAt": now, "updatedAt": now,
    }
    if isinstance(data.get("degradeOnVerifyExhausted"), bool):
        job["degradeOnVerifyExhausted"] = data["degradeOnVerifyExhausted"]
    if data.get("maxAuditRetries") is not None:
        job["maxAuditRetries"] = _number(data["maxAuditRetries"], 2)
    cooldown = _first_non_null(data.get("autoResumeCooldownMs"), raw.get("autoResumeCooldownMs"))
    if cooldown is not None:
        job["autoResumeCooldownMs"] = _number(cooldown, None)
    return job


def chapter_version(chapter):
    fields = {field: chapter.get(field) or "" for field in ("title", "content", "summary", "updatedAt")}
    return hashlib.sha256(_json(fields).encode("utf-8")).hexdigest()


def _chapter_view(chapter):
    return {**chapter, "version": chapter_version(chapter)} if chapter is not None else None


def _chapter_payload(chapter):
    if chapter is not None and "version" in chapter:
        return {key: value for key, value in chapter.items() if key != "version"}
    return chapter


def _chapter_record(number, data, now):
    content = _first_non_null(data.get("content"), data.get("text"), "")
    return {
        "chapterNumber": number, "title": data.get("title") or f"第{number}章", "content": content,
        "summary": data.get("summary") or "",
        "wordCount": data["wordCount"] if data.get("wordCount") is not None else count_chinese_words(content),
        "status": data.get("status") or "completed", "verification": data.get("verification"),
        "repairCount": _first_non_null(data.get("repairCount"), 0),
        "updatedAt": now, "createdAt": data.get("createdAt") or now,
        **({"titleCheck": data["titleCheck"]} if data.get("titleCheck") is not None else {}),
        **({"authorEdited": True} if data.get("authorEdited") is True else {}),
    }


def _chapter_index_entry(chapter):
    return {key: chapter[key] for key in (
        "chapterNumber", "title", "wordCount", "status", "repairCount", "updatedAt",
    )} | ({"factsStale": True} if chapter.get("factsStale") else {})


def _body_hash(content):
    return hashlib.sha256(content.encode("utf-8", errors="surrogatepass")).hexdigest()


def _chapter_fact_view(chapter, body_hashes):
    bound = body_hashes.get(chapter["chapterNumber"])
    if bound is not None and bound != _body_hash(chapter.get("content") or ""):
        return {**chapter, "factsStale": True}
    return chapter


def _fact_body_hashes(job):
    return {row["chapter"]: row["bodyHash"] for row in _chapter_records(_dict(job.get("canonicalFacts")).get("factHistory"))
            if row.get("bodyHash")}


def fact_input_versions(chapters, before):
    return tuple((row["chapterNumber"], chapter_version(row), row.get("status"))
                 for row in chapters if row["chapterNumber"] < before)


def _facts_changed(job, updated, *, force=False):
    previous = _number(job.get("factsGeneration"))
    keys = ("canonicalFacts", "bookPlan", "outlines", "arcPlans")
    changed = force or any(job.get(key) != updated.get(key) for key in keys)
    updated["factsGeneration"] = previous + int(changed)
    return updated


def _chapter_timestamp(now, previous):
    old = previous.get("updatedAt")
    if old is not None and old >= now:
        try:
            return (datetime.fromisoformat(old) + timedelta(milliseconds=1)).isoformat(
                timespec="milliseconds").replace("+00:00", "Z")
        except (ValueError, OverflowError):
            pass
    return now


@contextmanager
def exclusive_file_lock(path):
    with path.open("a+b") as handle:
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise FileLockBusy(str(path)) from exc
            raise
        yield


class FileLockBusy(RuntimeError):
    pass


@contextmanager
def claim_data_dir(directory: Path):
    """Allow a single process to schedule runs and update a data directory."""
    directory.mkdir(parents=True, exist_ok=True)
    try:
        with exclusive_file_lock(directory / ".novel-forge.lock"):
            yield
    except FileLockBusy as exc:
        raise RuntimeError(f"Novel Forge is already using {directory}") from exc


def read_legacy_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        log.warning("Could not import %s: %s", path.name, exc)
        return None


class Store:
    def __init__(self, directory: Path):
        self.directory = Path(directory).resolve()
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "novel-forge.sqlite3"
        self.config_path = self.directory / "config.json"
        with _config_locks_guard:
            lock_key = os.path.normcase(str(self.config_path))
            self._config_lock = _config_locks.get(lock_key) or threading.RLock()
            _config_locks[lock_key] = self._config_lock
        with self._connection() as db:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            db.execute("BEGIN IMMEDIATE")
            with db:
                self.import_legacy(db, self.directory / "jobs")

    @contextmanager
    def _connection(self):
        with closing(sqlite3.connect(self.path, timeout=5, isolation_level=None)) as db:
            db.execute("PRAGMA foreign_keys=ON")
            yield db

    @contextmanager
    def _write(self):
        # Read the latest data only after reserving the single SQLite writer.
        with self._connection() as db:
            db.execute("BEGIN IMMEDIATE")
            with db:
                yield db

    def _read_config(self):
        with self._config_lock:
            try:
                config = json.loads(self.config_path.read_text(encoding="utf-8-sig"))
                if not isinstance(config, dict):
                    raise ValueError("供应商配置须为 JSON 对象")
                return config
            except FileNotFoundError:
                return {"activeProvider": "deepseek", "providers": {}}

    def get_provider_config(self, provider=None):
        return _provider_config(self._read_config(), provider)

    def get_model_catalog_configs(self):
        saved = self._read_config()
        return {"activeProvider": saved.get("activeProvider"),
                "configs": {provider: _provider_config(saved, provider) for provider in PROVIDERS}}

    def get_public_provider_config(self, provider=None):
        if provider == SIWC:
            return self._public_siwc_config()
        return _public_provider(self.get_provider_config(provider))

    def _public_siwc_config(self):
        service = getattr(self, "openai_siwc", None)
        status = service.catalog() if service else {}
        return {"provider": SIWC, "baseUrl": SIWC_RESOURCE, "model": status.get("selectedModel", ""),
                "hasKey": False, "maskedKey": "", "thinkingMode": "disabled",
                "configured": status.get("configured", False), "oauthState": status.get("state", "disabled"),
                "proxyUrl": status.get("proxyUrl", ""), "envProxyUrl": status.get("envProxyUrl", "")}

    def get_all_public_provider_configs(self):
        saved = self._read_config()
        providers = {key: _public_provider(_provider_config(saved, key)) for key in PROVIDERS if key not in ("mock", SIWC)}
        service = getattr(self, "openai_siwc", None)
        if service and service.status()["enabled"]:
            providers[SIWC] = self._public_siwc_config()
        return {"activeProvider": saved.get("activeProvider") or ("deepseek" if providers["deepseek"]["hasKey"] else "mock"),
                "map": providers}

    def save_provider_config(self, patch=None):
        patch = patch or {}
        with self._config_lock:
            store = self._read_config()
            provider = str(patch.get("provider") or store.get("activeProvider") or "deepseek").lower()
            if provider == SIWC:
                raise ProviderCatalogError("ChatGPT 连接只能通过登录管理。", 400, "SIWC_OAUTH_ONLY")
            providers = _dict(store.get("providers"))
            if provider == "mock":
                updated = {**store, "activeProvider": "mock", "providers": providers}
                _atomic_write_json(self.config_path, updated)
                return _public_provider(_provider_config(updated, "deepseek"))

            default_url, default_model, default_thinking = _provider_defaults(provider)
            saved = _dict(providers.get(provider))
            current = _provider_config(store, provider)
            expected = patch.get("expectedConnection")
            if expected is not None and any(expected.get(field) != current[field] for field in ("baseUrl", "apiKey")):
                raise ProviderCatalogError("连接配置已变更，请重新同步模型。", 409, "CONNECTION_CHANGED")
            base_url = (str(patch.get("baseUrl") or "").strip() or default_url) if "baseUrl" in patch else current["baseUrl"]
            key = patch.get("apiKey")
            key = key.strip() if isinstance(key, str) and not is_masked_api_key(key) else ""
            validate = patch.get("validateConnection")
            if (current["apiKey"] and not key and patch.get("clearApiKey") is not True
                    and not same_endpoint_origin(current["baseUrl"], base_url)):
                raise ProviderCatalogError("更换服务地址时，请确认该地址对应的 API Key。", 400, "KEY_REQUIRED")
            next_key = "" if patch.get("clearApiKey") is True else key or saved.get("apiKey") or ""
            if provider == "openai-compatible":
                env_base = os.getenv("OPENAI_COMPATIBLE_BASE_URL", "").strip()
                initial_binding = not env_base and not saved.get("baseUrl") and saved.get("useEnvironmentKey") is not False
                if patch.get("clearApiKey") is True or next_key:
                    saved["useEnvironmentKey"] = False
                    saved.pop("envKeyOrigin", None)
                elif not os.getenv("OPENAI_COMPATIBLE_API_KEY"):
                    saved.pop("envKeyOrigin", None)
                elif base_url and "baseUrl" in patch and (initial_binding or same_endpoint_origin(base_url, env_base)):
                    # Without an operator-configured origin only the initial endpoint selection grants access.
                    saved["envKeyOrigin"] = base_url
                    saved.pop("useEnvironmentKey", None)
            effective_key = next_key or _env_api_key(provider, base_url, saved)
            if validate and provider_requires_key(provider) and not effective_key:
                raise ProviderCatalogError("请填写此供应商的 API Key。", 400, "KEY_REQUIRED")
            updated_at = _now()
            updated_provider = {
                **saved, "baseUrl": base_url,
                "model": (str(patch.get("model") or "").strip() or default_model)
                if "model" in patch else saved.get("model") or "",
                "thinkingMode": patch["thinkingMode"] if "thinkingMode" in patch else saved.get("thinkingMode") or default_thinking,
                "apiKey": next_key, "updatedAt": updated_at,
            }
            if "manualModels" in patch:
                updated_provider["manualModels"] = normalize_model_ids(patch["manualModels"])
            if "discoveredModels" in patch:
                updated_provider["discoveredModels"] = normalize_model_ids(patch["discoveredModels"])
            elif base_url != current["baseUrl"] or effective_key != current["apiKey"]:
                updated_provider["discoveredModels"] = []
            updated = {**store, "providers": {**providers, provider: updated_provider}, "updatedAt": updated_at}
            if not patch.get("keepActiveProvider"):
                updated["activeProvider"] = provider
            _atomic_write_json(self.config_path, updated)
            return _public_provider(_provider_config(updated, provider))

    def import_legacy(self, db: sqlite3.Connection, legacy: Path):
        if db.execute("SELECT 1 FROM metadata WHERE key = 'legacy_imported'").fetchone():
            return
        for path in sorted(legacy.glob("*.json")):
            job = read_legacy_json(path)
            if not isinstance(job, dict) or job.get("id") != path.stem:
                continue
            job_id = job["id"]
            inserted = db.execute("INSERT OR IGNORE INTO jobs VALUES (?, ?)", (job_id, json.dumps(job)))
            if not inserted.rowcount:
                continue
            for chapter_path in sorted((legacy / job_id / "chapters").glob("*.json")):
                chapter = read_legacy_json(chapter_path)
                if isinstance(chapter, dict) and isinstance(chapter.get("chapterNumber"), int):
                    db.execute(
                        "INSERT OR IGNORE INTO chapters VALUES (?, ?, ?)",
                        (job_id, chapter["chapterNumber"], json.dumps(chapter)),
                    )
        db.execute("INSERT INTO metadata VALUES ('legacy_imported')")

    def list_jobs(self):
        with self._connection() as db:
            rows = db.execute("SELECT payload FROM jobs ORDER BY json_extract(payload, '$.updatedAt') DESC")
            return [public_job(json.loads(row[0])) for row in rows]

    def get_job(self, job_id: str):
        record = self.get_job_record(job_id)
        return public_job(record) if record is not None else None

    @staticmethod
    def _get_job(db, job_id, *, required=False):
        row = db.execute("SELECT payload FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None and required:
            raise StorageError(f"Job not found: {job_id}", 404, "JOB_NOT_FOUND")
        if row is None:
            return None
        job = json.loads(row[0])
        job.setdefault("factsGeneration", 0)
        return job

    @staticmethod
    def _insert_job(db, job):
        try:
            db.execute("INSERT INTO jobs (id, payload) VALUES (?, ?)", (job["id"], _json(job)))
        except sqlite3.IntegrityError as exc:
            raise StorageError("该作品 ID 已存在。", 409, "JOB_ALREADY_EXISTS") from exc

    @staticmethod
    def _write_job(db, job):
        db.execute("""INSERT INTO jobs (id, payload) VALUES (?, ?)
                      ON CONFLICT(id) DO UPDATE SET payload=excluded.payload""",
                   (job["id"], _json(job)))

    def get_job_record(self, job_id):
        """Internal lookup used by workers. Public callers use get_job()."""
        with self._connection() as db:
            return self._get_job(db, job_id)

    def create_job(self, data=None):
        data = data or {}
        provider = str(_dict(data.get("llmConfig")).get("provider") or data.get("provider") or "mock").lower()
        job = _job_record(data, self.get_provider_config(provider), _now())
        with self._write() as db:
            self._insert_job(db, job)
        return job

    def create_imported_manuscript(self, parsed, *, title=""):
        """Save a parsed manuscript and all of its chapters as one finished work."""
        now = _now()
        chapters = [_chapter_record(row["chapterNumber"], row, now) for row in parsed["chapters"]]
        count = len(chapters)
        total_words = parsed["totalWords"]
        job = _job_record({
            "title": title or parsed["inferredTitle"],
            "genre": "未指定", "pov": "沿用原稿", "styleGuide": "保持原稿文风与人物口吻。",
            "targetWords": total_words, "wordsPerChapter": max(1, (total_words + count // 2) // count),
            "totalChapters": count, "status": "completed", "stage": "completed",
            "llmConfig": {"useSavedConnection": True},
        }, self.get_provider_config(), now)
        job.update({
            "progress": 100, "completedChapters": count, "totalWords": total_words,
            "importedChapterCount": count,
            "chapterIndex": {str(row["chapterNumber"]): _chapter_index_entry(row) for row in chapters},
        })
        with self._write() as db:
            self._insert_job(db, job)
            for row in chapters:
                self._write_chapter(db, job["id"], row)
        return job

    def update_job(self, job_id, patch):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            changes = patch(deepcopy(job)) if callable(patch) else patch
            updated = {**job, **(changes or {}), "id": job["id"], "updatedAt": _now()}
            if "createdAt" in job:
                updated["createdAt"] = job["createdAt"]
            else:
                updated.pop("createdAt", None)
            self._write_job(db, _facts_changed(job, updated))
        return updated

    def job_detail(self, job_id: str, *, public=True):
        with self._connection() as db:
            db.execute("BEGIN")
            job = self._get_job(db, job_id)
            if job is None:
                return None
            return {"job": public_job(job) if public else job, "chapters": self._fact_chapters(db, job)}

    def _fact_chapters(self, db, job):
        hashes = _fact_body_hashes(job)
        return [_chapter_view(_chapter_fact_view(row, hashes)) for row in self._get_chapters(db, job["id"])]

    def _chapter_snapshot(self, job_id, number):
        detail = self.job_detail(job_id, public=False)
        if detail is not None:
            chapter = next((row for row in detail["chapters"] if row["chapterNumber"] == number), None)
            if chapter is not None:
                return detail["job"], chapter, detail["chapters"]
        raise StorageError("找不到作品或章节。", 404, "NOT_FOUND")

    def chapter_review_context(self, job_id: str, number: int) -> dict:
        job, chapter, chapters = self._chapter_snapshot(job_id, number)
        prior = [row for row in chapters if row["chapterNumber"] < number]
        stale = {row["chapterNumber"] for row in prior if row.get("factsStale")}
        facts = _rollback_facts(job.get("canonicalFacts"), number, book_plan=job.get("bookPlan"), stale_dependents=stale,
                                chapters=chapters)
        if stale:
            raise _stale_prefix_error(stale)
        return {"job": job, "chapter": chapter, "inputVersions": fact_input_versions(prior, number),
                "priorChapters": prior, "factsGeneration": job["factsGeneration"],
                "factsBefore": facts}

    def downstream_snapshot(self, job_id: str, number: int) -> dict:
        job, chapter, chapters = self._chapter_snapshot(job_id, number)
        if ambiguous := _prefix_clue_ambiguities(job, number, chapters=chapters):
            raise _stale_prefix_error(ambiguous)
        generation = job["factsGeneration"]
        stale = [row["chapterNumber"] for row in chapters if row.get("factsStale")]
        context = {
            "chapters": [(row["chapterNumber"], row["version"]) for row in chapters],
            "staleChapters": stale, "factsGeneration": generation,
            **{key: job.get(key) for key in ("bookPlan", "outlines", "arcPlans", "pov", "wordsPerChapter",
                                            "writingOptions")},
        }
        return {"job": job, "chapter": chapter, "chapters": chapters, "factsGeneration": generation,
                "facts": _canonical_facts(job.get("canonicalFacts")), "staleChapters": stale,
                "contextHash": hashlib.sha256(_json(context).encode("utf-8")).hexdigest()}

    def finish_audited_job(self, job_id, report, gate, current_hash):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            chapters = self._get_chapters(db, job_id)
            valid = gate.get("passed") and gate.get("auditInputHash") == current_hash(job, chapters)
            now = _now()
            stage = "completed" if valid else "full_audit"
            checkpoint = {**_dict(job.get("checkpoint")), "stage": stage, "nextChapter": job["totalChapters"] + 1,
                          "savedAt": now}
            if valid:
                patch = {"status": "completed", "progress": 100, "auditReport": report, "auditGate": gate, "error": None}
            else:
                patch = {"status": "interrupted", "progress": 95, "auditCache": None, "auditReport": None,
                         "auditGate": None, "error": {"code": "AUDIT_SOURCE_CHANGED", "retryable": True,
                         "message": "门禁校验后稿件已变更，请重新终审。"}}
            updated = {**job, **patch, "stage": stage, "checkpoint": checkpoint, "updatedAt": now}
            self._write_job(db, updated)
            return updated

    def record_audit_repair(self, job_id, chapter):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            ledger = _dict(job.get("auditRepairs"))
            number = chapter["chapterNumber"]
            key = str(number)
            if _number(ledger.get(key)) >= 1 or self._get_chapter(db, job_id, number) != _chapter_payload(chapter):
                return False
            self._write_job(db, {**job, **_audit_repair_result(job, number, "unchanged"), "updatedAt": _now()})
            return True

    def accept_audit_override(self, job_id, note="") -> dict | None:
        with self._write() as db:
            job = self._get_job(db, job_id)
            if job is None:
                return None
            gate = _dict(job.get("auditGate"))
            allowed = all(gate.get(key) is True for key in ("chaptersComplete", "wordCountInRange", "exportValid"))
            blocked = gate.get("verdict") == "blocked" or gate.get("auditPassed") is False
            if not (allowed and blocked) or job.get("status") not in ("failed", "completed"):
                return None
            chapters = self._get_chapters(db, job_id)
            bounds = gate.get("allowedRange") or [
                math.floor(job["targetWords"] * 0.9 + 0.5), math.floor(job["targetWords"] * 1.18 + 0.5),
            ]
            words = sum(count_chinese_words(row.get("content")) for row in chapters)
            if not completion_chapters_valid(chapters, job["totalChapters"]) or not bounds[0] <= words <= bounds[1]:
                return None
            if gate.get("override"):
                return job
            now = _now()
            override = {"at": now, "note": note[:240], "hardBlockerCount": gate.get(
                "hardBlockerCount", len(_list(_dict(job.get("auditReport")).get("blockingIssues")))
            )}
            checkpoint = {**_dict(job.get("checkpoint")), "stage": "completed", "updatedAt": now}
            updated = {**job, "status": "completed", "stage": "completed", "progress": 100, "error": None, "checkpoint": checkpoint,
                       "auditGate": {**gate, "verdict": "blocked", "override": override}, "updatedAt": now}
            self._write_job(db, updated)
            return updated

    @staticmethod
    def _get_chapters(db, job_id):
        rows = db.execute("SELECT payload FROM chapters WHERE job_id = ? ORDER BY number", (job_id,))
        return [json.loads(row[0]) for row in rows]

    @staticmethod
    def _fact_inputs_match(db, job, before, generation, versions, *, check_replay=True):
        if generation is not None and (versions is None or job["factsGeneration"] != generation):
            return False
        rows = [json.loads(row[0]) for row in db.execute(
            "SELECT payload FROM chapters WHERE job_id=? AND number<? ORDER BY number", (job["id"], before),
        )]
        if versions is not None and fact_input_versions(rows, before) != versions:
            return False
        hashes = _fact_body_hashes(job)
        return (not any(_chapter_fact_view(row, hashes).get("factsStale") for row in rows)
                and (not check_replay or not _prefix_clue_ambiguities(job, before, chapters=rows)))

    def get_chapters(self, job_id, *, start_chapter=None, end_chapter=None):
        with self._connection() as db:
            db.execute("BEGIN")
            job = self._get_job(db, job_id)
            if job is None:
                return []
            if start_chapter is None and end_chapter is None:
                return self._fact_chapters(db, job)
            rows = db.execute(
                "SELECT payload FROM chapters WHERE job_id=? AND number BETWEEN ? AND ? ORDER BY number",
                (job_id, start_chapter if start_chapter is not None else 1,
                 end_chapter if end_chapter is not None else 2**63 - 1),
            )
            hashes = _fact_body_hashes(job)
            return [_chapter_view(_chapter_fact_view(json.loads(row[0]), hashes)) for row in rows]

    @staticmethod
    def _get_chapter(db, job_id, number):
        row = db.execute("SELECT payload FROM chapters WHERE job_id = ? AND number = ?", (job_id, number)).fetchone()
        return _chapter_payload(json.loads(row[0])) if row else None

    def get_chapter(self, job_id: str, number: int):
        with self._connection() as db:
            db.execute("BEGIN")
            chapter = self._get_chapter(db, job_id, number)
            if chapter is None:
                return None
            return _chapter_view(_chapter_fact_view(chapter, _fact_body_hashes(self._get_job(db, job_id))))

    @staticmethod
    def _write_chapter(db, job_id, chapter):
        db.execute("""INSERT INTO chapters (job_id, number, payload) VALUES (?, ?, ?)
                      ON CONFLICT(job_id, number) DO UPDATE SET payload=excluded.payload""",
                   (job_id, chapter["chapterNumber"], _json(_chapter_payload(chapter))))

    def _save_chapter(self, job_id, number, data, facts_delta, long_memory, *, meme_title=None, story_ledger=False,
                      track_author_edit=False, expected_chapter=None, expected_book=None, audit_repair=None,
                      evaluation_patch=None, expected_facts_generation=None, expected_input_versions=None,
                      new_chapter=False, require_stale=False):
        number = _number(number, None)
        if type(number) is not int or number < 1:
            raise ValueError("Chapter number must be a positive integer")
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            current = _canonical_facts(job.get("canonicalFacts"))
            migration_chapters = self._migration_chapters(db, job)
            if ambiguous := _prefix_clue_ambiguities(job, number, chapters=migration_chapters):
                raise _stale_prefix_error(ambiguous)
            previous = self._get_chapter(db, job_id, number)
            previous = _chapter_fact_view(previous, _fact_body_hashes(job)) if previous else {}
            if (expected_chapter is not None and previous != _chapter_payload(expected_chapter)
                    or expected_facts_generation is not None and job["factsGeneration"] != expected_facts_generation
                    or require_stale and (not previous.get("factsStale") or not _is_committed(previous)
                                          or previous.get("status") == "needs_review" or not isinstance(facts_delta, dict))
                    or new_chapter and _is_committed(previous)):
                return None, current
            if ((expected_facts_generation is not None or expected_input_versions is not None or require_stale)
                    and not self._fact_inputs_match(db, job, number, expected_facts_generation, expected_input_versions,
                                                   check_replay=False)):
                return None, current
            if expected_book is not None and not expected_book(
                job, self._fact_chapters(db, job)
            ):
                return None, current
            if audit_repair is not None and (current != audit_repair["facts"] or _dict(job.get("auditRepairs")).get(str(number))):
                return None, current
            now = _now()
            chapter = _chapter_record(number, data, _chapter_timestamp(now, previous))
            content_changed = bool(previous) and previous.get("content") != chapter["content"]
            if previous.get("factsStale"):
                chapter["factsStale"] = True
            if chapter["status"] == "needs_review":
                _discard_verification_facts(chapter)
            verified_delta = (isinstance(facts_delta, dict) and _is_committed(chapter)
                              and chapter["status"] != "needs_review"
                              and (_dict(chapter.get("verification")).get("passed") is not False or require_stale))
            first_review = chapter["status"] == "needs_review" and not (previous.get("content") or "").strip()
            orphaned_review_facts = first_review and any(
                row["chapter"] == number for key in ("factHistory", "factReplayBase") for row in current.get(key, [])
            )
            if first_review and not orphaned_review_facts:
                _recover_injury_base(current)
                orphaned_review_facts = (any(row["chapter"] == number for row in _legacy_fact_base(current))
                    or any(row["chapter"] == number for row in current["injuryReplayEvents"])
                    or any(_number(row.get("sourceChapter")) == number for row in current["injuryReplayBase"])
                    or _has_clue_reference(current, number)
                )
            stale_dependents, audit_stale = set(), set()
            if content_changed or verified_delta or orphaned_review_facts:
                facts = _replace_or_invalidate_facts(
                    job, {number: (chapter, facts_delta if verified_delta else None)}, timestamp=now,
                    long_memory=long_memory, story_ledger=story_ledger, normalized=audit_repair is not None,
                    prune_journal_links=bool(previous) or orphaned_review_facts or _has_clue_reference(current, number),
                    stale_dependents=stale_dependents, chapters=migration_chapters, audit_stale=audit_stale,
                )
                if orphaned_review_facts:
                    chapter.pop("factsStale", None)
                if number in stale_dependents:
                    chapter["factsStale"] = True
                    _discard_verification_facts(chapter)
                    stale_dependents.remove(number)
                elif verified_delta and (require_stale or isinstance(chapter.get("verification"), dict)):
                    verification = dict(_dict(chapter.get("verification")))
                    if require_stale:
                        verification.pop("boundaryChanges", None)
                    verification["factsDelta"] = next(row["delta"] for row in facts["factHistory"]
                                                      if row["chapter"] == number)
                    chapter["verification"] = verification
            else:
                facts = current
            if track_author_edit and previous and any(previous.get(key) != chapter[key] for key in ("title", "content")):
                chapter["authorEdited"] = True
                chapter.pop("titleCheck", None)
            elif previous.get("authorEdited") is True:
                chapter["authorEdited"] = True
            index = dict(_dict(job.get("chapterIndex")))
            index[str(number)] = _chapter_index_entry(chapter)
            self._mark_stale_fact_chapters(db, job_id, index, stale_dependents, now, preserve_verifications=audit_stale)
            self._sync_fact_verifications(db, job_id, current, facts, index, now, skip={number, *stale_dependents})
            updated = {**job, "chapterIndex": index, "updatedAt": now,
                       "completedChapters": sum(_is_committed(item) for item in index.values()),
                       "totalWords": sum(_number(item.get("wordCount")) for item in index.values())}
            if meme_title and _is_committed(chapter):
                updated["usedMemeTitles"] = _unique_strings([*_list(job.get("usedMemeTitles")), meme_title])
            if audit_repair is not None:
                updated.update(_audit_repair_result(job, number, "committed"))
            elif previous and (content_changed or verified_delta or any(
                previous.get(key) != chapter[key] for key in ("title", "summary", "status")
            )):
                updated.update(_invalidated_reviews(job, retain_pending=True))
            if content_changed:
                facts = _refresh_drift_ledger(facts, {number: chapter})
            archives = [*_list(current.get("volumeSummaries")), *_list(current.get("arcSummaries"))]
            if any(_archive_touches(archive, [number]) for archive in archives):
                if (any(previous.get(key) != chapter[key] for key in ("title", "content", "summary"))
                        or (previous.get("status") == "needs_review") != (chapter["status"] == "needs_review")
                        or (_is_committed(previous) and not _is_committed(chapter))):
                    facts = _invalidate_archives(_refresh_drift_ledger(facts, {}), [number])
            if audit_repair is not None and audit_repair["driftIds"]:
                facts = dict(facts)
                facts["driftLedger"] = [
                    {**row, "status": "repaired", "reason": "audit_repair", "resolution": {"by": "auto", "at": now}}
                    if row["id"] in audit_repair["driftIds"] and not _is_human_drift(row) and (
                        row.get("status") in ("open", "deferred") or row.get("reason") == "source_changed"
                    ) else row
                    for row in drift_ledger(facts)
                ]
                affected = [row for row in _list(current.get("arcSummaries")) if _archive_touches(row, [number])]
                if affected:
                    chapters = self._get_chapters(db, job_id)
                    refreshed = [arc for row in affected if (arc := _refresh_audit_arc(row, chapters, chapter))]
                    unaffected = [row for row in facts["arcSummaries"] if not _archive_touches(row, [number])]
                    facts["arcSummaries"] = sorted([*unaffected, *refreshed], key=lambda row: row["startChapter"])
            if facts != current:
                updated["canonicalFacts"] = facts
            self._write_chapter(db, job_id, chapter)
            if evaluation_patch is not None:
                updated.update(evaluation_patch(updated))
            boundary_changed = (_dict(previous.get("verification")).get("boundaryChanges") !=
                                _dict(chapter.get("verification")).get("boundaryChanges"))
            self._write_job(db, _facts_changed(
                job, updated, force=verified_delta or content_changed or not previous or boundary_changed,
            ))
        return _chapter_view(chapter), _canonical_facts(updated.get("canonicalFacts"))

    def _mark_stale_fact_chapters(self, db, job_id, index, numbers, now, *, preserve_verifications=()):
        for number in sorted(numbers):
            chapter = self._get_chapter(db, job_id, number)
            if chapter is None or chapter.get("factsStale"):
                continue
            chapter.update(factsStale=True, updatedAt=_chapter_timestamp(now, chapter))
            if number not in preserve_verifications:
                _discard_verification_facts(chapter)
            chapter.setdefault("repairCount", 0)
            index[str(number)] = _chapter_index_entry(chapter)
            self._write_chapter(db, job_id, chapter)

    def _sync_fact_verifications(self, db, job_id, previous, facts, index, now, *, skip=(), check_chapters=()):
        if previous is facts and not check_chapters:
            return
        old = {row["chapter"]: _dict(row.get("delta")) for row in previous["factHistory"]}
        new = {row["chapter"]: _dict(row.get("delta")) for row in facts["factHistory"]}
        for number in sorted(old.keys() | new.keys()):
            delta = new.get(number)
            if number in skip or (number not in check_chapters and old.get(number) == delta):
                continue
            chapter = self._get_chapter(db, job_id, number)
            if chapter is None or delta is not None and (chapter.get("factsStale") or chapter.get("status") == "needs_review"):
                continue
            verification = dict(_dict(chapter.get("verification")))
            if delta is None:
                if "factsDelta" not in verification:
                    continue
                verification.pop("factsDelta")
            else:
                if verification.get("factsDelta") == delta:
                    continue
                verification["factsDelta"] = delta
            chapter.update(verification=verification, updatedAt=_chapter_timestamp(now, chapter))
            index[str(number)] = _chapter_index_entry(chapter)
            self._write_chapter(db, job_id, chapter)

    def save_chapter(self, job_id, number, data, *, facts_delta=None, long_memory=False, story_ledger=False,
                     track_author_edit=True, expected_chapter=None, expected_book=None, evaluation_patch=None,
                     expected_facts_generation: int | None = None, expected_input_versions=None):
        chapter, _ = self._save_chapter(job_id, number, data, facts_delta, long_memory, story_ledger=story_ledger,
                                        track_author_edit=track_author_edit, expected_chapter=expected_chapter,
                                        expected_book=expected_book, evaluation_patch=evaluation_patch,
                                        expected_facts_generation=expected_facts_generation,
                                        expected_input_versions=expected_input_versions)
        return chapter

    def rebuild_chapter_facts(self, job_id, chapter, delta, *, expected_facts_generation, long_memory, story_ledger,
                              expected_input_versions=None):
        saved, _ = self._save_chapter(
            job_id, chapter["chapterNumber"], chapter, delta, long_memory, story_ledger=story_ledger,
            expected_chapter=chapter, expected_facts_generation=expected_facts_generation, require_stale=True,
            expected_input_versions=expected_input_versions,
        )
        return saved

    def save_audit_repair(self, job_id, chapter, updated, *, facts, delta=None, drift_ids=()):
        saved, _ = self._save_chapter(job_id, chapter["chapterNumber"], updated, delta, False, expected_chapter=chapter,
                                      audit_repair={"facts": facts, "driftIds": set(drift_ids)})
        return saved

    def save_verified_chapter(self, job_id, number, data, facts_delta=None, *, long_memory=False, meme_title=None,
                              story_ledger=False, expected_facts_generation=None, expected_input_versions=None):
        chapter, facts = self._save_chapter(job_id, number, data, facts_delta, long_memory, meme_title=meme_title,
                                           story_ledger=story_ledger, expected_facts_generation=expected_facts_generation,
                                           expected_input_versions=expected_input_versions,
                                           new_chapter=expected_facts_generation is not None or expected_input_versions is not None)
        return {"chapter": chapter, "canonicalFacts": facts}

    def record_chapter_rejection(self, job_id, number, patch, *, expected_facts_generation, expected_input_versions):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if (_is_committed(self._get_chapter(db, job_id, number) or {}) or not self._fact_inputs_match(
                db, job, number, expected_facts_generation, expected_input_versions,
            )):
                return False
            self._write_job(db, {**job, **patch, "updatedAt": _now()})
            return True

    def get_canonical_facts(self, job_id):
        with self._connection() as db:
            return _canonical_facts(self._get_job(db, job_id, required=True).get("canonicalFacts"))

    def commit_chapter_facts(self, job_id, number, facts_delta=None, *, long_memory=False, chapter_text=None,
                             story_ledger=False):
        number = _number(number, None)
        if type(number) is not int or number < 1:
            raise ValueError("Chapter number must be a positive integer")
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            now = _now()
            chapter = self._get_chapter(db, job_id, number)
            migration_chapters = self._migration_chapters(db, job)
            if chapter is not None:
                if facts_delta:
                    stale = _prefix_clue_ambiguities(job, number, chapters=migration_chapters)
                    stale.update(row["chapterNumber"] for row in self._fact_chapters(db, job)
                                 if row["chapterNumber"] < number and row.get("factsStale"))
                    if stale:
                        raise _stale_prefix_error(stale)
                chapter = _chapter_fact_view(chapter, _fact_body_hashes(job))
                if chapter["status"] == "needs_review" or chapter.get("factsStale"):
                    raise StorageError("请先复核章节事实。", 409, "FACTS_STALE", {"staleChapters": [number]})
                if chapter_text is not None and chapter_text != chapter["content"]:
                    raise StorageError("事实来源与已保存正文不一致。", 409, "CHAPTER_CONFLICT")
                chapter_text = chapter["content"]
            stale_dependents, audit_stale = set(), set()
            facts = _merge_chapter_facts(job.get("canonicalFacts"), number, facts_delta or {}, long_memory, chapter_text, now,
                                         story_ledger=story_ledger, book_plan=job.get("bookPlan"),
                                         stale_dependents=stale_dependents, chapters=migration_chapters,
                                         audit_stale=audit_stale)
            updated = {**job, "canonicalFacts": facts, "updatedAt": now}
            index = dict(_dict(job.get("chapterIndex")))
            if stale_dependents:
                self._mark_stale_fact_chapters(db, job_id, index, stale_dependents, now, preserve_verifications=audit_stale)
            self._sync_fact_verifications(db, job_id, _canonical_facts(job.get("canonicalFacts")), facts, index, now,
                                          skip=stale_dependents, check_chapters={number})
            if index != job.get("chapterIndex"):
                updated.update(_invalidated_reviews(job), chapterIndex=index)
            self._write_job(db, _facts_changed(job, updated, force=True))
        return facts

    def delete_uncommitted_facts(self, job_id, from_chapter, *, preserve_committed=False):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if preserve_committed and any(
                row["chapterNumber"] >= from_chapter and _is_committed(row) for row in self._get_chapters(db, job_id)
            ):
                return _canonical_facts(job.get("canonicalFacts"))
            previous = _canonical_facts(job.get("canonicalFacts"))
            stale_dependents, audit_stale = set(), set()
            facts = _rollback_facts(previous, _number(from_chapter), book_plan=job.get("bookPlan"),
                                    stale_dependents=stale_dependents, chapters=self._migration_chapters(db, job),
                                    audit_stale=audit_stale)
            index, now = dict(_dict(job.get("chapterIndex"))), _now()
            self._mark_stale_fact_chapters(db, job_id, index, stale_dependents, now, preserve_verifications=audit_stale)
            self._sync_fact_verifications(db, job_id, previous, facts, index, now, skip=stale_dependents)
            updated = {**job, "canonicalFacts": facts, "chapterIndex": index, "updatedAt": now}
            if stale_dependents:
                updated.update(_invalidated_reviews(job, retain_pending=True))
            self._write_job(db, _facts_changed(job, updated))
        return facts

    def _migration_chapters(self, db, job):
        if _dict(job.get("canonicalFacts")).get("factReplayVersion") != _FACT_REPLAY_VERSION:
            return self._get_chapters(db, job["id"])
        return ()

    def save_volume_summary(self, job_id, end_chapter, source_hash, summary, *,
                            expected_facts_generation=None, expected_input_versions=None):
        """Commit an archive only while the verified inputs still match its hash."""
        if type(end_chapter) is not int or end_chapter < 10 or end_chapter % 10:
            return False
        start = end_chapter - 9
        normalized = normalize_volume_summary(summary, start, end_chapter)
        if normalized is None:
            return False
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if not self._fact_inputs_match(db, job, end_chapter + 1, expected_facts_generation, expected_input_versions):
                return False
            rows = db.execute("SELECT payload FROM chapters WHERE job_id=? AND number BETWEEN ? AND ? ORDER BY number",
                              (job_id, start, end_chapter))
            chapters = [json.loads(row[0]) for row in rows]
            if (len(chapters) != 10 or any(not _is_committed(chapter) or chapter.get("chapterNumber") != number
                                           for number, chapter in enumerate(chapters, start))
                    or volume_source_hash(chapters) != source_hash):
                return False
            facts = _canonical_facts(job.get("canonicalFacts"))
            archives = _list(facts["volumeSummaries"])
            if any(volume["endChapter"] == end_chapter and volume["sourceHash"] == source_hash for volume in archives):
                return True
            review = [chapter["chapterNumber"] for chapter in chapters if chapter["status"] == "needs_review"]
            record = {"volume": end_chapter // 10, "startChapter": start, "endChapter": end_chapter,
                      "sourceHash": source_hash, **normalized,
                      **({"needsReviewChapters": review} if review else {})}
            facts["volumeSummaries"] = sorted([volume for volume in archives if volume["endChapter"] != end_chapter] + [record],
                                               key=lambda volume: volume["endChapter"])
            self._write_job(db, _facts_changed(job, {**job, "canonicalFacts": facts, "updatedAt": _now()}))
            return True

    def save_checkpoint(self, job_id, checkpoint, *, outlines=None, facts_before=_UNSET,
                        expected_facts_generation=_UNSET, expected_input_versions=_UNSET):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if any(value is not _UNSET for value in (facts_before, expected_facts_generation, expected_input_versions)):
                if (type(facts_before) is not int or facts_before < 1 or type(expected_facts_generation) is not int
                        or expected_input_versions is None or expected_input_versions is _UNSET or not self._fact_inputs_match(
                            db, job, facts_before, expected_facts_generation, expected_input_versions,
                        )):
                    return None
            saved = _checkpoint_with_drift_draft(job, checkpoint, _now())
            updated = {**job, "checkpoint": saved, "updatedAt": saved["savedAt"]}
            if outlines is not None:
                updated["outlines"] = outlines
            self._write_job(db, _facts_changed(job, updated))
        return saved

    def save_arc_plan(self, job_id, arc, outlines, *, total, expected_context, checkpoint,
                      expected_facts_generation=None, expected_input_versions=None):
        """Save one full arc and its cursor as a single job update."""
        start, end = arc["startChapter"], arc["endChapter"]
        if not 1 <= start <= end <= total or [row["chapterNumber"] for row in outlines] != list(range(start, end + 1)):
            return False
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if job.get("totalChapters") != total or not self._fact_inputs_match(
                db, job, start, expected_facts_generation, expected_input_versions,
            ):
                return False
            preceding = [row for row in self._get_chapters(db, job_id)
                         if row["chapterNumber"] < start and _is_committed(row)]
            facts = _dict(job.get("canonicalFacts"))
            boundary_state = collect_boundary_state(preceding, before_chapter=start, book_plan=job.get("bookPlan"))
            if arc_context_version(facts, preceding, start, boundary_state=boundary_state) != expected_context:
                return False
            plans = saved_arc_plans(job)
            if any(record["arcIndex"] == arc["arcIndex"] or
                   record["startChapter"] <= end and start <= record["endChapter"] for record in plans):
                return False
            previous = {}
            for value in _list(job.get("outlines")):
                row = _dict(value)
                number = _number(row.get("chapterNumber"))
                if type(number) is int and 1 <= number <= total:
                    previous.setdefault(number, row)
            for number in range(start, end + 1):
                if number in previous and not legacy_outline_placeholder(previous[number], number):
                    return False
                chapter = self._get_chapter(db, job_id, number)
                if chapter and _is_committed(chapter):
                    return False
            previous.update((row["chapterNumber"], row) for row in outlines)
            now = _now()
            self._write_job(db, _facts_changed(job, {
                **job, "arcPlans": [*plans, arc], "outlines": [previous[n] for n in sorted(previous)],
                "checkpoint": _checkpoint_with_drift_draft(job, checkpoint, now), "updatedAt": now,
            }))
            return True

    def discard_arc_archive(self, job_id, archive, *, before, expected_facts_generation, expected_input_versions, story_ledger):
        """Remove a summary that could not be verified against the consumer's snapshot."""
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if not self._fact_inputs_match(db, job, before, expected_facts_generation, expected_input_versions):
                return False
            facts = _canonical_facts(job.get("canonicalFacts"))
            if archive not in facts["arcSummaries"]:
                return False
            surviving = [row for row in facts["arcSummaries"] if row != archive]
            now = _now()
            verified = _verified_archive_sources(job, self._fact_chapters(db, job), surviving, story_ledger=story_ledger)
            facts["driftLedger"] = _discard_archived_drifts(drift_ledger(facts), archive, verified, now)
            facts["arcSummaries"] = surviving
            self._write_job(db, _facts_changed(job, {**job, "canonicalFacts": facts, "updatedAt": now}))
            return True

    def save_arc_summary(self, job_id, arc, source_hash, summary, *, story_ledger=False, plan_canon=False,
                         expected_facts_generation=None, expected_input_versions=None, expected_input_hash=None,
                         book_plan=None):
        start, end = arc["startChapter"], arc["endChapter"]
        index = arc["arcIndex"]
        if not isinstance(expected_input_hash, str) or not expected_input_hash:
            return False
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            if not self._fact_inputs_match(db, job, end + 1, expected_facts_generation, expected_input_versions):
                return False
            if not any((row["arcIndex"], row["startChapter"], row["endChapter"]) == (index, start, end)
                       for row in saved_arc_plans(job)):
                return False
            rows = db.execute("SELECT payload FROM chapters WHERE job_id=? AND number BETWEEN ? AND ? ORDER BY number",
                              (job_id, start, end))
            chapters = [json.loads(row[0]) for row in rows]
            if ([row["chapterNumber"] for row in chapters] != list(range(start, end + 1))
                    or not all(_is_committed(row) for row in chapters) or volume_source_hash(chapters) != source_hash):
                return False
            facts = _canonical_facts(job.get("canonicalFacts"))
            archives = _list(facts["arcSummaries"])
            _, input_hash, _ = arc_archive_request(job, arc, self._get_chapters(db, job_id),
                                                   story_ledger=story_ledger, book_plan=book_plan)
            if expected_input_hash != input_hash:
                return False
            if any(arc_summary_matches(row, arc, source_hash, input_hash) for row in archives):
                return True
            normalized = normalize_arc_summary(summary, chapters, story_ledger=story_ledger, plan_canon=plan_canon)
            if normalized is None:
                return False
            review = [row["chapterNumber"] for row in chapters if row.get("status") == "needs_review"]
            drifts = normalized.get("driftChecks", [])
            now = _now()
            generation = max([_number(job.get("arcArchiveGeneration")),
                              *(_number(_dict(row).get("archiveGeneration")) for row in archives)]) + 1
            facts["driftLedger"] = _merge_archive_drifts(drift_ledger(facts), index, source_hash, generation, drifts, now)
            record = {"arc": index, "startChapter": start, "endChapter": end, "sourceHash": source_hash, **normalized,
                      "inputHash": input_hash, "archiveGeneration": generation, "storyLedger": story_ledger,
                      "driftRepair": {"state": "pending" if drifts else "done", "tries": 0},
                      **({"needsReviewChapters": review} if review else {})}
            facts["arcSummaries"] = sorted([row for row in archives if isinstance(row, dict) and row.get("arc") != index] + [record],
                                           key=lambda row: _number(row.get("endChapter")))
            checkpoint = _dict(job.get("checkpoint"))
            if str(index) in _dict(checkpoint.get("driftRepairDraft")):
                _clear_drift_draft(checkpoint, index)
            self._write_job(db, _facts_changed(job, {**job, "canonicalFacts": facts, "checkpoint": checkpoint,
                                                     "arcArchiveGeneration": generation, "updatedAt": now}))
            return True

    @staticmethod
    def _pending_drift_archive(facts, arc, source_hash, generation):
        if type(generation) is not int:
            return None
        return next((row for row in facts["arcSummaries"]
                     if (row.get("arc"), row.get("startChapter"), row.get("endChapter"), row.get("sourceHash"),
                         row.get("archiveGeneration")) == (
                         arc["arcIndex"], arc["startChapter"], arc["endChapter"], source_hash, generation,
                     ) and _dict(row.get("driftRepair")).get("state") == "pending"), None)

    def _current_drift_archive(self, db, job, facts, arc, chapters, source_hash, generation, *,
                               expected_facts_generation, expected_input_versions):
        archive = self._pending_drift_archive(facts, arc, source_hash, generation)
        if (archive is None or expected_facts_generation is None or job["factsGeneration"] != expected_facts_generation
                or expected_input_versions != fact_input_versions(chapters, math.inf)
                or not self._fact_inputs_match(db, job, arc["endChapter"] + 1, None, None)):
            return None
        current_source, input_hash, _ = arc_archive_request(job, arc, chapters, story_ledger=archive["storyLedger"])
        return archive if arc_summary_matches(archive, arc, current_source, input_hash) else None

    def save_drift_repair_draft(self, job_id, arc, source_hash, chapter, draft, *, expected_archive_generation=None,
                               expected_facts_generation=None, expected_input_versions=None):
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            facts = _canonical_facts(job.get("canonicalFacts"))
            if self._current_drift_archive(db, job, facts, arc, self._get_chapters(db, job_id), source_hash,
                                            expected_archive_generation, expected_facts_generation=expected_facts_generation,
                                            expected_input_versions=expected_input_versions) is None:
                return None
            checkpoint = _dict(job.get("checkpoint")).copy()
            cache = checkpoint.setdefault("driftRepairDraft", {})
            chapters = cache.setdefault(str(arc["arcIndex"]), {}).setdefault(source_hash, {})
            receipt = {"archiveGeneration": expected_archive_generation, "factsGeneration": expected_facts_generation,
                       "inputVersions": [list(version) for version in expected_input_versions]}
            saved = chapters.setdefault(str(chapter), {})
            if any(saved.get(key) != value for key, value in receipt.items()):
                saved.clear()
            saved.update(draft, **receipt)
            checkpoint["savedAt"] = now = _now()
            self._write_job(db, {**job, "checkpoint": checkpoint, "updatedAt": now})
            return saved

    def apply_arc_drift_repairs(self, job_id, arc, *, expected_source_hash, patched_chapters, updated_facts_deltas,
                                ledger_updates, drift_repair_state, expected_archive_generation=None,
                                expected_facts_generation=None, expected_input_versions=None) -> dict | None:
        start, end, arc_index = arc["startChapter"], arc["endChapter"], arc["arcIndex"]
        with self._write() as db:
            job = self._get_job(db, job_id, required=True)
            all_chapters = self._get_chapters(db, job_id)
            chapters = [row for row in all_chapters if start <= row["chapterNumber"] <= end]
            if ([row["chapterNumber"] for row in chapters] != list(range(start, end + 1))
                    or not all(_is_committed(row) for row in chapters)
                    or volume_source_hash(chapters) != expected_source_hash):
                return None
            facts = _canonical_facts(job.get("canonicalFacts"))
            archive = self._current_drift_archive(db, job, facts, arc, all_chapters, expected_source_hash,
                                                  expected_archive_generation, expected_facts_generation=expected_facts_generation,
                                                  expected_input_versions=expected_input_versions)
            if archive is None:
                return None
            prior_state = archive["driftRepair"]
            if drift_repair_state.get("tries", 0) < prior_state.get("tries", 0):
                return None

            updates = {row["id"]: row for row in ledger_updates}
            ledger = drift_ledger(facts)
            human = {row["id"] for row in ledger if row["status"] in ("dismissed", "repaired") or _is_human_drift(row)}
            patches = {row["chapterNumber"]: row for row in patched_chapters}
            if patches and (any(row.get("authorEdited") for row in chapters)
                            or any(_is_committed(row) and row["chapterNumber"] > end for row in all_chapters)
                            or any(updates[key].get("status") == "repaired" for key in human.intersection(updates))
                            or any(not start <= n <= end for n in patches)
                            or any(row["chapterNumber"] in patches and row["status"] == "needs_review" for row in chapters)):
                return None

            now = _now()
            index = _dict(job.get("chapterIndex")).copy()
            changed, body_changes = {}, {}
            stale_dependents, audit_stale = set(), set()
            hashes = _fact_body_hashes(job)
            for chapter in chapters:
                number = chapter["chapterNumber"]
                if number in patches:
                    chapter = _chapter_fact_view(chapter, hashes)
                    updated = {**chapter, **patches[number], "updatedAt": _chapter_timestamp(now, chapter)}
                    updated.pop("factsStale", None)
                    if chapter.get("factsStale"):
                        updated["factsStale"] = True
                    updated["wordCount"] = count_chinese_words(updated["content"])
                    changed[number] = updated
                    if chapter.get("content") != updated["content"]:
                        delta = updated_facts_deltas.get(number)
                        body_changes[number] = (updated, delta if isinstance(delta, dict) else None)
            if body_changes:
                facts = _replace_or_invalidate_facts(job, body_changes, timestamp=now, long_memory=False,
                                                     story_ledger=bool(ledger_updates), normalized=True,
                                                     stale_dependents=stale_dependents, chapters=chapters, audit_stale=audit_stale)
            if changed:
                recorded = {row["chapter"]: row["delta"] for row in facts["factHistory"]}
                for number, updated in changed.items():
                    if number in stale_dependents:
                        updated["factsStale"] = True
                        if number not in audit_stale:
                            _discard_verification_facts(updated)
                    elif number in body_changes and number in recorded and not updated.get("factsStale"):
                        updated["verification"] = {**_dict(updated.get("verification")), "factsDelta": recorded[number]}
                    self._write_chapter(db, job_id, updated)
                    index[str(number)] = _chapter_index_entry(updated)
                chapters = [changed.get(row["chapterNumber"], row) for row in chapters]
                facts = _invalidate_archives(facts, changed)
                facts = _refresh_drift_ledger(facts, changed)
            self._mark_stale_fact_chapters(db, job_id, index, stale_dependents, now, preserve_verifications=audit_stale)
            self._sync_fact_verifications(db, job_id, _canonical_facts(job.get("canonicalFacts")), facts, index, now,
                                          skip={*body_changes, *stale_dependents})
            archive_changed = prior_state != drift_repair_state
            if not changed:
                archive["driftRepair"] = dict(drift_repair_state)
            if updates:
                facts["driftLedger"] = [
                    {**row, **updates[row["id"]]} if row["id"] in updates and row["id"] not in human else row
                    for row in drift_ledger(facts)
                ]
            checkpoint = _dict(job.get("checkpoint")).copy()
            if drift_repair_state["state"] == "done":
                _clear_drift_draft(checkpoint, arc_index)
            total_words = sum(_number(row.get("wordCount")) for row in index.values())
            updated = {**job, "canonicalFacts": facts, "checkpoint": checkpoint, "chapterIndex": index,
                       "totalWords": total_words, "updatedAt": now}
            if changed:
                updated.update(_invalidated_reviews(job))
            if not changed and not updates and drift_repair_state.get("state") == "pending":
                # A retry cursor does not change any input used to generate this correction.
                self._write_job(db, updated)
            else:
                self._write_job(db, _facts_changed(job, updated, force=bool(body_changes) or archive_changed))
            return {"chapters": chapters, "canonicalFacts": facts, "totalWords": total_words}

    def set_drift_status(self, job_id, drift_id, status, reason="human") -> dict | None:
        if status not in ("dismissed", "deferred"):
            raise ValueError("Invalid drift status")
        with self._write() as db:
            job = self._get_job(db, job_id)
            if job is None:
                return None
            facts = _canonical_facts(job.get("canonicalFacts"))
            ledger = drift_ledger(facts)
            for index, row in enumerate(ledger):
                if row["id"] == drift_id:
                    now = _now()
                    entry = {**row, "status": status, "reason": reason, "resolution": {"by": "human", "at": now}}
                    facts["driftLedger"] = [*ledger[:index], entry, *ledger[index + 1:]]
                    self._write_job(db, _facts_changed(job, {**job, "canonicalFacts": facts, "updatedAt": now}))
                    return entry
            return None

    def append_job_log(self, job_id, entry):
        with self._write() as db:
            job = self._get_job(db, job_id)
            if job is None:
                return None
            item = {"ts": _now(), "level": entry.get("level") or "info", "stage": entry.get("stage") or job.get("stage"),
                    "message": entry.get("message") or "", "meta": entry.get("meta", None)}
            logs = [*_list(job.get("logs")), item][-500:]
            self._write_job(db, {**job, "logs": logs, "updatedAt": item["ts"]})
            return item

    def append_repair_log(self, job_id, entry):
        with self._write() as db:
            job = self._get_job(db, job_id)
            if job is None:
                return None
            item = {"ts": _now(), "attempt": _first_non_null(entry.get("attempt"), 1),
                    "issues": entry.get("issues") or [], "action": entry.get("action") or "auto_repair",
                    "resolved": bool(entry.get("resolved"))}
            if "chapterNumber" in entry:
                item["chapterNumber"] = entry["chapterNumber"]
            self._write_job(db, {**job, "repairLogs": [*_list(job.get("repairLogs")), item], "updatedAt": item["ts"]})
            return item

    def apply_manuscript_revision(self, job_id, revision, is_active=False):
        revision_id = revision.get("revisionId")
        turn, candidate_hash = revision.get("candidateTurn"), revision.get("candidateHash")
        if not isinstance(revision_id, str) or not revision_id or not isinstance(revision.get("changes"), list):
            raise StorageError("候选稿含有重复、缺失或无效章节。", 400, "REVISION_INVALID_CHAPTER")
        with self._write() as db:
            job = self._get_job(db, job_id)
            if job is None:
                raise StorageError("找不到作品。", 404, "JOB_NOT_FOUND")
            if (job.get("appliedRevisionId"), job.get("appliedRevisionTurn"), job.get("appliedRevisionHash")) == (
                    revision_id, turn, candidate_hash):
                return
            chapters = self._get_chapters(db, job_id)
            active = is_active(job_id) if callable(is_active) else is_active
            readiness = revision_manuscript_state(job, chapters, active)
            if readiness == "busy":
                raise StorageError("请在写作任务结束且评估空闲时应用修订。", 409, "REVISION_JOB_BUSY")
            if readiness == "incomplete":
                raise StorageError("已保存章节未达到全书目标或章节编号不连续。", 409, "REVISION_CHAPTERS")
            if manuscript_fingerprint(chapters) != revision.get("sourceVersion"):
                raise StorageError("正文在修订期间发生变化，候选稿已保留，请基于当前正文重新评估。", 409, "REVISION_SOURCE_CHANGED")

            prior = {chapter["chapterNumber"]: chapter for chapter in chapters}
            index = dict(_dict(job.get("chapterIndex")))
            now = _now()
            changed, body_changes, seen = {}, {}, set()
            hashes = _fact_body_hashes(job)
            for edit in revision["changes"]:
                number = _dict(edit).get("chapterNumber")
                title, content = _dict(edit).get("title"), _dict(edit).get("content")
                if (type(number) is not int or number not in prior or number in seen or not isinstance(title, str)
                        or not title.strip() or not isinstance(content, str) or not content.strip()):
                    raise StorageError("候选稿含有重复、缺失或无效章节。", 400, "REVISION_INVALID_CHAPTER")
                seen.add(number)
                previous = _chapter_fact_view(prior[number], hashes)
                if previous.get("title") == title and previous.get("content") == content:
                    continue
                content_changed = previous.get("content") != content
                chapter = {
                    **previous, "title": title, "updatedAt": _chapter_timestamp(now, previous),
                }
                chapter.setdefault("repairCount", 0)
                changed[number] = chapter
                if content_changed:
                    chapter.update(content=content, wordCount=count_chinese_words(content))
                    if previous.get("status") != "needs_review":
                        chapter.update(status="completed", verification=None)
                    chapter.pop("aiIssues", None)
                    body_changes[number] = (chapter, None)
                chapter["authorEdited"] = True
                chapter.pop("titleCheck", None)
            updated = {
                **job, "chapterIndex": index, "updatedAt": now, "appliedRevisionId": revision_id,
                "appliedRevisionTurn": turn, "appliedRevisionHash": candidate_hash,
                "totalWords": sum(_number(item.get("wordCount")) for item in index.values()),
                "evaluationStatus": None, "evaluationReport": None, "evaluationCheckpoint": None,
                "evaluationProgress": "已应用修订稿，可以重新评估。",
            }
            if changed:
                stale_dependents, audit_stale = set(), set()
                facts = _replace_or_invalidate_facts(job, body_changes, timestamp=now, long_memory=False,
                                                     story_ledger=False, stale_dependents=stale_dependents,
                                                     chapters=self._migration_chapters(db, job),
                                                     audit_stale=audit_stale) if body_changes else _canonical_facts(
                                                         job.get("canonicalFacts"))
                updated["canonicalFacts"] = _invalidate_archives(_refresh_drift_ledger(facts, changed), changed)
                for number, chapter in changed.items():
                    index[str(number)] = _chapter_index_entry(chapter)
                    self._write_chapter(db, job_id, chapter)
                self._mark_stale_fact_chapters(db, job_id, index, stale_dependents, now, preserve_verifications=audit_stale)
                self._sync_fact_verifications(db, job_id, _canonical_facts(job.get("canonicalFacts")), facts, index, now,
                                              skip={*body_changes, *stale_dependents})
                updated["totalWords"] = sum(_number(item.get("wordCount")) for item in index.values())
                updated.update(_invalidated_reviews(job))
                updated["evaluationProgress"] = "已应用修订稿，可以重新评估。"
            self._write_job(db, _facts_changed(job, updated, force=bool(body_changes)))


def public_job(job: dict):
    if "auditCache" in job:
        job = {key: value for key, value in job.items() if key != "auditCache"}
    facts = _dict(job.get("canonicalFacts"))
    if not facts.get("driftLedger") and (ledger := drift_ledger(facts)):
        job = {**job, "canonicalFacts": {**facts, "driftLedger": ledger}}
    config = job.get("llmConfig") or {}
    key = config.get("apiKey")
    if isinstance(key, str) and key:
        job = {**job, "llmConfig": {**config, "apiKey": mask_api_key(key)}}
    checkpoint = job.get("evaluationCheckpoint")
    if isinstance(checkpoint, dict):
        total = checkpoint.get("totalBatches", 0)
        completed = min(total, sum(
            bool(batch.get("batchRange")) and not re.match(r"^JSON\s*解析失败", str(batch.get("timelineSummary", "")))
            for batch in checkpoint.get("batchResults") or []
            if isinstance(batch, dict)
        ))
        job["evaluationCheckpoint"] = {
            "mode": checkpoint.get("mode"),
            "stage": "flash" if completed < total else checkpoint.get("stage"),
            "updatedAt": checkpoint.get("updatedAt"),
            "totalBatches": total,
            "selection": checkpoint.get("selection"),
            "completedBatches": completed,
        }
    return job




def _audit_repair_result(job, number, state):
    patch = {"auditRepairsVersion": 2, "auditRepairs": {**_dict(job.get("auditRepairs")), str(number): 1}}
    cache = _dict(job.get("auditCache"))
    if cache.get("state") == "pending" and cache.get("targets"):
        patch["auditCache"] = {**cache, "targets": [
            {**target, "state": state} if target["chapterNumber"] == number else target for target in cache["targets"]
        ]}
    return patch


def _invalidated_reviews(job, *, retain_pending=False):
    patch = {"auditReport": None, "auditGate": None}
    if not retain_pending or _dict(job.get("auditCache")).get("state") != "pending":
        patch["auditCache"] = None
    return patch


def _discard_verification_facts(chapter):
    if isinstance(verification := chapter.get("verification"), dict):
        chapter["verification"] = {key: value for key, value in verification.items()
                                   if key not in ("factsDelta", "boundaryChanges")}


def _empty_facts():
    return {
        "characters": {}, "injuries": [], "timeline": [], "items": {}, "secrets": [],
        "locations": {}, "foreshadowing": [], "relations": [], "factHistory": [],
        **empty_long_memory(), "volumeSummaries": [], "arcSummaries": [], "driftLedger": [],
    }


_SECRET_LIST_FIELDS = ("holders", "revealedTo", "excludedCharacters")


def normalize_secret_lists(row):
    names = {key: list(dict.fromkeys(value.strip() for value in row[key] if isinstance(value, str) and value.strip()))
             if isinstance(row[key], (list, tuple)) else [] for key in _SECRET_LIST_FIELDS if key in row}
    if "excludedCharacters" in names:
        known = set(names.get("holders", [])) | set(names.get("revealedTo", []))
        names["excludedCharacters"] = [name for name in names["excludedCharacters"] if name not in known]
    return {**row, **names}


def _chapter_index(value, *, minimum=1):
    if isinstance(value, str) and value.isdecimal():
        try:
            value = int(value)
        except ValueError:
            return None
    return value if type(value) is int and value >= minimum else None


def _chapter_records(rows, *, minimum=1):
    for row in _list(rows):
        if (number := _chapter_index(_dict(row).get("chapter"), minimum=minimum)) is not None:
            yield row if type(row["chapter"]) is int else {**row, "chapter": number}


def _canonical_facts(saved):
    facts = {**_empty_facts(), **_dict(saved)}
    facts["factHistory"] = list(_chapter_records(facts["factHistory"]))
    if "factReplayBase" in facts:
        # Chapter zero denotes legacy metadata without a recorded source chapter.
        facts["factReplayBase"] = list(_chapter_records(facts["factReplayBase"], minimum=0))
    facts["secrets"] = [normalize_secret_lists(row) for row in _list(facts["secrets"]) if _valid_secret(row)]
    return facts


def _valid_secret(row):
    value = _dict(row).get("secret")
    return isinstance(value, str) and bool(value.strip())


def _validated_delta(delta):
    if "secrets" in delta:
        return {**delta, "secrets": [normalize_secret_lists(row) for row in _list(delta["secrets"]) if _valid_secret(row)]}
    return delta


def _fact_name(value):
    return isinstance(value, str) and bool(value.strip())


def _fact_string_list(value):
    return isinstance(value, list) and all(_fact_name(item) for item in value)


def _fact_chapter_list(value):
    return isinstance(value, list) and all(_chapter_index(item) is not None for item in value)


def _fact_fields(row, *, strings=(), names=(), chapters=(), nullable=(), flags=()):
    return (isinstance(row, dict)
            and all(key not in row or isinstance(row[key], str) for key in strings)
            and all(key not in row or _fact_string_list(row[key]) for key in names)
            and all(key not in row or row[key] is None or _chapter_index(row[key]) is not None for key in chapters)
            and all(key not in row or row[key] is None or isinstance(row[key], str) for key in nullable)
            and all(key not in row or type(row[key]) is bool for key in flags))


def _fact_named_rows(payload, field, aliases, validator, *, string_values=False):
    rows = payload.get(field, {})
    if isinstance(rows, dict):
        return all(_fact_name(name) and ((string_values and isinstance(row, str)) or validator(row))
                   for name, row in rows.items())
    return isinstance(rows, list) and all(validator(row) and _named_key(row, aliases) for row in rows)


def _fact_rows(payload, field, validator):
    rows = payload.get(field, [])
    return isinstance(rows, list) and all(validator(row) for row in rows)


def valid_extracted_facts(delta):
    if not isinstance(delta, dict):
        return False
    if delta.get("memory") is not None and not isinstance(delta["memory"], dict):
        return False
    if delta and ("factsDelta" in delta or not delta.keys() & {
        "characters", "items", "locations", "timeline", "injuries", "secrets", "foreshadowing", "relations", "memory",
    }):
        return False
    memory = _dict(delta.get("memory"))
    if memory and ("factsDelta" in memory or not memory.keys() & {
        "characterStates", "storySeen", "constraints", "commitments", "subplots", "storyClock", "ledgerBalances",
    }):
        return False
    source = ("sourceChapter", "updatedAtChapter")

    def character_state(row):
        return (_fact_fields(row, nullable=("name", "currentGoal", "emotion", "stance", "stanceTier"),
                             strings=("quote",), names=("knownFacts",), flags=("seen",))
                and all(isinstance(row[key], dict) and all(_fact_name(name) and isinstance(value, str)
                                                           for name, value in row[key].items())
                        for key in ("relationships", "storyRelationships") if key in row))

    def memory_entry(row):
        return _fact_fields(row, strings=("text", "quote", "status"), names=("characters",),
                            nullable=("id", "deadline"), flags=("isNew",))

    return all((
        _fact_named_rows(delta, "characters", ("name",), lambda row: _fact_fields(
            row, strings=("name", "status", "location", "quote"), names=("traits", "knownSecrets"), chapters=source)),
        _fact_named_rows(delta, "items", ("name",), lambda row: _fact_fields(
            row, strings=("name", "owner", "location", "status", "quote"), names=("attributes",), chapters=source)),
        _fact_named_rows(delta, "locations", ("entity", "character", "name"), lambda row: _fact_fields(
            row, strings=("location", "quote"), nullable=("entity", "character", "name"), chapters=source),
            string_values=True),
        _fact_rows(delta, "timeline", lambda row: _fact_fields(
            row, strings=("event", "description", "dayOrTime", "time", "quote"), names=("characters",), chapters=source)
            and (_fact_name(row.get("event")) or _fact_name(row.get("description")))),
        _fact_rows(delta, "injuries", lambda row: _fact_fields(
            row, strings=("character", "description", "bodyPart", "severity", "quote"), nullable=("id",),
            chapters=(*source, "healedChapter"), flags=("active",)) and _fact_name(row.get("character"))),
        _fact_rows(delta, "secrets", lambda row: _fact_fields(
            row, strings=("secret", "quote"), names=_SECRET_LIST_FIELDS, nullable=("id",), chapters=source)
            and _fact_name(row.get("secret"))),
        _fact_rows(delta, "foreshadowing", lambda row: _fact_fields(
            row, strings=("clue", "status", "details", "quote"), nullable=("id",),
            chapters=(*source, "plantedChapter", "payoffChapter"))
            and _fact_name(row.get("clue")) and _fact_chapter_list(row.get("relatedChapters", []))),
        _fact_rows(delta, "relations", lambda row: _fact_fields(
            row, strings=("from", "to", "type", "status", "relation", "relationship", "details", "quote"), chapters=source)
            and _fact_name(row.get("from")) and _fact_name(row.get("to"))),
        _fact_named_rows(memory, "characterStates", ("name",), character_state),
        _fact_rows(memory, "storySeen", character_state),
        all(_fact_rows(memory, field, memory_entry) for field in ("constraints", "commitments", "subplots")),
        _fact_fields(memory.get("storyClock", {}), strings=("day", "season", "timeOfDay", "countdown", "quote")),
        _fact_rows(memory, "ledgerBalances", lambda row: _fact_fields(row, strings=("label", "quote"))
                   and _fact_name(row.get("label"))
                   and type(row.get("value")) in (str, int)
                   and ("change" not in row or row["change"] is None or type(row["change"]) in (str, int))),
        "version" not in memory or type(memory["version"]) is int,
    ))


def _checkpoint_with_drift_draft(job, checkpoint, now):
    draft = _dict(job.get("checkpoint")).get("driftRepairDraft")
    return {**({"driftRepairDraft": draft} if draft else {}), **checkpoint, "savedAt": now}


def _clear_drift_draft(checkpoint, arc_index):
    cache = _dict(checkpoint.get("driftRepairDraft"))
    cache.pop(str(arc_index), None)
    if not cache:
        checkpoint.pop("driftRepairDraft", None)


def _unique_strings(values):
    return list(dict.fromkeys(value for value in values if isinstance(value, str) and value.strip()))


def _named_key(row, keys):
    row = _dict(row)
    return next((row[key] for key in keys if _fact_name(row.get(key))), None)


def _named_entries(value, *keys):
    entries = ((_named_key(row, keys), row) for row in value) if isinstance(value, list) else _dict(value).items()
    return ((name, row) for name, row in entries if _fact_name(name))


def _matching_index(entries, match):
    return next((i for i, entry in enumerate(entries) if match(entry)), None)


_INJURY_PART = re.compile(r"左前臂|右前臂|左上臂|右上臂|左臂|右臂|左肩|右肩|左手|右手|左腿|右腿|双腿|胸口")


def _injury_part(entry):
    for field in ("bodyPart", "description"):
        matches = {re.sub(r"[前上]臂$", "臂", part) for part in _INJURY_PART.findall(str(entry.get(field) or ""))}
        if matches:
            return next(iter(matches)) if len(matches) == 1 else None
    return None


def _apply_injuries(injuries, changes, number):
    for ordinal, change in enumerate(_list(changes), 1):
        change = _dict(change)
        character = change.get("character")
        if not isinstance(character, str) or not character.strip():
            continue
        identifier = change.get("id") if isinstance(change.get("id"), str) else None
        description = change.get("description")
        part = _injury_part(change)
        active = change.get("active") is not False
        candidates = [(i, row) for i, row in enumerate(injuries)
                      if row.get("character") == character and _number(row.get("sourceChapter")) <= number]
        index = next((i for i, row in candidates if identifier and row.get("id") == identifier), None)
        candidates = [(i, row) for i, row in candidates if row.get("active") is not False]
        if index is None and isinstance(description, str) and description.strip():
            index = next((i for i, row in candidates if row.get("description") == description), None)
        if index is None and part:
            matches = [i for i, row in candidates if _injury_part(row) == part]
            if len(matches) == 1:
                index = matches[0]
            elif matches and not identifier:
                continue
        if index is None and (not active or not isinstance(description, str) or not description.strip()):
            continue

        previous = injuries[index] if index is not None else {}
        if "active" not in change and previous:
            active = previous.get("active") is not False
        if previous.get("id"):
            identifier = previous["id"]
        elif not identifier or any(row.get("id") == identifier for row in injuries):
            identifier = f"inj_{number}_{ordinal}"
            while any(row.get("id") == identifier for row in injuries):
                identifier += "_new"
        record = {
            **previous, "id": identifier,
            "character": character, "severity": change.get("severity") or previous.get("severity") or "medium",
            "active": active, "sourceChapter": _first_non_null(previous.get("sourceChapter"), number),
            "updatedAtChapter": number, "healedChapter": None if active else (
                _first_non_null(previous.get("healedChapter"), number) if "active" not in change else number
            ),
        }
        if active and isinstance(description, str) and description.strip():
            record["description"] = description
        if part:
            record["bodyPart"] = part
        if index is None:
            injuries.append(record)
        else:
            injuries[index] = record


def _injury_identity(row):
    character, identifier = row.get("character"), row.get("id")
    return (character if _fact_name(character) else None, identifier if _fact_name(identifier) else None,
            _chapter_index(row.get("sourceChapter"), minimum=0))


def _replay_injuries(base, history, legacy_events=()):
    injuries = [dict(entry) for entry in _list(base) if isinstance(entry, dict)]
    journal = {row["chapter"]: row for row in history if row.get("injuryMergeVersion") == 1}
    legacy = {}
    for row in legacy_events:
        legacy.setdefault(row["chapter"], []).append(row)
    for number in sorted(journal.keys() | legacy.keys()):
        if number in journal:
            _apply_injuries(injuries, _dict(journal[number].get("delta")).get("injuries"), number)
        for event in legacy.get(number, ()):
            identity = tuple(event["injury"])
            index = _matching_index(injuries, lambda row: _injury_identity(row) == identity)
            if index is not None:
                injuries[index].update(event["patch"])
    return injuries


def _injury_events(history):
    return [{**row, "injuryMergeVersion": 1} if _dict(row.get("delta")).get("injuries") else row for row in history]


def _recover_injury_base(facts):
    if "injuryReplayBase" in facts and "injuryReplayEvents" in facts:
        return
    events = _injury_events(facts["factHistory"])
    logged = {_injury_identity(row) for row in _replay_injuries([], events)}
    materialized = [row for row in _list(facts["injuries"]) if isinstance(row, dict)]
    base = facts.get("injuryReplayBase", [row for row in materialized if _injury_identity(row) not in logged])
    snapshots, legacy = [], []
    for row in base:
        source, healed = _number(row.get("sourceChapter")), _number(row.get("healedChapter"))
        if healed > source and row.get("active") is False:
            patch = {key: row[key] for key in ("active", "healedChapter", "updatedAtChapter") if key in row}
            legacy.append({"chapter": healed, "injury": list(_injury_identity(row)), "patch": patch})
            row = {**row, "active": True, "healedChapter": None, "updatedAtChapter": source}
        snapshots.append(row)
    projected = {_injury_identity(row): row for row in _replay_injuries(snapshots, events, legacy)}
    for row in materialized:
        identity = _injury_identity(row)
        previous = projected.get(identity)
        if previous is None:
            continue
        patch = {key: value for key, value in row.items() if previous.get(key) != value}
        if patch:
            changed = _number(row.get("updatedAtChapter"), _number(row.get("sourceChapter")))
            healed = _number(row.get("healedChapter"))
            if healed and row.get("active") is False and healed != _number(previous.get("healedChapter")):
                healing = {key: patch.pop(key) for key in ("active", "healedChapter", "updatedAtChapter")
                           if key in patch and (key != "updatedAtChapter" or changed == healed)}
                legacy.append({"chapter": healed, "injury": list(identity), "patch": healing})
            if patch:
                legacy.append({"chapter": changed, "injury": list(identity), "patch": patch})
    facts["injuryReplayBase"] = snapshots
    facts["injuryReplayEvents"] = legacy
    facts["factHistory"] = events


def _same_clue(left, right):
    left_id, right_id = left.get("id"), right.get("id")
    left_origin, right_origin = _clue_origin(left), _clue_origin(right)
    if left_origin is not None and right_origin is not None and left_origin != right_origin:
        return False
    if _fact_name(left_id) and _fact_name(right_id):
        return left_id == right_id
    return bool(left.get("clue")) and left["clue"] == right.get("clue")


def _clue_origin(row):
    return _chapter_index(row.get("plantedChapter")) or _chapter_index(row.get("sourceChapter"))


def _clue_matches(rows, item):
    matches = [(index, row) for index, row in enumerate(rows) if _same_clue(row, item)]
    if _fact_name(identifier := item.get("id")):
        exact = [(index, row) for index, row in matches if row.get("id") == identifier]
        if exact:
            return exact
    return matches


def _auto_clue_id_parts(identifier):
    match = re.fullmatch(r"fs_([1-9]\d*)_([1-9]\d*)", identifier) if isinstance(identifier, str) else None
    return (_chapter_index(match[1]), _chapter_index(match[2])) if match else (None, None)


def _reserve_clue_ids(facts, rows):
    slots = dict(_dict(facts.get("clueIdSlots")))
    for row in rows:
        origin, slot = _auto_clue_id_parts(_dict(row).get("id"))
        if origin is not None and slot is not None:
            key = str(origin)
            slots[key] = max(_chapter_index(slots.get(key)) or 0, slot)
    if slots:
        facts["clueIdSlots"] = slots
    return slots


def _journal_clue_events(history):
    for entry in history:
        for row in _list(_dict(entry.get("delta")).get("foreshadowing")):
            yield entry["chapter"], row


def _journal_clues(history):
    for _, row in _journal_clue_events(history):
        yield row


def _clue_rows(facts):
    yield from _list(facts.get("foreshadowing"))
    for entry in _list(facts.get("factReplayBase")):
        if _dict(entry).get("kind") == "foreshadowing":
            yield entry.get("record")


def _clue_snapshot_events(facts):
    for entry in _list(facts.get("factReplayBase")):
        if entry.get("kind") == "foreshadowing" and not entry.get("overlay"):
            yield entry["chapter"], entry["record"]


def _snapshot_clue_origin(number, row):
    payoff = _chapter_index(row.get("payoffChapter"))
    planting = row.get("status") != "paid_off" or (payoff is not None and payoff > number)
    return (_chapter_index(row.get("plantedChapter")) or (number if number > 0 and planting else None)
            or _chapter_index(row.get("sourceChapter")))


def _snapshot_clue_payoff(number, row):
    return _chapter_index(row.get("payoffChapter")) or (number if number and row.get("status") == "paid_off" else None)


def _unlogged_clue_plants(facts, events, origins, journaled, *, preserve_sources=()):
    """Find independent plants that occupied slots without a journaled birth."""
    anonymous = {}
    references = set()
    for number, raw in events:
        row = _dict(raw)
        if _fact_name(row.get("id")):
            references.add(row["id"])
        elif _fact_name(row.get("clue")):
            anonymous.setdefault(number, set()).add(row["clue"])
    plants, retained_ids = [], set()
    snapshots = [(True, number, row) for number, row in sorted(_clue_snapshot_events(facts), key=lambda event: event[0])]
    materialized = [(False, 0, row) for row in _list(facts.get("foreshadowing"))]
    for snapshot, chapter, raw in [*snapshots, *materialized]:
        row = _with_clue_origin(_dict(raw), origins)
        label, identifier = row.get("clue"), row.get("id")
        if not _fact_name(label):
            continue
        identifier = identifier if _fact_name(identifier) else None
        if identifier in retained_ids:
            continue
        origin = origins.get(identifier) or (_snapshot_clue_origin(chapter, row) if snapshot else _clue_origin(row))
        labels = anonymous.get(origin, ())
        # An anonymous journal event may own this ID even if a later reference renamed it.
        if identifier in journaled or (not snapshot and origin not in preserve_sources and (
            label in labels or (labels and identifier in references and _auto_clue_id_parts(identifier)[0] == origin)
        )):
            continue
        if origin and not _chapter_index(row.get("plantedChapter")):
            row = {**row, "plantedChapter": origin}
        if snapshot and origin and origin < chapter:
            # A later observation proves existence, but does not date its fields to the birth.
            row = {"id": identifier, "clue": label, "plantedChapter": origin, "status": "planted"}
            if _snapshot_clue_payoff(chapter, _dict(raw)) == origin:
                row.update(status="paid_off", payoffChapter=origin)
        elif snapshot and (payoff := _snapshot_clue_payoff(chapter, row)) and not _chapter_index(row.get("payoffChapter")):
            row = {**row, "payoffChapter": payoff}
        if not _clue_matches(plants, row):
            plants.append(row)
            if identifier is not None:
                retained_ids.add(identifier)
    return plants


def _with_clue_origin(row, origins):
    identifier = row.get("id")
    if _fact_name(identifier) and not _chapter_index(row.get("plantedChapter")):
        source = _chapter_index(row.get("sourceChapter"))
        origin = origins.get(identifier)
        if source and origin and source != origin:
            return {**row, "plantedChapter": origin}
    return row


def _clue_key(row):
    identifier, label = row.get("id"), row.get("clue")
    if _fact_name(identifier):
        return "id", identifier
    if _fact_name(label):
        return "origin", _clue_origin(row), label
    return None


def _clue_timeline(facts, events, unlogged, origins):
    """Replay historical slots and names at the same ordered event boundaries."""
    active, allocations, names_in_use, positions, states, targets = [], {}, set(), {}, {}, {}
    seeded_names = {}
    for number, raw in _clue_snapshot_events(facts):
        row = _dict(raw)
        identifier = row.get("id")
        if _fact_name(identifier) and number in (_snapshot_clue_origin(number, row), _snapshot_clue_payoff(number, row)):
            seeded_names.setdefault((identifier, number), row.get("clue"))
    referenced = {_dict(row)["id"] for _, row in events if _fact_name(_dict(row).get("id"))}
    timeline = [(_clue_origin(row) or _chapter_index(row.get("payoffChapter")) or 0, True, row) for row in unlogged]
    timeline.extend((number, False, row) for number, row in events)
    for order, (number, seed, raw) in enumerate(sorted(timeline, key=lambda event: (event[0], not event[1]))):
        row = _with_clue_origin(_dict(raw), origins)
        identifier, label = row.get("id"), row.get("clue")
        if seed:
            # A final materialized name does not establish an earlier alias for an ID that was renamed later.
            if _fact_name(identifier) and identifier in referenced:
                label = seeded_names.get((identifier, number))
            current = {**row, "clue": label}
            active.append(current)
        elif not _fact_name(label):
            continue
        else:
            positions[id(raw)] = (number, order)
            if any(old.get("clue") == label for old in active):
                names_in_use.add(id(raw))
            matches = _clue_matches(active, row)
            if len(matches) == 1:
                index, previous = matches[0]
                identifier = identifier if _fact_name(identifier) else previous.get("id")
                current = {**previous, **row, "id": identifier, "plantedChapter": _clue_origin(previous)}
                active[index] = current
            else:
                if not _fact_name(identifier):
                    # The old allocator counted even inserts that should have been rejected as ambiguous.
                    slot = len(active) + 1
                    used = {old["id"] for old in active if _fact_name(old.get("id"))}
                    while f"fs_{number}_{slot}" in used:
                        slot += 1
                    allocations[id(raw)] = f"fs_{number}_{slot}"
                    identifier = allocations[id(raw)]
                current = {**row, "id": identifier, "plantedChapter": _clue_origin(row) or number}
                active.append(current)
        if _fact_name(identifier):
            states.setdefault((identifier, _clue_origin(current)), []).append(((number, order), label))
        if not seed:
            targets[id(raw)] = _clue_key(current)
    return allocations, names_in_use, positions, states, targets


def _clue_is_planting(row, number):
    origin = _clue_origin(row)
    return (origin in (None, number) and row.get("status") in (None, "", "planted", "open")
            or origin == number)


def _automatic_clue_birth(row, number):
    return _auto_clue_id_parts(row.get("id"))[0] == number and _clue_origin(row) in (None, number)


def _clue_identity_sources(facts, events):
    identities, origins, journaled = {}, {}, set()
    # An explicit birth in the journal is evidence. An unqualified first ID use can be a later rename.
    for number, raw in events:
        row = _dict(raw)
        if _fact_name(row.get("id")) and _chapter_index(row.get("plantedChapter")) == number and _clue_is_planting(row, number):
            origins.setdefault(row["id"], number)
    for number, raw in sorted(_clue_snapshot_events(facts), key=lambda event: event[0]):
        row = _dict(raw)
        if _fact_name(row.get("id")) and (origin := _snapshot_clue_origin(number, row)) is not None:
            origins.setdefault(row["id"], origin)
    for raw in _list(facts.get("foreshadowing")):
        row = _dict(raw)
        if _fact_name(row.get("id")) and (origin := _clue_origin(row)) is not None:
            origins.setdefault(row["id"], origin)
    for number, raw in events:
        row = _dict(raw)
        identifier = row.get("id")
        if (_fact_name(identifier) and _fact_name(row.get("clue"))
                and (_clue_is_planting(row, number) or _automatic_clue_birth(row, number))
                and _auto_clue_id_parts(identifier)[0] in (None, number)
                and origins.setdefault(identifier, number) == number and identifier not in journaled):
            journaled.add(identifier)
            identities.setdefault((number, row["clue"]), set()).add(identifier)
    return identities, origins, journaled


def _clue_binding_sources(facts):
    history = sorted(_chapter_records(facts.get("factHistory")), key=lambda row: row["chapter"])
    events = list(_journal_clue_events(history))
    identities, _, journaled = _clue_identity_sources(facts, events)
    previous = {row["chapter"]: list(_list(_dict(row.get("delta")).get("foreshadowing"))) for row in history}
    for number, raw in _clue_snapshot_events(facts):
        row = _dict(raw)
        label, identifier = row.get("clue"), row.get("id")
        if _fact_name(label) and _fact_name(identifier) and identifier not in journaled:
            if number > 0 and _snapshot_clue_origin(number, row) == number:
                identities.setdefault((number, label), set()).add(identifier)
                previous.setdefault(number, []).append(row)
    return identities, previous, _dict(facts.get("clueIdSlots"))


def _materialized_clue_ids(facts, origins):
    aliases = {}
    for row in map(_dict, _clue_rows(facts)):
        identifier = row.get("id")
        origin = (origins.get(identifier) or _clue_origin(row)) if _fact_name(identifier) else None
        if origin is not None and _fact_name(row.get("clue")):
            aliases.setdefault((origin, row["clue"]), set()).add(row["id"])
    return aliases


_CLUE_IDENTITY_FIELDS = {"id", "clue", "status", "plantedChapter", "sourceChapter", "relatedChapters"}


def _clue_evidence_value(value):
    if isinstance(value, str):
        return bool(normalize_quote(value))
    return value is not None and (not isinstance(value, (dict, list)) or bool(value))


def _clue_birth_conflicts(row, birth):
    return any(
        _clue_evidence_value(row[key]) and _clue_evidence_value(birth[key])
        and not _same_clue_value(row[key], birth[key])
        for key in (row.keys() & birth.keys()) - _CLUE_IDENTITY_FIELDS
    )


def _bind_clue_ids(delta, number, identities, previous, slots, *, allocations=None, names_in_use=(), legacy_ids=None,
                   stale_dependents=None):
    if "foreshadowing" not in delta:
        return delta
    clues = []
    rows = _list(delta["foreshadowing"])
    old = previous.get(number, ())
    births, repeated_labels, old_events = {}, set(), {}
    for raw in old:
        row = _dict(raw)
        identifier, label = row.get("id"), row.get("clue")
        if _fact_name(identifier):
            old_events.setdefault(identifier, []).append(row)
        if _fact_name(label) and _fact_name(identifier) and identifier in identities.get((number, label), ()):
            if identifier in births:
                repeated_labels.add((identifier, label))
            else:
                births[identifier] = row
    explicit_events, first_explicit_pos, anon_positions = {}, {}, {}
    for position, raw in enumerate(rows):
        row = _dict(raw)
        identifier, label = row.get("id"), row.get("clue")
        if _fact_name(identifier):
            explicit_events.setdefault(identifier, []).append(row)
            first_explicit_pos.setdefault(identifier, position)
        if _fact_name(label) and not _fact_name(identifier) and _clue_is_planting(row, number):
            anon_positions.setdefault(label, []).append(position)
    occupied, claims, ambiguous = set(), {}, set()
    considered = set()
    for raw in rows:
        row = _dict(raw)
        identifier, label = row.get("id"), row.get("clue")
        if (_fact_name(label) and _fact_name(identifier) and identifier in identities.get((number, label), ())
                and (_clue_is_planting(row, number)
                     or (_clue_origin(row) is None and (identifier, label) in repeated_labels))):
            occupied.add(identifier)
            claim = (identifier, label)
            if (claim in repeated_labels and claim not in considered
                    and len(explicit_events[identifier]) < len(old_events[identifier])):
                considered.add(claim)
                birth = births[identifier]
                explicit = explicit_events[identifier]
                recorded = old_events[identifier]
                supplements_birth = any(
                    not _same_clue_value(event[field], birth.get(field)) for event in explicit
                    for field in event.keys() - {"id", "plantedChapter", "sourceChapter"}
                )
                follows_recorded_birth = (len(explicit) == len(recorded) - 1 and all(
                    _canonical_clue_receipt_event(incoming) == _canonical_clue_receipt_event(previous)
                    for incoming, previous in zip(explicit, recorded[1:])
                ))
                if supplements_birth or follows_recorded_birth:
                    matches = [position for position in anon_positions.get(label, ())
                               if position < first_explicit_pos[identifier]
                               and not _clue_birth_conflicts(_dict(rows[position]), birth)]
                    if len(matches) == 1:
                        claims.setdefault(matches[0], set()).add(identifier)
                    elif len(matches) > 1:
                        ambiguous.update(matches)
    ambiguous.update(position for position, identifiers in claims.items() if len(identifiers) > 1)
    matched_ids = {}
    for position, identifiers in claims.items():
        if len(identifiers) == 1:
            matched_ids.setdefault(next(iter(identifiers)), []).append(position)
    ambiguous.update(position for positions in matched_ids.values() if len(positions) > 1 for position in positions)
    direct_bindings = {positions[0]: identifier for identifier, positions in matched_ids.items()
                       if len(positions) == 1 and positions[0] not in ambiguous}
    reserved = occupied.difference(direct_bindings.values())
    reserved_slots = _reserve_clue_ids({"clueIdSlots": slots}, rows)
    next_slot = (_chapter_index(reserved_slots.get(str(number))) or 0) + 1
    rebound_births, conflicting_births = [], []
    if ambiguous and stale_dependents is not None:
        stale_dependents.add(number)
    for position, raw in enumerate(rows):
        row = _dict(raw)
        origin = _clue_origin(row)
        label = row.get("clue")
        if position in ambiguous:
            if stale_dependents is None:
                clues.append(raw)
            continue
        if position in direct_bindings:
            identifier = direct_bindings[position]
            raw = {**row, "id": identifier}
        elif _fact_name(label) and _clue_is_planting(row, number) and not _fact_name(row.get("id")):
            fields = row.keys() - {"id", "clue", "status", "plantedChapter", "sourceChapter"}
            possible_update = origin is None and fields and id(raw) in names_in_use
            candidates = set(identities.get((number, label), ()))
            if not possible_update and (identifier := (allocations or {}).get(id(raw))):
                candidates = {identifier}
            elif not candidates and not possible_update:
                candidates = set((legacy_ids or {}).get((number, label), ()))
            compatible = {identifier for identifier in candidates
                          if not _clue_birth_conflicts(row, _dict(births.get(identifier)))}
            available = compatible - occupied
            if len(candidates) > 1 and available:
                for field in row.keys() - _CLUE_IDENTITY_FIELDS:
                    if not _clue_evidence_value(row[field]):
                        continue
                    matches = {identifier for identifier in candidates
                               if _same_clue_value(_dict(births.get(identifier)).get(field), row[field])}
                    if matches:
                        available &= matches
            if len(available) == 1:
                identifier = next(iter(available))
                occupied.add(identifier)
                raw = {**row, "id": identifier}
            elif candidates and not compatible:
                conflicting_births.append((len(clues), candidates))
            elif len(candidates) > 1:
                if stale_dependents is not None:
                    stale_dependents.add(number)
                else:
                    clues.append(raw)
                continue
        elif (_fact_name(identifier := row.get("id")) and identifier in reserved
              and position == first_explicit_pos[identifier] and origin is None):
            if (_fact_name(label) and any(index < position for index in anon_positions.get(label, ()))
                    and identifier in identities.get((number, label), ())
                    and (_clue_is_planting(row, number) or (identifier, label) in repeated_labels)):
                raw = {**row, "plantedChapter": number}
        if (allocations is None and isinstance(raw, dict) and raw is not row and not _fact_name(row.get("id")) and origin is None
                and raw.get("id") in births):
            rebound_births.append(len(clues))
        clues.append(raw)
    dropped = set()
    for index, candidates in conflicting_births:
        # A new seal may precede the returning ones. Resolve all their claims before allocating its ID.
        if len(candidates) == 1 or candidates <= occupied:
            clues[index] = {**clues[index], "id": f"fs_{number}_{next_slot}", "plantedChapter": number}
            next_slot += 1
        elif stale_dependents is not None:
            stale_dependents.add(number)
            dropped.add(index)
    if rebound_births:
        # Qualify live births against the names in use before this chapter and all its incoming IDs.
        prior_names = {}
        for chapter in sorted(n for n in previous if n < number):
            for event in map(_dict, previous[chapter]):
                if _fact_name(event.get("id")) and _fact_name(event.get("clue")):
                    prior_names[event["id"]] = event["clue"]
        names = {}
        for identifier, label in prior_names.items():
            names.setdefault(label, set()).add(identifier)
        for index, event in enumerate(map(_dict, clues)):
            if index not in dropped and _fact_name(event.get("clue")):
                cid = event.get("id")
                names.setdefault(event["clue"], set()).add(cid if _fact_name(cid) else None)
        for index in rebound_births:
            event = clues[index]
            if len(names[event["clue"]]) > 1:
                clues[index] = {**event, "plantedChapter": number}
    if dropped:
        clues = [event for index, event in enumerate(clues) if index not in dropped]
    return {**delta, "foreshadowing": clues} if clues != delta["foreshadowing"] else delta


def _fold_chapter_facts(facts, number, delta, *, clue_defaults=(), stale_dependents=None, rejected_clues=None):
    for name, info in _named_entries(delta.get("characters"), "name"):
        if not name:
            continue
        previous = _dict(facts["characters"].get(name))
        info = _dict(info)
        facts["characters"][name] = {
            **previous, **info, "name": name,
            "traits": _unique_strings([*_list(previous.get("traits")), *_list(info.get("traits"))]),
            "knownSecrets": _unique_strings([*_list(previous.get("knownSecrets")), *_list(info.get("knownSecrets"))]),
            "sourceChapter": _first_non_null(previous.get("sourceChapter"), number), "updatedAtChapter": number,
        }

    if isinstance(delta.get("timeline"), list):
        for event in delta["timeline"]:
            if not event:
                continue
            detail = _dict(event)
            record = {
                "dayOrTime": detail.get("dayOrTime") or detail.get("time") or f"第{number}章时间点",
                "event": detail.get("event") or detail.get("description") or
                ("[object Object]" if isinstance(event, dict) else str(event)),
                "characters": detail.get("characters") or [],
                "sourceChapter": _first_non_null(detail.get("sourceChapter"), number),
            }
            index = _matching_index(facts["timeline"], lambda row: row.get("sourceChapter") == record["sourceChapter"]
                                    and row.get("event") == record["event"] and row.get("dayOrTime") == record["dayOrTime"])
            if index is None:
                facts["timeline"].append(record)
            else:
                facts["timeline"][index] = record

    for name, info in _named_entries(delta.get("items"), "name"):
        if name:
            previous = _dict(facts["items"].get(name))
            facts["items"][name] = {**previous, **_dict(info), "name": name,
                                    "sourceChapter": _first_non_null(previous.get("sourceChapter"), number),
                                    "updatedAtChapter": number}

    for secret in _list(delta.get("secrets")):
        if not _valid_secret(secret):
            continue
        index = _secret_index(facts["secrets"], secret)
        secret = normalize_secret_lists(secret)
        identifier = secret.get("id") if _fact_name(secret.get("id")) else None
        fields = _SECRET_LIST_FIELDS
        if index is not None:
            previous = facts["secrets"][index]
            facts["secrets"][index] = {
                **previous, **secret, **{key: _unique_strings([*_list(previous.get(key)), *_list(secret.get(key))]) for key in fields},
                "id": identifier or previous.get("id"),
                "updatedAtChapter": number,
            }
        else:
            facts["secrets"].append({
                "id": identifier or f'sec_{number}_{len(facts["secrets"]) + 1}', "secret": secret["secret"],
                **{key: _unique_strings(_list(secret.get(key))) for key in fields},
                "sourceChapter": _first_non_null(secret.get("sourceChapter"), number),
            })

        slot = index if index is not None else -1
        facts["secrets"][slot] = normalize_secret_lists(facts["secrets"][slot])

    for entity, info in _named_entries(delta.get("locations"), "entity", "character", "name"):
        if entity:
            facts["locations"][entity] = {
                **_dict(facts["locations"].get(entity)), **({"location": info} if isinstance(info, str) else _dict(info)), "entity": entity, "sourceChapter": number,
            }

    slots = _reserve_clue_ids(facts, _list(delta.get("foreshadowing"))) if delta.get("foreshadowing") else {}
    clues = []
    for original in _list(delta.get("foreshadowing")):
        if not _dict(original).get("clue"):
            clues.append(original)
            continue
        item = original
        defaults = _clue_matches(clue_defaults, item)
        if len(defaults) == 1 or (_fact_name(item.get("id")) and defaults
                                 and all(row.get("id") == item["id"] for _, row in defaults)):
            merged_defaults = {}
            for _, row in defaults:
                merged_defaults.update(row)
            item = {**merged_defaults, **item}
        planted = facts["foreshadowing"]
        identifier = item.get("id")
        known = [row for row in planted if _fact_name(identifier) and row.get("id") == identifier]
        origin = _clue_origin(original)
        effective_origin = _clue_origin(item)
        id_conflict = len(known) > 1 or any(effective_origin is not None and _clue_origin(row) not in (None, effective_origin)
                                            for row in known)
        new_plant = _fact_name(original.get("id")) and not known and (
            _chapter_index(original.get("plantedChapter")) == number
            or origin in (None, number) and original.get("status") in (None, "", "planted", "open")
        )
        matches = [] if new_plant else _clue_matches(planted, item)
        same_name = any(row.get("clue") == item["clue"] for row in planted)
        added_fields = original.keys() - {"id", "clue", "status", "plantedChapter", "sourceChapter"}
        update = (item.get("status") not in (None, "", "planted", "open") or origin is not None and origin < number
                  or origin != number and same_name and bool(added_fields))
        conflicting = len(matches) > 1 or (not matches and (same_name or known))
        if id_conflict or (update and not new_plant and conflicting):
            if stale_dependents is not None:
                stale_dependents.add(number)
            if rejected_clues is not None:
                rejected_clues.setdefault(number, []).append(original)
            continue
        index, previous = matches[0] if len(matches) == 1 else (None, {})
        related = [n for value in _list(item.get("relatedChapters")) if (n := _chapter_index(value)) is not None]
        related.append(number)
        if index is not None and not _fact_name(identifier):
            identifier = previous.get("id")
        if not _fact_name(identifier):
            key = str(number)
            slot = (_chapter_index(slots.get(key)) or 0) + 1
            slots[key] = slot
            facts["clueIdSlots"] = slots
            identifier = f"fs_{number}_{slot}"
        clues.append({**original, "id": identifier} if not _fact_name(original.get("id")) else original)
        declared = item.get("status")
        status = declared or previous.get("status") or "planted"
        previous_payoff = _chapter_index(previous.get("payoffChapter"))
        if previous.get("status") == "paid_off" and declared == "reinforced":
            status = "paid_off"
        payoff = None
        if status == "paid_off":
            carried = previous_payoff if declared != "paid_off" else None
            payoff = _first_non_null(_chapter_index(item.get("payoffChapter")), carried, number)
        if index is not None:
            facts["foreshadowing"][index] = {
                **previous, **item, "relatedChapters": list(dict.fromkeys([*_list(previous.get("relatedChapters")), *related])),
                "status": status, "payoffChapter": payoff, "id": identifier,
            }
        else:
            facts["foreshadowing"].append({
                **item,
                "id": identifier, "clue": item["clue"],
                "plantedChapter": _first_non_null(item.get("plantedChapter"), number), "status": status,
                "payoffChapter": payoff,
                "relatedChapters": list(dict.fromkeys(related)), "details": item.get("details") or "",
                "sourceChapter": _first_non_null(item.get("sourceChapter"), number),
            })

    for relation in _list(delta.get("relations")):
        if not (_dict(relation).get("from") and relation.get("to")):
            continue
        index = _matching_index(facts["relations"], lambda previous:
                                previous.get("from") == relation["from"] and previous.get("to") == relation["to"])
        record = {**relation, "sourceChapter": _first_non_null(relation.get("sourceChapter"), number)}
        if index is not None:
            facts["relations"][index] = record
        else:
            facts["relations"].append(record)
    return {**delta, "foreshadowing": clues} if "foreshadowing" in delta and clues != delta["foreshadowing"] else delta

def _merge_chapter_facts(saved, number, delta, long_memory, chapter_text, timestamp, *, story_ledger=False, book_plan=None,
                         stale_dependents=None, chapters=(), audit_stale=None):
    facts = _canonical_facts(deepcopy(saved))
    delta = _validated_delta(delta)
    migrate_clues = facts.get("factReplayVersion") != _FACT_REPLAY_VERSION or bool(
        _prefix_clue_ambiguities({"canonicalFacts": facts, "bookPlan": book_plan}, number, chapters=chapters)
    )
    _, affected, audited = _prepare_clue_replay(facts, force_migration=migrate_clues, chapters=chapters)
    if stale_dependents is not None:
        stale_dependents.update(affected - {number})
    if audit_stale is not None:
        audit_stale.update(audited - {number})
    delta = _bind_clue_ids(delta, number, *_clue_binding_sources(facts), stale_dependents=stale_dependents)
    has_injury_changes = bool(_list(delta.get("injuries")))
    if has_injury_changes or facts.get("injuries") or "injuryReplayBase" in facts:
        # Old books may have verified injuries without matching history entries.
        _recover_injury_base(facts)
    history = [item for item in _list(facts["factHistory"]) if _number(_dict(item).get("chapter")) != number]
    rewrite = len(history) != len(facts["factHistory"]) or _has_clue_reference(facts, number)
    if rewrite:
        base, history = _prune_replaced_clue_links(facts, facts["factReplayBase"], history, {number: delta},
                                                  stale_dependents)
        facts["factReplayBase"] = base
    memory = normalize_memory_delta(
        delta.get("memory"), number, chapter_text, story_ledger=story_ledger, long_memory=long_memory,
        book_plan=book_plan, history=history,
    ) if long_memory or story_ledger else None
    recorded = {key: value for key, value in delta.items() if key != "memory"}
    if memory:
        recorded["memory"] = memory
    history.append({"chapter": number, "timestamp": timestamp, "delta": recorded,
                    **({"bodyHash": _body_hash(chapter_text)} if isinstance(chapter_text, str) else {}),
                    **({"injuryMergeVersion": 1} if has_injury_changes else {})})
    if migrate_clues or rewrite or any(row["chapter"] >= number for row in facts["factHistory"]) or any(
        entry["chapter"] >= number for entry in facts["factReplayBase"]
    ):
        return rebuild_canonical_facts(facts, history, book_plan=book_plan, stale_dependents=stale_dependents)
    resolved = _fold_chapter_facts(facts, number, recorded, stale_dependents=stale_dependents)
    history[-1]["delta"] = resolved
    facts["factHistory"] = history
    if "injuryReplayBase" in facts:
        facts["injuries"] = _replay_injuries(facts["injuryReplayBase"], history, facts["injuryReplayEvents"])
    for key in ("storyClock", "ledgerBalances"):
        facts.pop(key, None)
    facts.update(replay_long_memory(history, book_plan=book_plan))
    return facts


_FACT_COLLECTION_KEYS = {
    "characters": None, "items": None, "locations": None,
    "timeline": ("sourceChapter", "dayOrTime", "event"), "secrets": ("secret",),
    "foreshadowing": ("clue",), "relations": ("from", "to"),
}
_MERGED_FACT_FIELDS = {"characters": ("traits", "knownSecrets"), "secrets": _SECRET_LIST_FIELDS}
_FACT_REPLAY_VERSION = 25


def _secret_index(rows, record):
    identifier = record.get("id")
    if _fact_name(identifier):
        index = _matching_index(rows, lambda row: row.get("id") == identifier)
        if index is not None:
            return index
    return _matching_index(rows, lambda row: row.get("secret") == record["secret"])


def _matching_secret(rows, record):
    index = _secret_index(rows, record)
    return rows[index] if index is not None else None


def _secret_identity(record, logged):
    identifier = record.get("id") or logged.get("id")
    return {"secret": record["secret"], **({"id": identifier} if _fact_name(identifier) else {})}


def _legacy_field_patch(kind, record, logged):
    patch = {key: value for key, value in record.items() if key not in logged or logged[key] != value}
    for key in _MERGED_FACT_FIELDS.get(kind, ()):
        if key in patch:
            known = set(_unique_strings(_list(logged.get(key))))
            additions = [value for value in _unique_strings(_list(patch.pop(key))) if value not in known]
            if additions:
                patch[key] = additions
    return patch


def _update_legacy_fact(kind, target, row):
    merged = {key: _unique_strings([*_list(target.get(key)), *_list(row[key])])
              for key in _MERGED_FACT_FIELDS.get(kind, ()) if key in row}
    if kind == "foreshadowing" and "relatedChapters" in row:
        values = [*_list(target.get("relatedChapters")), *_list(row["relatedChapters"])]
        merged["relatedChapters"] = list(dict.fromkeys(number for value in values if (number := _chapter_index(value)) is not None))
    target.update(row)
    target.update(merged)


def _fact_records(facts, kind, fields):
    if fields is None:
        return _dict(facts[kind])
    if kind == "foreshadowing":
        return {("id", row["id"]) if _fact_name(row.get("id")) else ("origin", _clue_origin(row), row.get("clue")): row
                for row in _list(facts[kind])}
    return {tuple(str(row.get(field)) for field in fields): row for row in _list(facts[kind])}


def _first_clue_chapter(history, record, default):
    return min((event["chapter"] for event in history if any(
        _dict(clue).get("clue") and _same_clue(clue, record)
        for clue in _list(_dict(event.get("delta")).get("foreshadowing"))
    )), default=default)


def _only_clue_plantings(delta, record):
    related = [row for raw in _list(_dict(delta).get("foreshadowing"))
               if _fact_name((row := _dict(raw)).get("clue")) and _same_clue(row, record)]
    return bool(related) and all(row.get("status") in (None, "", "planted") and not _chapter_index(row.get("payoffChapter"))
                                 for row in related)


def _post_fold_fields(record, delta):
    """Keep independent facts from a superseded payment without replacing journaled fields."""
    supplied = {k for _, event in _clue_matches(_list(_dict(delta).get("foreshadowing")), record) for k in event}
    return {k: v for k, v in record.items()
            if k not in _CLUE_IDENTITY_FIELDS and k not in ("payoffChapter", "updatedAtChapter") and k not in supplied}


def _legacy_snapshot(kind, key, record, logged, history, *, fallback_chapter=None, source_texts=None, origin_receipt=None):
    chapter = _number(record.get("updatedAtChapter") or record.get("sourceChapter"))
    entry = {"kind": kind, "key": key}
    if kind == "foreshadowing":
        planted = _snapshot_clue_origin(fallback_chapter or 0, record) or 0
        if planted and fallback_chapter and not _chapter_index(record.get("plantedChapter")):
            record = {**record, "plantedChapter": planted}
        payoff = _snapshot_clue_payoff(fallback_chapter or 0, record) or 0
        identity = {k: record[k] for k in ("id", "clue") if k in record}
        if planted:
            identity["plantedChapter"] = planted
        if fallback_chapter and 0 < planted < fallback_chapter:
            observation = {**record, **({"payoffChapter": payoff} if payoff else {})}
            source_text = (source_texts or {}).get(planted, "")
            source_fields = {field: value for field, value in record.items()
                             if field not in {"id", "clue", "plantedChapter", "status", "payoffChapter", "relatedChapters"}
                             and _clue_field_supported(field, value, source_text, origin_receipt or {})}
            for field in source_fields:
                observation.pop(field)
            if payoff == planted:
                source_fields.update(status="paid_off", payoffChapter=payoff)
            if source_fields:
                birth = {**identity, **source_fields}
                if _fact_name(birth.get("id")):
                    birth.pop("clue", None)
                post_fold = payoff == planted and any(
                    row["chapter"] == planted and _only_clue_plantings(row.get("delta"), record) for row in history
                )
                yield {**entry, "chapter": planted, "record": birth, **({"postFold": True} if post_fold else {})}
            if planted < payoff < fallback_chapter:
                payment = {**identity, "status": "paid_off", "payoffChapter": payoff}
                quote = observation.get("quote")
                if _fact_name(quote) and locate_quote(quote, (source_texts or {}).get(payoff, "")):
                    payment["quote"] = observation.pop("quote")
                if not logged or any(not _same_clue_value(logged.get(field), value) for field, value in payment.items()):
                    yield {**entry, "chapter": payoff, "record": payment}
            if not logged or any(not _same_clue_value(logged.get(field), value) for field, value in observation.items()):
                yield {**entry, "chapter": fallback_chapter, "record": observation}
            return
        if fallback_chapter and payoff and (not planted or payoff <= fallback_chapter):
            payment = {**record, "payoffChapter": payoff}
            if not logged or any(not _same_clue_value(logged.get(field), value) for field, value in payment.items()):
                yield {**entry, "chapter": payoff, "record": payment}
            return
        if logged and planted == _clue_origin(logged):
            extra = {k: v for k, v in record.items() if k not in ("id", "clue", "payoffChapter", "status")
                     and (k not in logged or not _same_clue_value(logged[k], v))}
            if "status" in record and record["status"] != logged.get("status") and not payoff:
                extra["status"] = record.get("status")
            if extra:
                first = _first_clue_chapter(history, record, planted)
                yield {**entry, "chapter": min(planted, first), "overlay": True, "record": {**identity, **extra}}
        elif planted or not payoff:
            plant = {**record, "payoffChapter": None, "status": "planted"} if payoff else record
            yield {**entry, "chapter": planted or fallback_chapter or 0, "record": plant}
        if payoff and (not logged or logged.get("payoffChapter") != payoff):
            yield {**entry, "chapter": payoff, "record": {
                **identity,
                "payoffChapter": payoff, "status": record.get("status") or "paid_off",
            }}
        return
    if logged and (_FACT_COLLECTION_KEYS[kind] is None or kind == "secrets"):
        # Carry only values absent from or differing from the old journal projection.
        patch = _legacy_field_patch(kind, record, logged)
        if not patch:
            return
        if (record.get("updatedAtChapter") == logged.get("updatedAtChapter")
                and record.get("sourceChapter") != logged.get("sourceChapter")):
            chapter = _number(record.get("sourceChapter"))
        record = {**patch, **_secret_identity(record, logged)} if kind == "secrets" else patch
    elif logged and record.get("sourceChapter") == logged.get("sourceChapter") and (
        _number(record.get("updatedAtChapter")) <= _number(logged.get("updatedAtChapter"))
    ):
        return
    yield {**entry, "chapter": chapter, "record": record}


def _same_clue_value(left, right):
    if type(left) is not type(right):
        return False
    if isinstance(left, str) and isinstance(right, str):
        return normalize_quote(left) == normalize_quote(right)
    if isinstance(left, dict):
        return left.keys() == right.keys() and all(_same_clue_value(value, right[key]) for key, value in left.items())
    if isinstance(left, list):
        return len(left) == len(right) and all(_same_clue_value(a, b) for a, b in zip(left, right))
    return left == right


_MISSING = object()
_REMOVED = object()


def _clue_value_supported(value, source_text, receipt_value):
    if receipt_value is not _MISSING and _same_clue_value(receipt_value, value):
        return True
    if _fact_name(value) and source_text:
        normalized = normalize_quote(value)
        return bool(normalized and (normalized in source_text or locate_quote(value, source_text)))
    if isinstance(value, dict) and value:
        return all(_clue_value_supported(v, source_text, _dict(receipt_value).get(k, _MISSING))
                   for k, v in value.items())
    return False


def _clue_field_supported(field, value, source_text, receipt):
    return _clue_value_supported(value, source_text, receipt.get(field, _MISSING))


def _clue_dict_list(value):
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


_CLUE_LIST_KEYS = frozenset(("id", "name", "floor", "key"))


def _clue_contains_value(value, subset):
    if isinstance(value, dict) and isinstance(subset, dict):
        return all(k in value and _clue_contains_value(value[k], v) for k, v in subset.items())
    if _clue_dict_list(value) and _clue_dict_list(subset):
        matches = list(_clue_list_matches(value, subset))
        return len({i for i, _ in matches}) == len(subset) and all(_clue_contains_value(value[i], v) for i, v in matches)
    return _same_clue_value(value, subset)


def _clue_list_matches(seed, other, *, known_selectors=None):
    """Map partial dictionary observations to unique seed elements, independent of list order."""
    if not _clue_dict_list(other):
        return
    if _same_clue_value(seed, other):
        yield from enumerate(other)
        return
    for item in other:
        compatible, identified = [], []
        candidates = ([{**known_selectors.get(i, {}), **row} for i, row in enumerate(seed)]
                      if known_selectors else seed)
        for index, candidate in enumerate(candidates):
            shared = [k for k in _CLUE_LIST_KEYS if k in candidate and k in item
                      and _clue_evidence_value(candidate[k]) and _clue_evidence_value(item[k])]
            if all(_same_clue_value(candidate[k], item[k]) for k in shared):
                compatible.append(index)
                if shared:
                    identified.append(index)
        matches = identified or compatible
        if len(identified) != 1 and not (len(seed) == len(other) == 1):
            matches = [i for i in matches if item and _clue_contains_value(candidates[i], item)]
            if not matches and not identified:
                # Older baselines can have lost the selector during a previous subtraction.
                selectors = item.keys() & _CLUE_LIST_KEYS
                payload = {k: v for k, v in item.items() if k not in _CLUE_LIST_KEYS}
                if selectors and payload:
                    matches = [i for i in compatible if _clue_contains_value(seed[i], payload)]
        if len(matches) == 1:
            yield matches[0], item


def _clue_list_evidence(seed, values, known_selectors):
    evidence = {}
    for index, item in _clue_list_matches(seed, values, known_selectors=known_selectors):
        evidence[index] = item if index not in evidence else _MISSING
    return {index: item for index, item in evidence.items() if item is not _MISSING}


def _compact_clue_selectors(list_selectors, path, survivors):
    """Move both element identities and their nested list paths to the surviving indices."""
    indices = {old: new for new, old in enumerate(survivors)}
    known = list_selectors[path]
    list_selectors[path] = {indices[i]: fields for i, fields in known.items() if i in indices}
    depth = len(path)
    descendants = {p: list_selectors.pop(p) for p in list(list_selectors) if len(p) > depth and p[:depth] == path}
    for p, fields in descendants.items():
        if p[depth] in indices:
            list_selectors[(*path, indices[p[depth]], *p[depth + 1:])] = fields


def _strip_clue_field_value(seed, write, source_text, receipt, *, fallback=_REMOVED, list_selectors=None, path=()):
    if list_selectors is None:
        list_selectors = {}
    if isinstance(seed, dict) and isinstance(write, dict) and seed:
        remaining = {}
        receipt_fields, fallback_fields = _dict(receipt), _dict(fallback)
        for key, value in seed.items():
            if key in write:
                value = _strip_clue_field_value(value, write[key], source_text, receipt_fields.get(key, _MISSING),
                                                fallback=fallback_fields.get(key, _REMOVED),
                                                list_selectors=list_selectors, path=(*path, key))
            if value is not _REMOVED:
                remaining[key] = value
        return remaining if remaining else fallback
    if _clue_dict_list(seed) and _clue_dict_list(write):
        result = seed.copy()
        known = list_selectors.setdefault(path, {})
        protected = _clue_list_evidence(seed, receipt, known)
        # Source identities constrain which element a later payload can claim.
        for index, source in protected.items():
            known.setdefault(index, {}).update({k: source[k] for k in source.keys() & _CLUE_LIST_KEYS
                                                if _clue_evidence_value(source[k])})
        defaults = _clue_list_evidence(seed, fallback, known)
        for index, patch in _clue_list_matches(seed, write, known_selectors=known):
            item = result[index]
            if item is _REMOVED:
                continue
            for k in patch.keys() & _CLUE_LIST_KEYS:
                if _clue_evidence_value(patch[k]):
                    known.setdefault(index, {}).setdefault(k, patch[k])
            kept = _strip_clue_field_value(item, patch, source_text, protected.get(index, _MISSING),
                                           fallback=defaults.get(index, _REMOVED),
                                           list_selectors=list_selectors, path=(*path, index))
            if isinstance(kept, dict) and (selectors := patch.keys() & _CLUE_LIST_KEYS):
                if kept.keys() - _CLUE_LIST_KEYS:
                    # Keep the address of a surviving element for subsequent chapter writes. A
                    # missing v21 selector can be recovered when the payload matched uniquely
                    # and its siblings use that selector too.
                    address = {k: item.get(k, patch[k]) for k in selectors if _clue_evidence_value(patch[k])
                               and (k in item or any(k in sibling for sibling in seed))}
                    kept = {**kept, **address}
                elif not any(_clue_value_supported(value, source_text, _dict(protected.get(index)).get(k, _MISSING))
                             for k, value in kept.items()):
                    kept = _REMOVED
            result[index] = kept
        survivors = [i for i, item in enumerate(result) if item is not _REMOVED]
        if len(survivors) != len(result):
            _compact_clue_selectors(list_selectors, path, survivors)
        return [result[i] for i in survivors] or fallback
    if _same_clue_value(seed, write) and not _clue_value_supported(seed, source_text, receipt):
        return fallback
    return seed


def _shares_clue_field_value(seed, write):
    return not _same_clue_value(seed, _strip_clue_field_value(seed, write, "", _MISSING))


def _strip_clue_contributions(record, logged, claims, *, source_text="", receipt=None):
    result = record.copy()
    list_selectors = {}
    identity = {"id", "clue", "plantedChapter", "status", "payoffChapter", "relatedChapters"}
    contributed_chapters = set()
    for number, claim in sorted(claims, key=lambda entry: entry[0]):
        contributed_chapters.update((number, _chapter_index(claim.get("payoffChapter"))))
        contributed_chapters.update(map(_chapter_index, _list(claim.get("relatedChapters"))))
        for key in (claim.keys() & result.keys()) - identity:
            value = _strip_clue_field_value(result[key], claim[key], source_text, (receipt or {}).get(key, _MISSING),
                                            fallback=logged.get(key, _REMOVED), list_selectors=list_selectors, path=(key,))
            if value is _REMOVED:
                result.pop(key)
            else:
                result[key] = value
    if "relatedChapters" in result:
        protected = set(map(_chapter_index, _list(logged.get("relatedChapters"))))
        removable = contributed_chapters - protected
        result["relatedChapters"] = [value for value in _list(result["relatedChapters"])
                                     if _chapter_index(value) not in removable]
    return result


def _legacy_ghost_ids(allocations, rejected, historical_ids):
    return {allocations[id(event)] for events in rejected.values() for event in events
            if allocations.get(id(event)) in historical_ids}


def _omit_ghost_clues(history, ghosts, stale_dependents):
    clean = []
    for entry in history:
        delta = _dict(entry.get("delta"))
        rows = _list(delta.get("foreshadowing"))
        kept = [row for row in rows if not _fact_name(_dict(row).get("id")) or row["id"] not in ghosts]
        if len(kept) != len(rows):
            if stale_dependents is not None:
                stale_dependents.add(entry["chapter"])
            entry = {**entry, "delta": {**delta, "foreshadowing": kept}}
        clean.append(entry)
    return clean


def _later_clue_overlay_contributions(record, journaled_payoffs, clue_evidence, origins, positions, states, *, fallback_origin=None):
    identifier = record.get("id")
    if not _fact_name(identifier):
        return []
    origin = origins.get(identifier) or _snapshot_clue_origin(fallback_origin or 0, record)
    if origin is None:
        return []
    related, fields = clue_evidence.get((identifier, origin), (set(), ()))
    history = states.get((identifier, origin), ())
    def name_matches(label, number, payoff, event):
        cutoff = (payoff, -1) if payoff < number else positions[id(event)]
        index = bisect_left(history, cutoff, key=lambda state: state[0])
        return index > 0 and _same_clue_value(history[index - 1][1], label)
    return [(number, event) for (label, plant, payoff), claims in journaled_payoffs.items()
            for number, event in claims if number > origin and (number in related or payoff in related)
            and name_matches(label, number, payoff, event)
            and (event.get("id") != identifier if _fact_name(event.get("id")) else plant is not None and plant != origin)
            and any(field in event and _shares_clue_field_value(value, event[field]) for field, value in fields)]


def _unlogged_clue_seed(row, later_events, source_text, *, as_of=None, receipt=None):
    origin = as_of if as_of is not None else (_clue_origin(row) or 0)
    seed = row.copy()
    list_selectors = {}
    identity = {"id", "clue", "plantedChapter", "relatedChapters"}
    if (payoff := _chapter_index(row.get("payoffChapter"))) is not None and payoff <= origin:
        identity.update(("status", "payoffChapter"))
    for number, event in later_events:
        if number <= origin:
            continue
        undated_support = (not source_text and not receipt and payoff is not None and payoff <= origin
                           and _chapter_index(event.get("payoffChapter")) == payoff)
        writes = event
        if event.get("status") == "paid_off" and not _chapter_index(event.get("payoffChapter")):
            writes = {**event, "payoffChapter": number}
        for key in (writes.keys() & seed.keys()) - identity:
            if undated_support and key != "quote":
                continue
            value = _strip_clue_field_value(seed[key], writes[key], source_text, (receipt or {}).get(key, _MISSING),
                                            list_selectors=list_selectors, path=(key,))
            if value is _REMOVED:
                seed.pop(key)
            else:
                seed[key] = value
    if "relatedChapters" in seed:
        seed["relatedChapters"] = [number for value in _list(seed["relatedChapters"])
                                  if (number := _chapter_index(value)) is not None and number <= origin]
    if row.get("status") == "paid_off" and "status" not in seed:
        seed["status"] = "planted"
    return seed


def _copied_clue_payoff(number, row, writes):
    payoff = _snapshot_clue_payoff(number, row)
    return bool(payoff and payoff > number and any(
        event.get("status") == "paid_off" and _snapshot_clue_payoff(chapter, event) == payoff
        for chapter, event in writes if chapter > number
    ))


def _anonymous_clue_writes(number, row, plants, alias_chapters, key, alias_stale):
    origin, payoff = _clue_origin(row), _snapshot_clue_payoff(number, row)
    fields = row.keys() - _CLUE_IDENTITY_FIELDS - {"payoffChapter", "updatedAtChapter"}
    for plant in plants:
        source, label = _clue_origin(plant), plant["clue"]
        if source is None or source >= number or origin not in (None, source):
            continue
        if payoff and _chapter_index(plant.get("payoffChapter")) not in (None, payoff):
            continue
        renames = alias_chapters.get((source, label), set()) | alias_chapters.get((None, label), set())
        renamed_later = row["clue"] != label and any(n > number for n in renames)
        if key is not None and not renamed_later:
            continue
        if (origin is None and not payoff and not renamed_later and row.get("status") in (None, "", "planted", "open")
                and number not in map(_chapter_index, _list(plant.get("relatedChapters")))):
            continue
        # Field evidence can date several materialized copies without assigning the event an identity.
        contribution = {k: row[k] for k in fields & plant.keys() if _clue_evidence_value(row[k])
                        and _shares_clue_field_value(plant[k], row[k])}
        if contribution or origin == source or renamed_later:
            if alias_stale is not None:
                alias_stale.update((source, number))
                alias_stale.update(n for n in renames if n > source)
            if contribution:
                yield _clue_key(plant), {**contribution, "clue": row["clue"], "plantedChapter": source}


def _clue_event_writes(events, targets, unlogged, origins, positions, states, *, alias_stale=None):
    by_clue, alias_chapters = {}, {}
    anonymous = [plant for plant in unlogged if not _fact_name(plant.get("id"))]
    for chapter, event in events:
        if not _fact_name(_dict(event).get("id")) and _fact_name(_dict(event).get("clue")):
            alias_chapters.setdefault((_clue_origin(event), event["clue"]), set()).add(chapter)
    for number, raw in events:
        row = _dict(raw)
        explicit = _fact_name(row.get("id"))
        key = _clue_key(row) if explicit else targets.get(id(raw))
        if not explicit:
            origin, label = _clue_origin(row), row.get("clue")
            unresolved = key is None or (key[0] == "id" and key[1] not in origins)
            fields = row.keys() - _CLUE_IDENTITY_FIELDS - {"payoffChapter", "updatedAtChapter"}
            resolved = None if unresolved else key
            if unresolved and _fact_name(label) and (origin or fields or row.get("status") == "paid_off"):
                candidates = {_clue_key(plant) for plant in unlogged
                              if (source := _clue_origin(plant)) and source < number
                              and (origin is None or source == origin) and _same_clue_value(plant.get("clue"), label)}
                for (known_id, source), timeline in states.items():
                    if known_id not in origins or source is None or source >= number or (origin is not None and source != origin):
                        continue
                    index = bisect_left(timeline, positions[id(raw)], key=lambda state: state[0])
                    current_name = timeline[index - 1][1] if index else None
                    if _same_clue_value(current_name, label):
                        candidates.add(("id", known_id))
                    elif _fact_name(current_name):
                        candidates.discard(("id", known_id))
                if len(candidates) == 1:
                    resolved = key = next(iter(candidates))
            if _fact_name(label) and (resolved is None or (origin is None and resolved[0] == "origin")):
                for candidate, patch in _anonymous_clue_writes(number, row, anonymous, alias_chapters, resolved, alias_stale):
                    by_clue.setdefault(candidate, []).append((number, patch))
        if key is not None:
            by_clue.setdefault(key, []).append((number, row))
    return by_clue


def _legacy_fact_base(facts, *, force_migration=False, ghost_ids=None, chapters=(), audit_stale=(), alias_stale=None):
    """Recover unjournaled fields, including earlier releases' full-row replay bases."""
    if not force_migration and facts.get("factReplayVersion") == _FACT_REPLAY_VERSION and "factReplayBase" in facts:
        return facts["factReplayBase"]
    projected = _empty_facts()
    history = sorted(facts["factHistory"], key=lambda row: row["chapter"])
    events = list(_journal_clue_events(history))
    _, origins, journaled = _clue_identity_sources(facts, events)
    unlogged = _unlogged_clue_plants(facts, events, origins, journaled, preserve_sources=audit_stale)
    allocations, _, positions, states, targets = _clue_timeline(facts, events, unlogged, origins)
    _reserve_clue_ids(projected, [*_journal_clues(history), *_list(facts.get("foreshadowing"))])
    journaled_payoffs = {}
    for number, raw in events:
        clue = _dict(raw)
        identifier, label = clue.get("id"), clue.get("clue")
        if not _fact_name(label):
            continue
        if clue.get("status") == "paid_off":
            origin = _clue_origin(clue) or (origins.get(identifier) if _fact_name(identifier) else None)
            key = (label, origin, _chapter_index(clue.get("payoffChapter")) or number)
            journaled_payoffs.setdefault(key, []).append((number, clue))
    clue_evidence = {}
    clue_sources = [*events, *_clue_snapshot_events(facts), *((None, row) for row in _clue_rows(facts))]
    named_ids = set()
    for number, raw in clue_sources:
        row = _dict(raw)
        identifier = row.get("id")
        if _fact_name(identifier):
            if _fact_name(row.get("clue")):
                named_ids.add(identifier)
            origin = origins.get(identifier) or _snapshot_clue_origin(number or 0, row)
            related, fields = clue_evidence.setdefault((identifier, origin), (set(), []))
            related.update(map(_chapter_index, _list(row.get("relatedChapters"))))
            related.add(_chapter_index(row.get("payoffChapter")))
            fields.extend((key, row[key]) for key in row.keys() - _CLUE_IDENTITY_FIELDS - {"payoffChapter", "updatedAtChapter"}
                          if _clue_evidence_value(row[key]))
    historical_ids = {_dict(row).get("id") for _, row in clue_sources if _fact_name(_dict(row).get("id"))} - journaled
    if audit_stale:
        historical_ids = {identifier for identifier in historical_ids if _auto_clue_id_parts(identifier)[0] not in audit_stale}
    source_texts = {row["chapterNumber"]: normalize_quote(row.get("content") or "") for row in chapters}
    receipts = _verified_clue_receipts(history, chapters)

    def source_receipt(record, number):
        matches = _clue_matches(receipts.get(number, ()), record)
        if len(matches) > 1:
            identifier = matches[0][1].get("id")
            if not _fact_name(identifier) or any(row.get("id") != identifier for _, row in matches):
                return {}
        # The journal replaces each supplied field, including nested values and explicit clears.
        return {field: value for _, row in matches for field, value in row.items()}

    def strip_contributions(record, logged, claims, *, fallback_origin=None):
        identifier = record.get("id")
        origin = origins.get(identifier) if _fact_name(identifier) else None
        origin = origin or _snapshot_clue_origin(fallback_origin or 0, record)
        return _strip_clue_contributions(record, logged, claims, source_text=source_texts.get(origin, ""),
                                         receipt=source_receipt(record, origin))
    base = []
    old_base = _list(facts.get("factReplayBase"))
    existing = {}
    for number, raw in _clue_snapshot_events(facts):
        row = _dict(raw)
        if (origin := _snapshot_clue_origin(number, row)) is not None and not _chapter_index(row.get("plantedChapter")):
            row = {**row, "plantedChapter": origin}
        existing.setdefault(number, []).append(row)
    by_clue = _clue_event_writes(events, targets, unlogged, origins, positions, states, alias_stale=alias_stale)
    seed_base, materialized_seeds, copied_payoffs = [], set(), set()
    for row in unlogged:
        origin, identifier = _clue_origin(row), row.get("id")
        identity = _clue_key(row)
        snapshot_chapter = origin or _chapter_index(row.get("payoffChapter"))
        future_links = set()
        if identity is not None:
            writes = by_clue.get(identity, ())
            if _clue_matches(existing.get(snapshot_chapter, ()), row):
                if origin and _copied_clue_payoff(origin, row, writes):
                    if _fact_name(identifier) and identifier in historical_ids:
                        copied_payoffs.add(identifier)
                    row = _unlogged_clue_seed(row, writes, source_texts.get(origin, ""), receipt=source_receipt(row, origin))
            else:
                materialized_seeds.add(identity)
                journaled_links = {number for number, _ in writes}
                for _, event in writes:
                    journaled_links.update(map(_chapter_index, _list(event.get("relatedChapters"))))
                future_links = {number for value in _list(row.get("relatedChapters"))
                                if (number := _chapter_index(value)) is not None and number > (origin or 0)
                                and number not in journaled_links}
                row = _unlogged_clue_seed(row, writes, source_texts.get(origin, ""), receipt=source_receipt(row, origin))
        seed_base.extend(_legacy_snapshot("foreshadowing", None, row, None, history, fallback_chapter=snapshot_chapter))
        link_identity = {"id": identifier} if _fact_name(identifier) else {"clue": row.get("clue")}
        seed_base.extend({"kind": "foreshadowing", "key": None, "chapter": number,
                          "record": {**link_identity, "plantedChapter": origin, "relatedChapters": [number]}}
                         for number in sorted(future_links))
    old_base = [*old_base, *(entry for entry in seed_base
                            if not _clue_matches(existing.get(entry["chapter"], ()), entry["record"]))]
    # Older bases could retain complete materialized entities. Strip journal fields as of each
    # snapshot, while preserving an earlier unjournaled state for rollback before later writes.
    snapshots = {}
    for entry in old_base:
        snapshots.setdefault(entry["chapter"], []).append(entry)
    chapter_events = {row["chapter"]: row for row in history}
    rejected = {}
    superseded_payoffs = {}
    for number in sorted(chapter_events.keys() | snapshots.keys()):
        if number in chapter_events:
            delta = _dict(chapter_events[number].get("delta"))
            _fold_chapter_facts(projected, number, delta)
        for entry in snapshots.get(number, ()):
            kind, key, record = entry["kind"], entry["key"], entry["record"]
            if _FACT_COLLECTION_KEYS[kind] is None:
                # Earlier versions also persisted field-only baselines without their chapter metadata.
                logged = _dict(projected[kind].get(key))
                patch = _legacy_field_patch(kind, record, logged)
                if patch:
                    base.append({**entry, "record": patch})
            elif kind == "foreshadowing":
                identifier = record.get("id")
                sparse = _fact_name(identifier) and not _fact_name(record.get("clue"))
                origin = (origins.get(identifier) if _fact_name(identifier) else None) or _snapshot_clue_origin(number, record)
                if origin is not None and not _chapter_index(record.get("plantedChapter")):
                    record = {**record, "plantedChapter": origin}
                matches = _clue_matches(projected[kind], record)
                logged = matches[0][1] if len(matches) == 1 else None
                claims = _later_clue_overlay_contributions(record, journaled_payoffs, clue_evidence, origins, positions, states,
                                                           fallback_origin=number)
                if claims:
                    record = strip_contributions(record, _dict(logged), claims, fallback_origin=number)
                writes = by_clue.get(_clue_key(record), ())
                if entry.get("overlay") or sparse:
                    source = origin or number
                    linked = {_chapter_index(value) for value in _list(record.get("relatedChapters"))}
                    recorded_links = {source}
                    recorded_links.update(map(_chapter_index, _list(_dict(logged).get("relatedChapters"))))
                    for chapter, event in writes:
                        recorded_links.add(chapter)
                        recorded_links.update(map(_chapter_index, _list(event.get("relatedChapters"))))
                    if any(chapter > source for chapter, _ in writes):
                        record = _unlogged_clue_seed(record, writes, source_texts.get(source, ""), as_of=source,
                                                     receipt=source_receipt(record, source))
                    if _fact_name(identifier) and identifier in named_ids:
                        # Keep independently recorded links at their own chapters.
                        for link in sorted(link for link in linked - recorded_links if link is not None and link > source):
                            base.append({**entry, "chapter": link, "overlay": False, "record": {
                                "id": identifier, "plantedChapter": origin, "relatedChapters": [link],
                            }})
                    remaining_links = [link for link in _list(record.get("relatedChapters"))
                                       if (link_number := _chapter_index(link)) is not None
                                       and link_number <= source and link_number not in recorded_links]
                    record = {field: value for field, value in record.items() if field != "relatedChapters"}
                    if remaining_links:
                        record["relatedChapters"] = remaining_links
                    if not record.keys() - {"id", "clue", "plantedChapter", "sourceChapter", "updatedAtChapter"}:
                        continue
                else:
                    linked = {_chapter_index(value) for value in _list(record.get("relatedChapters"))}
                    known_payoff = _chapter_index(record.get("payoffChapter"))
                    receipt = source_receipt(record, number)
                    if entry.get("postFold") or _copied_clue_payoff(number, record, writes) or any(
                        chapter > number and (receipt or chapter in linked or (known_payoff and known_payoff <= number
                            and _chapter_index(event.get("payoffChapter")) == known_payoff))
                        for chapter, event in writes
                    ):
                        record = _unlogged_clue_seed(record, writes, source_texts.get(number, ""), as_of=number,
                                                     receipt=receipt)
                payoff = _snapshot_clue_payoff(number, record) or 0
                delta = _dict(chapter_events.get(number)).get("delta")
                only_plantings = _only_clue_plantings(delta, record)
                if entry.get("postFold") and number in chapter_events and not only_plantings:
                    superseded_payoffs.setdefault(_clue_key(record), []).append((number, record))
                    identity = {k: record[k] for k in ("id", "plantedChapter", "clue") if k in record}
                    receipt = source_receipt(record, number)
                    independent = _post_fold_fields(record, delta)
                    grounded = {k: v for k, v in independent.items()
                                if _clue_field_supported(k, v, source_texts.get(number, ""), receipt)}
                    if grounded:
                        # Apply dated evidence before the journal, so any same-chapter update still wins.
                        base.append({**entry, "postFold": False, "record": {**identity, **grounded}})
                    defaults = {k: v for k, v in independent.items() if k not in grounded}
                    if not defaults:
                        continue
                    record = {**identity, **defaults}
                if entry.get("postFold") or (not entry.get("overlay") and payoff == number
                        and origin in (None, number) and record.get("status") == "paid_off"
                        and only_plantings):
                    base.append({**entry, "postFold": True, "record": record})
                elif entry.get("overlay"):
                    if payoff > number:
                        record = {key: value for key, value in record.items() if key not in ("status", "payoffChapter")}
                    base.append({**entry, "record": record})
                elif (origin and origin < number) or payoff > number or (payoff and not _chapter_index(record.get("payoffChapter"))) or (
                    not payoff and facts.get("factReplayVersion") not in range(2, 9)
                ):
                    base.extend(_legacy_snapshot(kind, key, record, logged, history, fallback_chapter=number,
                                                 source_texts=source_texts, origin_receipt=source_receipt(record, origin)))
                else:
                    base.append({**entry, "record": record})
            else:
                if kind == "secrets":
                    logged = _matching_secret(projected[kind], record)
                    if logged:
                        patch = _legacy_field_patch(kind, record, logged)
                        if patch:
                            base.append({**entry, "record": {**patch, **_secret_identity(record, logged)}})
                        continue
                base.append(entry)
    _replay_fact_records(projected, seed_base, history, rejected_clues=rejected)
    ghosts = _legacy_ghost_ids(allocations, rejected, historical_ids)
    if copied_payoffs:
        # Older formats sometimes stored a renamed payoff as a full row at the phantom's birth.
        # Check that copied row against the rejected source event before accepting it as another slot.
        independent = [row for row in unlogged if not _fact_name(row.get("id")) or row["id"] not in copied_payoffs]
        copy_slots, _, _, _, _ = _clue_timeline(facts, events, independent, origins)
        ghosts.update(_legacy_ghost_ids(copy_slots, rejected, copied_payoffs))
    if base or ghosts:
        rejected.clear()
        base = [entry for entry in base if entry["kind"] != "foreshadowing" or _dict(entry["record"]).get("id") not in ghosts]
        _replay_fact_records(projected, base, _omit_ghost_clues(history, ghosts, None), rejected_clues=rejected)
        ghosts.update(_legacy_ghost_ids(allocations, rejected, historical_ids))
    if ghosts:
        if ghost_ids is not None:
            ghost_ids.update(ghosts)
        base = [entry for entry in base if entry["kind"] != "foreshadowing" or _dict(entry["record"]).get("id") not in ghosts]
        _replay_fact_records(projected, base, _omit_ghost_clues(history, ghosts, None))
    for kind, fields in _FACT_COLLECTION_KEYS.items():
        journal = _fact_records(projected, kind, fields)
        for key, record in _fact_records(facts, kind, fields).items():
            logged = _matching_secret(projected[kind], record) if kind == "secrets" else journal.get(key)
            fallback_chapter = None
            if kind == "foreshadowing":
                record = _with_clue_origin(record, origins)
                if _fact_name(record.get("id")) and record["id"] in ghosts:
                    continue
                if not logged:
                    matches = _clue_matches(projected[kind], record)
                    logged = matches[0][1] if len(matches) == 1 else None
                if logged and (superseded := superseded_payoffs.get(_clue_key(record))):
                    paid = _chapter_index(record.get("payoffChapter"))
                    old_patches = [(number, patch) for number, patch in superseded
                                   if _snapshot_clue_payoff(number, patch) == paid]
                    if old_patches and paid != _chapter_index(logged.get("payoffChapter")):
                        record = strip_contributions(record, logged, old_patches)
                        record.update(status=logged.get("status"), payoffChapter=logged.get("payoffChapter"))
                if record.get("status") == "paid_off" and not _chapter_index(record.get("payoffChapter")):
                    fallback_chapter = _chapter_index(_dict(logged).get("payoffChapter"))
                identity = _clue_key(record)
                if identity in materialized_seeds and logged and "relatedChapters" in record:
                    record = {**record, "relatedChapters": logged.get("relatedChapters", [])}
                if identity in materialized_seeds and identity[0] == "origin":
                    own_writes = by_clue.get(identity, ())
                    if any(not _same_clue_value(event.get("clue"), record.get("clue")) for _, event in own_writes):
                        source = _clue_origin(record)
                        record = _unlogged_clue_seed(record, own_writes, source_texts.get(source, ""),
                                                     receipt=source_receipt(record, source))
                payoff = _chapter_index(record.get("payoffChapter"))
                origin, logged_origin = _clue_origin(record), _clue_origin(_dict(logged))
                claim = (record.get("clue"), origin, payoff)
                unqualified = (record.get("clue"), None, payoff)
                # The old name-first fold could give a stable ID another plant's origin. A
                # different, correctly attributed plant may also have paid off in this chapter.
                wrong_origin = logged is not None and logged_origin != origin
                claims = journaled_payoffs.get(claim, ()) if not _fact_name(record.get("id")) or wrong_origin else ()
                if not claims:
                    claims = [(number, event) for number, event in journaled_payoffs.get(unqualified, ())
                              if event in rejected.get(number, ())]
                if payoff and claims and _dict(logged).get("payoffChapter") != payoff:
                    record = strip_contributions(record, _dict(logged), claims)
                    record.update(status=_dict(logged).get("status") or "planted", payoffChapter=_dict(logged).get("payoffChapter"))
                    if logged_origin is not None and origin != logged_origin:
                        record["plantedChapter"] = logged_origin
                elif claims := _later_clue_overlay_contributions(record, journaled_payoffs, clue_evidence, origins, positions, states):
                    record = strip_contributions(record, _dict(logged), claims)
            base.extend(_legacy_snapshot(kind, key if fields is None else None, record, logged, history,
                                         fallback_chapter=fallback_chapter))
    return base


def _verified_clue_receipts(history, chapters):
    hashes = {row["chapter"]: row["bodyHash"] for row in history if row.get("bodyHash")}
    receipts = {}
    for chapter in chapters:
        number = chapter["chapterNumber"]
        verification = _dict(chapter.get("verification"))
        clues = _dict(verification.get("factsDelta")).get("foreshadowing")
        if (isinstance(clues, list) and verification.get("passed") is not False
                and not chapter.get("factsStale") and chapter.get("status") != "needs_review"
                and (number not in hashes or hashes[number] == _body_hash(chapter.get("content") or ""))):
            receipts[number] = clues
    return receipts


def _canonical_clue_receipt_event(row):
    def canonical_value(value):
        if isinstance(value, str):
            return "str", normalize_quote(value)
        if isinstance(value, dict):
            return "dict", tuple((key, canonical_value(item)) for key, item in sorted(value.items()))
        if isinstance(value, list):
            return "list", tuple(canonical_value(item) for item in value)
        return type(value).__name__, value

    return tuple((key, canonical_value(value)) for key, value in sorted(row.items()) if key != "id")


def _clue_receipt_disagreements(proposed, receipt):
    def entries(rows):
        return [(row.get("id"), _canonical_clue_receipt_event(row))
                for raw in rows if _fact_name((row := _dict(raw)).get("clue"))]

    recorded, incoming = entries(receipt), entries(proposed)
    same_events = [event for _, event in recorded] == [event for _, event in incoming]
    expected, actual = {}, {}
    for identifier, event in recorded:
        if _fact_name(identifier):
            expected.setdefault(identifier, []).append(event)
    for index, (identifier, event) in enumerate(incoming):
        # An unchanged anonymous event can acquire an ID, including one already used in the receipt.
        if _fact_name(identifier) and (not same_events or _fact_name(recorded[index][0])):
            actual.setdefault(identifier, []).append(event)
    conflicts = {identifier for identifier in expected.keys() | actual.keys() if expected.get(identifier) != actual.get(identifier)}
    if not same_events:
        conflicts.add(None)
    return conflicts


def _clue_reference_chapters(number, identifiers, writes):
    return {number, *(chapter for identifier in identifiers for chapter, _ in writes.get(("id", identifier), ())
                      if chapter > number)}


def _bind_clue_history(history, facts, *, stale_dependents=None, chapters=(), skip=(), receipt_stale=None):
    events = list(_journal_clue_events(sorted(facts["factHistory"], key=lambda row: row["chapter"])))
    _, origins, journaled = _clue_identity_sources(facts, events)
    unlogged = _unlogged_clue_plants(facts, events, origins, journaled)
    legacy_ids = _materialized_clue_ids(facts, origins)
    historical_ids = {_dict(row).get("id") for row in [*_clue_rows(facts), *_journal_clues(facts["factHistory"])]
                      if _fact_name(_dict(row).get("id"))}
    allocations, names_in_use, positions, states, targets = _clue_timeline(facts, events, unlogged, origins)
    allocations = {event: identifier for event, identifier in allocations.items() if identifier in historical_ids}
    receipts = _verified_clue_receipts(facts["factHistory"], chapters)
    writes = _clue_event_writes(events, targets, unlogged, origins, positions, states) if receipts else {}
    sources = _clue_binding_sources(facts)
    result = []
    for row in history:
        number = row["chapter"]
        if number in skip:
            result.append(row)
            continue
        delta = _dict(row.get("delta"))
        bound = _bind_clue_ids(delta, number, *sources, allocations=allocations, names_in_use=names_in_use,
                              legacy_ids=legacy_ids, stale_dependents=stale_dependents)
        if number in receipts:
            conflicts = _clue_receipt_disagreements(_list(bound.get("foreshadowing")), receipts[number])
            if conflicts:
                if receipt_stale is not None:
                    receipt_stale.update(_clue_reference_chapters(number, conflicts, writes))
                result.append(row)
                continue
        elif isinstance(bound.get("foreshadowing"), list):
            clues = [_with_clue_origin(clue, origins) if isinstance(clue, dict) else clue for clue in bound["foreshadowing"]]
            if clues != bound["foreshadowing"]:
                bound = {**bound, "foreshadowing": clues}
        result.append({**row, "delta": bound} if bound is not delta else row)
    return result


def _audit_legacy_clue_ids(facts, *, chapters=()):
    """Flag missing births without changing any stored clue, ID, or verification."""
    events = list(_journal_clue_events(sorted(facts["factHistory"], key=lambda row: row["chapter"])))
    _, origins, journaled = _clue_identity_sources(facts, events)
    unlogged = _unlogged_clue_plants(facts, events, origins, journaled)
    allocations, _, positions, states, targets = _clue_timeline(facts, events, unlogged, origins)
    writes = _clue_event_writes(events, targets, unlogged, origins, positions, states)
    snapshot_births, copied_snapshots = set(), set()
    for number, raw in _clue_snapshot_events(facts):
        row = _dict(raw)
        identifier = row.get("id")
        if _auto_clue_id_parts(identifier)[0] == number and _snapshot_clue_origin(number, row) == number:
            if _copied_clue_payoff(number, row, writes.get(("id", identifier), ())):
                copied_snapshots.add(identifier)
            else:
                snapshot_births.add(identifier)
    births = {row["id"] for number, row in events if _automatic_clue_birth(_dict(row), number)}
    historical_ids = {_dict(row).get("id") for row in [*_clue_rows(facts), *(row for _, row in events)]
                      if _fact_name(_dict(row).get("id"))}
    receipts = _verified_clue_receipts(facts["factHistory"], chapters)
    proposed = {}
    for number, raw in events:
        row = _dict(raw)
        candidate = allocations.get(id(raw))
        if (not _fact_name(row.get("id")) and candidate in historical_ids
                and _clue_is_planting(row, number)):
            row = {**row, "id": candidate}
            if number not in receipts:
                # Anonymous legacy births still have positive evidence when their historical slot is used later.
                births.add(candidate)
        proposed.setdefault(number, []).append(row)
    active_sources = {number for number, _ in events}
    original = {}
    for number, row in events:
        original.setdefault(number, []).append(row)
    affected = set()
    for number, receipt in receipts.items():
        conflicts = (_clue_receipt_disagreements(original.get(number, ()), receipt)
                     | _clue_receipt_disagreements(proposed.get(number, ()), receipt))
        if conflicts:
            affected.update(_clue_reference_chapters(number, conflicts, writes))
        else:
            births.update(row["id"] for row in proposed.get(number, ()) if _automatic_clue_birth(row, number))
    for key, events_for_clue in writes.items():
        if key[0] != "id":
            continue
        identifier = key[1]
        origin, _ = _auto_clue_id_parts(identifier)
        if origin is None or identifier in births or identifier in snapshot_births:
            continue
        if origin in active_sources or origin in receipts or identifier in copied_snapshots:
            references = {chapter for chapter, _ in events_for_clue if chapter > origin}
            if references:
                affected.update({origin, *references})
    return affected


def _prepare_clue_replay(facts, *, force_migration=False, chapters=()):
    history = facts["factHistory"]
    _reserve_clue_ids(facts, [*_list(facts.get("foreshadowing")), *_journal_clues(history),
                              *(entry.get("record") for entry in _list(facts.get("factReplayBase"))
                                if _dict(entry).get("kind") == "foreshadowing")])
    affected, audit_affected = set(), set()
    if facts.get("factReplayVersion") in range(11, _FACT_REPLAY_VERSION):
        audit_affected.update(_audit_legacy_clue_ids(facts, chapters=chapters))
    if force_migration or facts.get("factReplayVersion") != _FACT_REPLAY_VERSION:
        facts["factHistory"] = _bind_clue_history(history, facts, stale_dependents=affected, chapters=chapters,
                                                 skip=audit_affected, receipt_stale=audit_affected)
    affected.update(audit_affected)
    ghosts, alias_stale = set(), set()
    facts["factReplayBase"] = _legacy_fact_base(facts, force_migration=force_migration, ghost_ids=ghosts, chapters=chapters,
                                               audit_stale=audit_affected, alias_stale=alias_stale)
    affected.update(alias_stale)
    audit_affected.update(alias_stale)
    if ghosts:
        affected.update(_auto_clue_id_parts(identifier)[0] for identifier in ghosts)
        facts["factHistory"] = _omit_ghost_clues(facts["factHistory"], ghosts, affected)
        facts["foreshadowing"] = [row for row in facts["foreshadowing"]
                                 if not _fact_name(_dict(row).get("id")) or row["id"] not in ghosts]
    facts["factReplayVersion"] = _FACT_REPLAY_VERSION
    return ghosts, affected, audit_affected


def _replay_fact_records(result, base, history, *, stale_dependents=None, rejected_clues=None):
    _reserve_clue_ids(result, [*_journal_clues(history), *(entry["record"] for entry in base if entry["kind"] == "foreshadowing")])
    for kind, fields in _FACT_COLLECTION_KEYS.items():
        result[kind] = {} if fields is None else []
    snapshots = {}
    for entry in base:
        number = entry["chapter"]
        if entry.get("overlay"):
            # A field default belongs to the first journal write even when the plant predates it.
            number = _first_clue_chapter(history, entry["record"], None)
            if number is None:
                continue
        snapshots.setdefault(number, []).append(entry)
    events = {row["chapter"]: row for row in history}
    resolved = {}

    def apply_snapshot(entry, number):
        kind, row = entry["kind"], entry["record"]
        fields = _FACT_COLLECTION_KEYS[kind]
        if fields is None:
            _update_legacy_fact(kind, result[kind].setdefault(entry["key"], {}), row)
            return
        if kind == "secrets":
            index = _secret_index(result[kind], row)
        elif kind == "foreshadowing":
            matches = _clue_matches(result[kind], row)
            index = matches[0][0] if len(matches) == 1 else None
            identifier = row.get("id")
            if index is None and _fact_name(identifier) and any(old.get("id") == identifier for old in result[kind]):
                if number > 0 and stale_dependents is not None:
                    stale_dependents.add(number)
                return
        else:
            index = _matching_index(result[kind], lambda old: all(old.get(k) == row.get(k) for k in fields))
        if index is None:
            result[kind].append(row.copy())
        else:
            if kind == "foreshadowing" and not _fact_name(row.get("id")) and _fact_name(result[kind][index].get("id")):
                row = {**row, "id": result[kind][index]["id"]}
            _update_legacy_fact(kind, result[kind][index], row)

    for number in sorted(events.keys() | snapshots.keys()):
        clue_defaults, post_fold = [], []
        for entry in snapshots.get(number, ()):
            if entry.get("overlay"):
                clue_defaults.append(entry["record"])
            elif entry.get("postFold"):
                post_fold.append(entry)
            else:
                apply_snapshot(entry, number)
        if number in events:
            delta = _dict(events[number].get("delta"))
            normalized = _fold_chapter_facts(result, number, delta, clue_defaults=clue_defaults, stale_dependents=stale_dependents,
                                            rejected_clues=rejected_clues)
            if normalized is not delta:
                resolved[number] = normalized
        for entry in post_fold:
            if number not in events or _only_clue_plantings(delta, entry["record"]):
                apply_snapshot(entry, number)
            else:
                matches = _clue_matches(result["foreshadowing"], entry["record"])
                if len(matches) == 1:
                    target = matches[0][1]
                    target.update({k: v for k, v in _post_fold_fields(entry["record"], delta).items()
                                   if k not in target or (k == "details" and target[k] == "")})
    return [{**row, "delta": resolved[row["chapter"]]} if row["chapter"] in resolved else row for row in history]


def rebuild_canonical_facts(facts, fact_history, *, book_plan=None, stale_dependents=None):
    """Replay journaled facts in chapter order alongside unjournaled legacy snapshots."""
    history = sorted(_chapter_records(fact_history), key=lambda row: row["chapter"])
    rebuilt = _canonical_facts(facts)
    original = {row["chapter"]: row for row in rebuilt["factHistory"]} if rebuilt.get("factReplayVersion") != _FACT_REPLAY_VERSION else {}
    ghosts, affected, _ = _prepare_clue_replay(rebuilt)
    if original:
        migrated = {row["chapter"]: row for row in rebuilt["factHistory"]}
        history = [migrated.get(row["chapter"], row) if original.get(row["chapter"]) == row else row for row in history]
    if ghosts:
        history = _omit_ghost_clues(history, ghosts, affected)
    if stale_dependents is not None:
        stale_dependents.update(affected)
    history = _replay_fact_records(rebuilt, rebuilt["factReplayBase"], history, stale_dependents=stale_dependents)
    _recover_injury_base(rebuilt)
    history = _injury_events(history)
    rebuilt["injuries"] = _replay_injuries(rebuilt["injuryReplayBase"], history, rebuilt["injuryReplayEvents"])
    rebuilt["factHistory"] = history
    for key in ("storyClock", "ledgerBalances"):
        rebuilt.pop(key, None)
    rebuilt.update(replay_long_memory(history, book_plan=book_plan))
    return rebuilt


def _replace_or_invalidate_facts(job, changes, *, timestamp, long_memory, story_ledger, normalized=False,
                                 prune_journal_links=True, stale_dependents=None, chapters=(), audit_stale=None):
    """Freeze legacy state, remove affected sources, then replay the complete journal."""
    facts = _canonical_facts(job.get("canonicalFacts"))
    plan = job.get("bookPlan")
    _, affected, audited = _prepare_clue_replay(facts, chapters=chapters)
    if stale_dependents is not None:
        stale_dependents.update(affected - changes.keys())
    if audit_stale is not None:
        audit_stale.update(audited - changes.keys())
    sources = _clue_binding_sources(facts)
    changes = {number: (chapter, _bind_clue_ids(_validated_delta(delta), number, *sources, stale_dependents=stale_dependents)
                        if delta is not None else None)
               for number, (chapter, delta) in changes.items()}
    _recover_injury_base(facts)
    base = [row for row in facts["factReplayBase"] if row["chapter"] not in changes]
    history = [row for row in facts["factHistory"] if row["chapter"] not in changes]
    if prune_journal_links:
        base, history = _prune_replaced_clue_links(facts, base, history,
                                                  {number: delta for number, (_, delta) in changes.items()},
                                                  stale_dependents)
    facts["factReplayBase"] = base
    injury_base = []
    for row in facts["injuryReplayBase"]:
        if _number(row.get("sourceChapter")) in changes:
            continue
        if _number(row.get("healedChapter")) in changes:
            row = {**row, "active": True, "healedChapter": None, "updatedAtChapter": row.get("sourceChapter")}
        injury_base.append(row)
    facts["injuryReplayBase"] = injury_base
    facts["injuryReplayEvents"] = [
        row for row in facts["injuryReplayEvents"] if row["chapter"] not in changes
    ]
    history = {row["chapter"]: row for row in history}
    for number, (chapter, delta) in sorted(changes.items()):
        if delta is None:
            chapter["factsStale"] = True
            _discard_verification_facts(chapter)
            continue
        chapter.pop("factsStale", None)
        recorded = dict(delta)
        if not normalized:
            raw_memory = recorded.pop("memory", None)
            if long_memory or story_ledger:
                prefix = [history[n] for n in sorted(history) if n < number]
                memory = normalize_memory_delta(raw_memory, number, chapter["content"], story_ledger=story_ledger,
                                                long_memory=long_memory, book_plan=plan, history=prefix)
                if memory:
                    recorded["memory"] = memory
        history[number] = {"chapter": number, "timestamp": timestamp, "delta": recorded,
                           "bodyHash": _body_hash(chapter["content"])}
    return rebuild_canonical_facts(facts, list(history.values()), book_plan=plan, stale_dependents=stale_dependents)


def replace_drift_fact_deltas(facts, deltas, *, timestamp, book_plan=None):
    """Replace already grounded chapter deltas and project the candidate facts."""
    history = {row["chapter"]: row for row in _chapter_records(facts.get("factHistory"))}
    sources = _clue_binding_sources(facts)
    for number, delta in deltas.items():
        bound = _bind_clue_ids(_validated_delta(delta), number, *sources, stale_dependents=set())
        history[number] = {"chapter": number, "delta": bound, "timestamp": timestamp,
                           **({"injuryMergeVersion": 1} if _list(delta.get("injuries")) else {})}
    return rebuild_canonical_facts(facts, list(history.values()), book_plan=book_plan)


def _retain_clues(rows, excluded, removed=()):
    for row in _list(rows):
        if (not isinstance(row, dict) or excluded(_number(row.get("plantedChapter")))
                or any(_same_clue(row, clue) for clue in removed)):
            continue
        if "relatedChapters" in row:
            row = {**row, "relatedChapters": [n for value in _list(row["relatedChapters"])
                                              if (n := _chapter_index(value)) is not None and not excluded(n)]}
        if excluded(_number(row.get("payoffChapter"))):
            row = {**row, "payoffChapter": None, "status": "planted"}
        if any(excluded(_number(row.get(key))) for key in ("sourceChapter", "updatedAtChapter")):
            row = {key: value for key, value in row.items()
                   if key not in ("sourceChapter", "updatedAtChapter") or not excluded(_number(value))}
        yield row


def _has_clue_reference(facts, number):
    rows = [*_list(facts.get("foreshadowing"))]
    for entry in _list(facts.get("factHistory")):
        rows.extend(_list(_dict(_dict(entry).get("delta")).get("foreshadowing")))
    rows.extend(entry["record"] for entry in _list(facts.get("factReplayBase"))
                if _dict(entry).get("kind") == "foreshadowing" and isinstance(entry.get("record"), dict))
    return any(number in (_chapter_index(row.get("plantedChapter")), _chapter_index(row.get("payoffChapter")))
               or any(_chapter_index(value) == number for value in _list(row.get("relatedChapters")))
               for row in map(_dict, rows))


def _prune_replaced_clue_links(facts, base, history, changes, stale_dependents):
    if stale_dependents is None:
        stale_dependents = set()
    old_clues = _list(facts.get("foreshadowing"))
    original_plants = {}
    for entry in facts["factHistory"]:
        number = entry["chapter"]
        if number not in changes:
            continue
        original_plants[number] = [row for row in _list(_dict(entry.get("delta")).get("foreshadowing"))
                                   if isinstance(row, dict) and _fact_name(row.get("id"))
                                   and (_chapter_index(row.get("plantedChapter")) or number) == number]

    def retain(row, chapter):
        origin = _chapter_index(row.get("plantedChapter"))
        candidates = [clue for _, clue in _clue_matches(old_clues, row)]
        old = candidates[0] if len(candidates) == 1 else {}
        if origin is None:
            origin = _chapter_index(old.get("plantedChapter") or old.get("sourceChapter"))
            ambiguous_origins = {_chapter_index(clue.get("plantedChapter") or clue.get("sourceChapter")) for clue in candidates}
            if not old and any(source in changes and chapter > source for source in ambiguous_origins if source is not None):
                stale_dependents.add(chapter)
                return None
        if origin in changes:
            identities = {clue["id"] for clue in original_plants.get(origin, ()) if _same_clue(row, clue)}
            original_id = row.get("id") or (next(iter(identities)) if len(identities) == 1 else old.get("id"))
            original = {**row, "id": original_id}
            replacement = _list(_dict(changes[origin]).get("foreshadowing"))
            same_plant = len(identities) <= 1 and (len(candidates) <= 1 or bool(original_id)) and any(
                _same_clue(original, _dict(item)) and _number(_dict(item).get("plantedChapter")) in (0, origin)
                for item in replacement
            )
            if not same_plant:
                if chapter > origin and chapter not in changes:
                    stale_dependents.add(chapter)
                return None
        return next(_retain_clues([row], lambda number: number in changes and number != origin), None)

    clean_base, clean_history = [], []
    for entry in base:
        if entry["kind"] == "foreshadowing":
            row = retain(entry["record"], entry["chapter"])
            if row is None:
                continue
            entry = {**entry, "record": row}
        clean_base.append(entry)
    for entry in history:
        delta = _dict(entry.get("delta"))
        if "foreshadowing" in delta:
            rows = [kept for row in _list(delta["foreshadowing"])
                    if isinstance(row, dict) and (kept := retain(row, entry["chapter"])) is not None]
            entry = {**entry, "delta": {**delta, "foreshadowing": rows}}
        clean_history.append(entry)
    return clean_base, clean_history


def arc_archive_request(job, arc, chapters, *, story_ledger=False, book_plan=None):
    # Prompt builders also use storage utilities. Resolve this dependency after module initialization.
    from .prompts import build_arc_summary_prompt

    start, end = arc["startChapter"], arc["endChapter"]
    rows = [row for row in chapters if start <= row["chapterNumber"] <= end]
    if [row["chapterNumber"] for row in rows] != list(range(start, end + 1)) or not all(map(_is_committed, rows)):
        return None, None, None
    plan = job.get("bookPlan") or book_plan
    source_hash = volume_source_hash(rows)
    prompt = build_arc_summary_prompt(
        arc, rows, story_ledger=story_ledger, book_plan=plan,
        canonical_facts=_rollback_facts(job.get("canonicalFacts"), end + 1, book_plan=plan, chapters=chapters),
        boundary_state=collect_boundary_state(chapters, before_chapter=start, book_plan=plan),
    )
    return source_hash, _body_hash(_json([source_hash, prompt["system"], prompt["prompt"]])), prompt


def arc_summary_matches(row, arc, source_hash, input_hash):
    return (source_hash is not None and input_hash is not None
            and type(_dict(row).get("archiveGeneration")) is int
            and (row.get("arc"), row.get("startChapter"), row.get("endChapter"), row.get("sourceHash"), row.get("inputHash"))
            == (arc["arcIndex"], arc["startChapter"], arc["endChapter"], source_hash, input_hash))


def _verified_archive_sources(job, chapters, summaries, *, story_ledger):
    facts = _canonical_facts(job.get("canonicalFacts"))
    candidates = prior_arc_summaries({"arcSummaries": summaries}, job["totalChapters"] + 1)
    plans = {(arc["arcIndex"], arc["startChapter"], arc["endChapter"]): arc for arc in saved_arc_plans(job)}
    verified = []
    for row in reversed(candidates):
        index, start, end = row.get("arc"), row["startChapter"], row["endChapter"]
        if (type(index) is not int or index < 1 or not _fact_name(row.get("inputHash"))
                or any(chapter.get("factsStale") for chapter in chapters if chapter["chapterNumber"] <= end)
                or _prefix_clue_ambiguities(job, end + 1, chapters=chapters)):
            continue
        arc = plans.get((index, start, end), {"arcIndex": index, "startChapter": start, "endChapter": end})
        current = {**job, "canonicalFacts": {**facts, "arcSummaries": verified}}
        source, digest, _ = arc_archive_request(current, arc, chapters, story_ledger=story_ledger)
        if arc_summary_matches(row, arc, source, digest):
            verified.append(row)
    return verified


def _merge_archive_drifts(ledger, index, source_hash, generation, drifts, now):
    reported = {drift_id(drift) for drift in drifts}
    previous = {row["id"]: row for row in ledger}
    merged = merge_drift_entries(ledger, arc_index=index, drifts=drifts, source_hash=source_hash, timestamp=now)
    for i, row in enumerate(merged):
        prior = previous.get(row["id"], {})
        if _is_human_drift(prior):
            merged[i] = prior
            continue
        if row["id"] in reported:
            if prior.get("reason") == "archive_superseded":
                row.update(status="open", reason=None, resolution=None, detectedSourceHash=source_hash)
            row["detectedArchiveGeneration"] = generation
        elif row.get("arc") == index and row.get("status") in ("open", "deferred"):
            row.update(status="dismissed", reason="archive_superseded", resolution={"by": "auto", "at": now})
    return merged


def _discard_archived_drifts(ledger, archive, surviving, now):
    def findings(summary):
        return {drift_id(row): row for row in map(_dict, _list(summary.get("driftChecks")))
                if type(row.get("chapter")) is int and isinstance(row.get("kind"), str)
                and isinstance(row.get("issue"), str)}

    removed = findings(archive)
    source_hash = archive.get("sourceHash")
    support = {}
    for summary in map(_dict, surviving):
        for identifier, finding in findings(summary).items():
            support[identifier] = summary, finding
    result = []
    for row in ledger:
        generation = row.get("detectedArchiveGeneration")
        owned = (generation == archive.get("archiveGeneration") if type(generation) is int else (
            row.get("arc") == archive.get("arc") and row.get("detectedSourceHash") == source_hash
            and (_fact_name(source_hash) or row.get("id") in removed)
        ))
        if owned and row.get("status") in ("open", "deferred") and not _is_human_drift(row):
            if surviving_source := support.get(row["id"]):
                summary, finding = surviving_source
                row = {**row, **{key: finding[key] for key in ("quote", "fixHint") if key in finding},
                       "arc": summary.get("arc"), "detectedSourceHash": summary.get("sourceHash"),
                       "detectedArchiveGeneration": summary.get("archiveGeneration")}
            else:
                row = {**row, "status": "dismissed", "reason": "archive_superseded", "resolution": {"by": "auto", "at": now}}
        result.append(row)
    return result


def _stale_prefix_error(chapters):
    return StorageError("请先复核前面的章节事实。", 409, "FACTS_STALE", {"staleChapters": sorted(chapters)})


def _prefix_clue_ambiguities(job, before, *, chapters=()):
    saved = _dict(job.get("canonicalFacts"))
    history = [row["chapter"] for row in _chapter_records(saved.get("factHistory"))
               if _dict(row.get("delta")).get("foreshadowing")]
    baseline = [row["chapter"] for row in _chapter_records(saved.get("factReplayBase"), minimum=0)
                if row.get("kind") == "foreshadowing"]
    ambiguous = set()
    if (any(number < before for number in (*history, *baseline))
            or (saved.get("factReplayVersion") != _FACT_REPLAY_VERSION
                and (saved.get("foreshadowing") or history or baseline or chapters))):
        _rollback_facts(saved, before, book_plan=job.get("bookPlan"), stale_dependents=ambiguous, chapters=chapters)
    return ambiguous


def _rollback_facts(saved, from_chapter, *, book_plan=None, stale_dependents=None, chapters=(), audit_stale=None):
    previous, result = _canonical_facts(saved), _empty_facts()
    excluded = lambda chapter: chapter >= from_chapter
    _, affected, audited = _prepare_clue_replay(previous, chapters=chapters)
    if stale_dependents is not None:
        stale_dependents.update(number for number in affected if not excluded(number))
    if audit_stale is not None:
        audit_stale.update(number for number in audited if not excluded(number))
    if "clueIdSlots" in previous:
        result["clueIdSlots"] = previous["clueIdSlots"].copy()
    _recover_injury_base(previous)
    retained_history = [row for row in previous["factHistory"] if row["chapter"] < from_chapter]
    retained_base = [entry for entry in previous["factReplayBase"] if entry["chapter"] < from_chapter]
    retained_history = _replay_fact_records(result, retained_base, retained_history, stale_dependents=stale_dependents)
    removed = [row for row in result["foreshadowing"] if _number(row.get("plantedChapter")) >= from_chapter]
    result["foreshadowing"] = list(_retain_clues(result["foreshadowing"], excluded))
    # A later rebuild must not resurrect removed plants via a retained reinforcement or payoff.
    history = []
    for row in retained_history:
        delta = _dict(row.get("delta"))
        if "foreshadowing" in delta:
            clues = list(_retain_clues(delta["foreshadowing"], excluded, removed))
            row = {**row, "delta": {**delta, "foreshadowing": clues}}
        history.append(row)
    base = []
    for entry in retained_base:
        if entry["kind"] == "foreshadowing":
            record = next(_retain_clues([entry["record"]], excluded, removed), None)
            if record is None:
                continue
            entry = {**entry, "record": record}
        base.append(entry)
    result["factReplayBase"] = base
    result["factReplayVersion"] = _FACT_REPLAY_VERSION
    result["factHistory"] = history
    base = [entry for entry in previous["injuryReplayBase"] if _number(entry.get("sourceChapter")) < from_chapter]
    base = [{**entry, "active": True, "healedChapter": None, "updatedAtChapter": entry.get("sourceChapter")}
            if _number(entry.get("healedChapter")) >= from_chapter else entry for entry in base]
    result["injuryReplayBase"] = base
    result["injuryReplayEvents"] = [row for row in previous["injuryReplayEvents"] if not excluded(row["chapter"])]
    result["injuries"] = _replay_injuries(base, history, result["injuryReplayEvents"])
    result.update(replay_long_memory(history, book_plan=book_plan))
    result["volumeSummaries"] = [volume for volume in _list(previous["volumeSummaries"])
                                 if _number(volume.get("endChapter"), math.inf) < from_chapter]
    result["arcSummaries"] = [arc for arc in _list(previous["arcSummaries"])
                              if _number(_dict(arc).get("endChapter"), math.inf) < from_chapter]
    result["driftLedger"] = [row for row in drift_ledger(previous) if row["chapter"] < from_chapter]
    return result
