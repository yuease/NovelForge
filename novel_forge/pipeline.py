"""In-process writing pipeline and the phase protocol used by the workflow driver."""

import asyncio
import math
import json
import os
import random
import re
import unicodedata
import time
from collections import Counter
from contextlib import aclosing
from copy import deepcopy
from datetime import datetime, timedelta, timezone

from .arc_planning import (
    _ACTION_MODIFIERS, _ACTION_REVERSAL, _title_key, arc_entity_names, arc_plan_soft_feedback, arc_rhythm,
    find_theme_collisions, horizon_memory, legacy_outline_placeholder, prior_arc_summaries, theme_collision_evidence,
    saved_arc_plans, validate_arc_plan,
)
from .audit_judge import adjudicate_audit, select_audit_repairs, valid_audit_response
from .book_diagnostics import audit_input_hash, collect_book_diagnostics
from .book_plan import (
    PLAN_VERSION_V2, BookPlanValidationError, collect_boundary_state, is_v2_book_plan, validate_book_plan, volume_for_chapter,
    verified_boundary_changes,
)
from .chapter_style import (
    build_style_cap_warnings, can_save_unverified_draft, normalize_mock_chapter_prose, reaction_counts, run_deterministic_checks,
)
from .chapter_title import clean_retitle, local_retitle, strip_conflicting_number, title_body_conflicts
from .docx_export import DOCX_CONTENT_TYPE, FANQIE_SIZE_LIMIT, build_fanqie_docx, format_fanqie_chapter_title, split_fanqie_paragraphs
from .draft_quality import clean_chapter_draft, normalize_style_bible, strip_draft_headings
from .drift_repair import apply_text_patches, classify_drifts, downstream_light_check, identity_alias_conflicts, quote_span, touches_fact_evidence
from .evaluator import evaluate_book
from .hotspots import HotspotsFeed, select_or_generate_concept
from .ledger_checks import assess_ledger_delta
from .llm import (
    DEFAULT_MAX_TOKENS, LLMError, build_mock_volume_summary, call_llm, model_cooling_down,
    output_was_truncated, protected_output_budget,
)
from .long_memory import drift_ledger, normalize_memory_delta, normalize_volume_summary, story_ledger_view
from .memes import MemeStore
from .prompt_budget import (
    ARC_PROMPT_BUDGET_EXCEEDED, DEFAULT_ARC_INPUT_BUDGET, normalize_budget_profile, normalize_stage_budgets,
    read_arc_input_budget, read_audit_input_budget, read_review_input_budget, resolve_stage_budgets,
)
from .prompts import (
    PROVISIONAL_CHAPTER_NOTICE,
    STYLE_PRESETS,
    build_arc_outlines_prompt,
    build_book_plan_prompt,
    build_chapter_outlines_prompt,
    build_chapter_write_prompt,
    build_drift_patch_prompt,
    build_fact_extraction_prompt,
    build_full_book_audit_prompt,
    build_retitle_prompt,
    build_volume_summary_prompt,
    build_word_count_adjust_prompt,
    extract_relevant_facts,
    read_writing_options as read_prompt_writing_options,
)
from .providers import get_provider_definition, is_masked_api_key, same_endpoint_origin, thinking_capability
from .rate_limits import humanize_wait, is_long_quota, positive_env_int, seconds_until
from .storage import (
    _archive_touches, _canonical_facts, _is_committed, _rollback_facts, arc_archive_request, arc_context_version,
    arc_summary_matches, chapter_version, completion_chapters_valid,
    count_chinese_words, fact_input_versions, public_job, replace_drift_fact_deltas, valid_extracted_facts,
    volume_source_hash,
)
from .surgical_patch import (
    apply_edits, body_hash, build_patch_prompt, exact_span, paragraph_targets,
    protected_names, strict_json,
)
from .text_evidence import locate_quote, normalize_quote
from .thinking_policy import (
    normalize_stage_thinking, resolve_stage_thinking, resolve_writing_thinking, stage_llm_config as _stage_llm_config, writing_profile,
)
from .verifier import (
    _llm_options, _patch_error_propagates, _review_request, parse_json_from_llm,
    review_chapter_stages, verify_and_repair_chapter,
)


_WORD_TARGET_DEFAULT = 2000
_UNTITLED = "未命名小说项目"
_USAGE_KEYS = ("promptTokens", "completionTokens", "totalTokens", "cacheHitTokens")
_HANDOFF_LOSS = re.compile(r"烧毁|焚毁|(?:化为|烧成)灰烬|毁掉|摧毁|烧尽|烧光|失踪|身亡|死亡|死去|"
                           r"遗失|丢失|弄丢|丢了|丢弃|破碎|打碎|被毁|彻底消失|销毁|耗尽|用尽|杀死|被杀|灭失|"
                           r"不复存在|下落不明|丧命|断气|服尽|喝完|吃掉|吞下|碎成|碾碎|没了|损毁")
_HANDOFF_ITEM = re.compile(r"(?:唯一|仅存的?|最后一(?:份|枚|瓶|把|封|件|本|张|个|颗)?|仅剩的?)"
                           r"([^\W\d_]{2,10}?)(?=的|交|到|已|被|彻底|手里|手中|并|$|[^\w])")
_HANDOFF_OBJECT = re.compile(
    r"(?:刚(?:接过|送来|收到|拿到|带回|交付|递过来|交给[^，。；\n]{1,8})的|凭借|依靠)"
    r"([\u3400-\u9fff]{2,16}?)(?=打开|进入|前往|找到|完成|验证|服下|使用|确认|并|$|[^\w])"
)
_HANDOFF_PROP = re.compile(r"解药|药剂|钥匙|密钥|信物|信笺|账本|名单|文书|卷宗|证据|令牌|"
                           r"地图|契约|凭据|药方|口供|信件|印章|解毒剂|密信|玉佩|残页")
_HANDOFF_NOUN = re.compile(rf"{_HANDOFF_PROP.pattern}|药师|人质|证人")
_HANDOFF_REFERENCE = re.compile(r"刚|接过|交给|交到|递给|移交|交付|送到|拿到|手中|手里|服用|"
                                r"凭借|依靠|依赖|带来|带回|接到|据此|打开|使用|承接|"
                                r"可用|服下|饮下|喝下|吞下|取过|取用|递出|转交|交出|拆阅|查阅|出示|验看|用")
_HANDOFF_BOUNDARY = re.compile(r"[。！？!?；;，,：:\n]")
_HANDOFF_AFTERMATH = re.compile(
    r"善后|追悼|哀悼|祭奠|收拾|另(?:寻|找|取|配|制)|重(?:配|制|做)|替代|备用|代替|仿制|复制品|重新(?:配制|制造)"
)
_HANDOFF_REMNANTS = re.compile(r"(?:的)?(?:灰烬|残骸|碎片|残渣|副本|替代品|复制品)")
_HANDOFF_NEGATED = re.compile(
    rf"(?!{_ACTION_REVERSAL})(?:没有|并未|未曾|尚未|还没|还未|并非|不能|不愿|不想|不肯|不敢|不会|不再|"
    r"拒绝|阻止|避免|防止|计划|打算|试图|企图|险些|差点(?:儿)?|未能|没能|从未|绝不|决不|不曾|"
    r"没(?=在|于|从|向|对|给|跟|和|同|把|将|当众|亲自|亲手|偷偷|立刻|马上|再次|继续))"
    rf"{_ACTION_MODIFIERS}"
    r"|(?<![毫绝岂能得无莫不])(?:未|不|没)(?:曾|再|会|能|被|遭|将)?$"
)
_HANDOFF_ANAPHOR = re.compile(
    r"它们?|(?<![尤极与])其(?![他她它余中实次])|此物|该物|那物|这物|这瓶|那瓶|此药|那药|这封|那封|这枚|那枚|整瓶|全部"
)
_HANDOFF_LOCATION = re.compile(r"(?:在|于)[\u3400-\u9fff]+?(?:手中|手里|面前|身边|中|里|下|内|外|旁)")
_HANDOFF_OMITTED_SUBJECT = re.compile(
    rf"(?:\s|{_ACTION_REVERSAL}|随即|随后|彻底|当即|旋即|已经|早已|早就|不知何时|不知不觉[中间]?|"
    r"很快|不久|转眼|当场|立刻|立即|瞬间|渐渐|忽然|突然|便|就|也|竟已?|已然|被|遭)*"
)
_HANDOFF_OBJECT_LEAD = re.compile(r"(?:了|掉|尽|光|\s)*(?:这|那)?[本瓶封枚份]?(?:仅存的?|唯一)?")
_HANDOFF_EVENT_NOUN = (
    r"(?:同时|全?过程|瞬间|刹那|时候|时刻|一刻|之际|前后|之后|以后|当中|途中|"
    r"一幕|画面|现场|举动|行为|事实|结果|消息|经过|景象|场景)"
    r"(?!(?:照片|录像|视频|录音|影像|底片|胶卷|记录|报告|文档|图纸|副本|拷贝|影印件))"
)
_HANDOFF_POSSESSIVE = re.compile(rf"的(?!确|{_HANDOFF_EVENT_NOUN})[\u3400-\u9fff]")
_HANDOFF_ACTION_BOUNDARY = r"后|之后|便|就|才|并|然后|接着|随即|随后"
_HANDOFF_FRONTED_OBJECT = re.compile(
    rf"[把将]((?:(?!{_HANDOFF_ACTION_BOUNDARY}|[收放藏装拿接]好|收起|收下|放下|藏起|揣入怀[中里]|交给|递给|移交).){{1,24}})$"
)
_HANDOFF_POSTPOSED_OBJECT = re.compile(
    rf"(?:了|掉|尽|光)\s*(?!的|(?:之)?前|而后|再也|{_HANDOFF_ACTION_BOUNDARY})[\u3400-\u9fff]{{2,}}"
)


def _outline_fields(chapter):
    return [value for value in (chapter.get("title"), chapter.get("goal"), chapter.get("summary"), chapter.get("hook"),
                                *(chapter.get("keyEvents") or ())) if isinstance(value, str)]


def _handoff_anchors(left, right, entities):
    before, after = "\n".join(_outline_fields(left)), "\n".join(_outline_fields(right))
    unique = {match[1] for match in _HANDOFF_ITEM.finditer(after) if match[1] in before}
    unique_phrases = {match[0] for match in _HANDOFF_ITEM.finditer(after) if match[0] in before}
    objects = set(_HANDOFF_OBJECT.findall(after))
    # Handoffs can name inventories in quotation marks or refer to established characters.
    named = set(entities) | set(re.findall(r"[「“《]([^」”》\n]{2,24})[」”》]", before + "\n" + after))
    shared = {item for item in named | set(_HANDOFF_NOUN.findall(after)) | objects if item in before and item in after}
    explicit = "\n".join(field for field in _outline_fields(right) if _HANDOFF_REFERENCE.search(field))
    required = unique | unique_phrases | {item for item in shared | objects if item in before and item in explicit}
    return {"shared": sorted(shared | unique), "required": sorted(required)}


def _requires_handoff_review(anchors):
    return bool(anchors["required"]) or any(_HANDOFF_PROP.search(item) for item in anchors["shared"])


def _handoff_clauses(chapter):
    fields = (chapter.get("goal"), chapter.get("summary"), *(chapter.get("keyEvents") or ()), chapter.get("hook"))
    return [clause.strip() for field in fields if isinstance(field, str)
            for clause in _HANDOFF_BOUNDARY.split(field) if clause.strip()]


def _handoff_conflicts(left, right, entities):
    before, after = _handoff_clauses(left), _handoff_clauses(right)
    named = set(_handoff_anchors(left, right, entities)["shared"])
    used = set()
    for clause in after:
        if _HANDOFF_AFTERMATH.search(clause):
            continue
        if not any(not _HANDOFF_NEGATED.search(clause[:hit.start()]) for hit in _HANDOFF_REFERENCE.finditer(clause)):
            continue
        used.update(item for item in named if any(not _HANDOFF_REMNANTS.match(clause, hit.end())
                                                  for hit in re.finditer(re.escape(item), clause)))
    if not used:
        return []
    names = "|".join(re.escape(item) for item in sorted(named | set(entities), key=lambda item: (-len(item), item)))
    noun = re.compile(rf"(?:{names}|{_HANDOFF_NOUN.pattern})")
    subjects = re.compile(rf"(?P<noun>{noun.pattern})|(?P<reference>{_HANDOFF_ANAPHOR.pattern})|(?<!其)[他她]们?")
    modifiers = re.compile(rf"(?:在|于|由|被|遭)(?:{subjects.pattern})")
    mentioned, lost = set(), set()
    for clause in before:
        present = {item for item in used if item in clause}
        for loss in _HANDOFF_LOSS.finditer(clause):
            prefix = clause[:loss.start()]
            if _HANDOFF_NEGATED.search(prefix):
                continue
            obj = noun.match(clause, _HANDOFF_OBJECT_LEAD.match(clause, loss.end()).end())
            if obj:
                if obj[0] in present and not _HANDOFF_POSSESSIVE.match(clause, obj.end()):
                    lost.add(obj[0])
                continue
            if fronted := _HANDOFF_FRONTED_OBJECT.search(prefix):
                phrase = fronted[1]
                objects = list(noun.finditer(phrase))
                references = list(_HANDOFF_ANAPHOR.finditer(phrase))
                if objects or references:
                    targets = {hit[0] for hit in objects
                               if hit[0] in present and not _HANDOFF_POSSESSIVE.match(phrase, hit.end())}
                    if targets:
                        lost.update(targets)
                    elif any(not _HANDOFF_POSSESSIVE.match(phrase, hit.end()) for hit in references):
                        lost.update(mentioned)
                    continue
            if _HANDOFF_POSTPOSED_OBJECT.match(clause, loss.end()):
                continue
            # Location phrases can contain a named character without changing
            # the subject. Outside them, the nearest explicit subject wins.
            subject_prefix = modifiers.sub(" ", _HANDOFF_LOCATION.sub(" ", prefix))
            subjects_in_prefix = [match for match in subjects.finditer(subject_prefix) if match.lastgroup != "reference"]
            subject = subjects_in_prefix[-1] if subjects_in_prefix else None
            if subject is None:
                if not present and (any(not _HANDOFF_POSSESSIVE.match(subject_prefix, hit.end())
                                        for hit in _HANDOFF_ANAPHOR.finditer(subject_prefix))
                                    or _HANDOFF_OMITTED_SUBJECT.fullmatch(subject_prefix)):
                    lost.update(mentioned)
            elif subject[0] in present and not _HANDOFF_POSSESSIVE.match(subject_prefix, subject.end()):
                lost.add(subject[0])
        if present:
            mentioned = present
    return sorted(lost)


def _adjacent_handoff_error(batch, adjacent, entities):
    merged = {**adjacent, **{row["chapterNumber"]: row for row in batch}}
    edges = sorted({left for row in batch for left in (row["chapterNumber"] - 1, row["chapterNumber"])})
    for left in edges:
        if left in merged and left + 1 in merged:
            if items := _handoff_conflicts(merged[left], merged[left + 1], entities):
                return f"第 {left} 章已毁损或丧失{'、'.join(items)}，第 {left + 1} 章仍需要交接使用。"
    return ""


_MAX_AUTO_RESUMES = 15
_SHORT_RATE_CODES = {"HTTP_429", "SIWC_RATE_LIMIT"}
_TRANSIENT_ERRORS = {
    *_SHORT_RATE_CODES, "TIMEOUT", "HTTP_503", "HTTP_502", "HTTP_504", "NETWORK_ERROR", "EMPTY_RESPONSE",
    "ECONNRESET", "ETIMEDOUT", "UND_ERR_CONNECT_TIMEOUT",
}
_MANUAL_RESUME = {"QUOTA_EXCEEDED", "SIWC_USAGE_LIMIT", "QUOTA_SUSPECTED", "CIRCUIT_OPEN",
                  "AUDIT_SOURCE_CHANGED", "AUDIT_RESPONSE_INVALID", "FACT_EXTRACTION_INVALID", "OUTPUT_TRUNCATED",
                  "FACTS_STALE", "FACTS_CONTEXT_CHANGED",
                  "OPENAI_RATE_LIMIT", "OUTLINE_PARSE_FAILED",
                  "ARC_SUMMARY_INVALID", "ARC_SOURCE_CHANGED", "CONTENT_BLOCKED", "BOOK_PLAN_INVALID", ARC_PROMPT_BUDGET_EXCEEDED}
_COMEDY = re.compile(r"吐槽|搞笑|反差|打脸|震惊|直播|吃瓜|反转|嘴替|荒诞|尴尬|发疯")
_PLACEHOLDERS = re.compile(r"【待补充|\[TODO\]|TBD|placeholder", re.I)
_MARKDOWN_HEADING = re.compile(r"^#{1,6}\s*")


def read_writing_options(job=None):
    budgets = resolve_stage_budgets(job)
    return {
        **read_prompt_writing_options(job),
        "input_budget": budgets["chapter"],
        "arc_input_budget": budgets["arc"],
        "verify_input_budget": budgets["verify"],
        "repair_input_budget": budgets["repair"],
        "audit_input_budget": budgets["audit"],
    }


def _arc_archive_model(story_ledger):
    return os.environ.get("NOVEL_FORGE_ARC_REVIEW_MODEL", "").strip() if story_ledger else ""


def _handoff_review_config(config, fast):
    stage = "outline_handoff_verify"
    auxiliary = _stage_llm_config(stage, config, role="auxiliary")
    if auxiliary.get("model") == fast.get("model") and config.get("model") and config["model"] != fast.get("model"):
        return _stage_llm_config(stage, config)
    return auxiliary


def quota_resume_config(job, error):
    config = _dict(job.get("llmConfig"))
    stage = error.get("stage")
    if stage == "outline_handoff_verify":
        return _handoff_review_config(config, _stage_llm_config("outline_patch", config, role="fast"))
    if stage == "word_adjust":
        role = error.get("connectionRole")
        if role not in ("fast", "auxiliary"):
            return None
    elif stage in {"style_patch", "fact_patch", "seam_patch", "outline_patch", "chapter_retitle"}:
        role = "fast"
    elif stage in {"chapter_verify", "fact_extraction", "arc_archive",
                   "volume_archive", "drift_patch"}:
        role = "auxiliary"
    elif stage in {"topic_selection", "book_plan", "chapter_outlines", "chapter_writing", "chapter_repair", "full_audit"}:
        role = "primary"
    else:
        return None
    effective = _stage_llm_config(stage, config, role=role)
    if stage == "arc_archive" and (override := _arc_archive_model(read_writing_options(job)["story_ledger"])):
        effective["model"] = override
    return effective


def _quota_error_fields(error, stage):
    fields = getattr(error, "connection_metadata", None)
    if not fields:
        return {}
    role = getattr(error, "connection_role", None)
    return {**fields, "stage": getattr(error, "call_stage", None) or stage,
            **({"connectionRole": role} if role else {})}


class PipelineError(RuntimeError):
    def __init__(self, message, code, status=409):
        super().__init__(message)
        self.code = code
        self.status = status


def _now(after_ms=0):
    stamp = datetime.now(timezone.utc) + timedelta(milliseconds=after_ms)
    return stamp.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _is_manual_resume_code(code, error_obj=None):
    if isinstance(error_obj, dict):
        return code in _MANUAL_RESUME or error_obj.get("resumePolicy") == "manual"
    return code in _MANUAL_RESUME or is_long_quota(error_obj) or getattr(error_obj, "no_replay", False)


def quota_message(error, current, *, suspected=False):
    if suspected:
        return "当前断点连续触发限流，可能已达到用量上限。请等待额度恢复，或切换模型后手动继续。"
    wait = humanize_wait(seconds_until(getattr(error, "retry_at", None)))
    config = _dict(current.get("llmConfig"))
    model = getattr(error, "model", None) or config.get("model")
    subject = f"模型 {model}" if model else "当前模型"
    if wait:
        return f"{subject}的用量额度已受限，预计 {wait.removeprefix('约 ')}后恢复。请等待恢复或切换模型后手动继续。"
    if getattr(error, "quota_kind", None) == "billing":
        return f"{subject}的计费额度已用尽。请检查余额或切换模型后手动继续。"
    return f"{subject}的用量额度已受限。请等待额度恢复，或切换模型后手动继续。"


def _number(value, default=0):
    try:
        number = float(value)
        if math.isfinite(number):
            return int(number) if number.is_integer() else number
    except (TypeError, ValueError, OverflowError):
        pass
    return default


def _dict(value):
    return value if isinstance(value, dict) else {}


def _list(value):
    return value if isinstance(value, list) else []


def _round(number):
    return math.floor(number + 0.5)


def _elapsed(start):
    return max(1, _round((time.monotonic() - start) * 1000))


def _chapter_number(chapter):
    return _number(chapter.get("chapterNumber"))


def _word_count(chapter):
    saved_count = _number(chapter.get("wordCount"), None)
    return saved_count if saved_count is not None else count_chinese_words(chapter.get("content") or "")


def _utf16_length(text):
    return len(text.encode("utf-16-le", "surrogatepass")) // 2


def _excerpt(text, units, *, tail=False):
    raw = str(text or "").encode("utf-16-le", "surrogatepass")
    return (raw[-2 * units:] if tail else raw[:2 * units]).decode("utf-16-le", errors="ignore")


def _summary(outline, chapter_text):
    clean = re.sub(r"\s+", " ", str(chapter_text or "")).strip()
    head = _excerpt(clean, 90)
    tail = " ... " + _excerpt(clean, 70, tail=True) if _utf16_length(clean) > 180 else ""
    base = str(_dict(outline).get("summary") or "").strip()
    return f"{base} [正文节选: {head}{tail}]".strip()


def _drift_repair_enabled():
    return os.environ.get("NOVEL_FORGE_DRIFT_REPAIR", "1").strip() != "0"


def _new_hard_conflicts(before, after):
    def keys(issues):
        return Counter(tuple(issue.get(field) for field in ("type", "rule", "chapter", "message", "scope", "alias", "character", "quote"))
                       for issue in issues if issue.get("severity") == "error")

    return bool(keys(after) - keys(before))


def _plan_audit_evidence(plan, chapters):
    if not is_v2_book_plan(plan):
        return []
    locks = _dict(plan.get("canonLocks"))
    terms = {
        "identityAliases": {row["alias"] for row in locks.get("identityAliases", [])},
        "assetSets": {term for row in locks.get("assetSets", []) for term in (row["name"], *row["members"])},
        "boundaries": {row["subject"] for row in locks.get("boundaries", [])},
    }
    patterns = {key: re.compile("|".join(re.escape(term) for term in sorted(values, key=lambda term: (-len(term), term))))
                for key, values in terms.items() if values}
    matches = {}
    for chapter in chapters:
        number = chapter["chapterNumber"]
        body = chapter.get("content") or ""
        if not (volume := volume_for_chapter(plan, number)):
            continue
        verification = _dict(chapter.get("verification"))
        changes = []
        if verification.get("passed") is True and chapter.get("status") != "needs_review":
            changes = verified_boundary_changes(verification.get("boundaryChanges"), book_plan=plan, chapter_text=body)
        for category, pattern in patterns.items():
            if category == "boundaries" and changes:
                quote = changes[0]["quote"]
            elif hit := pattern.search(body):
                start = max(0, hit.start() - 40)
                quote = body[start:start + 120].strip()
            else:
                continue
            snippet = {"volume": volume["volume"], "category": category, "chapter": number, "quote": quote}
            pair = matches.setdefault((volume["volume"], category), [])
            if len(pair) < 2:
                pair.append(snippet)
            else:
                pair[1] = snippet
    return [snippet for pair in matches.values() for snippet in pair]


def _safe_job(job):
    return public_job(deepcopy(job)) if job is not None else None


async def _write(method, *args, **kwargs):
    """Keep a cancelled run registered until any transaction already in flight settles."""
    task = asyncio.create_task(asyncio.to_thread(method, *args, **kwargs))
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def _audit_json_reply(request, code, message):
    try:
        reply = await request
    except LLMError as error:
        if error.code not in ("EMPTY_RESPONSE", "OUTPUT_TRUNCATED") and not output_was_truncated(error.finish_reason):
            raise
        raise LLMError(message, code=code, status=502, retryable=True) from error
    raw = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
    if not isinstance(raw, dict):
        raise LLMError(message, code=code, status=502, retryable=True)
    return raw


def review_action(event):
    if event.get("passed") or event.get("canCommitForReview"):
        return "commit"
    return "repair" if event.get("canRepair") else "reject"


def _is_finale(chapter_number, total):
    count = 3 if total >= 6 else 2 if total >= 4 else 1
    return 0 < chapter_number <= total and chapter_number > total - count


def compute_dynamic_chapter_target(job, written_words, remaining_chapters, *, chapter_number=None):
    base = _number(job.get("wordsPerChapter")) or _WORD_TARGET_DEFAULT
    chapters = _number(job.get("totalChapters"))
    total = _number(job.get("targetWords")) or base * chapters
    if remaining_chapters <= 0:
        return base
    number = chapters - remaining_chapters + 1 if chapter_number is None else chapter_number
    floor = base if _is_finale(number, chapters) else _round(base * 0.85)
    ideal = _round(max(300, total - written_words) / remaining_chapters)
    return min(_round(base * 1.5), max(300, floor, ideal))


def _meme_title(sample):
    title = _dict(sample).get("title")
    return " ".join(unicodedata.normalize("NFKC", title).split()).casefold() if isinstance(title, str) else ""


def _saved_outlines(job):
    saved = {}
    for value in _list(job.get("outlines")):
        entry = _dict(value)
        number = _chapter_number(entry)
        if type(number) is int and 1 <= number <= job["totalChapters"]:
            saved.setdefault(number, entry)
    return saved


def _display_title(chapter):
    return _MARKDOWN_HEADING.sub("", str(chapter.get("title") or f"第{chapter['chapterNumber']}章")).strip()


def _recent_titles(chapters, number):
    preceding = sorted((chapter for chapter in chapters if chapter["chapterNumber"] < number), key=_chapter_number)
    return [chapter["title"] for chapter in preceding[-12:] if chapter.get("title")]


def strip_leading_chapter_heading(content="", chapter_title="", chapter_number=None):
    text = str(content or "")
    lines = text.replace("\r\n", "\n").split("\n")
    first = next((index for index, line in enumerate(lines) if line.strip()), len(lines))
    if first == len(lines):
        return ""
    line = lines[first].strip()
    clean = _MARKDOWN_HEADING.sub("", line).strip()
    title = _MARKDOWN_HEADING.sub("", str(chapter_title or "")).strip()
    markdown = re.match(r"^#{1,6}\s*第\s*[0-9一二三四五六七八九十百千万]+\s*章(?:\s|$|[：:\-—])", line)
    chapter = re.escape(str(_number(chapter_number)))
    numbered = chapter_number is not None and _utf16_length(clean) <= 40 and re.match(
        rf"^(?:#{{1,6}}\s*)?第\s*{chapter}\s*章(?:\s|$|[：:\-—])", line,
    )
    return "\n".join(lines[first + 1:]).strip() if (title and clean == title) or markdown or numbered else text.strip()


def _export(job, chapters, output_format):
    title = job.get("title") or "未命名小说"
    kind = str(output_format or "txt").lower()
    imported_count = _number(job.get("importedChapterCount"))
    if kind in ("docx", "fanqie", "fanqie-docx"):
        entries = []
        for index, chapter in enumerate(sorted(chapters, key=_chapter_number), 1):
            number = max(1, math.floor(_chapter_number(chapter) or index))
            heading = format_fanqie_chapter_title(chapter.get("title"), number)
            body = chapter.get("content") or ""
            if number > imported_count:
                body = strip_leading_chapter_heading(body, chapter.get("title") or heading, number)
                body = strip_leading_chapter_heading(body, heading, number)
            entries.append({"heading": heading, "paragraphs": split_fanqie_paragraphs(body)})
        content = build_fanqie_docx(entries)
        return {"filename": f"{title}-番茄投稿.docx", "contentType": DOCX_CONTENT_TYPE, "content": content,
                "sizeBytes": len(content), "exceedsFanqieLimit": len(content) > FANQIE_SIZE_LIMIT}
    logline = _dict(job.get("bookPlan")).get("logline") or job.get("premise") or ""
    genre, pov, words = job.get("genre", ""), job.get("pov", ""), job.get("totalWords", 0)
    if kind == "md":
        lines = [f"# {title}", "", f"- **题材**：{genre}", f"- **叙事视角**：{pov}",
                 f"- **章节数**：{len(chapters)} / {job.get('totalChapters', 0)}", f"- **总字数**：{words}",
                 "", f"> {logline}", "", "---", ""]
    else:
        lines = [f"《{title}》", f"题材：{genre} | 视角：{pov} | 总字数：{words}", f"简介：{logline}", "=" * 40, ""]
    for chapter in chapters:
        heading = _display_title(chapter)
        body = (chapter.get("content") or "").strip("\n")
        if chapter["chapterNumber"] > imported_count:
            body = strip_leading_chapter_heading(body, heading, chapter["chapterNumber"])
        lines.extend([f"## {heading}" if kind == "md" else heading, "", body, ""])
        if kind != "md":
            lines.extend(["-" * 30, ""])
    suffix, mime = ("md", "markdown") if kind == "md" else ("txt", "plain")
    return {"filename": f"{title}.{suffix}", "contentType": f"text/{mime}; charset=utf-8", "content": "\n".join(lines)}


def _patched_connection(existing, patch, saved):
    provider = str(patch.get("provider") or existing.get("provider") or "deepseek").strip().lower()
    changed = provider != existing.get("provider")
    key = patch.get("apiKey")
    real_key = isinstance(key, str) and bool(key.strip()) and not is_masked_api_key(key)
    url = patch.get("baseUrl")
    has_url = isinstance(url, str)
    saved_mode = patch.get("useSavedConnection") is True or (
        patch.get("useSavedConnection") is not False and existing.get("useSavedConnection") is True
        and not changed and not real_key and not has_url
    )
    saved_url = saved.get("baseUrl") or ""
    if saved_mode:
        base = saved_url
    elif changed or has_url:
        base = (url.strip() if has_url else "") or saved_url
    else:
        base = existing.get("baseUrl") or saved_url
    updates = {**existing, "provider": provider, "baseUrl": base}
    if saved_mode:
        updates["useSavedConnection"] = True
        updates.pop("apiKey", None)
    else:
        updates.pop("useSavedConnection", None)
        if real_key:
            updates["apiKey"] = key.strip()
        elif not changed and same_endpoint_origin(base, existing.get("baseUrl")) and existing.get("apiKey"):
            updates["apiKey"] = existing["apiKey"]
        elif same_endpoint_origin(base, saved_url) and saved.get("apiKey"):
            updates["apiKey"] = saved["apiKey"]
        else:
            updates.pop("apiKey", None)
    model = patch.get("model")
    updates["model"] = (model.strip() if isinstance(model, str) else "") or (
        existing.get("model") if not changed else None
    ) or saved.get("model") or ""
    for field in ("lightModel", "fastModel"):
        value = patch.get(field)
        if isinstance(value, str) and value.strip():
            updates[field] = value.strip()
        elif changed or field in patch:
            updates.pop(field, None)
    requested = patch.get("thinkingMode")
    if requested in ("enabled", "disabled", "auto"):
        updates.update(thinkingMode=requested, thinkingModeSource="auto" if requested == "auto" else "user")
    elif "thinkingMode" not in existing:
        updates.update(thinkingMode="disabled", thinkingModeSource="default")
    if "budgetProfile" in patch:
        profile = normalize_budget_profile(patch.get("budgetProfile"))
        if profile:
            updates["budgetProfile"] = profile
        else:
            updates.pop("budgetProfile", None)
    if "stageBudgets" in patch:
        budgets = normalize_stage_budgets(patch.get("stageBudgets"))
        if budgets:
            updates["stageBudgets"] = budgets
        else:
            updates.pop("stageBudgets", None)
    if "stageThinking" in patch:
        stage_thinking = normalize_stage_thinking(patch.get("stageThinking"))
        if stage_thinking:
            updates["stageThinking"] = stage_thinking
        else:
            updates.pop("stageThinking", None)
    for key, low, high, default in (("timeoutMs", 1000, math.inf, 300_000), ("maxRetries", 0, 20, 5)):
        number = _number(patch.get(key), None)
        updates[key] = (max(low, min(high, math.floor(number))) if number is not None
                        else _number(existing.get(key), default))
    return updates


def _legacy_continuations(plan, total):
    """Read the continuation-only stub persisted by older versions for a book without a plan."""
    if not isinstance(plan, dict) or set(plan) != {"volumes", "continuationNotes"}:
        return []
    pending = []
    for volume in _list(plan["volumes"]):
        span = _list(_dict(volume).get("chapters"))
        if (len(span) != 2 or not all(type(n) is int for n in span) or not 1 < span[0] <= span[1]
                or pending and pending[-1]["total"] + 1 != span[0]):
            return []
        label = f"[第{span[0]}-{span[1]}章续写方向] "
        direction = next((note[len(label):] for note in _list(plan["continuationNotes"])
                          if isinstance(note, str) and note.startswith(label)), "")
        pending.append({"previous": span[0] - 1, "total": span[1], "direction": direction,
                        "finalize_book": "终局完结篇" in str(volume.get("title") or "")})
    return pending if pending and pending[-1]["total"] == total else []


def _append_continuation(old_plan, *, previous, total, direction, finalize_book):
    volumes = _list(old_plan.get("volumes"))
    v2 = is_v2_book_plan(old_plan)
    if v2 and len(volumes) >= 24:
        raise PipelineError("全书总纲已达24卷，无法追加新卷。", "BOOK_PLAN_VOLUME_LIMIT")
    notes = _list(old_plan.get("continuationNotes"))
    title = "终局完结篇" if finalize_book else "续章新篇"
    escalation = {}
    if v2:
        previous_ladder = _dict(volumes[-1].get("escalation")) if volumes else {}
        previous_tactics = _list(previous_ladder.get("retiredTactics"))
        cost = "关键承诺落空，主角将失去现有盟友的支持"
        if previous_ladder.get("costAtRisk") == cost:
            cost = "若处置失败，主角将失去继续调查的资格"
        escalation = {"escalation": {
            "pressure": " ".join(direction.split())[:64] or "旧冲突的后果引来新的对手与阻力",
            "costAtRisk": cost,
            "retiredTactics": previous_tactics or [
                {"tactic": "照搬前卷破局方案", "whyFails": "对手已掌握前卷公开的破局手段并作出防备"},
            ],
            "stageTransition": None,
        }}
    return {**old_plan, "volumes": [*volumes, {
        "volume": len(volumes) + 1, "title": f"第{len(volumes) + 1}卷 {title}", "chapters": [previous + 1, total],
        "summary": (direction[:240] if v2 else direction) or f"承接前{previous}章剧情与未回收伏笔继续推进主线冲突",
        **escalation,
    }], "continuationNotes": [*notes, *([f"[第{previous + 1}-{total}章续写方向] {direction}"] if direction else [])]}


def _chapter_write_inputs(number, job, plan, outline, facts, committed, reaction_cache, options, arcs,
                          samples, used_samples, config, write_config, *, provisional_previous=False):
    total = int(job["totalChapters"])
    rolling, story_ledger = options["rolling_arc_outlines"], options["story_ledger"]
    meme_level = job.get("memeLevel") or "none"
    recent = [committed[n] for n in sorted(committed) if n < number][-5:]
    recent_chapters = [
        committed.get(n, {}).get("content") or "" for n in range(max(1, number - 3), number)
    ] if options["chapter_ai_gate"] else None
    prev = (recent[-1].get("content") or "") if recent else ""
    summaries = [{"chapterNumber": ch["chapterNumber"], "summary": ch.get("summary") or "",
                  "needsReview": ch.get("status") == "needs_review"} for ch in recent]
    context = " ".join(str(item or "") for item in (
        outline.get("title"), outline.get("summary"), *_list(outline.get("keyEvents")), _excerpt(prev, 300, tail=True),
    ))
    relevant = None if rolling or options["long_memory"] else extract_relevant_facts(
        facts, context_text=context, current_chapter=number, story_ledger=story_ledger,
    )
    running_words = sum(_word_count(row) for row in committed.values())
    remaining = total - len(committed)
    target = compute_dynamic_chapter_target(job, running_words, remaining, chapter_number=number)
    finale = _is_finale(number, total)
    pov = job.get("pov") or "第三人称限知"
    style_key = job.get("stylePreset") or job.get("style")
    style = job.get("styleGuide") or STYLE_PRESETS.get(style_key, STYLE_PRESETS["番茄爽文"])
    sample = None
    if number <= 3 or number % 3 == 0 or _COMEDY.search(f"{context} {outline.get('goal') or ''}"):
        sample = next((entry for entry in samples if _meme_title(entry) not in used_samples), None)
    boundary_state = collect_boundary_state(committed.values(), before_chapter=number, book_plan=plan)
    prompt = build_chapter_write_prompt(
        book_plan=plan, outline=outline, prev_chapter_ending=prev, recent_summaries=summaries,
        canonical_facts=facts, relevant_facts=relevant, input_budget=options["input_budget"],
        draft_quality=options["draft_quality"], long_memory=options["long_memory"], pov=pov,
        chapter_ai_gate=options["chapter_ai_gate"],
        rolling_arc_outlines=rolling, story_ledger=story_ledger,
        target_words=target, total_chapters=total, style_guide=style, meme_level=meme_level,
        meme_samples=[sample] if sample is not None else [], boundary_state=boundary_state, arc_plans=arcs,
        provisional_previous=provisional_previous,
        style_cap_warnings=build_style_cap_warnings(
            recent_chapters=recent_chapters or (), reaction_history=reaction_cache,
            chapter_number=number, ai_gate=options["chapter_ai_gate"],
        ),
    )
    meme_title = _meme_title(sample) if sample and any(
        line.startswith(f"- 【{sample['title']}】") for line in prompt["system"].splitlines()
    ) else None
    budget = None
    if write_config["thinkingMode"] == "enabled":
        base_budget = int(_number(_llm_options(config).get("max_tokens"), DEFAULT_MAX_TOKENS)) or DEFAULT_MAX_TOKENS
        budget = protected_output_budget(base_budget, max(base_budget, 16_384))
    return {"prompt": prompt, "budget": budget, "target": target, "pov": pov, "finale": finale,
            "memeTitle": meme_title, "previous": prev, "recent": recent_chapters, "boundary": boundary_state,
            "writeConfig": write_config}


def _overlap_fact_state(facts):
    state = {key: value for key, value in facts.items() if key != "factHistory" and value}
    state["factHistory"] = [(row["chapter"], row["delta"]) for row in facts.get("factHistory", ())
                            if any(_dict(row.get("delta")).values())]
    return state


def _overlap_eligible(job, number, committed, outlines, arcs, facts, options):
    enabled = os.environ.get("NOVEL_FORGE_PIPELINE_OVERLAP", "1").strip().lower() not in {"0", "false", "off"}
    try:
        minimum = max(0, int(os.environ.get("NOVEL_FORGE_PIPELINE_OVERLAP_MIN_CHAPTERS", "10")))
    except ValueError:
        minimum = 10
    next_outline = outlines.get(number + 1)
    if (not enabled or number >= job["totalChapters"] or not next_outline
            or legacy_outline_placeholder(next_outline, number + 1)
            or set(committed) != set(range(1, number)) or any(arc["endChapter"] == number for arc in arcs)
            or options["long_memory"] and number % 10 == 0
            or any(_dict(row.get("driftRepair")).get("state") == "pending" for row in facts.get("arcSummaries") or ())):
        return False
    model_chapters = [row for row in committed.values()
                      if row["chapterNumber"] > _number(job.get("importedChapterCount")) and not row.get("authorEdited")
                      and not _dict(row.get("verification")).get("rewrittenAfterReview")]
    recent = sorted(model_chapters, key=_chapter_number)[-10:]
    repairs = sum(bool(_dict(row.get("verification")).get("initialWholeChapterRepairs", row.get("repairCount")))
                  for row in recent)
    return len(recent) >= minimum and (not recent or repairs * 10 < len(recent) * 3)


def _seam_replacements(old_inputs, new_inputs, draft):
    if old_inputs["prompt"]["system"] != new_inputs["prompt"]["system"]:
        return []
    before, after = old_inputs["previous"], new_inputs["previous"]
    lines = lambda body: re.findall(r"[^。！？\r\n]+[。！？]?", body)
    old_lines, new_lines = lines(before), lines(after)
    if len(old_lines) != len(new_lines):
        return []
    pairs = [(old, new) for old, new in zip(old_lines, new_lines) if old != new]
    if not 1 <= len(pairs) <= 2:
        return []
    projected = old_inputs["prompt"]["prompt"]
    punctuation = str.maketrans({",": "，", ";": "；", ":": "："})
    for old, new in pairs:
        if (len(old) > 90 or len(new) > 90 or len(old) < 4 or not exact_span(before, old)
                or not exact_span(draft, old) or not exact_span(projected, old)
                or old not in before[-400:] or new not in after[-400:]
                or old.translate(punctuation) != new.translate(punctuation)):
            return []
        projected = projected.replace(old, new, 1)
    return pairs if projected == new_inputs["prompt"]["prompt"] else []


class PipelineRuntime:
    def __init__(self, store, hotspots_feed=None, meme_store=None, client=None):
        self.store = store
        self.hotspots_feed = hotspots_feed if hotspots_feed is not None else HotspotsFeed(store.directory, client=client)
        self.meme_store = meme_store if meme_store is not None else MemeStore(store.directory, client=client)
        self.client = client
        self._active = {}
        self._locks = {}
        self._subscribers = {}
        self.runner = self._consume
        self._closing = False

    async def _job(self, job_id):
        job = await asyncio.to_thread(self.store.get_job_record, job_id)
        if job is None:
            raise PipelineError("找不到作品。", "JOB_NOT_FOUND", 404)
        return job

    def _lock(self, job_id):
        return self._locks.setdefault(job_id, asyncio.Lock())

    def _publish(self, job_id, event, **fields):
        if "job" in fields:
            fields["job"] = _safe_job(fields["job"])
        payload = {"jobId": job_id, "event": event, "ts": _now(), **fields}
        for queue in self._subscribers.get(job_id, ()):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(payload)

    async def subscribe_job_events(self, job_id, *, max_pending=128, include_snapshot=True):
        queue = asyncio.Queue(maxsize=max(1, max_pending))
        listeners = self._subscribers.setdefault(job_id, set())
        listeners.add(queue)
        try:
            if include_snapshot:
                yield {"jobId": job_id, "event": "snapshot", "ts": _now(), "job": _safe_job(await self._job(job_id))}
            while True:
                yield deepcopy(await queue.get())
        finally:
            listeners.discard(queue)
            if not listeners:
                self._subscribers.pop(job_id, None)

    async def _log(self, job_id, level, stage, message, meta=None):
        entry = await _write(self.store.append_job_log, job_id,
                             {"level": level, "stage": stage, "message": message, "meta": meta})
        if entry is not None:
            self._publish(job_id, "job:log", log=entry)

    async def _update(self, job_id, patch):
        return await _write(self.store.update_job, job_id, patch)

    async def _checkpoint(self, job_id, stage, **fields):
        return await _write(self.store.save_checkpoint, job_id, {"stage": stage, **fields})

    def is_job_running(self, job_id):
        task = self._active.get(job_id)
        return task is not None and not task.done()

    async def _consume(self, job_id):
        async with aclosing(self.run_pipeline(job_id)) as stages:
            phase = await anext(stages)
            while True:
                try:
                    phase = await stages.asend(review_action(phase) if phase["phase"] == "review" else None)
                except StopAsyncIteration:
                    return

    async def _launch(self, job):
        if self._closing:
            raise PipelineError("工作台正在关闭。", "SERVICE_STOPPING", 503)
        job_id = job["id"]
        if self.is_job_running(job_id) or job.get("status") == "completed":
            return _safe_job(job)
        try:
            running = await self._update(job_id, {"status": "running", "error": None, "autoRetryState": None})
        except asyncio.CancelledError:
            # _write has settled and the per-job launch lock still excludes another launcher.
            restore = {field: job.get(field) for field in ("status", "error", "autoRetryState")}
            if restore["status"] == "running":
                restore["status"] = "interrupted"
            await self._update(job_id, lambda saved: restore if saved.get("status") == "running" else {})
            raise
        task = asyncio.create_task(self.runner(job_id), name=f"write:{job_id}")
        self._active[job_id] = task

        def finished(done):
            if self._active.get(job_id) is done:
                self._active.pop(job_id, None)
            if not done.cancelled():
                done.exception()

        task.add_done_callback(finished)
        return _safe_job(running)

    async def start_job(self, job_id):
        async with self._lock(job_id):
            return await self._launch(await self._job(job_id))

    async def wait_for_job(self, job_id):
        task = self._active.get(job_id)
        if task is not None:
            try:
                await asyncio.shield(task)
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling() or not task.cancelled():
                    raise
                # Pause owns the state change after the writer has stopped.
                async with self._lock(job_id):
                    return _safe_job(await self._job(job_id))
        return _safe_job(await self._job(job_id))

    async def pause_job(self, job_id):
        async with self._lock(job_id):
            task = self._active.get(job_id)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            job = await self._job(job_id)
            if job.get("status") not in ("completed", "paused"):
                job = await self._update(job_id, {"status": "paused", "autoRetryState": None})
                await self._log(job_id, "info", job.get("stage"), "任务已由用户暂停，断点已保存")
                job = await self._job(job_id)
                self._publish(job_id, "job:paused", job=job)
            return _safe_job(job)

    async def _patch_llm(self, job, patch):
        provider = str(patch.get("provider") or _dict(job.get("llmConfig")).get("provider") or "deepseek").strip().lower()
        if get_provider_definition(provider) is None:
            raise PipelineError("不支持此模型供应商。", "UNSUPPORTED_PROVIDER", 400)
        stored = await asyncio.to_thread(self.store.get_provider_config, provider)
        config = _patched_connection(_dict(job.get("llmConfig")), patch, stored)
        updates = {"llmConfig": config}
        if type(patch.get("autoResumeOnRateLimit")) is bool:
            updates["autoResumeOnRateLimit"] = patch["autoResumeOnRateLimit"]
        changed = await self._update(job["id"], updates)
        await self._log(job["id"], "info", job.get("stage") or "config",
                        f"⚙️ 模型配置已更新: provider={provider}, model={config.get('model') or '(默认)'}")
        return changed

    async def update_job_llm_config(self, job_id, llm_patch=None):
        async with self._lock(job_id):
            return _safe_job(await self._patch_llm(await self._job(job_id), _dict(llm_patch)))

    async def resume_job(self, job_id, *, llm_config=None):
        async with self._lock(job_id):
            job = await self._job(job_id)
            if job.get("status") == "completed":
                return _safe_job(job)
            previous = self._active.get(job_id)
            if previous is not None and not previous.done():
                if job.get("status") not in ("paused", "interrupted", "failed"):
                    return _safe_job(job)
                # The terminal status can be visible before LangGraph finishes its last checkpoint.
                await asyncio.shield(asyncio.gather(previous, return_exceptions=True))
                job = await self._job(job_id)
                if job.get("status") == "completed":
                    return _safe_job(job)
            if llm_config is not None:
                job = await self._patch_llm(job, _dict(llm_config))
            return await self._launch(job)

    async def extend_job(self, job_id, *, add_chapters=None, add_words=None, target_total_words=None,
                         direction="", finalize_book=False, meme_level=None, meme_source_mode=None, llm_config=None):
        async with self._lock(job_id):
            if self.is_job_running(job_id):
                raise PipelineError("任务正在运行中，请等待当前阶段完成或先暂停后再续写", "JOB_RUNNING")
            job = await self._job(job_id)
            previous = int(_number(job.get("totalChapters")))
            actual = _number(job.get("totalWords"))
            target = _number(job.get("targetWords"))
            base = _number(job.get("wordsPerChapter")) or _round((target or 20000) / max(1, previous)) or _WORD_TARGET_DEFAULT
            requested = _number(target_total_words)
            baseline = actual or target
            if requested > baseline:
                total_words = requested
                added = int(_number(add_chapters)) or _round((requested - baseline) / max(800, base))
            else:
                added = int(_number(add_chapters)) or 10
                total_words = max(target, actual) + (max(500, _number(add_words)) if add_words else max(1, min(300, added)) * base)
            added = max(1, min(300, added))
            total = previous + added
            direction = str(direction or "").strip()
            old_plan = _dict(job.get("bookPlan"))
            pending = _list(job.get("pendingContinuations")) or _legacy_continuations(old_plan, previous)
            if len(pending) >= 23:
                raise PipelineError("须为原稿总纲保留至少一卷，待续卷数不能超过23卷。", "BOOK_PLAN_VOLUME_LIMIT")
            intent = {"previous": previous, "total": total, "direction": direction, "finalize_book": bool(finalize_book)}
            plan = _append_continuation(old_plan, **intent) if old_plan and not pending else None
            stage = "chapter_outlines" if plan else "book_plan"
            if llm_config is not None:
                await self._patch_llm(job, _dict(llm_config))
            checkpoint = {"stage": stage, "nextOutlineChapter": previous + 1, "nextChapter": previous + 1,
                          "completedChapter": _number(job.get("completedChapters")), "savedAt": _now()}
            if draft := _dict(job.get("checkpoint")).get("driftRepairDraft"):
                checkpoint["driftRepairDraft"] = draft
            patch = {
                "stage": stage, "totalChapters": total, "targetWords": total_words, "bookPlan": plan,
                "pendingContinuations": [] if plan else [*pending, intent],
                "continuationBaseWords": None if plan else job.get("continuationBaseWords") or target,
                "continuationDirection": direction or job.get("continuationDirection") or "", "extendedFromChapter": previous,
                "finalizeBook": bool(finalize_book), "auditGate": None, "auditReport": None, "error": None, "checkpoint": checkpoint,
                "status": "paused",
            }
            if meme_level:
                patch["memeLevel"] = meme_level
            if meme_source_mode:
                patch["memeSourceMode"] = meme_source_mode
            next_job = await self._update(job_id, patch)
            await self._log(job_id, "info", stage, f"发起续写：追加第 {previous + 1}~{total} 章（新目标总字数 {total_words} 字）")
            return await self._launch(next_job)

    async def recover_interrupted_jobs(self, *, auto_resume=True):
        recovered = []
        for listed in await asyncio.to_thread(self.store.list_jobs):
            job_id = listed["id"]
            if listed.get("status") not in ("running", "interrupted"):
                continue
            async with self._lock(job_id):
                job = await self._job(job_id)
                if self.is_job_running(job_id) or job.get("status") not in ("running", "interrupted"):
                    continue
                updated = await self._update(job_id, {"status": "interrupted", "autoRetryState": None})
                recovered.append(_safe_job(updated))
                stage = _dict(updated.get("checkpoint")).get("stage") or updated.get("stage")
                await self._log(job_id, "warn", updated.get("stage"), f"检测到服务重启前的未完成任务，从断点恢复（stage={stage}）")
                saved_error = _dict(updated.get("error"))
                if auto_resume and not _is_manual_resume_code(saved_error.get("code"), saved_error):
                    await self._launch(updated)
        return recovered

    async def close(self):
        self._closing = True
        running = tuple(self._active.items())
        for _, task in running:
            task.cancel()
        await asyncio.gather(*(task for _, task in running), return_exceptions=True)
        for job_id, _ in running:
            await self._update(job_id, lambda job: {"status": "interrupted", "autoRetryState": None}
                               if job.get("status") == "running" else {})

    async def export_novel(self, job_id, format="txt"):
        detail = await asyncio.to_thread(self.store.job_detail, job_id)
        if detail is None:
            raise PipelineError("找不到作品。", "JOB_NOT_FOUND", 404)
        return await asyncio.to_thread(_export, detail["job"], detail["chapters"], format)

    async def _record_usage(self, job_id, stage, usage, duration_ms, retries=0, model=None):
        usage = _dict(usage)
        increments = {key: _number(usage.get(key)) for key in _USAGE_KEYS}

        def add_usage(prior):
            return {key: _number(_dict(prior).get(key)) + increments[key] for key in _USAGE_KEYS}

        def patch(job):
            stats = _dict(job.get("stageStats"))
            prior = _dict(stats.get(stage))
            stage_stats = {
                **add_usage(prior), "calls": _number(prior.get("calls")) + 1,
                "retries": _number(prior.get("retries")) + retries,
                "durationMs": _number(prior.get("durationMs")) + _round(duration_ms),
            }
            by_model = _dict(job.get("tokenUsageByModel"))
            stage_models = _dict(prior.get("byModel"))
            if model and any(increments.values()):
                by_model = {**by_model, model: add_usage(by_model.get(model))}
                stage_models = {**stage_models, model: add_usage(stage_models.get(model))}
            if stage_models or "byModel" in prior:
                stage_stats["byModel"] = stage_models
            return {"tokenUsage": add_usage(job.get("tokenUsage")), "tokenUsageByModel": by_model,
                    "stageStats": {**stats, stage: stage_stats}}

        await self._update(job_id, patch)

    async def _speed_metric(self, job_id, stage, outcome):
        def patch(job):
            metrics = _dict(job.get("speedMetrics"))
            counts = _dict(metrics.get(stage))
            return {"speedMetrics": {**metrics, stage: {**counts, outcome: _number(counts.get(outcome)) + 1}}}

        await self._update(job_id, patch)

    async def _request_llm(self, job_id, stage, effective, prompt, temperature, *, max_tokens=None, on_attempt=None,
                           connection_defaults=None):
        options = {**_llm_options(effective), "allow_parallel": True}
        if connection_defaults is not None:
            options["connection_defaults"] = connection_defaults
        options.pop("on_attempt", None)
        if stage in ("chapter_retitle", "outline_patch", "outline_handoff_verify", "seam_patch"):
            options.update(retries=0, apply_output_floor=False, retry_empty_response=False)
        if max_tokens is not None:
            options["max_tokens"] = max_tokens
        try:
            return await call_llm(
                **options, **prompt, temperature=temperature,
                cache_key=f"nf-write-{job_id}-{stage}"[:64],
                store=self.store, client=self.client, on_attempt=on_attempt,
            )
        except LLMError as error:
            error.call_stage = stage
            error.connection_role = effective.get("_connectionRole")
            raise

    async def _llm(self, job_id, stage, config, prompt, temperature, *, max_tokens=None, retries=0):
        effective = config if stage in ("chapter_writing", "word_adjust") else _stage_llm_config(
            stage, config, role="fast" if stage == "chapter_retitle" else "primary",
        )
        charges = []
        started = time.monotonic()
        try:
            reply = await self._request_llm(job_id, stage, effective, prompt, temperature, max_tokens=max_tokens,
                                            on_attempt=lambda *charge: charges.append(charge))
            if not charges:
                charges.append((reply.get("usage"), reply.get("durationMs", _elapsed(started)),
                                reply.get("model") or effective.get("model") or effective.get("provider")))
            return reply
        finally:
            for index, (usage, duration, model) in enumerate(charges):
                await self._record_usage(job_id, stage, usage, duration, retries if index == 0 else 1, model)

    async def _set_stage(self, job_id, stage, progress=None):
        patch = {"stage": stage}
        if progress is not None:
            patch["progress"] = progress
        job = await self._update(job_id, patch)
        self._publish(job_id, "job:stage", stage=stage, progress=job.get("progress", 0))
        return job

    async def _boundary_interrupt(self, job_id, scenario, stage):
        if not isinstance(scenario, dict) or scenario.get("interruptAtStage") != stage:
            return
        key = f"interrupt_{stage}"
        if _dict(scenario.get("_triggered")).get(key):
            return
        updated = {**scenario, "_triggered": {**_dict(scenario.get("_triggered")), key: True}}
        await self._update(job_id, {"testScenario": updated})
        raise LLMError(f"Simulated interruption at stage {stage}", code="TIMEOUT", status=408, retryable=True)

    async def _failed(self, job_id, job_stage, code, message, *, status="failed", retryable=True, fields=None,
                      chapter_inputs=None, **error_fields):
        error = {"code": code, "message": message, "retryable": retryable, **error_fields}
        patch = {"status": status, "stage": job_stage, "error": error, "autoRetryState": None, **(fields or {})}
        if chapter_inputs is None:
            await self._update(job_id, patch)
        else:
            number, generation, versions = chapter_inputs
            if not await _write(self.store.record_chapter_rejection, job_id, number, patch,
                                expected_facts_generation=generation, expected_input_versions=versions):
                raise self._context_changed(number)
        await self._log(job_id, "error", job_stage, message, {"chapterNumber": error_fields["chapterNumber"]}
                        if error_fields.get("chapterNumber") else None)
        self._publish(job_id, "job:error", job=await self._job(job_id), error=error)

    async def run_pipeline(self, job_id):
        """Advance by awaiting the next phase, or send the action chosen at review."""
        yield {"phase": "prepare"}
        progress_key, retry_count, rate_streak = None, 0, 0
        streak_limit = positive_env_int("NOVEL_FORGE_RATE_STREAK_LIMIT", 4)
        thinking_warnings = set()
        while True:
            try:
                async with aclosing(self._run_once(job_id, thinking_warnings=thinking_warnings)) as stages:
                    phase = await anext(stages)
                    while True:
                        action = yield phase
                        phase = await stages.asend(action)
            except StopAsyncIteration:
                return
            except asyncio.CancelledError:
                raise
            except Exception as error:
                current = await self._job(job_id)
                checkpoint = _dict(current.get("checkpoint"))
                key = (current.get("stage"), checkpoint.get("nextChapter"), _number(current.get("completedChapters")))
                if key != progress_key:
                    retry_count = rate_streak = 0
                retry_count += 1
                progress_key = key
                code = getattr(error, "code", "PIPELINE_ERROR")
                if code == "FACTS_CONTEXT_CHANGED" and retry_count <= 3:
                    yield {"phase": "retry"}
                    continue
                if code in ("ABORTED", "JOB_PAUSED"):
                    paused = await self._update(job_id, {"status": "paused", "autoRetryState": None})
                    self._publish(job_id, "job:paused", job=paused)
                    return
                long_quota = is_long_quota(error)
                rate_streak = rate_streak + 1 if code in _SHORT_RATE_CODES and not long_quota else 0
                if rate_streak >= streak_limit:
                    code = "QUOTA_SUSPECTED"
                    long_quota = True
                stage = current.get("stage") or "init"
                connection = _quota_error_fields(error, stage)
                chapter_number = getattr(error, "chapter_number", None)
                if chapter_number is None and stage == "chapter_writing":
                    chapter_number = checkpoint.get("nextChapter")
                if long_quota:
                    config = _dict(current.get("llmConfig"))
                    suspected = code == "QUOTA_SUSPECTED"
                    retry_at = None if suspected else getattr(error, "retry_at", None)
                    await self._failed(
                        job_id, stage, code, quota_message(error, current, suspected=suspected),
                        status="interrupted", retryable=True,
                        chapterNumber=chapter_number, resumePolicy="manual", quotaScope="long",
                        quotaKind="unknown" if suspected else getattr(error, "quota_kind", None) or "usage",
                        resetSource=getattr(error, "reset_source", None) or "none",
                        **{"provider": getattr(error, "provider", None) or config.get("provider"),
                           "model": getattr(error, "model", None) or config.get("model"), **connection},
                        **({"retryAt": retry_at} if (seconds_until(retry_at) or 0) > 0 else {}),
                    )
                    return
                if not self._can_auto_retry(current, error, code, retry_count):
                    retry_at = getattr(error, "retry_at", None) or getattr(error, "circuit_retry_at", None)
                    if retry_at is None and connection and (delay := getattr(error, "retry_after_ms", None)):
                        retry_at = _now(delay)
                    output_budget = getattr(error, "request_max_tokens", None)
                    manual = _is_manual_resume_code(code, error)
                    retryable = manual or code in _TRANSIENT_ERRORS or bool(getattr(error, "retryable", False))
                    await self._failed(
                        job_id, stage, code, f"{error}", status="interrupted" if retryable else "failed", retryable=retryable,
                        chapterNumber=chapter_number,
                        **connection,
                        **({"resumePolicy": "manual"} if manual else {}),
                        **({"retryAt": retry_at} if retry_at else {}),
                        **({"outputBudget": output_budget, "finishReason": getattr(error, "finish_reason", None)}
                           if output_budget else {}),
                    )
                    return
                yield {"phase": "retry"}
                await self._cooldown(job_id, current, error, code, retry_count)

    @staticmethod
    def _can_auto_retry(job, error, code, attempts):
        return (
            not _is_manual_resume_code(code, error) and attempts <= _MAX_AUTO_RESUMES and not job.get("testScenario")
            and not getattr(error, "circuit_retry_at", None)
            and (code in _TRANSIENT_ERRORS or getattr(error, "retryable", False))
            and job.get("autoResumeOnRateLimit") is not False
            and (_dict(job.get("llmConfig")).get("provider") != "mock" or job.get("autoResumeOnRateLimit") is True)
        )

    async def _cooldown(self, job_id, job, error, code, attempt):
        steps = (45_000, 75_000, 120_000, 180_000, 240_000, 300_000) if code in _SHORT_RATE_CODES else (
            15_000, 30_000, 60_000, 120_000, 180_000,
        )
        configured = _number(job.get("autoResumeCooldownMs"))
        hint_ms = _number(getattr(error, "retry_after_ms", None), None)
        source = "schedule"
        if configured > 0:
            delay = configured
        elif hint_ms is not None and 0 <= hint_ms <= 300_000:
            jitter = min(5_000, max(500, int(hint_ms * 0.1)))
            delay = min(300_000, max(5_000, int(hint_ms) + jitter))
            source = "server"
        else:
            delay = steps[min(attempt - 1, len(steps) - 1)] + random.randrange(4000)
        state = {"waiting": True, "code": code, "message": str(error)[:160], "attempt": attempt,
                 "maxAttempts": _MAX_AUTO_RESUMES, "cooldownMs": delay, "resumeAt": _now(delay),
                 "retryAfterSource": source}
        stage = job.get("stage") or "chapter_writing"
        state.update(_quota_error_fields(error, stage))
        await self._update(job_id, {"status": "running", "error": None, "autoRetryState": state})
        await self._log(job_id, "warn", stage,
                        f"触发限流/网络波动（{code}），保留已完成断点，自动冷却 {max(1, _round(delay / 1000))} 秒后继续创作")
        self._publish(job_id, "job:progress", stage=stage, progress=job.get("progress"), autoRetryState=state)
        await asyncio.sleep(delay / 1000)
        await self._update(job_id, {"autoRetryState": None})
        await self._log(job_id, "info", stage, "自动冷却完成，正在从断点继续创作")

    async def _topic(self, job, config):
        if job.get("topicPackage") is not None:
            return job
        job_id = job["id"]
        charges = []
        config = {**_stage_llm_config("topic_selection", config), "allowParallel": True,
                  "onAttempt": lambda *charge: charges.append(charge)}
        await self._set_stage(job_id, "topic_selection", 2)
        await self._log(job_id, "info", "topic_selection", "正在锁定选题立项方案...")
        try:
            package = await select_or_generate_concept(
                premise=job.get("premise") or "", title="" if job.get("title") == _UNTITLED else job.get("title") or "",
                genre=job.get("genre") or "都市爽文", pov=job.get("pov") or "第三人称限知", llm_config=config,
                prefer_freeform=bool(job.get("preferFreeform")), meme_level=job.get("memeLevel") or "none",
                meme_source_mode=job.get("memeSourceMode") or "active_only", feed=self.hotspots_feed, meme_store=self.meme_store,
                store=self.store, client=self.client,
            )
        finally:
            for usage, duration, model in charges:
                await self._record_usage(job_id, "topic_selection", usage, duration, model=model)
        package = {**package, "lockedAt": package.get("lockedAt") or _now()}
        job = await self._update(job_id, {
            "title": (package.get("title") or _UNTITLED) if job.get("title") == _UNTITLED else job.get("title"),
            "premise": job.get("premise") or package.get("premise") or "", "topicPackage": package,
            "inspirationMode": package.get("inspirationMode") or "user_premise", "progress": 4,
        })
        await self._checkpoint(job_id, "topic_locked", nextChapter=1, completedChapter=0)
        await self._log(job_id, "info", "topic_selection", f"选题已锁定（模式：{job['inspirationMode']}）：《{job['title']}》")
        self._publish(job_id, "job:progress", stage="topic_selection", progress=4, topicPackage=package,
                      inspirationMode=job["inspirationMode"])
        await self._boundary_interrupt(job_id, config.get("testScenario"), "topic_locked")
        return job

    async def _book_plan(self, job, config, meme_level, meme_samples, draft_quality, *, rolling_arc_outlines=False,
                         options=None):
        pending = _list(job.get("pendingContinuations")) or _legacy_continuations(job.get("bookPlan"), job["totalChapters"])
        baseline_limit = 24 - len(pending)
        if baseline_limit < 1:
            raise PipelineError("须为原稿总纲保留至少一卷，待续卷数不能超过23卷。", "BOOK_PLAN_VOLUME_LIMIT")
        if job.get("bookPlan") and not pending:
            return job
        job_id = job["id"]
        await self._set_stage(job_id, "book_plan", 5)
        await self._log(job_id, "info", "book_plan", "开始生成全书总纲 (BookPlan)...")
        total = pending[0]["previous"] if pending else job["totalChapters"]
        prompt = build_book_plan_prompt(
            title=job.get("title") or "", premise=job.get("premise") or "", genre=job.get("genre") or "都市爽文",
            pov=job.get("pov") or "第三人称限知", target_words=(job.get("continuationBaseWords") if pending else None) or job["targetWords"], total_chapters=total,
            hotspot_context=job.get("hotspotContext"), topic_package=job.get("topicPackage"), meme_level=meme_level,
            meme_samples=meme_samples, draft_quality=draft_quality, rolling_arc_outlines=rolling_arc_outlines,
            plan_version=PLAN_VERSION_V2,
        )
        if pending:
            prompt["prompt"] += f"\n原稿总纲最多{baseline_limit}卷，为后续{len(pending)}卷预留名额。"
            existing = await asyncio.to_thread(self.store.get_chapters, job_id, end_chapter=total)
            committed = [row for row in existing if _is_committed(row)]
            # Sample across the whole manuscript, including the ending, within a bounded input.
            samples = [committed[i * (len(committed) - 1) // 23] for i in range(24)] if len(committed) > 24 else committed
            evidence = "\n".join(f"第{row['chapterNumber']}章 {row['title']}："
                                 f"{(row.get('summary') or row['content'])[:180]}" for row in samples)
            if evidence:
                prompt["prompt"] += f"\n请依据以下已有章节建立原稿总纲，保留已写事件与人物。\n{evidence}"
        feedback = ""
        for attempt in range(2):
            request = prompt if not feedback else {**prompt, "prompt": (
                f"{prompt['prompt']}\n上次总纲校验：{feedback}。请逐项纠正并完整重发 JSON。"
            )}
            try:
                try:
                    reply = await self._llm(job_id, "book_plan", config, request, 0.7, retries=attempt)
                    truncated = output_was_truncated(reply.get("finishReason"))
                except LLMError as error:
                    if error.code == "EMPTY_RESPONSE" and not output_was_truncated(error.finish_reason):
                        raise BookPlanValidationError(["bookPlan: 响应为空，须返回完整 JSON"]) from error
                    if error.code != "OUTPUT_TRUNCATED" and not output_was_truncated(error.finish_reason):
                        raise
                    truncated = True
                if truncated:
                    raise BookPlanValidationError(["bookPlan: 输出被截断，压缩措辞并返回完整 JSON"])
                plan, warnings, ladder_issues = validate_book_plan(
                    parse_json_from_llm(reply.get("text")), total_chapters=total, rolling_arc_outlines=rolling_arc_outlines,
                )
                if len(plan["volumes"]) > baseline_limit:
                    raise BookPlanValidationError([f"volumes: 原稿总纲最多{baseline_limit}卷，请合并分卷"])
            except BookPlanValidationError as error:
                feedback = str(error)
                await self._log(job_id, "warn", "book_plan", f"第{attempt + 1}次总纲校验未通过：{feedback}")
                continue
            for warning in warnings:
                await self._log(job_id, "warn", "book_plan", warning)
            if ladder_issues:
                feedback = "；".join(ladder_issues)
                if not attempt:
                    await self._log(job_id, "warn", "book_plan", f"分卷阶梯待补齐：{feedback}")
                    continue
                plan["volumeLadderStatus"] = "partial"
                await self._log(job_id, "warn", "book_plan", f"分卷阶梯仍有缺项，已保存为 partial：{feedback}")
            else:
                plan.pop("volumeLadderStatus", None)
            plan.pop("degraded", None)
            break
        else:
            if os.environ.get("NOVEL_FORGE_BOOK_PLAN_DEGRADED_OK") != "1":
                raise LLMError(f"全书总纲未通过校验：{feedback}", code="BOOK_PLAN_INVALID", status=502, retryable=True)
            plan, _, _ = validate_book_plan({
                "title": job.get("title") or _UNTITLED, "genre": job.get("genre"), "pov": job.get("pov"),
                "logline": job.get("premise") or "主角应对核心冲突",
                "worldview": {"setting": job.get("premise") or "按选题梗概铺设舞台"},
                "mainCharacters": [{"name": "主角", "role": "主角"}],
                "volumes": [{"volume": 1, "title": "第一卷", "chapters": [1, total], "summary": "承接选题推进主线"}],
            }, total_chapters=total)
            plan.update(degraded=True, volumeLadderStatus="partial")
            await self._log(job_id, "warn", "book_plan", "已启用总纲降级开关，保存临时总纲。")
        for intent in pending:
            plan = _append_continuation(plan, **intent)
        if draft_quality and "styleBible" in plan:
            style = normalize_style_bible(plan["styleBible"])
            if style is None:
                plan.pop("styleBible")
            else:
                plan["styleBible"] = style
        options = read_writing_options(job) if options is None else options
        if options["input_budget"] is not None:
            try:
                build_chapter_write_prompt(
                    book_plan=plan, outline={"chapterNumber": 1}, total_chapters=total,
                    input_budget=options["input_budget"], draft_quality=draft_quality,
                    long_memory=options["long_memory"], chapter_ai_gate=options["chapter_ai_gate"],
                    rolling_arc_outlines=rolling_arc_outlines, story_ledger=options["story_ledger"],
                    pov=job.get("pov") or "第三人称限知", target_words=job["wordsPerChapter"],
                    style_guide=job.get("styleGuide") or STYLE_PRESETS["番茄爽文"],
                )
            except LLMError as error:
                if error.code != "CHAPTER_PROMPT_BUDGET_EXCEEDED":
                    raise
                await self._log(job_id, "warn", "book_plan", f"第1章空上下文预算检查：{error}")
        title = (plan.get("title") or _UNTITLED) if job.get("title") == _UNTITLED else job.get("title")
        job = await self._update(job_id, {"bookPlan": plan, "title": title, "progress": 10,
                                          "pendingContinuations": [], "continuationBaseWords": None})
        await self._checkpoint(job_id, "chapter_outlines", nextOutlineChapter=1)
        await self._log(job_id, "info", "book_plan", f"全书总纲生成完成：《{title}》")
        self._publish(job_id, "job:progress", stage="book_plan", progress=10, bookPlan=plan)
        return job

    async def _outlines(self, job, config, *, through=None):
        job_id = job["id"]
        snapshot = await self._clean_fact_snapshot(job_id, before_chapter=1)
        total = int(snapshot["job"]["totalChapters"])

        def existing(detail):
            committed = {_chapter_number(chapter) for chapter in detail["chapters"] if _is_committed(chapter)}
            return {n: row for n, row in _saved_outlines(detail["job"]).items()
                    if n in committed or not legacy_outline_placeholder(row, n)}

        saved = existing(snapshot)

        def missing_numbers():
            return [number for number in range(1, total + 1) if number not in saved]

        def missing_ranges(numbers):
            if not numbers:
                return
            start = end = numbers[0]
            for number in numbers[1:]:
                if number != end + 1 or number - start >= 5:
                    yield start, end
                    start = number
                end = number
            yield start, end

        missing = [n for n in missing_numbers() if through is None or n <= through]
        if not missing:
            return saved
        await self._set_stage(job_id, "chapter_outlines", 12 if through is None else None)
        message = f"开始生成 {total} 章连续章纲..." if through is None else f"补齐历史章纲缺口（至第 {through} 章）。"
        await self._log(job_id, "info", "chapter_outlines", message)
        async def fill(start, end):
            nonlocal saved
            detail = await self._clean_fact_snapshot(job_id, before_chapter=start)
            current = detail["job"]
            if total != current["totalChapters"]:
                raise self._context_changed(start)
            saved = existing(detail)
            if all(n in saved for n in range(start, end + 1)):
                return
            plan = current["bookPlan"]
            facts = extract_relevant_facts(_rollback_facts(current.get("canonicalFacts"), start, book_plan=plan)) if start > 1 else None
            history = detail["chapters"]
            prompt = build_chapter_outlines_prompt(
                book_plan=plan, start_chapter=start, end_chapter=end, total_chapters=total,
                existing_outlines=[saved[n] for n in sorted(saved) if n < start], target_words_per_chapter=current["wordsPerChapter"],
                topic_package=current.get("topicPackage"), relevant_facts=facts,
                continuation_direction=current.get("continuationDirection") or "", finalize_book=bool(current.get("finalizeBook")),
                boundary_state=collect_boundary_state(history, before_chapter=start, book_plan=plan),
            )
            reply = await self._llm(job_id, "chapter_outlines", config, prompt, 0.6)
            decoded = parse_json_from_llm(reply.get("text"), [])
            batch = decoded if isinstance(decoded, list) else _list(_dict(decoded).get("chapters")) or _list(_dict(decoded).get("outlines"))
            for entry in batch:
                entry = _dict(entry)
                number = _chapter_number(entry)
                title, summary = entry.get("title"), entry.get("summary")
                has_story = (isinstance(summary, str) and summary.strip()) or any(
                    isinstance(event, str) and event.strip() for event in _list(entry.get("keyEvents"))
                )
                if (type(number) is int and start <= number <= end and isinstance(title, str)
                        and title.strip() and has_story and not legacy_outline_placeholder(entry, number)):
                    saved.setdefault(number, {**entry, "chapterNumber": number})
            pending = missing_numbers()
            checkpoint = await _write(self.store.save_checkpoint, job_id, {
                "stage": "chapter_outlines", "nextOutlineChapter": pending[0] if pending else total + 1,
            }, outlines=[saved[n] for n in sorted(saved)], facts_before=start,
                expected_facts_generation=current["factsGeneration"], expected_input_versions=fact_input_versions(history, start))
            if checkpoint is None:
                raise self._context_changed(start)

        for start, end in missing_ranges(missing):
            await fill(start, end)
            remaining = [number for number in range(start, end + 1) if number not in saved]
            for first, last in missing_ranges(remaining):
                await fill(first, last)
            remaining = [number for number in remaining if number not in saved]
            if remaining:
                chapters = "、".join(map(str, remaining))
                raise LLMError(f"第 {chapters} 章缺少可用章纲。已保存有效章纲，可从断点补齐缺章。",
                               code="OUTLINE_PARSE_FAILED", status=502, retryable=True)
        if through is not None:
            return saved
        await self._update(job_id, {"progress": 15})
        chapters = await asyncio.to_thread(self.store.get_chapters, job_id)
        committed = {_chapter_number(chapter) for chapter in chapters if _is_committed(chapter)}
        next_missing = next((number for number in range(1, total + 1) if number not in committed), total + 1)
        await self._checkpoint(job_id, "chapter_writing", nextChapter=next_missing, completedChapter=next_missing - 1)
        await self._log(job_id, "info", "chapter_outlines", f"全部 {len(saved)} 章章纲生成完成")
        self._publish(job_id, "job:progress", stage="chapter_outlines", progress=15)
        return saved

    async def _plan_arc(self, job, arcs, outlines, start, config, archive_config, *, story_ledger=False,
                        long_memory=False, arc_input_budget=DEFAULT_ARC_INPUT_BUDGET, committed=None):
        job_id, total = job["id"], job["totalChapters"]
        checkpoint = {"stage": "chapter_outlines", "nextChapter": start, "nextOutlineChapter": start,
                      "completedChapter": start - 1}
        await self._checkpoint(job_id, **checkpoint)
        await self.ensure_facts_current(job_id, before_chapter=start)
        repaired = await self._refresh_arc_archives(job_id, arcs, start, archive_config,
                                                   story_ledger=story_ledger, book_plan=job.get("bookPlan"),
                                                   committed=committed, outlines=outlines)
        snapshot = await self._fresh_arc_snapshot(job_id, start, archive_config, story_ledger=story_ledger,
                                                  repaired=repaired)
        preceding = [row for row in snapshot["chapters"] if row["chapterNumber"] < start and _is_committed(row)]
        if long_memory:
            await self._catch_up_volumes(job_id, start - 1, {row["chapterNumber"]: row for row in preceding}, archive_config)
            snapshot = await self._fresh_arc_snapshot(job_id, start, archive_config, story_ledger=story_ledger,
                                                      repaired=repaired)
            preceding = [row for row in snapshot["chapters"] if row["chapterNumber"] < start and _is_committed(row)]
        job = snapshot["job"]
        if total != job["totalChapters"]:
            raise self._context_changed(start)
        plan = job["bookPlan"]
        current_arcs, current_outlines = saved_arc_plans(job), _saved_outlines(job)
        await self._set_stage(job_id, "chapter_outlines")
        boundary_state = collect_boundary_state(preceding, before_chapter=start, book_plan=plan)
        facts = _canonical_facts(snapshot["job"].get("canonicalFacts"))
        source = arc_context_version(facts, preceding, start, boundary_state=boundary_state)
        archives = prior_arc_summaries(facts, start)
        available = {(row.get("arc"), row["startChapter"], row["endChapter"]) for row in archives}
        if any((arc["arcIndex"], arc["startChapter"], arc["endChapter"]) not in available
               for arc in current_arcs if arc["endChapter"] < start):
            raise LLMError("已有单元的正文在规划前发生变化，请从断点重新归档。",
                           code="ARC_SOURCE_CHANGED", status=409, retryable=True)
        arc_index = max([0, *(arc["arcIndex"] for arc in current_arcs),
                         *(row["arc"] for row in archives if type(row.get("arc")) is int)]) + 1
        prior_arcs = [arc for arc in current_arcs if arc["endChapter"] < start][-2:]
        title_floor = prior_arcs[0]["startChapter"] if prior_arcs else max(1, start - 12)
        committed_titles = {row["chapterNumber"]: row.get("title") for row in preceding}
        titles = [title for n in range(title_floor, start)
                  if (title := committed_titles.get(n) or current_outlines.get(n, {}).get("title"))]
        rhythm = arc_rhythm(current_arcs, archives, start_chapter=start, total_chapters=total)
        horizon = horizon_memory(facts, current_arcs, start)
        themes = horizon.get("themeEvidence", horizon["themes"])
        entities = arc_entity_names(plan, facts, archives)
        validation = dict(arc_index=arc_index, start_chapter=start, total_chapters=total, recent_titles=titles,
                          allowed_lengths=rhythm["allowedLengths"], soft=False)
        await self._log(job_id, "info", "chapter_outlines", f"从第 {start} 章规划第 {arc_index} 剧情单元。")
        error = ""
        for attempt in range(2):
            request = build_arc_outlines_prompt(
                book_plan=plan, canonical_facts=facts, start_chapter=start, total_chapters=total,
                arc_index=arc_index, preceding_chapters=preceding[-5:], recent_titles=titles,
                continuation_direction=job.get("continuationDirection") or "", finalize_book=bool(job.get("finalizeBook")),
                story_ledger=story_ledger, boundary_state=boundary_state, arc_plans=current_arcs, input_budget=arc_input_budget,
                rhythm=rhythm, retry_note=error,
            )
            reply = await self._llm(job_id, "chapter_outlines", config, request, 0.6, retries=attempt)
            try:
                arc, batch = validate_arc_plan(parse_json_from_llm(reply.get("text")), **validation)
                candidate = {**arc, "chapters": batch}
                feedback = arc_plan_soft_feedback(candidate, rhythm=rhythm)
                collisions = [hit for hit in theme_collision_evidence(candidate, themes, entities=entities)
                              if hit["confidence"] == "strong"]
                adjacent = {n: current_outlines[n] for n in (start - 1, arc["endChapter"] + 1) if n in current_outlines}
                if preceding and preceding[-1]["chapterNumber"] == start - 1:
                    chapter = preceding[-1]
                    adjacent[start - 1] = {
                        **adjacent.get(start - 1, {}), "chapterNumber": start - 1, "summary": chapter.get("summary"),
                        "hook": _excerpt(chapter.get("content") or "", 800, tail=True),
                    }
                if collisions and not feedback and not attempt and all(hit["chapterNumber"] is not None for hit in collisions):
                    fixed = await self._replace_arc_chapters(
                        job_id, config, arc, batch, collisions, validation, horizon, entities, adjacent=adjacent,
                    )
                    if fixed is not None:
                        batch, collisions = fixed, []
                if collisions:
                    raise ValueError("；".join(find_theme_collisions(candidate, themes, entities=entities)))
                if handoff_error := _adjacent_handoff_error(batch, adjacent, entities):
                    raise ValueError(handoff_error)
                if feedback and not attempt:
                    raise ValueError(feedback)
            except ValueError as issue:
                error = str(issue)
                await self._log(job_id, "warn", "chapter_outlines", f"第 {start} 章单元章纲第 {attempt + 1} 次校验未通过：{error}")
                continue
            if attempt and feedback:
                await self._log(job_id, "warn", "chapter_outlines", f"第 {start} 章单元章纲重试后保留，仍需留意：{feedback}")
            next_outline = arc["endChapter"] + 1
            saved = await _write(self.store.save_arc_plan, job_id, arc, batch, total=total, expected_context=source,
                                 expected_facts_generation=job["factsGeneration"],
                                 expected_input_versions=fact_input_versions(snapshot["chapters"], start),
                                 checkpoint={**checkpoint, "stage": "chapter_writing", "nextOutlineChapter": next_outline})
            if not saved:
                raise LLMError("规划期间已提交正文或单元边界发生变化，请从断点继续。",
                               code="ARC_SOURCE_CHANGED", status=409, retryable=True)
            arcs[:] = [*current_arcs, arc]
            outlines.clear()
            outlines.update(current_outlines)
            outlines.update((row["chapterNumber"], row) for row in batch)
            await self._log(job_id, "info", "chapter_outlines", f"已锁定第 {start}–{arc['endChapter']} 章单元「{arc['arcTitle']}」。")
            return repaired
        raise LLMError(f"第 {start} 章起的单元章纲未通过校验：{error} 已保存断点，可继续补齐。",
                       code="OUTLINE_PARSE_FAILED", status=502, retryable=True)

    async def _replace_arc_chapters(self, job_id, config, arc, batch, collisions, validation, horizon, entities, *,
                                    adjacent=None):
        numbers = {row["chapterNumber"] for row in collisions
                   if row["confidence"] == "strong" and row["chapterNumber"] is not None}
        if not 1 <= len(numbers) <= 2 or any(row["chapterNumber"] is None for row in collisions):
            return None
        nearby = [row for row in batch if any(abs(row["chapterNumber"] - number) <= 1 for number in numbers)]
        original = {**(adjacent or {}), **{row["chapterNumber"]: row for row in nearby}}
        edges = sorted({edge for n in numbers for edge in ((n - 1, n), (n, n + 1))
                        if all(chapter in original for chapter in edge)})
        frozen = {f"{left}-{right}": _handoff_anchors(original[left], original[right], entities)
                  for left, right in edges}
        request = {
            "system": ("[TASK:OUTLINE_PATCH]\n仅替换指定章号的章纲。保留单元目标与其他章纲，"
                       "冻结 frozenHandoffs 中的交接实体、存续状态和交付目标，从前章收束接入并交付后章需要的前提。"
                       "返回严格 JSON 对象，唯一键 chapters。"),
            "prompt": json.dumps({"arc": arc, "chapters": nearby, "adjacent": adjacent or {},
                                  "replace": sorted(numbers), "conflicts": collisions,
                                  "frozenHandoffs": frozen}, ensure_ascii=False),
        }
        outcome = "invalid_replacement"
        try:
            fast = _stage_llm_config("outline_patch", config, role="fast")
            auxiliary = _handoff_review_config(config, fast)
            independent = bool(auxiliary.get("model")) and auxiliary["model"] != fast.get("model")
            if not independent and any(_requires_handoff_review(edge) for edge in frozen.values()):
                outcome = "handoff_recheck"
                return None
            reply = await self._llm(job_id, "outline_patch", fast, request, 0.2, max_tokens=4096)
            if output_was_truncated(reply.get("finishReason")):
                return None
            raw = strict_json(reply.get("text"))
            replacements = raw.get("chapters") if isinstance(raw, dict) and set(raw) == {"chapters"} else None
            if not isinstance(replacements, list) or len(replacements) != len(numbers):
                return None
            if any(not isinstance(row, dict) or type(row.get("chapterNumber")) is not int for row in replacements):
                return None
            by_number = {row["chapterNumber"]: row for row in replacements}
            if set(by_number) != numbers:
                return None
            combined = {**arc, "chapters": [by_number.get(row["chapterNumber"], row) for row in batch]}
            _, revised = validate_arc_plan(combined, **validation)
            if find_theme_collisions({**arc, "chapters": revised}, horizon.get("themeEvidence", horizon["themes"]),
                                     entities=entities):
                outcome = "theme_recheck"
                return None
            merged = {**(adjacent or {}), **{row["chapterNumber"]: row for row in revised}}
            if any(number > 1 and number - 1 not in merged for number in numbers):
                outcome = "handoff_recheck"
                return None
            if _adjacent_handoff_error(revised, adjacent or {}, entities):
                outcome = "handoff_guard"
                return None
            handoffs = {}
            for left, right in edges:
                edge = f"{left}-{right}"
                for changed in numbers.intersection((left, right)):
                    body = "\n".join(_outline_fields(merged[changed]))
                    if any(anchor not in body for anchor in frozen[edge]["required"]):
                        outcome = "handoff_guard"
                        return None
                if not independent and _requires_handoff_review(_handoff_anchors(merged[left], merged[right], entities)):
                    outcome = "handoff_recheck"
                    return None
                handoffs[edge] = [merged[left], merged[right]]
            if handoffs and independent:
                outcome = "handoff_recheck"
                check = await self._llm(job_id, "outline_handoff_verify", auxiliary, {
                    "system": ("[TASK:OUTLINE_HANDOFF_VERIFY]\n逐对复核左章交付物与结束状态、右章开场前提与目标。"
                               "检查物品归属、可用性、人物知情和动作结果。发现冲突或信息不足以确认时返回 false。"
                               "仅返回 JSON 对象，逐一使用 handoffs 的原键，每项含 available 与 causal 两个布尔值。"),
                    "prompt": json.dumps({"arcGoal": arc["arcGoal"], "handoffs": handoffs,
                                          "frozenHandoffs": frozen}, ensure_ascii=False),
                }, 0.1, max_tokens=4096)
                if output_was_truncated(check.get("finishReason")):
                    return None
                verdict = strict_json(check.get("text"))
                if not isinstance(verdict, dict) or verdict.keys() != handoffs.keys() or not all(
                    isinstance(value, dict) and value.keys() == {"available", "causal"}
                    and value["available"] is True and value["causal"] is True for value in verdict.values()
                ):
                    return None
            outcome = "accepted"
            return revised
        except LLMError as error:
            if _patch_error_propagates(error):
                raise
            outcome = error.code
            return None
        except (TypeError, ValueError, RecursionError):
            return None
        finally:
            await self._speed_metric(job_id, "outline_patch", outcome)

    @staticmethod
    def _dirty_chapters(detail, before_chapter):
        return [row for row in detail["chapters"] if row.get("factsStale")
                and (before_chapter is None or row["chapterNumber"] < before_chapter)]

    @staticmethod
    def _facts_error(number, reason):
        error = PipelineError(f"第{number}章事实待核验：{reason}", "FACTS_STALE")
        error.chapter_number = number
        return error

    @staticmethod
    def _context_changed(number):
        error = PipelineError(f"第{number}章的写作输入已更新，重新读取当前版本。", "FACTS_CONTEXT_CHANGED")
        error.chapter_number = number
        return error

    async def ensure_facts_current(self, job_id, *, before_chapter: int | None = None) -> None:
        await self._clean_fact_snapshot(job_id, before_chapter=before_chapter)

    async def _extract_chapter_facts(self, job_id, number, config, prompt):
        try:
            reply = await self._llm(job_id, "fact_extraction", config, prompt, 0.2)
        except LLMError as exc:
            if _patch_error_propagates(exc):
                raise
            raise self._facts_error(number, f"补提请求失败（{exc.code}），请重试。") from exc
        delta = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
        if not valid_extracted_facts(delta):
            raise self._facts_error(number, "补提未返回结构有效的事实 JSON 对象。")
        return delta

    async def _clean_fact_snapshot(self, job_id, *, before_chapter=None):
        conflicts = 0
        while True:
            detail = await asyncio.to_thread(self.store.job_detail, job_id, public=False)
            if detail is None:
                raise PipelineError("找不到作品。", "JOB_NOT_FOUND", 404)
            dirty = self._dirty_chapters(detail, before_chapter)
            if not dirty:
                return detail
            chapter = dirty[0]
            number, body = chapter["chapterNumber"], chapter["content"]
            if chapter["status"] == "needs_review":
                raise self._facts_error(number, "请先人工复核正文。")
            if not _is_committed(chapter):
                raise self._facts_error(number, "请先确认章节正文。")
            job = detail["job"]
            plan = job.get("bookPlan")
            facts = _rollback_facts(job.get("canonicalFacts"), number, book_plan=plan)
            options = read_writing_options(job)
            config = {**_dict(job.get("llmConfig")), "testScenario": job.get("testScenario")}
            config["model"] = config.get("lightModel") or config.get("model")
            prompt = build_fact_extraction_prompt(
                chapter_number=number, chapter_text=body, outline=_saved_outlines(job).get(number), canonical_facts=facts,
                long_memory=options["long_memory"], story_ledger=options["story_ledger"], book_plan=plan,
                input_budget=options["verify_input_budget"],
            )
            delta = await self._extract_chapter_facts(job_id, number, config, prompt)
            if options["story_ledger"]:
                view = story_ledger_view(facts, chapter_number=number, book_plan=plan)
                assessment = assess_ledger_delta(delta, body, view, book_plan=plan)
                if assessment["issues"]:
                    raise self._facts_error(number, "补提发现台账硬冲突，请人工复核。")
                delta = assessment["cleanedDelta"]
            saved = await _write(
                self.store.rebuild_chapter_facts, job_id, chapter, delta, expected_facts_generation=job["factsGeneration"],
                long_memory=options["long_memory"], story_ledger=options["story_ledger"],
                expected_input_versions=fact_input_versions(detail["chapters"], number),
            )
            if saved is not None:
                if saved.get("factsStale"):
                    raise self._facts_error(number, "补提无法唯一确认伏笔回收来源，请人工复核。")
                conflicts = 0
            else:
                conflicts += 1
                if conflicts >= 3:
                    raise self._facts_error(number, "补提期间正文或事实多次变更，请重试。")

    async def _run_once(self, job_id, *, thinking_warnings=None):
        job = await self._update(job_id, {"status": "running", "error": None, "autoRetryState": None})
        job = (await self._clean_fact_snapshot(job_id))["job"]
        options = read_writing_options(job)
        rolling = options["rolling_arc_outlines"]
        story_ledger = options["story_ledger"]
        config = {**_dict(job.get("llmConfig")), "testScenario": job.get("testScenario")}
        auxiliary = {**config, "model": config.get("lightModel") or config.get("model")}
        archive_model = _arc_archive_model(story_ledger)
        archive_config = {**auxiliary, "model": archive_model} if archive_model else auxiliary
        total = int(job["totalChapters"])
        meme_level = job.get("memeLevel") or "none"

        yield {"phase": "topic"}
        job = await self._topic(job, config)
        samples = []
        if meme_level != "none":
            mode = job.get("memeSourceMode") or "active_only"
            limit = min(12, max(4, total // 4))
            pool = _dict(job.get("memeSamplePool"))
            if pool.get("mode") == mode and pool.get("limit") == limit:
                samples = _list(pool.get("samples"))
            if not samples:
                picks = await self.meme_store.get_meme_inspiration_samples(
                    genre=job.get("genre") or "", meme_source_mode=mode, limit=limit,
                )
                unique = {}
                for sample in picks:
                    if key := _meme_title(sample):
                        unique.setdefault(key, sample)
                samples = list(unique.values())[:limit]
                if samples:
                    job = await self._update(job_id, {"memeSamplePool": {"mode": mode, "limit": limit, "samples": samples}})
        used_samples = set(title for title in _list(job.get("usedMemeTitles")) if isinstance(title, str))
        yield {"phase": "plan"}
        job = await self._book_plan(job, config, meme_level, samples[:4], options["draft_quality"],
                                    rolling_arc_outlines=rolling, options=options)
        detail = await self._clean_fact_snapshot(job_id)
        job = detail["job"]
        plan = job["bookPlan"]
        committed = {
            chapter["chapterNumber"]: chapter for chapter in detail["chapters"] if _is_committed(chapter)
        }
        reaction_cache = {number: reaction_counts(chapter.get("content") or "") for number, chapter in committed.items()}
        running_words = sum(_word_count(chapter) for chapter in committed.values())

        def remember_repairs(repaired):
            nonlocal running_words
            if repaired:
                reaction_cache.update((row["chapterNumber"], reaction_counts(row["content"])) for row in repaired)
                running_words = sum(_word_count(chapter) for chapter in committed.values())

        first_missing = next((number for number in range(1, total + 1) if number not in committed), total + 1)
        audit_cache = _dict(job.get("auditCache"))
        cached_hash = audit_cache.get("auditInputHash")
        resume_cached_audit = (
            first_missing > total and bool(cached_hash)
            and _dict(job.get("checkpoint")).get("stage") in ("full_audit", "audit_revising")
            and (audit_cache.get("state") == "pending" or cached_hash == audit_input_hash(
                job, list(committed.values()), _canonical_facts(job.get("canonicalFacts")), _saved_outlines(job),
                saved_arc_plans(job)
            ))
        )
        profile = job.get("writingProfile")
        if thinking_warnings is None:
            thinking_warnings = set()
        capability = thinking_capability(config.get("provider"), config.get("model"), config.get("baseUrl"))

        async def configure_writing(before, facts):
            nonlocal profile
            recent = [committed[n] for n in sorted(committed) if n < before][-10:]
            current_profile = writing_profile({**job, "story_ledger": story_ledger, "canonicalFacts": facts},
                                              plan, recent_chapters=recent)
            if current_profile != profile:
                await self._update(job_id, {"writingProfile": current_profile})
                profile = current_profile
            decision = resolve_writing_thinking(config, profile, capability)
            if decision["warning"] and not thinking_warnings:
                await self._log(job_id, "warn", "chapter_writing", decision["warning"])
                thinking_warnings.add(decision["warning"])
            return _stage_llm_config("chapter_writing", config, profile=profile)

        write_config = await configure_writing(first_missing, _dict(job.get("canonicalFacts")))
        verify_config = _stage_llm_config("chapter_verify", config, role="auxiliary")
        arcs = saved_arc_plans(job) if rolling else []
        recovered_archives = False
        if options["long_memory"] and committed and not resume_cached_audit:
            recovered_archives = await self._catch_up_volumes(job_id, max(committed), committed, auxiliary)
        arc_options = {key: options[key] for key in ("story_ledger", "long_memory", "arc_input_budget")}

        def refresh_options(snapshot_job):
            nonlocal config, auxiliary, archive_config, capability, verify_config, options, arc_options
            options = read_writing_options(snapshot_job)
            arc_options = {key: options[key] for key in ("story_ledger", "long_memory", "arc_input_budget")}
            config = {**_dict(snapshot_job.get("llmConfig")), "testScenario": snapshot_job.get("testScenario")}
            auxiliary = {**config, "model": config.get("lightModel") or config.get("model")}
            archive_config = {**auxiliary, "model": archive_model} if archive_model else auxiliary
            capability = thinking_capability(config.get("provider"), config.get("model"), config.get("baseUrl"))
            verify_config = _stage_llm_config("chapter_verify", config, role="auxiliary")
        if not rolling:
            yield {"phase": "outlines"}
            outlines = await self._outlines(job, config)
            job = await self._set_stage(job_id, "chapter_writing")
        else:
            existing = _saved_outlines(job)
            historical_tail = max([0, *existing, *committed, *(arc["endChapter"] for arc in arcs)])
            need_historical = bool(historical_tail and any(
                n not in existing or (legacy_outline_placeholder(existing[n], n) and n not in committed)
                for n in range(1, historical_tail + 1)
            ))
            historical_arcs = [arc for arc in arcs if arc["endChapter"] < total]
            pending_archives = await self._pending_arc_archives(
                job_id, historical_arcs, first_missing, story_ledger=story_ledger, book_plan=plan,
            )
            in_outlines = False
            if need_historical:
                yield {"phase": "outlines"}
                in_outlines = True
                outlines = await self._outlines(job, config, through=historical_tail)
            else:
                outlines = existing
            if pending_archives:
                yield {"phase": "archive", "chapter": pending_archives[-1]["endChapter"]}
                in_outlines = False
                await self.ensure_facts_current(job_id, before_chapter=first_missing)
                remember_repairs(await self._refresh_arc_archives(
                    job_id, historical_arcs, first_missing, archive_config, story_ledger=story_ledger,
                    book_plan=plan, committed=committed, outlines=outlines,
                ))
            if first_missing <= total and first_missing not in outlines:
                if not in_outlines:
                    yield {"phase": "outlines", **({"chapter": first_missing} if first_missing > 1 else {})}
                job = await self._job(job_id)
                refresh_options(job)
                remember_repairs(await self._plan_arc(job, arcs, outlines, first_missing, config, archive_config,
                                                      committed=committed, **arc_options))
            elif not in_outlines and not pending_archives:
                yield {"phase": "outlines"}
            job = await self._set_stage(job_id, "chapter_writing", 15 if _number(job.get("progress")) < 15 else None)

        draft = None
        overlap_suppressed = False

        async def settle_draft(*, cancel=False):
            nonlocal draft, overlap_suppressed
            receipt = draft
            task = receipt["task"]
            if cancel and not task.done():
                task.cancel()
            try:
                if cancel:
                    result = (await asyncio.gather(task, return_exceptions=True))[0]
                    if isinstance(result, asyncio.CancelledError):
                        return None
                    if isinstance(result, BaseException):
                        raise result
                    return result
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                raise
            except Exception as error:
                if _patch_error_propagates(error):
                    overlap_suppressed = True
                await self._speed_metric(job_id, "overlap", getattr(error, "code", "request_failed"))
                return None
            finally:
                draft = None
                for usage, duration, model in receipt["charges"]:
                    await self._record_usage(job_id, "chapter_writing", usage, duration, model=model)

        async def speculative_write(next_inputs, temperature, defaults, charges):
            started = time.monotonic()
            write_config = next_inputs["writeConfig"]
            reply = await self._request_llm(
                job_id, "chapter_writing", write_config, next_inputs["prompt"],
                temperature, max_tokens=next_inputs["budget"], on_attempt=lambda *charge: charges.append(charge),
                connection_defaults=defaults,
            )
            if not charges and reply.get("usage") is not None:
                model = reply.get("model") or write_config.get("model") or write_config.get("provider")
                charges.append((reply["usage"], reply.get("durationMs", _elapsed(started)), model))
            return reply

        try:
            for number in range(1, total + 1):
                if number in committed:
                    continue
                await self.ensure_facts_current(job_id, before_chapter=number)
                if rolling and number not in outlines:
                    yield {"phase": "outlines", "chapter": number}
                    job = await self._job(job_id)
                    refresh_options(job)
                    remember_repairs(await self._plan_arc(job, arcs, outlines, number, config, archive_config,
                                                          committed=committed, **arc_options))
                    await self._set_stage(job_id, "chapter_writing")
                yield {"phase": "chapter", "chapter": number}
                # A previous attempt can leave provisional facts. Preserve committed facts past an imported gap.
                if not any(saved > number for saved in committed):
                    await _write(self.store.delete_uncommitted_facts, job_id, number, preserve_committed=True)
                snapshot = await self._fresh_arc_snapshot(job_id, number, archive_config, story_ledger=story_ledger,
                                                          include_missing=rolling, restore_stage="chapter_writing")
                job = snapshot["job"]
                refresh_options(job)
                plan, outlines = job["bookPlan"], _saved_outlines(job)
                arcs = saved_arc_plans(job) if rolling else []
                fresh = {row["chapterNumber"]: row for row in snapshot["chapters"] if _is_committed(row)}
                if number in fresh or number not in outlines or total != job["totalChapters"]:
                    raise self._context_changed(number)
                outline = outlines[number]
                next_outline = max(outlines) + 1 if rolling else None
                outline_cursor = {"nextOutlineChapter": next_outline} if rolling else {}
                await self._checkpoint(job_id, "chapter_writing", nextChapter=number, completedChapter=number - 1, **outline_cursor)
                await self._boundary_interrupt(job_id, config.get("testScenario"), "chapter_writing")
                reaction_cache = {n: counts for n, counts in reaction_cache.items() if n in fresh}
                for n, row in fresh.items():
                    if row != committed.get(n):
                        reaction_cache[n] = reaction_counts(row["content"])
                committed = fresh
                running_words = sum(_word_count(row) for row in committed.values())
                generation = job["factsGeneration"]
                versions = fact_input_versions(snapshot["chapters"], number)
                self._publish(job_id, "chapter:started", chapterNumber=number, totalChapters=total, title=outline.get("title"))
                facts = _rollback_facts(job.get("canonicalFacts"), number, book_plan=plan)
                write_config = await configure_writing(number, facts)
                inputs = _chapter_write_inputs(number, job, plan, outline, facts, committed, reaction_cache,
                                               options, arcs, samples, used_samples, config, write_config)
                prompt, budget, target, pov, finale = (inputs[key] for key in ("prompt", "budget", "target", "pov", "finale"))
                meme_title, prev, recent_chapters, boundary_state = (
                    inputs[key] for key in ("memeTitle", "previous", "recent", "boundary")
                )
                written = None
                if draft is not None:
                    receipt = draft
                    defaults = await asyncio.to_thread(self.store.get_provider_config, config.get("provider"))
                    source = committed.get(number - 1, {})
                    compatible = (
                        receipt["number"] == number and receipt["config"] == config
                        and receipt["connectionDefaults"] == defaults
                        and receipt.get("committedVersion") == chapter_version(source)
                        and receipt["versions"] == fact_input_versions(snapshot["chapters"], number - 1)
                        and receipt["criticalFacts"] == _overlap_fact_state(facts)
                        and receipt["inputs"]["writeConfig"] == write_config
                        and receipt["inputs"]["target"] == target and receipt["inputs"]["boundary"] == boundary_state
                    )
                    reply = await settle_draft(cancel=not compatible)
                    outcome = "discarded"
                    if compatible and reply and not output_was_truncated(reply.get("finishReason")):
                        projected = receipt["inputs"]
                        same_body = receipt["bodyHash"] == body_hash(prev)
                        style_only = receipt.get("styleOnly") and projected["previous"][-400:] == prev[-400:]
                        if projected["prompt"] == prompt and (same_body or style_only):
                            written, outcome = reply, "reused"
                        else:
                            raw = str(reply.get("text") or "").strip()
                            pairs = _seam_replacements(projected, inputs, raw)
                            if pairs:
                                fixed = await self._patch_seam(job_id, config, raw, pairs, plan, facts, number)
                                if fixed is not None:
                                    written, outcome = {**reply, "text": fixed}, "seam"
                    await self._speed_metric(job_id, "overlap", outcome)
                if written is None:
                    written = await self._llm(job_id, "chapter_writing", write_config, prompt, config.get("temperature", 0.7),
                                              max_tokens=budget)
                chapter_text = str(written.get("text") or "").strip()
                chapter_text = normalize_mock_chapter_prose(chapter_text, number)
                if output_was_truncated(written.get("finishReason")):
                    raise LLMError("写章输出达到上限，请从断点继续。", code="OUTPUT_TRUNCATED", status=502, retryable=True)
                words = count_chinese_words(chapter_text)
                minimum = max(200, _round(target * (0.82 if finale else 0.72)))
                maximum = _round(target * (1.25 if finale else 1.38))
                if (words < max(200, _round(target * 0.72)) or words > _round(target * 1.38)
                        or finale and (words < target * 0.85 or words > target * 1.2)):
                    chapter_text = await self._adjust_words(job_id, number, chapter_text, words, target, outline, pov, auxiliary)
                title = _MARKDOWN_HEADING.sub("", str(outline.get("title") or f"第{number}章")).strip()
                if options["draft_quality"]:
                    chapter_text = clean_chapter_draft(chapter_text, title=title, chapter_number=number,
                                                      previous_ending=prev, min_words=minimum)

                max_repairs = max(0, int(_number(job.get("maxRepairRetries"), 2)))

                async def start_draft(body, receipt):
                    nonlocal draft
                    provider = config.get("provider")
                    if (draft is not None or overlap_suppressed or provider == "openai-siwc"
                            or recovered_archives and number == first_missing
                            or not _overlap_eligible(job, number, committed, outlines, arcs, facts, options)):
                        return
                    defaults = await asyncio.to_thread(self.store.get_provider_config, provider)
                    model = config.get("model") or defaults.get("model")
                    base_url = config.get("baseUrl") or defaults.get("baseUrl") or ""
                    if model_cooling_down(provider, model, base_url):
                        return
                    next_committed = {**committed, number: {
                        "chapterNumber": number, "content": body, "summary": _summary(outline, body),
                        "verification": {}, "status": "provisional", "wordCount": count_chinese_words(body),
                    }}
                    next_samples = used_samples | ({meme_title} if meme_title else set())
                    profile = writing_profile({**job, "story_ledger": story_ledger, "canonicalFacts": facts}, plan,
                                              recent_chapters=list(next_committed.values())[-10:])
                    next_config = _stage_llm_config("chapter_writing", config, profile=profile)
                    next_inputs = deepcopy(_chapter_write_inputs(
                        number + 1, job, plan, outlines[number + 1], facts, next_committed,
                        {**reaction_cache, number: reaction_counts(body)}, options, arcs, samples, next_samples, config, next_config,
                        provisional_previous=True,
                    ))
                    charges = []
                    pending = {
                        "number": number + 1, "inputs": deepcopy(next_inputs), "config": deepcopy(config), "versions": versions,
                        "connectionDefaults": deepcopy(defaults), "criticalFacts": deepcopy(_overlap_fact_state(facts)),
                        "charges": charges, **receipt,
                    }
                    pending["inputs"]["prompt"]["system"] = pending["inputs"]["prompt"]["system"].removesuffix(
                        PROVISIONAL_CHAPTER_NOTICE
                    )
                    write = speculative_write(next_inputs, config.get("temperature", 0.7), defaults, charges)
                    try:
                        pending["task"] = asyncio.create_task(write, name=f"nf-prewrite:{job_id}:{number + 1}")
                    except BaseException:
                        write.close()
                        raise
                    draft = pending

                async def review_usage(stage, usage, duration, model):
                    await self._record_usage(job_id, stage, usage, duration, model=model)

                async def extract_missing_facts(body):
                    fact_prompt = build_fact_extraction_prompt(
                        chapter_number=number, chapter_text=body, outline=outline, canonical_facts=facts,
                        long_memory=options["long_memory"], story_ledger=story_ledger, book_plan=job.get("bookPlan"),
                        input_budget=options["verify_input_budget"],
                    )
                    return await self._extract_chapter_facts(job_id, number, auxiliary, fact_prompt)

                async with aclosing(review_chapter_stages(
                    job_id=job_id, chapter_number=number, chapter_text=chapter_text, outline=outline, canonical_facts=facts,
                    book_plan=plan, recent_chapters=recent_chapters, rolling_arc_outlines=rolling, boundary_state=boundary_state,
                    story_ledger=story_ledger, extract_missing_facts=extract_missing_facts,
                    raw_llm_config=config, on_usage=review_usage, on_local_ready=start_draft,
                    on_speed=lambda stage, outcome: self._speed_metric(job_id, stage, outcome),
                    prev_chapter_ending=prev, pov=pov, target_words=target, min_words=minimum, max_words=maximum,
                    llm_config=write_config, verify_llm_config=verify_config, test_scenario=config.get("testScenario"),
                    max_retries=max_repairs, chapter_ai_gate=options["chapter_ai_gate"], long_memory=options["long_memory"],
                    degrade_on_verify_exhausted=options["degrade_on_verify_exhausted"], store=self.store, client=self.client,
                    on_event=lambda name, fields: self._publish(job_id, name, **fields),
                    chapter_title=title, arc_plans=arcs, verify_input_budget=options["verify_input_budget"],
                    repair_input_budget=options["repair_input_budget"],
                    reaction_history={n: reaction_cache[n] for n in range(max(1, number - 9), number) if n in reaction_cache},
                )) as review:
                    verify = await anext(review)
                    while True:
                        yield verify
                        decision = await anext(review)
                        result = decision["result"]
                        body = result["chapterText"]
                        if not options["draft_quality"]:
                            body = strip_leading_chapter_heading(body, title, number)
                        elif result["repairCount"]:
                            body = strip_draft_headings(body, title=title, chapter_number=number, min_words=minimum)
                        needs_review = result["canCommitForReview"] and (
                            body == result["chapterText"] or can_save_unverified_draft(
                                body, result["verification"], chapter_number=number, canonical_facts=facts, pov=pov, min_words=minimum,
                                title=title, book_plan=plan,
                            )
                        )
                        decision = {**decision, "canCommitForReview": needs_review}
                        expected = review_action(decision)
                        action = yield decision
                        if action is not None and action != expected:
                            raise PipelineError(f"阶段 {expected} 收到不匹配的审校动作 {action}。", "WORKFLOW_ERROR")
                        if expected != "repair":
                            break
                        yield {"phase": "repair", "chapter": number}
                        verify = await review.asend("repair")

                yield {"phase": expected, "chapter": number}
                if expected == "reject":
                    issues = result["verification"]["issues"]
                    reason = "；".join(str(issue.get("message") or issue.get("type") or "") for issue in issues)
                    message = f"第{number}章一致性审校未通过（已达最大自动修复次数 {max_repairs}）：{reason}"
                    await self._failed(job_id, "error", "VERIFICATION_FAILED", message, chapterNumber=number, issues=issues,
                                       chapter_inputs=(number, generation, versions))
                    return

                delta = None if needs_review or body != result["chapterText"] else result["factsDelta"]
                if not needs_review and not valid_extracted_facts(delta):
                    delta = await extract_missing_facts(body)
                    if story_ledger:
                        assessment = assess_ledger_delta(delta, body, story_ledger_view(
                            facts, chapter_number=number, book_plan=plan,
                        ), book_plan=plan)
                        if assessment["issues"]:
                            raise self._facts_error(number, "核验后的最终正文存在台账硬冲突。")
                        delta = assessment["cleanedDelta"]
                title, title_check = await self._reconcile_title(job_id, number, title, body,
                                                                 _recent_titles(committed.values(), number), auxiliary)
                saved = await self._commit_chapter(job, number, title, body, outline, result, needs_review, delta,
                                                   options["long_memory"], meme_title=meme_title, next_outline_chapter=next_outline,
                                                   story_ledger=story_ledger, title_check=title_check,
                                                   expected_facts_generation=generation, expected_input_versions=versions)
                if draft is not None:
                    if needs_review:
                        await settle_draft(cancel=True)
                        await self._speed_metric(job_id, "overlap", "needs_review")
                    else:
                        draft["committedVersion"] = chapter_version(saved)
                        draft["styleOnly"] = not result["repairCount"] and result.get("surgicalPatches") == ["style_patch"]
                if meme_title:
                    used_samples.add(meme_title)
                committed[number] = saved
                reaction_cache[number] = reaction_counts(body)
                running_words += _word_count(saved)
                arc = next((arc for arc in arcs if arc["endChapter"] == number), None)
                archive_arc = arc is not None and any(n not in committed for n in range(number + 1, total + 1))
                volume_end = (number + 9) // 10 * 10
                archive_volume = options["long_memory"] and all(
                    n in committed for n in range(volume_end - 9, volume_end + 1)
                )
                if archive_arc or archive_volume:
                    yield {"phase": "archive", "chapter": number if archive_arc else volume_end}
                if archive_arc:
                    await self.ensure_facts_current(job_id, before_chapter=number + 1)
                    remember_repairs(await self._archive_arc(job_id, arc, archive_config, story_ledger=story_ledger,
                                                             book_plan=plan, committed=committed, outlines=outlines))
                if options["long_memory"]:
                    await self._catch_up_volumes(job_id, volume_end if archive_volume else number, committed, auxiliary)
                if (archive_arc or archive_volume) and number < total and number + 1 in outlines:
                    await self._set_stage(job_id, "chapter_writing")

        finally:
            if draft is not None:
                await settle_draft(cancel=True)

        yield {"phase": "calibrate"}
        word_range = (_round(job["targetWords"] * 0.9), _round(job["targetWords"] * 1.18))
        if not resume_cached_audit:
            await self._calibrate(job, outlines, committed, running_words, word_range, auxiliary)
        detail = await self._clean_fact_snapshot(job_id)
        committed = {row["chapterNumber"]: row for row in detail["chapters"] if _is_committed(row)}
        yield {"phase": "audit"}
        facts = _canonical_facts(detail["job"].get("canonicalFacts"))
        write_config = await configure_writing(total + 1, facts)
        report = await self._audit(job, outlines, config, auxiliary, options["long_memory"], rolling_arc_outlines=rolling,
                                   story_ledger=story_ledger, write_config=write_config, archive_config=archive_config)
        gate = await self._completion_gate(job, report, word_range, outlines=outlines)
        if not gate["passed"]:
            await self._checkpoint(job_id, "full_audit", nextChapter=total + 1)
            reasons = [reason for test, reason in (
                ("chaptersComplete", "章节不完整或含空章/占位符"),
                ("wordCountInRange", f"总字数 {gate['totalWords']} 超出目标区间 [{word_range[0]}, {word_range[1]}]"),
                ("auditPassed", "全书终审未通过：" + (
                    f"发现 {gate['hardBlockerCount']} 项阻塞问题" if gate["hardBlockerCount"] else report["summary"]
                )),
                ("exportValid", "TXT/MD 导出校验失败"),
            ) if not gate[test]]
            await self._failed(job_id, "error", "AUDIT_GATE_FAILED", f"完本四重门禁未通过：{'；'.join(reasons)}",
                               fields={"auditReport": report, "auditGate": gate})
            return
        yield {"phase": "finish"}
        await self._finish(job, config, report, gate)

    async def _patch_seam(self, job_id, config, body, pairs, plan, facts, number):
        targets = paragraph_targets(body, pairs, opening_only=True)
        if not targets:
            return None
        outcome = "invalid_edit"
        try:
            fast = _stage_llm_config("seam_patch", config, role="fast")
            request = build_patch_prompt("seam_patch", body, targets, [], authority=pairs)
            reply = await self._llm(job_id, "seam_patch", fast, request, 0.2, max_tokens=4096)
            if output_was_truncated(reply.get("finishReason")):
                return None
            candidate = apply_edits(body, body_hash(body), targets, reply.get("text"), names=protected_names(plan, facts))
            if candidate is not None and not identity_alias_conflicts(candidate, facts, plan, chapter_number=number):
                outcome = "accepted"
                return candidate
            return None
        except LLMError as error:
            if _patch_error_propagates(error):
                raise
            outcome = error.code
            return None
        finally:
            await self._speed_metric(job_id, "seam_patch", outcome)

    async def _reconcile_title(self, job_id, number, planned_title, body, recent_titles, auxiliary, *,
                               allow_llm=True) -> tuple[str, dict | None]:
        conflicts = title_body_conflicts(planned_title, body)
        if not conflicts:
            return planned_title, None
        fixed = local_retitle(planned_title, conflicts, body)
        method = "local"
        if fixed is None and allow_llm:
            request = build_retitle_prompt(planned_title=planned_title, conflicts=conflicts, chapter_text=body,
                                           recent_titles=recent_titles)
            try:
                effective = _stage_llm_config("chapter_retitle", auxiliary, role="fast")
                cap = thinking_capability(effective.get("provider"), effective.get("model"), effective.get("baseUrl"))
                effort = effective.get("reasoningEffort")
                if effective.get("thinkingMode") == "enabled" or effort in ("medium", "high"):
                    retitle_max_tokens = 4096
                elif effective.get("provider") != "mock" and (cap != "none" or effort):
                    retitle_max_tokens = 2048
                else:
                    retitle_max_tokens = 128
                reply = await self._llm(job_id, "chapter_retitle", auxiliary, request, 0.2, max_tokens=retitle_max_tokens)
            except LLMError:
                reply = {}
            candidate = clean_retitle(str(reply.get("text") or ""))
            normalized_recent = {_title_key(clean_retitle(title)) for title in recent_titles if isinstance(title, str)}
            if (2 <= len(candidate) <= 30 and _title_key(candidate) not in normalized_recent
                    and not output_was_truncated(reply.get("finishReason")) and not title_body_conflicts(candidate, body)):
                fixed, method = candidate, "llm"
        if fixed is None and (candidate := strip_conflicting_number(planned_title, conflicts)) and not title_body_conflicts(candidate, body):
            fixed, method = candidate, "strip"
        if fixed is None:
            await self._log(job_id, "warn", "chapter_writing", f"第{number}章章名数值与正文冲突，已保留原章名。")
            return planned_title, None
        await self._log(job_id, "info", "chapter_writing", f"第{number}章章名由「{planned_title}」调整为「{fixed}」。")
        return fixed, {"planned": planned_title, "final": fixed, "method": method, "conflicts": conflicts}

    async def _rewritten_title(self, job, chapter, body, chapters, auxiliary):
        number = chapter["chapterNumber"]
        if body == chapter["content"] or chapter.get("authorEdited") or number <= _number(job.get("importedChapterCount")):
            return {}
        planned = _dict(chapter.get("titleCheck")).get("planned") or chapter["title"]
        title, check = await self._reconcile_title(job["id"], number, planned, body,
                                                  _recent_titles(chapters, number), auxiliary)
        return {"title": title, "titleCheck": check}

    async def _adjust_words(self, job_id, number, body, words, target, outline, pov, auxiliary):
        prompt = build_word_count_adjust_prompt(chapter_number=number, chapter_text=body, current_words=words,
                                               target_words=target, outline=outline, pov=pov)
        light_adjustment = abs(words - target) <= target * 0.35
        effective = _stage_llm_config("word_adjust", auxiliary, role="fast" if light_adjustment else "primary")
        if not light_adjustment:
            effective = _stage_llm_config("archive", auxiliary)
        effective["_connectionRole"] = "fast" if light_adjustment else "auxiliary"
        reply = await self._llm(job_id, "word_adjust", effective, prompt, 0.5, retries=1)
        revised = str(reply.get("text") or "").strip()
        if (not output_was_truncated(reply.get("finishReason")) and _utf16_length(revised) > 100
                and abs(count_chinese_words(revised) - target) < abs(words - target)):
            return revised
        return body

    async def _commit_chapter(self, job, number, title, body, outline, result, needs_review, delta, long_memory, *,
                              meme_title=None, next_outline_chapter=None, story_ledger=False, title_check=None,
                              expected_facts_generation=None, expected_input_versions=None):
        job_id, total = job["id"], job["totalChapters"]
        status = "needs_review" if needs_review else ("repaired" if result["repairCount"] else "verified")
        verification = {**result["verification"], "initialWholeChapterRepairs": result["repairCount"]}
        if needs_review:
            verification = {**verification, "resolution": "needs_review"}
        saved = await _write(self.store.save_verified_chapter, job_id, number, {
            "title": title, "content": body, "summary": _summary(outline, body), "status": status,
            "verification": verification, "repairCount": result["repairCount"], "titleCheck": title_check,
        }, delta, long_memory=long_memory, meme_title=meme_title, story_ledger=story_ledger,
           expected_facts_generation=expected_facts_generation, expected_input_versions=expected_input_versions)
        if saved["chapter"] is None:
            raise self._context_changed(number)
        if not needs_review:
            self._publish(job_id, "facts:updated", chapterNumber=number, canonicalFacts=saved["canonicalFacts"])
        progress = min(92, 15 + _round(number / total * 77))
        job = await self._update(job_id, {"progress": progress})
        outline_cursor = {"nextOutlineChapter": next_outline_chapter} if next_outline_chapter is not None else {}
        await self._checkpoint(job_id, "chapter_writing", nextChapter=number + 1, completedChapter=number, **outline_cursor)
        chapter = saved["chapter"]
        if needs_review:
            await self._log(job_id, "warn", "chapter_writing", f"第{number}章返修用尽，正文已保存为待复核，继续写下一章。",
                            {"chapterNumber": number, "issues": verification["issues"]})
        else:
            repairs = f"，自动修复 {result['repairCount']} 次" if result["repairCount"] else ""
            await self._log(job_id, "info", "chapter_writing", f"第{number}/{total}章完成（{chapter['wordCount']}字{repairs}）")
        self._publish(job_id, "chapter:completed", chapter={
            key: chapter[key] for key in ("chapterNumber", "title", "wordCount", "status", "repairCount", "titleCheck")
            if key in chapter
        }, completedChapters=job["completedChapters"], totalChapters=total, totalWords=job["totalWords"], progress=progress,
            tokenUsage=job.get("tokenUsage"), stageStats=job.get("stageStats"))
        return chapter

    async def _pending_arc_archives(self, job_id, arcs, before, *, story_ledger=False, book_plan=None):
        preceding = [arc for arc in arcs if arc["endChapter"] < before]
        if not preceding:
            return []
        snapshot = await asyncio.to_thread(self.store.job_detail, job_id, public=False)
        return self._invalid_arc_archives(snapshot, preceding, before, story_ledger=story_ledger, book_plan=book_plan,
                                          include_pending=True)

    @staticmethod
    def _invalid_arc_archives(snapshot, arcs, before, *, story_ledger, book_plan=None, include_pending=False):
        job, chapters = snapshot["job"], snapshot["chapters"]
        facts = _canonical_facts(job.get("canonicalFacts"))
        archived = {}
        for row in prior_arc_summaries(facts, before):
            if type(row.get("arc")) is int:
                archived.setdefault((row["arc"], row["startChapter"], row["endChapter"]), []).append(row)
        pending = []
        for arc in arcs:
            rows = archived.get((arc["arcIndex"], arc["startChapter"], arc["endChapter"]), [])
            source, input_hash, _ = arc_archive_request(job, arc, chapters, story_ledger=story_ledger,
                                                        book_plan=book_plan)
            valid = [row for row in rows if arc_summary_matches(row, arc, source, input_hash)]
            if (source is not None or rows) and (not valid or (
                include_pending and _drift_repair_enabled() and _dict(valid[0].get("driftRepair")).get("state") == "pending"
            )):
                pending.append(arc)
        return pending

    async def _fresh_arc_snapshot(self, job_id, before, config, *, story_ledger, include_missing=True, repaired=None,
                                  restore_stage=None):
        attempts = {}
        discard_conflicts = 0
        while True:
            snapshot = await self._clean_fact_snapshot(job_id, before_chapter=before)
            job = snapshot["job"]
            facts = _dict(job.get("canonicalFacts"))
            auditing = before > job["totalChapters"]
            summaries = prior_arc_summaries(facts, math.inf if auditing else before)
            counts = Counter((row["arc"], row["startChapter"], row["endChapter"]) for row in summaries
                             if type(row.get("arc")) is int)
            plans = saved_arc_plans(job)
            planned = {(arc["arcIndex"], arc["startChapter"], arc["endChapter"]) for arc in plans}
            arcs = [arc for arc in plans if arc["endChapter"] < before and (
                include_missing and arc["endChapter"] < job["totalChapters"]
                or (arc["arcIndex"], arc["startChapter"], arc["endChapter"]) in counts
            )]
            invalid = self._invalid_arc_archives(snapshot, arcs, before, story_ledger=story_ledger)
            arc = min(invalid, key=lambda row: row["startChapter"], default=None)
            discard = None
            for summary in sorted(summaries, key=lambda row: row["startChapter"]):
                if arc is not None and arc["startChapter"] < summary["startChapter"]:
                    break
                index, start, end = summary.get("arc"), summary["startChapter"], summary["endChapter"]
                if end < before and type(index) is int and (index, start, end) in planned and counts[index, start, end] == 1:
                    continue
                if end < before and type(index) is int and index > 0:
                    standalone = {"arcIndex": index, "startChapter": start, "endChapter": end}
                    source, digest, _ = arc_archive_request(job, standalone, snapshot["chapters"], story_ledger=story_ledger)
                    if arc_summary_matches(summary, standalone, source, digest):
                        continue
                discard = summary
                break
            if discard is not None:
                if await _write(self.store.discard_arc_archive, job_id, discard, before=before, story_ledger=story_ledger,
                                expected_facts_generation=job["factsGeneration"],
                                expected_input_versions=fact_input_versions(snapshot["chapters"], before)):
                    discard_conflicts = 0
                else:
                    discard_conflicts += 1
                    if discard_conflicts >= 3:
                        raise self._context_changed(before)
                continue
            if arc is None:
                if attempts and restore_stage:
                    await self._set_stage(job_id, restore_stage)
                return snapshot
            index = arc["arcIndex"]
            attempts[index] = attempts.get(index, 0) + 1
            if attempts[index] > 3:
                raise self._context_changed(before)
            changed = await self._archive_arc(job_id, arc, config, story_ledger=story_ledger, book_plan=job.get("bookPlan"))
            if repaired is not None:
                repaired.extend(changed)

    async def _needs_volume_archive(self, job_id, start, end, chapters):
        source_hash = volume_source_hash(chapters)
        facts = await asyncio.to_thread(self.store.get_canonical_facts, job_id)
        return not any(summary.get("startChapter", start) == start and summary["endChapter"] == end
                       and summary.get("sourceHash") == source_hash
                       for summary in facts["volumeSummaries"])

    async def _catch_up_volumes(self, job_id, through, committed, config):
        updated = False
        for end in range(10, through + 1, 10):
            start = end - 9
            volume = [committed[number] for number in range(start, end + 1) if number in committed]
            if len(volume) == 10 and await self._needs_volume_archive(job_id, start, end, volume):
                await self._archive(job_id, start, end, volume, config)
                updated = True
        return updated

    async def _refresh_arc_archives(self, job_id, arcs, before, config, *, story_ledger=False, book_plan=None,
                                    committed=None, outlines=None):
        repaired = []
        for arc in sorted(arcs, key=lambda row: row["startChapter"]):
            if await self._pending_arc_archives(job_id, [arc], before, story_ledger=story_ledger, book_plan=book_plan):
                repaired.extend(await self._archive_arc(job_id, arc, config, story_ledger=story_ledger, book_plan=book_plan,
                                                        committed=committed, outlines=outlines))
        return repaired

    async def _archive_arc(self, job_id, arc, config, *, story_ledger=False, book_plan=None, committed=None, outlines=None,
                           repair=True):
        start, end = arc["startChapter"], arc["endChapter"]
        source_error = f"第 {start}–{end} 章正文未齐或在归档期间发生变化，请从断点继续。"
        snapshot = await self._clean_fact_snapshot(job_id, before_chapter=end + 1)
        job = snapshot["job"]
        book_plan = job.get("bookPlan") or book_plan
        arc = next((row for row in saved_arc_plans(job)
                    if (row["arcIndex"], row["startChapter"], row["endChapter"]) == (arc["arcIndex"], start, end)), arc)
        source_hash, input_hash, prompt = arc_archive_request(job, arc, snapshot["chapters"], story_ledger=story_ledger,
                                                            book_plan=book_plan)
        if prompt is None:
            raise LLMError(source_error, code="ARC_SOURCE_CHANGED", status=409, retryable=True)
        facts = _canonical_facts(snapshot["job"].get("canonicalFacts"))
        if not any(arc_summary_matches(row, arc, source_hash, input_hash) for row in prior_arc_summaries(facts, end + 1)):
            await self._set_stage(job_id, "arc_archive")
            arc_label = f"「{arc['arcTitle']}」" if arc.get("arcTitle") else ""
            await self._log(job_id, "info", "arc_archive", f"正在归档第 {start}–{end} 章剧情单元{arc_label}...")
            reply = await self._llm(job_id, "arc_archive", config, prompt, 0.15,
                                    max_tokens=protected_output_budget(16_384, DEFAULT_MAX_TOKENS))
            raw = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
            mainline = _dict(raw).get("mainline")
            if not isinstance(mainline, str) or not mainline.strip():
                raise LLMError(f"第 {start}–{end} 章单元摘要无效。正文已保存，从断点继续会先补归档。",
                               code="ARC_SUMMARY_INVALID", status=502, retryable=True)
            if not await _write(self.store.save_arc_summary, job_id, arc, source_hash, raw,
                                story_ledger=story_ledger, plan_canon=is_v2_book_plan(book_plan), book_plan=book_plan,
                                expected_input_hash=input_hash,
                                expected_facts_generation=job["factsGeneration"],
                                expected_input_versions=fact_input_versions(snapshot["chapters"], end + 1)):
                raise LLMError(source_error, code="ARC_SOURCE_CHANGED", status=409, retryable=True)
            await self._log(job_id, "info", "arc_archive", f"已完成第 {start}–{end} 章单元归档。")
        if not repair:
            return []
        changed = await self._repair_arc_drifts(job_id, arc, config, story_ledger=story_ledger, book_plan=book_plan,
                                                committed=committed, outlines=outlines)
        if changed:
            await self._archive_arc(job_id, arc, config, story_ledger=story_ledger, book_plan=book_plan, repair=False)
        return changed

    async def _repair_arc_drifts(self, job_id, arc, config, *, story_ledger=False, book_plan=None,
                                 committed=None, outlines=None, retry_on_conflict=True) -> list[dict]:
        if not _drift_repair_enabled():
            return []
        snapshot = await asyncio.to_thread(self.store.job_detail, job_id, public=False)
        job = snapshot["job"]
        facts = _dict(job.get("canonicalFacts"))
        archive = next((row for row in prior_arc_summaries(facts, arc["endChapter"] + 1)
                        if (row.get("arc"), row["startChapter"], row["endChapter"]) == (
                            arc["arcIndex"], arc["startChapter"], arc["endChapter"]
                        ) and _dict(row.get("driftRepair")).get("state") == "pending"), None)
        if archive is None:
            return []
        source_hash = archive["sourceHash"]
        generation = archive.get("archiveGeneration")
        versions = fact_input_versions(snapshot["chapters"], math.inf)
        receipt = {"expected_archive_generation": generation, "expected_facts_generation": job["factsGeneration"],
                   "expected_input_versions": versions}
        saved = {row["chapterNumber"]: row for row in snapshot["chapters"] if _is_committed(row)}
        chapters = [row for n, row in saved.items() if arc["startChapter"] <= n <= arc["endChapter"]]

        async def source_changed():
            await self._log(job_id, "info", "arc_archive", "纠偏期间正文或归档状态发生变化，已保留当前稿。",
                            {"arc": arc["arcIndex"], "reason": "source_changed"})
            if retry_on_conflict:
                fresh = await asyncio.to_thread(self.store.job_detail, job_id, public=False)
                current = _dict(fresh["job"].get("canonicalFacts"))
                live = next((row for row in prior_arc_summaries(current, arc["endChapter"] + 1)
                             if row.get("archiveGeneration") == generation
                             and _dict(row.get("driftRepair")).get("state") == "pending"), None)
                if live and not self._dirty_chapters(fresh, arc["endChapter"] + 1):
                    source, current_hash, _ = arc_archive_request(fresh["job"], arc, fresh["chapters"],
                                                                  story_ledger=story_ledger, book_plan=book_plan)
                    if arc_summary_matches(live, arc, source, current_hash):
                        return await self._repair_arc_drifts(job_id, arc, config, story_ledger=story_ledger,
                                                             book_plan=book_plan, committed=committed, outlines=outlines,
                                                             retry_on_conflict=False)
            return []

        current_source, input_hash, _ = arc_archive_request(job, arc, snapshot["chapters"], story_ledger=story_ledger,
                                                            book_plan=book_plan)
        if self._dirty_chapters(snapshot, arc["endChapter"] + 1) or not arc_summary_matches(
            archive, arc, current_source, input_hash,
        ):
            return await source_changed()
        book_plan = book_plan if book_plan is not None else job.get("bookPlan")
        options = read_writing_options(job)
        ledger = drift_ledger(facts)
        queue, deferred = classify_drifts(archive, chapters, facts=facts, book_plan=book_plan,
                                          latest_committed=max(saved, default=None), ledger=ledger,
                                          total_chapters=job["totalChapters"])
        by_arc = _dict(_dict(job.get("checkpoint")).get("driftRepairDraft"))
        cached_versions = [list(version) for version in versions]
        cache = {key: row for key, row in _dict(_dict(by_arc.get(str(arc["arcIndex"]))).get(source_hash)).items()
                 if _dict(row).get("archiveGeneration") == generation
                 and row.get("factsGeneration") == job["factsGeneration"] and row.get("inputVersions") == cached_versions}
        tries = archive["driftRepair"].get("tries", 0)
        retry_config = {**config, "retries": 0}

        async def save(patches, deltas, updates, state):
            return await _write(self.store.apply_arc_drift_repairs, job_id, arc, expected_source_hash=source_hash,
                                patched_chapters=patches, updated_facts_deltas=deltas, ledger_updates=updates,
                                drift_repair_state=state, **receipt)

        while True:
            try:
                patches, deltas, updates = await self._draft_arc_drift_repairs(
                    job, arc, source_hash, receipt, queue, cache, saved, facts, retry_config, book_plan=book_plan,
                    story_ledger=story_ledger, long_memory=options["long_memory"], outlines=outlines or _saved_outlines(job),
                    verify_input_budget=options["verify_input_budget"],
                )
                break
            except LLMError as error:
                if error.code == "DRIFT_SOURCE_CHANGED":
                    return await source_changed()
                tries += 1
                if not error.retryable or tries >= 2:
                    patches, deltas = [], {}
                    updates = [{"id": row["id"], "status": "deferred", "reason": "repair_unavailable", "autoRepairAttempts": 1}
                               for group in queue for row in group["drifts"]]
                    break
                if await save([], {}, [], {"state": "pending", "tries": tries}) is None:
                    return await source_changed()

        numbers = {row["chapterNumber"] for row in patches}
        state = {"state": "done", "tries": tries, "round": 1, "chapters": sorted(numbers), "at": _now()}
        result = await save(patches, deltas, [*deferred, *updates], state)
        if result is None:
            return await source_changed()
        repaired = [row for row in result["chapters"] if row["chapterNumber"] in numbers]
        saved.update((row["chapterNumber"], row) for row in repaired)
        if committed is not None:
            committed.update((row["chapterNumber"], row) for row in repaired)
        self._publish(job_id, "facts:updated", chapterNumber=arc["endChapter"], canonicalFacts=result["canonicalFacts"])
        if numbers and any(_archive_touches(volume, numbers) for volume in _list(facts.get("volumeSummaries"))):
            llm = _dict(job.get("llmConfig"))
            volume_config = {**config, "model": llm.get("lightModel") or llm.get("model") or config.get("model")}
            await self._catch_up_volumes(job_id, max(saved), saved, volume_config)
        return repaired

    async def _draft_arc_drift_repairs(self, job, arc, source_hash, receipt, queue, cache, chapters, facts, config, *,
                                       book_plan, story_ledger, long_memory, outlines, verify_input_budget):
        job_id = job["id"]
        previous_deltas = {row["chapter"]: _dict(row.get("delta")) for row in _list(facts.get("factHistory"))}
        patches, deltas, updates = [], {}, []
        candidate_facts = facts
        for group in sorted(queue, key=lambda row: row["chapter"]):
            number, drifts = group["chapter"], group["drifts"]
            chapter = chapters[number]
            key = str(number)
            record = cache.setdefault(key, {})
            view = story_ledger_view(candidate_facts, chapter_number=number, book_plan=book_plan)
            if "patches" not in record:
                boundary_state = collect_boundary_state(chapters.values(), before_chapter=number, book_plan=book_plan)
                prompt = build_drift_patch_prompt(chapter=chapter, drifts=drifts, book_plan=book_plan,
                                                 ledger_view=view, boundary_state=boundary_state)
                reply = await self._request_drift_patch(job_id, config, prompt)
                raw = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
                await self._save_drift_draft(job_id, arc, source_hash, receipt, number, record,
                                            {"patches": _list(_dict(raw).get("patches"))})

            text = chapter["content"]
            body, accepted, rejected = apply_text_patches(text, record["patches"], {row["id"]: row for row in drifts},
                                                         chapter_number=number, book_plan=book_plan)
            outcomes = {row["id"]: {"id": row["id"], "status": "deferred", "reason": "patch_regressed",
                                    "autoRepairAttempts": 1} for row in drifts}
            for row in rejected:
                identifier = row.get("driftId")
                if isinstance(identifier, str) and identifier in outcomes:
                    outcomes[identifier]["reason"] = row["reason"]
            updates.extend(outcomes.values())
            if not accepted:
                continue
            for row in accepted:
                outcomes[row["driftId"]]["reason"] = "patch_regressed"

            check_args = {"chapter_number": number, "canonical_facts": candidate_facts, "pov": job.get("pov") or "第三人称限知",
                          "min_words": 0, "book_plan": book_plan}
            before = run_deterministic_checks(chapter_text=text, **check_args)["issues"]
            after = run_deterministic_checks(chapter_text=body, **check_args)["issues"]
            before += identity_alias_conflicts(text, candidate_facts, book_plan, chapter_number=number)
            after += identity_alias_conflicts(body, candidate_facts, book_plan, chapter_number=number)
            if _new_hard_conflicts(before, after):
                continue

            old_delta = previous_deltas.get(number, {})
            delta = old_delta
            refresh_delta = touches_fact_evidence(text, accepted, old_delta)
            if refresh_delta:
                delta = await self._extract_drift_facts(
                    job_id, arc, source_hash, receipt, number, record, body, candidate_facts, config,
                    book_plan=book_plan, outline=outlines.get(number), story_ledger=story_ledger,
                    long_memory=long_memory, input_budget=verify_input_budget,
                )
            before = assess_ledger_delta(old_delta, text, view, book_plan=book_plan)
            after = assess_ledger_delta(delta, body, view, book_plan=book_plan)
            if _new_hard_conflicts(before["issues"], after["issues"]):
                continue

            next_facts = candidate_facts
            if refresh_delta:
                delta = {key: value for key, value in after["cleanedDelta"].items() if key != "memory"}
                memory = normalize_memory_delta(after["cleanedDelta"].get("memory"), number, body, story_ledger=story_ledger,
                                                long_memory=long_memory, book_plan=book_plan,
                                                history=candidate_facts.get("factHistory") or [])
                if memory:
                    delta["memory"] = memory
                next_facts = replace_drift_fact_deltas(candidate_facts, {number: delta}, timestamp=_now(), book_plan=book_plan)
            following = [chapters[n] for n in range(number + 1, arc["endChapter"] + 1)]
            if _new_hard_conflicts(downstream_light_check(following, candidate_facts, book_plan),
                                   downstream_light_check(following, next_facts, book_plan)):
                for row in accepted:
                    outcomes[row["driftId"]]["reason"] = "cascade"
                continue

            title, check = chapter["title"], chapter.get("titleCheck")
            if title_body_conflicts(title, body) != title_body_conflicts(title, text):
                title, check = await self._reconcile_title(job_id, number, title, body,
                                                           _recent_titles(chapters.values(), number), config, allow_llm=False)
            verification = chapter.get("verification")
            if isinstance(verification, dict):
                verification = {**verification, "wordCount": count_chinese_words(body), "rewrittenAfterReview": True}
                if "boundaryChanges" in verification:
                    verification["boundaryChanges"] = verified_boundary_changes(verification["boundaryChanges"],
                                                                                 book_plan=book_plan, chapter_text=body)
            outline = outlines.get(number) or {"summary": (chapter.get("summary") or "").partition(" [正文节选:")[0]}
            patch = {"chapterNumber": number, "title": title, "content": body, "summary": _summary(outline, body),
                     "verification": verification}
            if check is not None or "titleCheck" in chapter:
                patch["titleCheck"] = check
            patches.append(patch)
            candidate_facts = next_facts
            if refresh_delta or number in previous_deltas:
                deltas[number] = delta
            for row in accepted:
                outcomes[row["driftId"]].update(status="repaired", reason="auto_repair",
                                                resolution={"by": "auto", "at": _now(), "patchReason": str(row.get("reason") or "")[:40]})
        return patches, deltas, updates

    async def _request_drift_patch(self, job_id, config, prompt):
        effective = _stage_llm_config("drift_patch", config)
        effort = effective.get("reasoningEffort")
        cap = thinking_capability(effective.get("provider"), effective.get("model"), effective.get("baseUrl"))
        if effective.get("thinkingMode") == "enabled" or effort in ("medium", "high"):
            max_tokens = 16_384
        elif effort == "low" or cap == "always":
            max_tokens = 4096
        else:
            max_tokens = 2400
        options = {**_llm_options(effective), "retries": 0, "max_tokens": max_tokens, "apply_output_floor": False,
                   "cache_key": f"nf-drift-{job_id}"[:64]}

        async def account(stage, usage, duration, model):
            await self._record_usage(job_id, stage, usage, duration, model=model)

        return await _review_request(account, "drift_patch", options, prompt, 0.1, self.store, self.client)

    async def _save_drift_draft(self, job_id, arc, source_hash, receipt, number, record, draft):
        saved = await _write(self.store.save_drift_repair_draft, job_id, arc, source_hash, number, draft, **receipt)
        if saved is None:
            raise LLMError("纠偏期间归档已变化。", code="DRIFT_SOURCE_CHANGED", status=409)
        record.update(saved)

    async def _extract_drift_facts(self, job_id, arc, source_hash, receipt, number, record, body, facts, config, *,
                                   book_plan, outline, story_ledger, long_memory, input_budget):
        body_hash = volume_source_hash([{"chapterNumber": number, "content": body}])
        if record.get("factsSourceHash") == body_hash and isinstance(record.get("factsDelta"), dict):
            return record["factsDelta"]
        prompt = build_fact_extraction_prompt(
            chapter_number=number, chapter_text=body, outline=outline, canonical_facts=facts, story_ledger=story_ledger,
            long_memory=long_memory, book_plan=book_plan, input_budget=input_budget,
        )
        reply = await self._llm(job_id, "fact_extraction", config, prompt, 0.2)
        delta = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
        if not valid_extracted_facts(delta):
            raise LLMError("局部纠偏后的事实提取无效。", code="DRIFT_FACTS_INVALID", status=502, retryable=True)
        await self._save_drift_draft(job_id, arc, source_hash, receipt, number, record,
                                    {"factsSourceHash": body_hash, "factsDelta": delta})
        return record["factsDelta"]

    async def _archive(self, job_id, start, end, volume, config):
        snapshot = await self._clean_fact_snapshot(job_id, before_chapter=end + 1)
        job = snapshot["job"]
        volume = [row for row in snapshot["chapters"] if start <= row["chapterNumber"] <= end]
        if len(volume) != end - start + 1 or not all(_is_committed(row) for row in volume):
            raise LLMError(f"第{start}–{end}章未齐，请从断点继续归档。", code="VOLUME_SOURCE_CHANGED", status=409)
        source_hash = volume_source_hash(volume)
        facts = _canonical_facts(job.get("canonicalFacts"))
        if any(summary["endChapter"] == end and summary.get("sourceHash") == source_hash
               for summary in facts["volumeSummaries"]):
            return
        await self._set_stage(job_id, "volume_archive")
        await self._log(job_id, "info", "volume_archive", f"正在归档第 {start}–{end} 章卷摘要...")
        if config.get("provider") == "mock":
            started = time.monotonic()
            raw = build_mock_volume_summary(volume)
            await self._record_usage(job_id, "volume_archive", None, _elapsed(started))
        else:
            reply = await self._llm(job_id, "volume_archive", config, build_volume_summary_prompt(volume), 0.15,
                                    max_tokens=protected_output_budget(16_384, DEFAULT_MAX_TOKENS))
            raw = parse_json_from_llm(reply.get("text")) if not output_was_truncated(reply.get("finishReason")) else None
        summary = normalize_volume_summary(raw, start, end)
        if summary is None:
            raise LLMError(f"第{start}–{end}章卷摘要格式无效，已保存正文和断点，可以继续归档。",
                           code="VOLUME_SUMMARY_INVALID", status=502)
        if not await _write(self.store.save_volume_summary, job_id, end, source_hash, summary,
                            expected_facts_generation=job["factsGeneration"],
                            expected_input_versions=fact_input_versions(snapshot["chapters"], end + 1)):
            raise LLMError(f"第{start}–{end}章在归档期间有变动，请从断点继续。", code="VOLUME_SOURCE_CHANGED", status=409)
        await self._log(job_id, "info", "volume_archive", f"已完成第 {start}–{end} 章卷摘要归档。")

    async def _calibrate(self, job, outlines, committed, running_words, word_range, auxiliary):
        if word_range[0] <= running_words <= word_range[1] or not committed:
            return
        extension_start = _number(job.get("extendedFromChapter"))
        total = job["totalChapters"]
        base = _number(job.get("wordsPerChapter")) or _WORD_TARGET_DEFAULT
        shrinking = running_words > word_range[1]
        def shrink_floor(number):
            return base if _is_finale(number, total) else 300

        pool = [chapter for number, chapter in committed.items() if number > extension_start and (
            not shrinking or _word_count(chapter) > shrink_floor(number)
        )]
        if not pool:
            return
        if shrinking:
            protected_start = total - min(3, total // 5) + 1
            chapter = max(pool, key=lambda entry: (entry["chapterNumber"] < protected_start, _word_count(entry)))
        else:
            chapter = min(pool, key=_word_count)
        number = chapter["chapterNumber"]
        floor = shrink_floor(number) if shrinking else 300
        target = max(floor, _word_count(chapter) + job["targetWords"] - running_words)
        body = await self._adjust_words(job["id"], number, chapter["content"], _word_count(chapter), target,
                                        outlines.get(number), job.get("pov"), auxiliary)
        if (body != chapter["content"] and not _PLACEHOLDERS.search(body)
                and (not shrinking or count_chinese_words(body) >= floor)):
            title_fields = await self._rewritten_title(job, chapter, body, committed.values(), auxiliary)
            saved = await _write(self.store.save_chapter, job["id"], number, {
                **chapter, **title_fields, "wordCount": count_chinese_words(body), "content": body,
                "summary": _summary(outlines.get(number), body),
                "verification": {**_dict(chapter.get("verification")), "rewrittenAfterReview": True},
                "status": "needs_review" if chapter["status"] == "needs_review" else "repaired",
                "repairCount": _number(chapter.get("repairCount")) + 1,
            }, expected_chapter=chapter, track_author_edit=False)
            if saved is None:
                saved = await asyncio.to_thread(self.store.get_chapter, job["id"], number)
            if saved is None:
                committed.pop(number, None)
            else:
                committed[number] = saved

    async def _audit_surgical_patch(self, job, chapter, outline, facts, findings, config, *, boundary_state,
                                    story_ledger, long_memory, verify_budget):
        job_id, number, original = job["id"], chapter["chapterNumber"], chapter["content"]
        plan = job.get("bookPlan")
        drifts = {}
        for item in findings:
            quote = item.get("quote")
            if quote_span(quote, original):
                identifier = item.get("driftId") or f"audit-{number}-{len(drifts) + 1}"
                drifts.setdefault(identifier, {"id": identifier, "kind": item.get("kind") or item["code"],
                                               "issue": item.get("message") or "", "fixHint": item.get("fixHint")
                                               or item.get("suggestion") or "", "quote": quote})
            if len(drifts) == 3:
                break
        if not drifts:
            return None
        view = story_ledger_view(facts, chapter_number=number, book_plan=plan)
        prompt = build_drift_patch_prompt(chapter=chapter, drifts=list(drifts.values()), book_plan=plan,
                                         ledger_view=view, boundary_state=boundary_state)
        reply = await self._request_drift_patch(job_id, config, prompt)
        raw = None if output_was_truncated(reply.get("finishReason")) else parse_json_from_llm(reply.get("text"))
        patches = _dict(raw).get("patches")
        if not isinstance(patches, list) or any(
            not isinstance(row, dict) or not isinstance(row.get("driftId"), str) or row["driftId"] not in drifts
            or type(row.get("confirmed")) is not bool
            or any(not isinstance(row[key], str) for key in ("find", "replace", "reason") if key in row)
            or row["confirmed"] and (not row.get("find", "").strip() or "replace" not in row)
            for row in patches
        ):
            raise LLMError("终审补丁回复无效，请重试。", code="AUDIT_RESPONSE_INVALID", status=502, retryable=True)
        body, accepted, rejected = apply_text_patches(original, patches, drifts, chapter_number=number, book_plan=plan)
        if any(row["reason"] != "unconfirmed" for row in rejected):
            raise LLMError("终审补丁未能应用，请重试。", code="AUDIT_RESPONSE_INVALID", status=502, retryable=True)
        if not accepted:
            return None
        args = {"chapter_number": number, "canonical_facts": facts, "pov": job.get("pov") or "第三人称限知",
                "min_words": 0, "book_plan": plan}
        if _new_hard_conflicts(run_deterministic_checks(chapter_text=original, **args)["issues"],
                               run_deterministic_checks(chapter_text=body, **args)["issues"]):
            return None
        original_delta = next((_dict(row.get("delta")) for row in _list(facts.get("factHistory"))
                               if row.get("chapter") == number), {})
        delta = None
        if touches_fact_evidence(original, accepted, original_delta):
            prompt = build_fact_extraction_prompt(
                chapter_number=number, chapter_text=body, outline=outline, canonical_facts=facts, book_plan=plan,
                story_ledger=story_ledger, long_memory=long_memory, input_budget=verify_budget,
            )
            revised_delta = await _audit_json_reply(
                self._llm(job_id, "fact_extraction", config, prompt, 0.2),
                "FACT_EXTRACTION_INVALID", "终审返修事实补提无效，请重试。",
            )
            assessment = assess_ledger_delta(revised_delta, body, view, book_plan=plan)
            before = assess_ledger_delta(original_delta, original, view, book_plan=plan)
            if _new_hard_conflicts(before["issues"], assessment["issues"]):
                return None
            delta = assessment["cleanedDelta"]
        ids = {row["driftId"] for row in accepted}
        verification, status = chapter.get("verification"), chapter["status"]
        if status == "needs_review" and isinstance(verification, dict):
            proofs = {normalize_quote(drifts[identifier]["quote"]) for identifier in ids}
            source = normalize_quote(body)
            issues = _list(verification.get("issues"))
            remaining = [item for item in issues if not (
                isinstance(quote := _dict(item).get("quote"), str)
                and normalize_quote(quote) in proofs and not locate_quote(quote, source)
            )]
            if len(remaining) < len(issues):
                verification = {**verification, "issues": remaining}
                if (all(item.get("severity") == "warning" for item in remaining)
                        and not any(item.get("priority") == "P0" for item in _list(verification.get("aiIssues")))):
                    status = "repaired"
                    verification["resolution"] = "audit_repair"
        return {"body": body, "delta": delta, "driftIds": ids, "verification": verification,
                "status": "needs_review" if status == "needs_review" else "repaired"}

    async def _repair_audit_chapters(self, job, outlines, chapters, targets, config, auxiliary, long_memory, *,
                                     rolling_arc_outlines=False, story_ledger=False):
        job_id, plan = job["id"], job.get("bookPlan")
        indices = {row["chapterNumber"]: index for index, row in enumerate(chapters)}
        budgets = resolve_stage_budgets(job)
        verify_budget, repair_budget = budgets["verify"], budgets["repair"]
        verify_config = _stage_llm_config("chapter_verify", auxiliary)
        allow_repair = _number(job.get("maxRepairRetries"), 2) > 0
        if isinstance(targets, set):
            targets = [{"chapterNumber": number, "findings": []} for number in sorted(targets & indices.keys())]
        async def repair(target):
            number, findings = target["chapterNumber"], target["findings"]
            index = indices[number]
            chapter = chapters[index]
            outline = outlines.get(number)
            facts = await asyncio.to_thread(self.store.get_canonical_facts, job_id)
            boundary = collect_boundary_state(chapters, before_chapter=number, book_plan=plan)
            whole_repairs = 0
            if any(item.get("quote") for item in findings):
                if not allow_repair:
                    return
                candidate = await self._audit_surgical_patch(
                    job, chapter, outline, facts, findings, auxiliary, boundary_state=boundary,
                    story_ledger=story_ledger, long_memory=long_memory, verify_budget=verify_budget,
                )
            else:
                result = await verify_and_repair_chapter(
                    job_id=job_id, chapter_number=number, chapter_text=chapter["content"], outline=outline,
                    canonical_facts=facts, pov=job.get("pov") or "第三人称限知", target_words=job["wordsPerChapter"],
                    llm_config=config, raw_llm_config=job.get("llmConfig"), verify_llm_config=verify_config,
                    on_usage=lambda stage, usage, duration, model: self._record_usage(job_id, stage, usage, duration, model=model),
                    long_memory=long_memory, max_retries=int(allow_repair), allow_surgical_patches=allow_repair,
                    store=self.store, client=self.client, book_plan=plan, rolling_arc_outlines=rolling_arc_outlines,
                    story_ledger=story_ledger, boundary_state=boundary, chapter_title=chapter["title"],
                    verify_input_budget=verify_budget, repair_input_budget=repair_budget, arc_plans=saved_arc_plans(job),
                )
                whole_repairs = result["repairCount"]
                candidate = ({"body": result["chapterText"], "delta": result["factsDelta"], "driftIds": (),
                              "verification": result["verification"], "status": "repaired"} if result["passed"] else None)
            if not candidate or (candidate["body"] == chapter["content"] and chapter["status"] != "needs_review"):
                return
            body, delta = candidate["body"], candidate["delta"]
            count = count_chinese_words(body)
            verification = candidate["verification"]
            if isinstance(verification, dict):
                verification = {**verification, "wordCount": count, "rewrittenAfterReview": True}
            planned = _dict(chapter.get("titleCheck")).get("planned") or chapter["title"]
            conflicts = title_body_conflicts(planned, body)
            title = (local_retitle(planned, conflicts, body) if conflicts else planned) if not (
                chapter.get("authorEdited") or number <= _number(job.get("importedChapterCount"))
            ) else None
            updated = {**chapter, "content": body, "wordCount": count, "summary": _summary(outline, body),
                       "status": candidate["status"], "verification": verification,
                       "repairCount": _number(chapter.get("repairCount")) + whole_repairs}
            if title:
                updated.update(title=title, titleCheck={"planned": planned, "final": title, "method": "local",
                                                       "conflicts": conflicts} if conflicts else None)
            next_facts = facts
            if isinstance(delta, dict):
                memory = normalize_memory_delta(delta.get("memory"), number, body, story_ledger=story_ledger,
                                                long_memory=long_memory, book_plan=plan, history=facts["factHistory"])
                delta = {key: value for key, value in delta.items() if key != "memory"}
                if memory:
                    delta["memory"] = memory
                next_facts = replace_drift_fact_deltas(facts, {number: delta}, timestamp=_now(), book_plan=plan)
            following = chapters[index + 1:] if next_facts is not facts else []
            before = await asyncio.to_thread(downstream_light_check, [chapter, *following], facts, plan)
            after = await asyncio.to_thread(downstream_light_check, [updated, *following], next_facts, plan)
            if _new_hard_conflicts(before, after):
                return
            saved = await _write(self.store.save_audit_repair, job_id, chapter, updated, facts=facts,
                                 delta=delta, drift_ids=candidate["driftIds"])
            if saved is None:
                raise LLMError("终审返修提交时源稿或事实已变更，请重试。", code="AUDIT_SOURCE_CHANGED",
                               status=409, retryable=True)
            chapters[index] = saved
            return saved

        for target in targets:
            number = target["chapterNumber"]
            if _dict(job.get("auditRepairs")).get(str(number)):
                continue
            original = chapters[indices[number]]
            if await repair(target) is None:
                if not await _write(self.store.record_audit_repair, job_id, original):
                    raise LLMError("终审返修期间源稿已变更，请重试。", code="AUDIT_SOURCE_CHANGED",
                                   status=409, retryable=True)

    async def _audit_snapshot(self, job_id, outlines, before, archive_config, *, story_ledger, rolling_arc_outlines):
        detail = await self._fresh_arc_snapshot(job_id, before, archive_config, story_ledger=story_ledger,
                                                include_missing=rolling_arc_outlines, restore_stage="full_audit")
        job, chapters = detail["job"], detail["chapters"]
        facts = _canonical_facts(job.get("canonicalFacts"))
        diagnostics = await asyncio.to_thread(collect_book_diagnostics, job, chapters, facts, outlines, saved_arc_plans(job))
        return job, chapters, facts, diagnostics

    async def _audit(self, job, outlines, config, auxiliary, long_memory, *, rolling_arc_outlines=False, story_ledger=False,
                     write_config=None, archive_config=None):
        job_id, next_chapter = job["id"], job["totalChapters"] + 1
        archive_config = archive_config or auxiliary

        async def snapshot():
            return await self._audit_snapshot(job_id, outlines, next_chapter, archive_config,
                                              story_ledger=story_ledger, rolling_arc_outlines=rolling_arc_outlines)

        await self.ensure_facts_current(job_id)
        await self._checkpoint(job_id, "full_audit", nextChapter=next_chapter)
        await self._set_stage(job_id, "full_audit", 95)
        await self._boundary_interrupt(job_id, config.get("testScenario"), "full_audit")
        await self._log(job_id, "info", "full_audit", "开始全书定稿一致性终审与四重门禁校验...")
        for chapter in await asyncio.to_thread(self.store.get_chapters, job_id):
            title, body = chapter["title"], chapter.get("content") or ""
            conflicts = title_body_conflicts(title, body)
            if conflicts and (fixed := local_retitle(title, conflicts, body)):
                await _write(self.store.save_chapter, job_id, chapter["chapterNumber"], {
                    **chapter, "title": fixed, "titleCheck": {"planned": title, "final": fixed, "method": "local",
                                                            "conflicts": conflicts},
                }, track_author_edit=False, expected_chapter=chapter)
        job, chapters, facts, diagnostics = await snapshot()
        cache = _dict(job.get("auditCache"))
        matching = cache.get("auditInputHash") == diagnostics["auditInputHash"] and isinstance(cache.get("report"), dict)
        if matching and cache.get("state") == "final" and cache.get("version") == 2:
            return cache["report"]
        attempts = max(1, int(_number(job.get("maxAuditRetries"), 2)) + 1)
        input_budget = resolve_stage_budgets(job)["audit"]
        if not cache.get("state") and job.get("auditRepairs") and not job.get("auditRepairsVersion"):
            # Legacy ledgers reserved attempts before a repair had actually run.
            job = await self._update(job_id, {"auditRepairs": {}})
        report, start_attempt = {}, 1
        if cache.get("state") == "pending":
            versions = {row["chapterNumber"]: row["version"] for row in chapters}
            saved_targets = cache.get("targets")
            stale_target = False
            if isinstance(saved_targets, list):
                pending = [target for target in saved_targets if target["state"] == "pending"]
                remaining = [target for target in pending if versions.get(target["chapterNumber"]) == target["sourceVersion"]]
                stale_target = len(remaining) != len(pending)
            elif matching:
                remaining = [target for target in select_audit_repairs(cache["report"]["blockingIssues"], {})
                             if target["chapterNumber"] in cache.get("targetChapters", [])]
            else:
                remaining = []
            await self._repair_audit_chapters(job, outlines, chapters, remaining, write_config or config,
                                              auxiliary, long_memory, rolling_arc_outlines=rolling_arc_outlines,
                                              story_ledger=story_ledger)
            job, chapters, facts, diagnostics = await snapshot()
            if not stale_target and cache.get("auditInputHash") == diagnostics["auditInputHash"]:
                report = cache["report"]
            start_attempt = min(attempts, max(1, int(_number(cache.get("attempt"), 1)) + 1))
        for attempt in range(start_attempt, attempts + 1):
            fingerprint = diagnostics["auditInputHash"]
            if report.get("auditInputHash") != fingerprint:
                plan, words, target = job.get("bookPlan"), job["totalWords"], job["targetWords"]
                committed = [row for row in chapters if _is_committed(row)]
                boundary_state = collect_boundary_state(committed, before_chapter=next_chapter, book_plan=plan)
                prompt = build_full_book_audit_prompt(
                    book_plan=plan, diagnostics=diagnostics, chapters=chapters, input_budget=input_budget,
                    rolling_arc_outlines=rolling_arc_outlines,
                    canonical_facts={**facts, "arcPlans": saved_arc_plans(job)}, boundary_state=boundary_state,
                    plan_evidence=_plan_audit_evidence(plan, committed),
                    word_stats={"targetWords": target, "totalWords": words, "totalChapters": job["totalChapters"],
                                "completedChapters": len(committed),
                                "deviationPct": round((words - target) / target * 100, 2) if target else 0},
                )
                if meta := prompt.pop("budgetMeta", None):
                    await self._log(job_id, "warn", "full_audit", "终审保留必要证据，提示词超出配置预算。", meta=meta)
                raw = await _audit_json_reply(
                    self._llm(job_id, "full_audit", config, prompt, 0.2, retries=int(attempt > 1)),
                    "AUDIT_RESPONSE_INVALID", "终审回复无效或被截断，请重新终审。",
                )
                if not valid_audit_response(raw):
                    raise LLMError("终审回复无效或被截断，请重新终审。", code="AUDIT_RESPONSE_INVALID",
                                   status=502, retryable=True)
                report = adjudicate_audit(raw, diagnostics, chapters, strict_quote=True)
            targets = ([] if report["passed"] or attempt == attempts else
                       select_audit_repairs(report["blockingIssues"], _dict(job.get("auditRepairs"))))
            versions = {row["chapterNumber"]: row["version"] for row in chapters}
            targets = [{**target, "sourceVersion": versions[target["chapterNumber"]], "state": "pending"}
                       for target in targets]
            state = "pending" if targets else "final"
            await self._update(job_id, {"auditCache": {"version": 2, "auditInputHash": fingerprint, "diagnostics": diagnostics,
                                                      "state": state, "attempt": attempt, "report": report,
                                                      "targets": targets,
                                                      "targetChapters": [target["chapterNumber"] for target in targets]}})
            if not targets:
                break
            await self._checkpoint(job_id, "audit_revising", nextChapter=next_chapter, attempt=attempt)
            await self._log(job_id, "warn", "full_audit", f"全书终审第 {attempt} 次存在阻塞问题，正在复修受影响章节...")
            await self._repair_audit_chapters(job, outlines, chapters, targets, write_config or config, auxiliary, long_memory,
                                              rolling_arc_outlines=rolling_arc_outlines, story_ledger=story_ledger)
            job, chapters, facts, diagnostics = await snapshot()
        return report

    async def _completion_gate(self, job, report, word_range, *, outlines=None):
        detail = await asyncio.to_thread(self.store.job_detail, job["id"], public=False)
        job, chapters = detail["job"], detail["chapters"]
        facts = _canonical_facts(job.get("canonicalFacts"))
        outlines = _saved_outlines(job) if outlines is None else outlines
        arcs = saved_arc_plans(job)
        if report.get("auditInputHash") and report["auditInputHash"] != audit_input_hash(job, chapters, facts, outlines, arcs):
            diagnostics = await asyncio.to_thread(collect_book_diagnostics, job, chapters, facts, outlines, arcs)
            report.clear()
            report.update(adjudicate_audit({"passed": False, "summary": "终审期间正文或事实发生变化，请重新终审。"},
                                           diagnostics, chapters))
        words, target, total = job["totalWords"], job["targetWords"], job["totalChapters"]
        complete = completion_chapters_valid(chapters, total)
        export_valid = False
        try:
            export_valid = all(_export(job, chapters, fmt)["content"].strip() for fmt in ("txt", "md"))
        except (ValueError, TypeError, KeyError):
            pass
        checks = {"chaptersComplete": complete, "wordCountInRange": word_range[0] <= words <= word_range[1],
                  "auditPassed": report.get("passed") is True, "exportValid": export_valid}
        local = report.get("localDiagnostics", {})
        revision_chapters = report.get("issueChapters", [])
        if report.get("verdict") == "revise_recommended" and not revision_chapters:
            revision_chapters = sorted({item["chapterNumber"] for item in local.get("capItems", [])
                                        if "chapterNumber" in item})
        return {"passed": all(checks.values()), **checks, "totalWords": words, "targetWords": target,
                "allowedRange": list(word_range), "auditInputHash": report.get("auditInputHash"),
                "needsReviewChapters": [ch["chapterNumber"] for ch in chapters if ch["status"] == "needs_review"],
                "verdict": report.get("verdict"), "score": report.get("score"), "rawScore": report.get("rawScore"),
                "scoreCap": report.get("auditScoreCap"), "hardBlockerCount": len(report.get("blockingIssues", [])),
                "localDiagnostics": local, "unresolvedDrifts": report.get("unresolvedDrifts", []),
                "revisionEntry": {"route": "evaluation", "chapters": revision_chapters}}

    async def _finish(self, job, config, report, gate):
        job_id = job["id"]
        if job.get("enableEvaluation"):
            await self._log(job_id, "info", "evaluation", "正在启动完本后六维模型评估与 AI 味排查...")
            ev = _dict(job.get("evalConfig"))
            provider = ev.get("provider") or config.get("provider") or "vertex"
            definition = get_provider_definition(provider) or {}
            separate_vertex = provider != "vertex" and definition.get("transport") == "vertex"
            model = config.get("model")
            light = model
            if separate_vertex and provider != config.get("provider"):
                model = (await asyncio.to_thread(self.store.get_provider_config, provider)).get("model")
                light = model
            elif separate_vertex:
                light = config.get("lightModel") or model
            try:
                await evaluate_book(
                    self.store, job_id, mode=ev.get("mode") or "full", provider=provider,
                    flash_provider=ev.get("flashProvider") or provider,
                    flash_model=ev.get("flashModel") or ("gemini-3.8-flash" if provider == "vertex" else light),
                    pro_provider=ev.get("proProvider") or provider,
                    pro_model=ev.get("proModel") or ("gemini-3.1-pro-preview" if provider == "vertex" else model),
                    use_saved_connection=ev.get("useSavedConnection"), use_saved_flash_connection=ev.get("useSavedFlashConnection"),
                    use_saved_pro_connection=ev.get("useSavedProConnection"), client=self.client,
                    on_progress=lambda message: self._publish(job_id, "job:log", ts=_now(), level="info",
                                                              stage="evaluation", message=message),
                )
            except Exception as error:
                await self._log(job_id, "warn", "evaluation", f"完本后评估未完成（正文已保存）：{error}")
        def current_hash(saved, chapters):
            return audit_input_hash(saved, chapters, _canonical_facts(saved.get("canonicalFacts")),
                                    _saved_outlines(saved), saved_arc_plans(saved))

        current = await _write(self.store.finish_audited_job, job_id, report, gate, current_hash)
        if current["status"] != "completed":
            self._publish(job_id, "job:error", job=current, error=current["error"])
            return
        pending = len(gate["needsReviewChapters"])
        note = f"，{pending} 章待复核" if pending else ""
        await self._log(job_id, "info", "completed",
                        f"全书生成完成并通过四重门禁！共 {current['completedChapters']} 章，总计 {current['totalWords']} 字{note}")
        self._publish(job_id, "job:completed", job=await self._job(job_id))
