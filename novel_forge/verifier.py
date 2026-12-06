"""Chapter verification, targeted repair, and the stages used by the writer."""

import asyncio
import inspect
import json
import logging
import math
import re
import time
from contextlib import aclosing

from .arc_planning import character_name_registry, normalize_character_name
from .book_plan import collect_boundary_state, is_v2_book_plan, valid_plan_ref, verified_boundary_changes
from .chapter_style import (
    can_save_unverified_draft,
    find_chapter_style_issues,
    normalize_mock_chapter_prose,
    reaction_window_issues,
    run_deterministic_checks,
    verified_ai_blockers,
)
from .drift_repair import identity_alias_conflicts
from .llm import LLMError, call_llm, output_was_truncated
from .ledger_checks import assess_ledger_delta, is_dialogue_evidence
from .long_memory import story_ledger_label_key, story_ledger_view
from .prompts import build_repair_prompt, build_review_context, build_verify_prompt
from .rate_limits import is_long_quota
from .storage import StorageError, _chapter_fact_view, _fact_body_hashes, _rollback_facts, valid_extracted_facts
from .surgical_patch import (
    apply_edits, body_hash, build_patch_prompt, exact_span, numeric_tokens, paragraph_targets,
    protected_names, strict_json, style_targets,
)
from .thinking_policy import stage_llm_config, thinking_capability
from .text_evidence import locate_quote, normalize_quote


_DEFAULT_POV = "第三人称限知"
_FENCED_JSON = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.I)
_PRIORITIES = ("P0", "P1", "P2")
_CONNECTION_FIELDS = {
    "provider": "provider",
    "baseUrl": "base_url",
    "apiKey": "api_key",
    "model": "model",
    "thinkingMode": "thinking_mode",
    "reasoningEffort": "reasoning_effort",
    "timeoutMs": "timeout_ms",
    "maxTokens": "max_tokens",
    "maxRetries": "max_retries",
    "retries": "retries",
    "useSavedConnection": "use_saved_connection",
    "testScenario": "test_scenario",
    "allowParallel": "allow_parallel",
    "retryEmptyResponse": "retry_empty_response",
    "applyOutputFloor": "apply_output_floor",
}


def _llm_options(config):
    config = config or {}
    options = {snake: config[snake] if snake in config else config[camel]
               for camel, snake in _CONNECTION_FIELDS.items() if snake in config or camel in config}
    if callable(config.get("onAttempt")):
        options["on_attempt"] = config["onAttempt"]
    return options


async def _notify(callback, *args):
    if callback is not None:
        result = callback(*args)
        if inspect.isawaitable(result):
            await result


def _reject_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _strict_json(text):
    return json.loads(text, parse_constant=_reject_constant)


def _recover_objects(text):
    recovered = []
    start = None
    depth = 0
    in_string = escaped = False
    for index, char in enumerate(text):
        if in_string:
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char == '"':
            in_string = True
        elif char == "{":
            if depth == 0:
                start = index
            depth += 1
        elif char == "}" and depth:
            depth -= 1
            if depth == 0:
                try:
                    recovered.append(_strict_json(text[start:index + 1]))
                except (ValueError, RecursionError):
                    continue
    return recovered


def parse_json_from_llm(text, fallback=None):
    """Parse an LLM response, optionally recovering complete items from a truncated array."""
    if not isinstance(text, str) or not text:
        return fallback
    text = text.strip().strip("\ufeff").strip()
    candidates = [text]
    if fenced := _FENCED_JSON.search(text):
        candidates.append(fenced[1].strip())
    object_start = text.find("{")
    array_start = text.find("[")
    if object_start >= 0 and (array_start < 0 or object_start < array_start):
        start, end = object_start, text.rfind("}")
    else:
        start, end = array_start, text.rfind("]")
    if start >= 0 and end > start:
        candidates.append(text[start:end + 1])
    for candidate in candidates:
        try:
            return _strict_json(candidate)
        except (ValueError, RecursionError):
            continue
    if array_start >= 0 and isinstance(fallback, list):
        return _recover_objects(text[array_start + 1:]) or fallback
    return fallback


def _number(value):
    try:
        number = float(value)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    except (ValueError, TypeError, OverflowError):
        pass
    return None


_HARD_CONFLICTS = {"hard_value_conflict", "world_rule_conflict", "core_scene_repetition"}
_STORY_TYPES = {"hard_value_conflict", "character_ooc"}
_DISTINCT_NAME = re.compile(r"同名|重名|名字也叫|另(?:一个|一位)[^。！？.!?\n]{0,12}(?:也叫|叫|名叫|同名)|不是同一人|并非同一人|不是[^。！？.!?\n]{0,10}本人")
_NAME_EXCEPTIONS = re.compile(r"(?:并不|没有|不是|并非|可能|好像|以为)同名|化名|笔名|艺名|曾用名|假扮|改名")


def _hard_conflict_type(issue, kind):
    if kind == "inconsistent_details":
        kind = issue.get("hardConflictType")
    return kind if isinstance(kind, str) and kind in _HARD_CONFLICTS else None


def _merge_issues(local, remote):
    merged = list(local)
    for issue in remote:
        if not isinstance(issue, dict) or not issue.get("message"):
            continue
        fields = ("type", "sourceChapter", "message", "planRef")
        identity = tuple(issue.get(field) for field in fields)
        if not any(tuple(item.get(field) for field in fields) == identity for item in merged):
            merged.append({
                "type": issue.get("type") or "consistency",
                "severity": issue.get("severity") or "error",
                "message": issue["message"],
                **({"quote": issue["quote"]} if (_hard_conflict_type(issue, issue.get("type")) or issue.get("type") == "character_ooc")
                   and issue.get("quote") else {}),
                **({"ledgerRef": issue["ledgerRef"]} if "ledgerRef" in issue else {}),
                **({"planRef": issue["planRef"]} if "planRef" in issue else {}),
                **({"sourceChapter": _number(issue["sourceChapter"])} if "sourceChapter" in issue else {}),
            })
    return merged


def _items(value):
    return value if isinstance(value, list) else []


def _confirmed_name_collisions(candidates, chapter_text, facts, book_plan, chapter_number):
    registry = character_name_registry(book_plan, facts, before_chapter=chapter_number)
    source = normalize_quote(chapter_text)
    seen, issues = set(), []
    for entry in _items(candidates)[:12]:
        if not isinstance(entry, dict):
            continue
        key = normalize_character_name(entry.get("name"))
        identities = registry.get(key, ())
        identity, quote = entry.get("identity"), entry.get("quote")
        if (len(key) < 2 or key in seen or len(identities) != 1 or not isinstance(identity, str)
                or not identity.strip() or not isinstance(quote, str) or not 4 <= len(quote.strip()) <= 120):
            continue
        proof = locate_quote(quote, source)
        if not proof or len(proof) > 160 or _NAME_EXCEPTIONS.search(proof):
            continue
        proof = proof.casefold()
        name_token = (rf"(?:^|[^\w]|名叫|也叫|叫作|叫|名为|同名的|这个|那个)"
                      rf"{re.escape(key)}(?=$|[^\w]|是|与|和|也|本人|并非|来了)")
        if not any(name.end() >= marker.start() - 24 and name.start() <= marker.end() + 24
                   for name in re.finditer(name_token, proof) for marker in _DISTINCT_NAME.finditer(proof)):
            continue
        seen.add(key)
        name = identities[0]["name"]
        issues.append({"type": "character_name_collision", "severity": "error", "quote": quote.strip(),
                       "message": f"新出场人物与已有角色「{name}」完全同名，原文明示是不同的人。",
                       "suggestion": f"为新人物更名并同步修改本章称呼，保留原角色「{name}」的姓名。"})
    return issues


def _story_conflict(issue, kind, view, source):
    ref = issue.get("ledgerRef")
    if not isinstance(kind, str) or kind not in _STORY_TYPES or not isinstance(ref, dict) or not isinstance(ref.get("key"), str):
        return None
    quote = issue.get("quote")
    if not isinstance(quote, str) or len(quote) > 320 or not locate_quote(quote, source):
        return None
    record, key = ref.get("kind"), ref["key"]
    if kind == "character_ooc" and record == "character":
        state = next((state for name, state in view.get("characterStates", {}).items()
                      if normalize_character_name(name) == normalize_character_name(key)), {})
        chapter = state.get("stanceTierChapter") or state.get("updatedAtChapter")
        supported = state.get("stanceTier") or state.get("knownFacts")
    elif kind == "hard_value_conflict" and record == "clock":
        clock = view.get("storyClock", {})
        supported = key in ("day", "season", "timeOfDay", "countdown") and clock.get(key)
        chapter = clock.get("fieldChapters", {}).get(key)
    elif kind == "hard_value_conflict" and record == "balance":
        balance = next((row for row in view.get("ledgerBalances", [])
                        if story_ledger_label_key(row["label"]) == story_ledger_label_key(key)), {})
        supported, chapter = balance.get("label"), balance.get("updatedAtChapter")
    else:
        return None
    if not supported:
        return None
    return {**issue, "type": kind, "severity": "error", "ledgerRef": {"kind": record, "key": key},
            **({"sourceChapter": chapter} if chapter is not None else {})}


def ledger_arithmetic_conflicts(delta, chapter_text, view, *, book_plan=None):
    return assess_ledger_delta(delta, chapter_text, view, book_plan=book_plan)["issues"]


def _min_words(minimum, target):
    return max(200, math.floor(target * 0.75 + 0.5)) if minimum is None else minimum


def _local_preflight(text, facts, *, chapter_number, pov, minimum, maximum, chapter_title, book_plan,
                     chapter_ai_gate, recent_chapters, reaction_history):
    checks = run_deterministic_checks(chapter_number=chapter_number, chapter_text=text, canonical_facts=facts,
                                      pov=pov, min_words=minimum, max_words=maximum, title=chapter_title, book_plan=book_plan)
    local, word_count = checks["issues"], checks["wordCount"]
    if chapter_ai_gate:
        local.extend(find_chapter_style_issues(text, facts, word_count, recent_chapters=recent_chapters))
    local.extend(reaction_window_issues(text, reaction_history, chapter_number=chapter_number, ai_gate=chapter_ai_gate))
    return local, word_count


def _local_verification(chapter_number, word_count, issues):
    return {"passed": False, "chapterNumber": chapter_number, "wordCount": word_count, "issues": issues,
            "aiIssues": [], "factsDelta": None, "usage": None,
            "summary": f"第{chapter_number}章发现 {len(issues)} 处问题"}


async def verify_chapter(*, chapter_number, chapter_text, outline=None, canonical_facts=None, prev_chapter_ending="",
                         pov=_DEFAULT_POV, target_words=1500, min_words=None, max_words=None, llm_config=None,
                         verify_llm_config=None, test_scenario=None, chapter_ai_gate=False, long_memory=False,
                         strict_review_result=False, store=None, client=None, book_plan=None, recent_chapters=None,
                         rolling_arc_outlines=False, story_ledger=False, boundary_state=(), chapter_title=None,
                         reaction_history=None, input_budget=None, review_context=None, arc_plans=()):
    return await _verify_chapter(**locals())


async def _verify_chapter(*, chapter_number, chapter_text, outline=None, canonical_facts=None, prev_chapter_ending="",
                         pov=_DEFAULT_POV, target_words=1500, min_words=None, max_words=None, llm_config=None,
                         verify_llm_config=None, test_scenario=None, chapter_ai_gate=False, long_memory=False,
                         strict_review_result=False, store=None, client=None, book_plan=None, recent_chapters=None,
                         rolling_arc_outlines=False, story_ledger=False, boundary_state=(), chapter_title=None,
                         reaction_history=None, input_budget=None, review_context=None, arc_plans=(),
                          on_usage=None, strict_patch_review=False, require_remote_pass=False, preflight=None):
    chapter_text = str(chapter_text or "")
    facts = canonical_facts or {}
    minimum = _min_words(min_words, target_words)
    maximum = math.floor(target_words * 1.35 + 0.5) if max_words is None else max_words
    local, word_count = preflight if preflight is not None else _local_preflight(
        chapter_text, facts, chapter_number=chapter_number, pov=pov, minimum=minimum, maximum=maximum,
        chapter_title=chapter_title, book_plan=book_plan, chapter_ai_gate=chapter_ai_gate,
        recent_chapters=recent_chapters, reaction_history=reaction_history,
    )
    local = list(local)
    if any(issue["type"] == "ai_flavor" and issue["severity"] == "error" for issue in local):
        return _local_verification(chapter_number, word_count, local)

    if review_context is None and input_budget is not None:
        review_context = build_review_context(
            chapter_number=chapter_number, outline=outline, canonical_facts=facts, book_plan=book_plan,
            long_memory=long_memory, rolling_arc_outlines=rolling_arc_outlines, story_ledger=story_ledger,
            boundary_state=boundary_state, arc_plans=arc_plans,
        )
    prompt = build_verify_prompt(
        chapter_number=chapter_number, chapter_text=chapter_text, outline=outline, canonical_facts=facts,
        prev_chapter_ending=prev_chapter_ending, pov=pov, min_words=minimum, max_words=maximum,
        chapter_ai_gate=chapter_ai_gate, long_memory=long_memory, book_plan=book_plan, rolling_arc_outlines=rolling_arc_outlines,
        story_ledger=story_ledger, boundary_state=boundary_state, input_budget=input_budget, review_context=review_context,
        arc_plans=arc_plans,
    )
    budget_meta = prompt.pop("budgetMeta", None)
    config = _llm_options(verify_llm_config if verify_llm_config is not None else llm_config)
    scenario = test_scenario if test_scenario is not None else _llm_options(llm_config).get("test_scenario")
    if strict_patch_review:
        prompt["system"] += "\n仅返回一个严格 JSON 对象，逐项复核全文，按最终正文重新提取事实与边界变化。"
    config["test_scenario"] = scenario
    reply = await _review_request(on_usage, "chapter_verify", config, prompt, 0.2, store, client)
    strict = chapter_ai_gate or strict_review_result or strict_patch_review or require_remote_pass
    parsed = None
    if not output_was_truncated(reply.get("finishReason")):
        try:
            parsed = strict_json(reply.get("text")) if strict_patch_review else parse_json_from_llm(reply.get("text"))
        except (TypeError, ValueError, RecursionError):
            pass
    if strict and (not isinstance(parsed, dict) or type(parsed.get("passed")) is not bool
                   or not isinstance(parsed.get("issues"), list) or not isinstance(parsed.get("aiIssues"), list)):
        raise LLMError(f"第{chapter_number}章审校响应缺少有效 JSON，无法核验该章。",
                       code="CHAPTER_REVIEW_INVALID_JSON", status=502)
    parsed = parsed if isinstance(parsed, dict) else {}
    has_word_error = any(issue["type"] == "word_count" and issue["severity"] == "error" for issue in local)
    remote = []
    hard_quotes = set()
    v2 = is_v2_book_plan(book_plan)
    plan_source = normalize_quote(chapter_text) if v2 else ""
    ledger_view, ledger_source = {}, ""
    delta = parsed.get("factsDelta")
    delta = delta if isinstance(delta, dict) else None
    if story_ledger:
        ledger_view = (review_context["story_ledger_view"] if review_context is not None
                       else story_ledger_view(facts, chapter_number=chapter_number, book_plan=book_plan))
        ledger_source = normalize_quote(chapter_text)
        local.extend(_confirmed_name_collisions(parsed.get("newCharacterCandidates"), chapter_text, facts, book_plan, chapter_number))
        assessment = assess_ledger_delta(delta, chapter_text, ledger_view, book_plan=book_plan)
        local.extend([*assessment["issues"], *assessment["warnings"]])
        if delta is not None:
            delta = assessment["cleanedDelta"]

    def grounded(issue):
        return bool(verified_ai_blockers([{**issue, "priority": "P1"}], chapter_text))

    def story_conflict(issue, kind):
        confirmed = _story_conflict(issue, kind, ledger_view, ledger_source)
        if confirmed and confirmed["ledgerRef"]["kind"] == "balance" and is_dialogue_evidence(chapter_text, confirmed["quote"]):
            return {**confirmed, "severity": "warning"}
        return confirmed

    def plan_conflict(issue, kind):
        quote = issue.get("quote")
        confirmed = (kind and valid_plan_ref(book_plan, issue.get("planRef")) and isinstance(quote, str)
                     and locate_quote(quote, plan_source))
        return {**issue, "type": kind or issue.get("type"), "severity": "error" if confirmed else "warning"}

    for issue in _items(parsed.get("issues")):
        if not isinstance(issue, dict) or (chapter_ai_gate and issue.get("type") == "ai_flavor"):
            continue
        if issue.get("type") == "character_name_collision":
            continue
        kind = _hard_conflict_type(issue, issue.get("type"))
        if v2 and "planRef" in issue:
            remote.append(plan_conflict(issue, kind))
            continue
        if "ledgerRef" in issue or issue.get("type") == "character_ooc":
            if story_ledger and (confirmed := story_conflict(issue, issue.get("type"))):
                remote.append(confirmed)
            continue
        if kind and grounded(issue):
            issue = {**issue, "type": kind, "severity": "error"}
            if isinstance(issue.get("quote"), str):
                hard_quotes.add((kind, issue["quote"].strip()))
        remote.append({**issue, "severity": "warning"} if issue.get("type") == "word_count" and not has_word_error else issue)

    ai_issues = []
    ordinary_ai = []
    for issue in _items(parsed.get("aiIssues")):
        if not isinstance(issue, dict) or not any(issue.get(key) for key in ("quote", "suggestion", "impact")):
            continue
        entry = {
            "id": issue.get("id") or f"ch{chapter_number}_ai_{len(ai_issues) + 1}",
            "chapterNumber": _number(chapter_number),
            "category": issue.get("category") or "over_explaining",
            "quote": str(issue.get("quote") or "").strip(),
            "impact": str(issue.get("impact") or "").strip(),
            "priority": issue["priority"] if issue.get("priority") in _PRIORITIES else "P2",
            "suggestion": str(issue.get("suggestion") or "").strip(),
            "resolved": False,
        }
        if v2 and "planRef" in issue:
            conflict = plan_conflict({**entry, "planRef": issue["planRef"], "type": entry["category"],
                                      "message": entry["impact"] or entry["suggestion"] or "总纲口径冲突。"},
                                     _hard_conflict_type(issue, entry["category"]))
            remote.append(conflict)
            ai_issues.append({**entry, "priority": "P1" if conflict["severity"] == "error" else "P2"})
            continue
        if "ledgerRef" in issue or entry["category"] in ("character_ooc", "character_name_collision"):
            candidate = {**issue, "message": entry["impact"] or entry["suggestion"] or "正文与已核实的随章台账冲突。"}
            if story_ledger and (confirmed := story_conflict(candidate, entry["category"])):
                remote.append(confirmed)
                priority = "P2" if confirmed["severity"] == "warning" else "P1" if entry["priority"] == "P2" else entry["priority"]
                ai_issues.append({**entry, "priority": priority})
            continue
        if (kind := _hard_conflict_type(issue, entry["category"])) and grounded(entry):
            entry["priority"] = "P1" if entry["priority"] == "P2" else entry["priority"]
            key = kind, entry["quote"]
            if key not in hard_quotes:
                remote.append({"type": kind, "severity": "error", "quote": entry["quote"],
                               "message": entry["impact"] or entry["suggestion"] or "核心设定或桥段存在冲突。"})
                hard_quotes.add(key)
        else:
            ordinary_ai.append(entry)
        ai_issues.append(entry)
    if chapter_ai_gate:
        local = [*local, *verified_ai_blockers(ordinary_ai, chapter_text)]
    issues = _merge_issues(local, remote)
    passed = not any((issue.get("severity") or "error") == "error" for issue in issues) and (
        all(issue.get("severity") == "warning" for issue in issues) or parsed.get("passed") is not False
    )
    if require_remote_pass:
        passed = passed and parsed["passed"]
    if strict_patch_review:
        passed = passed and not (parsed["issues"] or parsed["aiIssues"])
    changes = verified_boundary_changes(parsed.get("boundaryChanges"), book_plan=book_plan, chapter_text=chapter_text) if passed else []
    return {
        "passed": passed, "chapterNumber": chapter_number, "wordCount": word_count, "issues": issues,
        "aiIssues": ai_issues, "factsDelta": delta if passed and isinstance(delta, dict) else None,
        "summary": (f"第{chapter_number}章发现 {len(issues)} 处问题" if issues
                    else parsed.get("summary") or f"第{chapter_number}章一致性审校通过"),
        "usage": reply.get("usage"),
        **({"boundaryChanges": changes} if changes else {}),
        **({"budgetMeta": budget_meta} if budget_meta else {}),
    }


async def _review_request(callback, stage, config, prompt, temperature, store, client):
    charges = []
    started = time.monotonic()
    options = {**config, "allow_parallel": True, "on_attempt": lambda *charge: charges.append(charge)}
    try:
        reply = await call_llm(**options, **prompt, temperature=temperature, store=store, client=client)
        if not charges:
            charges.append((reply.get("usage"), reply.get("durationMs", (time.monotonic() - started) * 1000),
                            reply.get("model") or config.get("model") or config.get("provider")))
        return reply
    except LLMError as error:
        error.call_stage = stage
        raise
    finally:
        for usage, duration, model in charges:
            await _notify(callback, stage, usage, duration, model)


def _patch_error_propagates(error):
    return (getattr(error, "no_replay", False) or is_long_quota(error)
            or getattr(error, "status", None) == 429 or getattr(error, "code", None) == "CIRCUIT_OPEN")


def _blockers(issues):
    return [issue for issue in issues if issue.get("severity", "error") == "error"]


def _evidence_quotes(value):
    if isinstance(value, dict):
        if isinstance(value.get("quote"), str):
            yield value["quote"]
        for item in value.values():
            yield from _evidence_quotes(item)
    elif isinstance(value, list):
        for item in value:
            yield from _evidence_quotes(item)


def _plan_value(plan, ref):
    if not valid_plan_ref(plan, ref):
        return None
    value = plan
    for key, index in re.findall(r"([A-Za-z]\w*)(?:\[(\d+)\])?", ref):
        value = value[key]
        if index:
            value = value[int(index)]
    return value


def _fact_clause(value):
    for number in numeric_tokens(value):
        masked = re.sub(r"[+＋\-－0-9０-９零〇一二两三四五六七八九十百千万亿兆点壹贰叁肆伍陆柒捌玖拾佰仟]+"
                        r"(?:[,，.．:/：][0-9０-９]+)*", "□", number, count=1)
        if masked == "□" and len(number.lstrip("+＋-－")) > 1 and number.endswith("两"):
            masked += "两"
        value = value.replace(number, masked, 1)
    return re.sub(r"\s+", "", value).strip("。！？，、；:：")


def _authority(issue, plan, ledger, facts):
    values = []
    if issue.get("planRef"):
        value = _plan_value(plan, issue["planRef"])
        if not isinstance(value, str):
            return None
        if not issue["planRef"].endswith(".alias"):
            clause = _fact_clause(issue["quote"])
            if len(clause.replace("□", "")) < 3 or clause != _fact_clause(value):
                return None
        values.append(value)
    ref = issue.get("ledgerRef")
    if isinstance(ref, dict):
        key = ref.get("key")
        if ref.get("kind") == "clock":
            values.append(ledger.get("storyClock", {}).get(key))
        elif ref.get("kind") == "balance" and isinstance(key, str):
            balance = next((row for row in ledger.get("ledgerBalances", [])
                            if story_ledger_label_key(row["label"]) == story_ledger_label_key(key)), {})
            label, value = balance.get("label"), balance.get("value")
            if not isinstance(label, str) or not isinstance(value, str):
                return None
            prefixes = (f"{label}为", f"{label}是") if label.endswith("余额") else (
                f"{label}余额为", f"{label}余额是", f"{label}的余额为", f"{label}的余额是",
            )
            if _fact_clause(issue["quote"]) not in {_fact_clause(prefix + value) for prefix in prefixes}:
                return None
            values.append(value)
        else:
            return None
    if not values and issue.get("sourceChapter"):
        for row in facts.get("factHistory", []):
            if row.get("chapter") == issue["sourceChapter"]:
                clause = _fact_clause(issue["quote"])
                values.extend(proof for proof in _evidence_quotes(row.get("delta"))
                              if len(clause.replace("□", "")) >= 4 and clause == _fact_clause(proof))
    if not values or any(not isinstance(value, str) for value in values):
        return None
    return values[0] if len(set(values)) == 1 else None


_ACCOUNT = r"@[\w.-]+"
_ASCII_ACCOUNT = r"@[A-Za-z0-9_.-]+"
_SPACE_BOUNDED_ACCOUNT = re.compile(rf"(?P<alias>{_ASCII_ACCOUNT})(?=[^\S\r\n]+\S)")
_ACCOUNT_DELIMITERS = dict(zip('「『“"《（(【', '」』”"》）)】'))


def _bounded_alias(value, *, key_value=False):
    closing = _ACCOUNT_DELIMITERS.get(value[:1])
    if closing:
        return re.match(rf"{re.escape(value[0])}(?P<alias>{_ACCOUNT}){re.escape(closing)}", value)
    if key_value:
        if structured := re.match(rf"(?P<alias>{_ASCII_ACCOUNT})(?=[ \t]*[；;|])", value):
            return structured
    return re.fullmatch(rf"(?P<alias>{_ASCII_ACCOUNT})", value) or _SPACE_BOUNDED_ACCOUNT.match(value)


def _fact_targets(text, blockers, plan, ledger, facts):
    if not 1 <= len(blockers) <= 2:
        return []
    replacements, quoted_values, alias_values = [], [], []
    for issue in blockers:
        passage = issue.get("quote")
        span = exact_span(text, passage)
        if not span:
            return []
        # Evidence excerpts cannot omit a qualifier, subject or scope elsewhere in the sentence.
        left, right = span
        start = max(text.rfind(separator, 0, left) for separator in "。！？\n\r") + 1
        tail = re.split(r"[。！？\n\r]", text[right:], maxsplit=1)[0]
        if (text[start:left].strip() or (passage[-1] not in "。！？" and tail.strip())
                or re.search(r"[。！？\r\n]", passage.rstrip("。！？"))):
            return []
        authority = _authority(issue, plan, ledger, facts)
        if not authority:
            return []
        ref = issue.get("planRef") or ""
        if ref.startswith("canonLocks.identityAliases[") and ref.endswith(".alias"):
            lock = _plan_value(plan, ref.removesuffix(".alias"))
            if not isinstance(lock, dict) or not all(isinstance(lock.get(key), str) and lock[key].strip()
                                                    for key in ("character", "scope")):
                return []
            character, scope = (re.escape(lock[key]) for key in ("character", "scope"))
            field_pattern = re.compile(
                rf"(?:{character}在{scope}(?:上|里|中)?(?:的)?|(?:在)?{scope}(?:上|里|中)?[，,]?{character}的)"
                r"(?:网名|账号|昵称|别名|化名)(?P<separator>是|为|叫|：|:)\s*(?P<value>.+)",
            )
            field = field_pattern.fullmatch(passage.strip().rstrip("。！？"))
            if field is None or not re.fullmatch(_ACCOUNT, authority):
                return []
            value = field["value"].rstrip()
            observed = _bounded_alias(value, key_value=field["separator"] in ("：", ":"))
            if observed is None:
                # A report's assertion can be exact while its unquoted account is ambiguous.
                # Historical proof must independently delimit the same scoped account.
                proven = {match["alias"] for quote in _evidence_quotes(facts)
                          if (assertion := field_pattern.fullmatch(quote.strip().rstrip("。！？")))
                          and (match := _bounded_alias(assertion["value"].rstrip(),
                                                       key_value=assertion["separator"] in ("：", ":")))}
                matches = [alias for alias in proven if re.match(
                    rf"""{re.escape(alias)}(?=\Z|[，,。！？!?；;：:、\s」』"”》）)】])""", value,
                )]
                if len(matches) != 1:
                    return []
                pair = matches[0], authority
                replacements.append(pair)
                alias_values.append(pair)
                continue
            old = observed[0]
            if not exact_span(text, old):
                return []
            a, b = observed.span("alias")
            pair = old, old[:a] + authority + old[b:]
            replacements.append(pair)
            alias_values.append(pair)
            if old[:1] in _ACCOUNT_DELIMITERS:
                quoted_values.append(pair)
            continue
        if issue["type"] not in ("hard_value_conflict", "timeline_conflict", "timeline_contradiction"):
            return []
        observed, expected = numeric_tokens(passage), numeric_tokens(authority)
        if len(observed) != 1 or len(expected) != 1:
            return []
        scalar = re.escape(observed[0])
        claim = re.fullmatch(r"(?P<subject>[\w·-]{2,}?)(?:的)?(?:底价|售价|价格|单价|总价|余额|数量|重量|长度|"
                             rf"高度|距离|金额|时长|倒计时|截止日期|年龄|持有量)(?:是|为|：|:){scalar}",
                             passage.strip().rstrip("。！？"))
        if not claim or claim["subject"].startswith(("他", "她", "它", "其", "此", "该", "这", "那", "某")):
            return []
        if isinstance(issue.get("ledgerRef"), dict) and issue["ledgerRef"].get("kind") == "clock":
            if _fact_clause(passage) != _fact_clause(authority):
                return []
        old, new = observed[0], expected[0]
        if _fact_clause(old) != _fact_clause(new):
            return []
        replacements.append((old, new))
    return paragraph_targets(text, replacements, quoted_values=quoted_values, alias_values=alias_values)


async def review_chapter_stages(*, chapter_number, chapter_text, job_id=None, outline=None, canonical_facts=None,
                                prev_chapter_ending="", pov=_DEFAULT_POV, target_words=1500, min_words=None,
                                max_words=None, llm_config=None, verify_llm_config=None, test_scenario=None,
                                max_retries=2, on_event=None, chapter_ai_gate=False, long_memory=False,
                                degrade_on_verify_exhausted=False, store=None, client=None, book_plan=None,
                                recent_chapters=None, rolling_arc_outlines=False, story_ledger=False,
                                extract_missing_facts=None, boundary_state=(), chapter_title=None, reaction_history=None,
                                verify_input_budget=None, repair_input_budget=None, arc_plans=(),
                                raw_llm_config=None, on_usage=None, on_local_ready=None, on_speed=None,
                                allow_surgical_patches=True):
    """Yield verify/review phases. Send 'repair' or advance normally to accept repair."""
    current = chapter_text
    repair_count = 0
    repair_input = None
    repairs = []
    accepted_patches = []
    usage = dict.fromkeys(("promptTokens", "completionTokens", "totalTokens", "cacheHitTokens"), 0)
    facts = canonical_facts or {}
    review_context = build_review_context(
        chapter_number=chapter_number, outline=outline, canonical_facts=facts, book_plan=book_plan,
        long_memory=long_memory, rolling_arc_outlines=rolling_arc_outlines, story_ledger=story_ledger,
        boundary_state=boundary_state, arc_plans=arc_plans,
    )
    context = {
        "chapter_number": chapter_number, "outline": outline, "canonical_facts": facts,
        "prev_chapter_ending": prev_chapter_ending, "pov": pov, "target_words": target_words,
        "chapter_ai_gate": chapter_ai_gate, "book_plan": book_plan, "long_memory": long_memory,
        "rolling_arc_outlines": rolling_arc_outlines, "story_ledger": story_ledger, "boundary_state": boundary_state,
        "review_context": review_context, "arc_plans": arc_plans,
    }
    check_options = {"chapter_number": chapter_number, "canonical_facts": facts, "pov": pov,
                     "min_words": _min_words(min_words, target_words), "title": chapter_title, "book_plan": book_plan}

    maximum = math.floor(target_words * 1.35 + 0.5) if max_words is None else max_words
    attempted = set()
    notified = False
    raw_llm_config = raw_llm_config if raw_llm_config is not None else llm_config
    resolved_verify = verify_llm_config if verify_llm_config is not None else stage_llm_config(
        "chapter_verify", raw_llm_config, role="auxiliary",
    )
    ledger = review_context.get("story_ledger_view", {})

    async def account(stage, reply_usage, duration, model):
        for key in usage:
            usage[key] += (reply_usage or {}).get(key) or 0
        await _notify(on_usage, stage, reply_usage, duration, model)

    def preflight(body):
        return _local_preflight(
            body, facts, chapter_number=chapter_number, pov=pov, minimum=check_options["min_words"], maximum=maximum,
            chapter_title=chapter_title, book_plan=book_plan, chapter_ai_gate=chapter_ai_gate,
            recent_chapters=recent_chapters, reaction_history=reaction_history,
        )

    async def verify(body, local, *, patch_stage=None):
        return await _verify_chapter(
            **context, chapter_text=body, min_words=min_words, max_words=max_words, llm_config=llm_config,
            verify_llm_config=resolved_verify, test_scenario=test_scenario,
            strict_review_result=degrade_on_verify_exhausted, store=store, client=client, recent_chapters=recent_chapters,
            input_budget=verify_input_budget, chapter_title=chapter_title, reaction_history=reaction_history,
            on_usage=account, strict_patch_review=patch_stage == "fact_patch",
            require_remote_pass=patch_stage is not None, preflight=local,
        )

    async def attempt_patch(stage, blockers, targets, previous=None):
        if not targets or not max_retries or not allow_surgical_patches or stage in attempted:
            return None
        attempted.add(stage)
        decision = "invalid_edit"
        try:
            config = stage_llm_config(stage, raw_llm_config, role="fast")
            options = _llm_options(config)
            capability = thinking_capability(config.get("provider"), config.get("model"), config.get("baseUrl"))
            budget = 4096 if capability == "always" or config["thinkingMode"] == "enabled" else 2048
            if test_scenario is not None:
                options["test_scenario"] = test_scenario
            options.update(retries=0, max_retries=0, allow_parallel=True, apply_output_floor=False,
                           retry_empty_response=False, max_tokens=budget)
            request = build_patch_prompt(stage, current, targets, blockers)
            reply = await _review_request(account, stage, options, request, 0.2, store, client)
            if output_was_truncated(reply.get("finishReason")):
                return None
            # Fact targets already contain the only permitted replacement at each byte-exact anchor.
            names = protected_names(book_plan, facts) if stage == "style_patch" else ()
            candidate = apply_edits(
                current, body_hash(current), targets, reply.get("text"), names=names,
                evidence=_evidence_quotes(facts), min_words=check_options["min_words"], max_words=maximum,
            )
            if candidate is None:
                return None
            local = preflight(candidate)
            decision = "local_recheck"
            alias_text = candidate
            if any(target.alias_check is not None for target in targets):
                alias_text = current
                for target in reversed(targets):
                    value = target.alias_check if target.alias_check is not None else target.expected
                    alias_text = alias_text[:target.start] + value + alias_text[target.end:]
            if _blockers(local[0]) or identity_alias_conflicts(alias_text, facts, book_plan, chapter_number=chapter_number):
                return None
            if previous is None and stage == "style_patch":
                await local_ready(candidate)
            decision = "remote_recheck"
            result = await verify(candidate, local, patch_stage=stage)
            if not result["passed"]:
                return None
            if stage == "fact_patch":
                if not valid_extracted_facts(result["factsDelta"]) or story_ledger and not result["factsDelta"]:
                    if extract_missing_facts is None:
                        return None
                    try:
                        result["factsDelta"] = await extract_missing_facts(candidate)
                    except ValueError:
                        decision = "FACT_EXTRACTION_INVALID"
                        return None
                    except RuntimeError as error:
                        if getattr(error, "code", None) != "FACTS_STALE" or _patch_error_propagates(error):
                            raise
                        decision = error.code
                        return None
                if not valid_extracted_facts(result["factsDelta"]):
                    return None
                if story_ledger:
                    assessment = assess_ledger_delta(result["factsDelta"], candidate, ledger, book_plan=book_plan)
                    if assessment["issues"] or any(issue not in previous["issues"] for issue in assessment["warnings"]):
                        return None
                    result["factsDelta"] = assessment["cleanedDelta"]
                if any(issue not in previous["issues"] for issue in result["issues"]):
                    return None
            accepted_patches.append(stage)
            decision = "accepted"
            return candidate, result
        except LLMError as error:
            if _patch_error_propagates(error):
                raise
            decision = error.code
            return None
        finally:
            await _notify(on_speed, stage, decision)

    async def local_ready(body):
        nonlocal notified
        if not notified:
            notified = True
            try:
                await _notify(on_local_ready, body, {"bodyHash": body_hash(body)})
            except Exception:
                logging.getLogger(__name__).warning("第 %s 章投机预写准备失败，继续审校当前章。", chapter_number,
                                                    exc_info=True)

    while True:
        yield {"phase": "verify", "chapter": chapter_number}
        local = preflight(current)
        blockers = _blockers(local[0])

        def stylistic_targets(issues):
            return style_targets(current, issues, recent_chapters=recent_chapters, reaction_history=reaction_history,
                                 chapter_number=chapter_number)

        patched = await attempt_patch("style_patch", blockers, stylistic_targets(blockers)) if blockers else None
        if patched:
            current, verification = patched
            blockers = []
        if not blockers:
            await local_ready(current)
        if not patched:
            verification = await verify(current, local)
        if not verification["passed"] and max_retries:
            blockers = _blockers(verification["issues"])
            patched = await attempt_patch("style_patch", blockers, stylistic_targets(blockers), verification)
            if not patched:
                patched = await attempt_patch(
                    "fact_patch", blockers, _fact_targets(current, blockers, book_plan, ledger, facts), verification,
                )
            if patched:
                current, verification = patched
        if story_ledger and extract_missing_facts and verification["passed"] and not isinstance(verification["factsDelta"], dict):
            delta = await extract_missing_facts(current)
            if not isinstance(delta, dict):
                raise LLMError(f"第{chapter_number}章事实补提未返回 JSON 对象。", code="FACT_EXTRACTION_INVALID",
                               status=502, retryable=True)
            assessment = assess_ledger_delta(delta, current, review_context["story_ledger_view"], book_plan=book_plan)
            conflicts = assessment["issues"]
            verification["factsDelta"] = assessment["cleanedDelta"] if not conflicts else None
            verification["issues"] = list(verification["issues"])
            for issue in [*conflicts, *assessment["warnings"]]:
                if issue not in verification["issues"]:
                    verification["issues"].append(issue)
            if conflicts:
                verification.pop("boundaryChanges", None)
                verification.update(passed=False, summary=f"第{chapter_number}章补提事实时发现余额硬冲突")
        passed = verification["passed"]
        if repair_input is not None:
            entry = {"chapterNumber": chapter_number, "attempt": repair_count, "issues": repair_input,
                     "action": "auto_repair", "resolved": passed}
            repairs.append(entry)
            if job_id and store is not None:
                await asyncio.to_thread(store.append_repair_log, job_id, entry)
            await _notify(on_event, "chapter:repaired", {
                "chapterNumber": chapter_number, "attempt": repair_count, "resolved": passed,
                "remainingIssues": verification["issues"],
            })

        can_repair = not passed and repair_count < max_retries
        exhausted = not passed and repair_count >= max_retries
        can_commit = bool(degrade_on_verify_exhausted and exhausted
                          and can_save_unverified_draft(current, verification, **check_options))
        result = {
            "passed": passed, "canCommitForReview": can_commit, "exceededMaxRetries": exhausted,
            "chapterNumber": chapter_number, "chapterText": current, "verification": verification,
            "aiIssues": verification["aiIssues"], "factsDelta": verification["factsDelta"] if passed else None,
            "repairCount": repair_count, "repairs": list(repairs), "usage": dict(usage),
            **({"surgicalPatches": list(accepted_patches)} if accepted_patches else {}),
        }
        action = yield {"phase": "review", "chapter": chapter_number, "passed": passed, "canRepair": can_repair,
                        "canCommitForReview": can_commit, "result": result}
        if not can_repair or action not in (None, "repair"):
            return
        repair_count += 1
        repair_input = verification["issues"]
        await _notify(on_event, "chapter:repair_started", {
            "chapterNumber": chapter_number, "attempt": repair_count, "maxRetries": max_retries, "issues": repair_input,
        })
        prompt = build_repair_prompt(
            **context, chapter_text=current, issues=repair_input, input_budget=repair_input_budget,
            ai_issues=[] if chapter_ai_gate else [issue for issue in verification["aiIssues"] if issue["priority"] in ("P0", "P1")],
        )
        prompt.pop("budgetMeta", None)
        config = _llm_options(llm_config)
        if test_scenario is not None:
            config["test_scenario"] = test_scenario
        reply = await _review_request(account, "chapter_repair", config, prompt, 0.4, store, client)
        rewritten = normalize_mock_chapter_prose(str(reply.get("text") or "").strip(), chapter_number)
        if not output_was_truncated(reply.get("finishReason")) and len(rewritten.encode("utf-16-le", "surrogatepass")) >= 100:
            current = rewritten


async def verify_and_repair_chapter(*, book_plan=None, **options):
    async with aclosing(review_chapter_stages(book_plan=book_plan, **options)) as stages:
        async for phase in stages:
            if phase["phase"] == "review":
                result = phase["result"]
    return result


async def recheck_downstream_chapters(*, changed_from_chapter, chapters=(), outlines=(), canonical_facts=None,
                                     pov=_DEFAULT_POV, target_words=1500, llm_config=None, test_scenario=None,
                                     store=None, client=None, book_plan=None, long_memory=False, rolling_arc_outlines=False,
                                     story_ledger=False, boundary_history=None, strict_review_result=False):
    chapter_order = lambda entry: _number(entry.get("chapterNumber")) or 0
    changed = _number(changed_from_chapter)
    chapters = tuple(chapters)
    boundary_history = chapters if boundary_history is None else tuple(boundary_history)
    downstream = sorted((chapter for chapter in chapters if chapter_order(chapter) > changed), key=chapter_order)
    if downstream:
        hashes = _fact_body_hashes({"canonicalFacts": canonical_facts})
        stale = sorted({
            row["chapterNumber"] for row in (*chapters, *boundary_history)
            if 0 < chapter_order(row) < chapter_order(downstream[-1])
            and _chapter_fact_view(row, hashes).get("factsStale")
        })
        if stale:
            raise StorageError("请先复核前置章节的事实。", 409, "FACTS_STALE", {"staleChapters": stale})
    by_chapter = {}
    for outline in outlines:
        by_chapter.setdefault(chapter_order(outline), outline)
    affected = []
    for chapter in downstream:
        number = chapter["chapterNumber"]
        boundary_state = collect_boundary_state(boundary_history, before_chapter=number, book_plan=book_plan)
        result = await verify_chapter(
            chapter_number=number, chapter_text=chapter.get("content") or "", outline=by_chapter.get(chapter_order(chapter)),
            canonical_facts=_rollback_facts(canonical_facts, number, book_plan=book_plan),
            pov=pov, target_words=target_words, llm_config=llm_config,
            test_scenario=test_scenario, store=store, client=client, book_plan=book_plan, long_memory=long_memory,
            rolling_arc_outlines=rolling_arc_outlines, story_ledger=story_ledger, boundary_state=boundary_state,
            strict_review_result=strict_review_result,
        )
        if not result["passed"]:
            affected.append({"chapterNumber": number, "issues": result["issues"], "summary": result["summary"]})
    return {"changedFromChapter": changed, "checkedCount": len(downstream), "affectedChapters": affected}
