"""Exact, bounded edits for unpublished manuscripts."""

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from difflib import SequenceMatcher
from itertools import combinations

from .arc_planning import character_name_registry
from .chapter_style import _STYLE_DIALOGUE, diagnose_chapter_style
from .storage import count_chinese_words


_SCALAR = (r"[+＋\-－]?(?:[0-9０-９]+(?:[,，.．:/：][0-9０-９]+)*[十百千万亿兆]*|"
           r"[零〇一二两三四五六七八九十百千万亿兆壹贰叁肆伍陆柒捌玖拾佰仟]+"
           r"(?:点[零〇一二两三四五六七八九]+)?)")
_MEASURES = (
    "平方公里 平方千米 平方厘米 平方毫米 平方米 立方公里 立方米 立方厘米 立方毫米 "
    "公里 千米 厘米 毫米 微米 纳米 公斤 千克 毫克 微克 毫升 微升 千瓦时 光年 海里 "
    "人民币 美元 万美元 亿元 万元 千元 百元 万亿 公顷 小时 分钟 秒钟 块钱 "
    "km² cm² mm² m² km³ cm³ mm³ m³ km cm mm µm μm kg mg µg μg ml µl μl kWh "
    "m g l L t h s km2 cm2 mm2 m2 km3 cm3 mm3 m3 % ％"
).split()
_CLASSIFIERS = (
    "元块角分克斤两吨里米尺丈亩石贯文毫升天日月年时秒岁"
    "个件次份名人本张枚级层步点瓶箱盒袋包罐桶支颗片粒双对只匹头辆艘架座间套把台根条卷排册杯碗盘滴"
    "盏丝抹扇口节段寸磅码加斗担株棵朵枝束捆幅副面封笔宗场轮局回遍趟圈道缕绺幢栋截"
)
_UNIT = "|".join(re.escape(unit) for unit in sorted(set(_MEASURES) | set(_CLASSIFIERS), key=lambda s: (-len(s), s)))
_NUMBERS = re.compile(rf"{_SCALAR}(?:[ \t]*(?:{_UNIT}))?", re.I)
_SUPER_EXP = r"(?:\^?[+-]?[0-9]+|[⁺⁻]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)"
_LATIN_SYMBOLS = r"[A-Za-zµμΩ°℃℉%％]+"
_LATIN_FACTOR = rf"{_LATIN_SYMBOLS}(?:{_SUPER_EXP})?"
_UNIT_SPACE = r"[ \t\u00a0\u2009]"
_LATIN_OP = rf"{_UNIT_SPACE}*(?:/|[·⋅∙•×*‧]){_UNIT_SPACE}*"
_UNIT_SYMBOL = (
    r"(?:da|[YZEPTGMkhdcmµμnpf])?(?:m|g|s|A|K|mol|cd|L|l|Hz|N|Pa|J|W|C|V|F|Ω|S|Wb|T|H|lm|lx|"
    r"Bq|Gy|Sv|kat|bar|h|hr|min|sec|eV|rad|sr|Wh|Ah)"
    r"|°C|°F|℃|℉|%|％|ppm|ppb|pH|dB|rpm|bps|atm|psi|mmHg|cal|kcal|in|ft|yd|mi|oz|lb|gal|px|pt|KB|MB|GB|TB|t"
    r"|(?:Ki|Mi|Gi|Ti|Pi|Ei)(?:B|b|bit)"
    r"|[mkMµμn]?IU|[kM]?Da|[kMG]?bp|Torr|torr|meq|eq|mOsm|Osm|dBm|fps|dpi|ppi|kbps|Mbps|Gbps"
)
_STANDALONE_FACTOR = rf"(?:{_LATIN_SYMBOLS}{_SUPER_EXP}|{_UNIT_SYMBOL})(?![A-Za-zµμΩ])"
_FIRST_FACTOR = rf"(?:{_LATIN_FACTOR}(?={_LATIN_OP}{_LATIN_FACTOR})|{_STANDALONE_FACTOR})"
_LATIN_UNIT = rf"{_FIRST_FACTOR}(?:{_LATIN_OP}{_LATIN_FACTOR}|{_UNIT_SPACE}+{_STANDALONE_FACTOR})*"
_QUANTITY = re.compile(rf"{_SCALAR}(?:[ \t]*(?:{_LATIN_UNIT}|(?!{_LATIN_SYMBOLS})(?:{_UNIT})|[\u3400-\u9fff]))?")
_UNIT_TAIL = re.compile(r"(?:(?!的|地|得|了|着|过|在|为|是|与|和|且|或|而|并)[\u3400-\u9fff])+")
_IDIOM_END = re.compile(r"(?:笑意|笑容|微笑|苦笑|冷笑|忧色|喜色|神色|惊讶|犹豫|迟疑|疑惑|不安|怒意|怜悯)")
_TIME_NEGATION = re.compile(
    r"从未|没有|并非|不再|不能|不会|不曾|不是|还没|尚未|尚无|禁止|未|无|不|没|否|"
    r"之前|之后|以前|以后|此前|此后|先前|随后|当时|翌日|昨日|明日|今天|明天|昨天|次日|"
    r"同时|刚才|已经|将要|尚且|仍然|先|再|才"
)
_PARAGRAPH = re.compile(r"[^\r\n]+")

_INSTANT = tuple("刹那 刹那间 转眼 转眼间 转瞬 立时 当下 登时 旋即 顷刻 顷刻间 随即 霎时 霎时间 这一刻 眨眼间 当即".split())
_SUDDEN = ("忽地", "倏地", "陡然", "猛地", "突然")
_TRACE = ("几分", "淡淡", "浅浅", "微弱", "些许", "一缕", "隐约")
_SAFE_STYLE_REPLACEMENTS = {
    "瞬间": _INSTANT + _SUDDEN,
    "骤然": _SUDDEN,
    "死寂": ("沉寂", "静默", "寂然无声"),
    "仿佛": ("好似", "好像", "似乎", "宛如", "犹如"),
    "一丝": _TRACE,
    "一抹": _TRACE,
    "嘴角": ("唇边", "口角"),
    "唇角": ("唇边", "口角"),
    "瞳孔骤缩": ("瞳仁猛缩", "瞳仁陡缩"),
    "瞳孔一缩": ("瞳仁一紧", "瞳仁缩紧"),
    "瞳孔微缩": ("瞳仁略缩",),
    "瞳孔紧缩": ("瞳仁收紧",),
    "瞳孔收缩": ("瞳仁收紧",),
    "指节泛白": ("指节褪去血色",),
    "指节发白": ("指节褪去血色",),
    "指节捏得发白": ("指节捏得泛白",),
    "喉结滚动": ("喉结起伏",),
    "喉结滑动": ("喉结起伏",),
    "全场死寂": ("四下静默", "全场寂然无声"),
    "鸦雀无声": ("一片静默",),
    "落针可闻": ("四下寂然",),
}
for _gasp in ("凉气", "冷气"):
    for _gasp_count in ("", "一口", "了一口"):
        _SAFE_STYLE_REPLACEMENTS[f"倒吸{_gasp_count}{_gasp}"] = (
            f"猛吸{_gasp_count}{_gasp}", f"急吸{_gasp_count}{_gasp}",
        )


@dataclass(frozen=True)
class Target:
    id: str
    start: int
    end: int
    old: str
    expected: str | None = None
    editable_spans: tuple[tuple[int, int], ...] = ()
    idiom_spans: tuple[tuple[int, int], ...] = ()
    safe_replacements: tuple[tuple[str, ...], ...] = ()
    alias_check: str | None = None


def body_hash(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def exact_span(text, passage):
    if not isinstance(passage, str) or not passage.strip():
        return None
    start = text.find(passage)
    if start < 0 or text.find(passage, start + 1) >= 0:
        return None
    return start, start + len(passage)


def protected_names(book_plan, facts):
    names = set()
    rows = [row for group in character_name_registry(book_plan, facts).values() for row in group]
    rows.extend((facts or {}).get("characters", {}).values())
    locks = (book_plan or {}).get("canonLocks") or {}
    rows.extend(locks.get("identityAliases") or ())
    for row in rows:
        if not isinstance(row, dict):
            continue
        for key in ("name", "character", "aliases", "alias", "publicName", "realName", "nickname", "identityAliases"):
            value = row.get(key)
            for name in value if isinstance(value, list) else (value,):
                if isinstance(name, str) and name:
                    names.add(name)
    return sorted(names, key=lambda name: (-len(name), name))


def style_targets(text, blockers, *, recent_chapters=None, reaction_history=None, chapter_number=1):
    required, spans, editable, idioms = {}, {}, {}, {}
    diagnostics = list(diagnose_chapter_style(text, recent_chapters=recent_chapters,
                                             reaction_history=reaction_history, chapter_number=chapter_number))
    for issue in blockers:
        if issue.get("type") != "ai_flavor" or issue.get("priority") == "P0":
            return []
        rule = issue.get("rule")
        matches = [hit for hit in diagnostics if hit["rule"] == rule and
                   (not issue.get("reactionFamily") or issue["reactionFamily"] == hit["family"])]
        if not matches:
            return []
        for hit in matches:
            start, end = hit["sentenceSpan"]
            requirement = rule, hit["family"]
            required[requirement] = hit["excess"]
            safe = {(a - start, b - start) for a, b in hit["editableSpans"]
                    if text[a:b] in _SAFE_STYLE_REPLACEMENTS}
            if (safe and end - start <= 320 and exact_span(text, text[start:end]) == (start, end)
                    and not _STYLE_DIALOGUE.search(text[start:end])):
                spans.setdefault((start, end), Counter())[requirement] += 1
                editable.setdefault((start, end), set()).update(safe)
                a, b = hit["span"]
                if (hit["family"] == "filler" and text[a:b] in ("一丝", "一抹")
                        and _IDIOM_END.match(text, b)):
                    idioms.setdefault((start, end), set()).add((a - start, b - start))

    # Bound the search across long chapters while preferring sentences that clear multiple blockers.
    pool = sorted(
        (span for span in spans if all(b <= c for (_, b), (c, _) in
                                       zip(sorted(editable[span]), sorted(editable[span])[1:]))),
        key=lambda span: (-sum(spans[span].values()), span),
    )[:16]
    for count in range(1, min(5, len(pool)) + 1):
        for subset in combinations(pool, count):
            coverage = sum((spans[span] for span in subset), Counter())
            if required and all(coverage[key] >= excess for key, excess in required.items()):
                return [Target(str(i), start, end, text[start:end],
                               editable_spans=tuple(sorted(editable[start, end])),
                               idiom_spans=tuple(sorted(idioms.get((start, end), ()))),
                               safe_replacements=tuple(_SAFE_STYLE_REPLACEMENTS[text[start+a:start+b]]
                                                       for a, b in sorted(editable[start, end])))
                        for i, (start, end) in enumerate(sorted(subset), 1)]
    return []


def numeric_tokens(text):
    return _NUMBERS.findall(text)


def _style_numbers(text, exempt=()):
    for match in _QUANTITY.finditer(text):
        if match.start() in exempt:
            continue
        end = match.end()
        # Keep an unclassified CJK continuation through the next grammatical boundary.
        if tail := _UNIT_TAIL.match(text, end):
            end = tail.end()
        yield text[match.start():end]


def paragraph_targets(text, replacements, *, opening_only=False, quoted_values=(), alias_values=()):
    paragraphs = [paragraph for paragraph in _PARAGRAPH.finditer(text) if paragraph[0].strip()]
    if opening_only:
        paragraphs = paragraphs[:2]
    grouped = {}
    for old, new in replacements:
        span = exact_span(text, old)
        if not span or not new or old == new:
            return []
        paragraph = next((p for p in paragraphs if p.start() <= span[0] < span[1] <= p.end()), None)
        if paragraph is None or len(paragraph[0]) > 800:
            return []
        grouped.setdefault(paragraph.span(), []).append((span[0] - paragraph.start(), old, new))
    targets = []
    for i, ((start, end), edits) in enumerate(sorted(grouped.items()), 1):
        old = text[start:end]
        expected, quote_check, alias_check, right = old, old, old, len(old)
        for offset, before, after in sorted(edits, reverse=True):
            if offset + len(before) > right:
                return []
            expected = expected[:offset] + after + expected[offset + len(before):]
            if (before, after) not in quoted_values:
                quote_check = quote_check[:offset] + after + quote_check[offset + len(before):]
            # The exact scoped account has already been verified by the caller.
            # Keep the rest of the paragraph visible to the alias recheck.
            alias_value = "\ufffc" if (before, after) in alias_values else after
            alias_check = alias_check[:offset] + alias_value + alias_check[offset + len(before):]
            right = offset
        if _STYLE_DIALOGUE.findall(old) != _STYLE_DIALOGUE.findall(quote_check):
            return []
        targets.append(Target(str(i), start, end, old, expected,
                              alias_check=alias_check if alias_check != expected else None))
    return targets if 1 <= len(targets) <= 2 else []


def _unique_object(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate JSON key")
    return result


def strict_json(text):
    def reject_constant(value):
        raise ValueError(value)

    return json.loads(text, object_pairs_hook=_unique_object, parse_constant=reject_constant)


def _style_substitutions(target, new):
    if not target.editable_spans or len(target.editable_spans) != len(target.safe_replacements):
        return None
    pieces, cursor = [], 0
    for (start, end), replacements in zip(target.editable_spans, target.safe_replacements):
        if not cursor <= start < end <= len(target.old):
            return None
        pieces.append(re.escape(target.old[cursor:start]))
        choices = (target.old[start:end], *replacements)
        pieces.append("(" + "|".join(map(re.escape, choices)) + ")")
        cursor = end
    pieces.append(re.escape(target.old[cursor:]))
    return re.fullmatch("".join(pieces), new)


def apply_edits(text, digest, targets, response, *, names=(), evidence=(), min_words=0, max_words=None):
    """Validate the entire authorized edit set before replacing any characters."""
    if not targets or digest != body_hash(text):
        return None
    try:
        raw = strict_json(response)
    except (TypeError, ValueError, RecursionError):
        return None
    if not isinstance(raw, dict) or set(raw) != {"edits"} or not isinstance(raw["edits"], list):
        return None
    by_id = {target.id: target for target in targets}
    if len(by_id) != len(targets) or len(raw["edits"]) != len(targets):
        return None
    edits, exempt = [], set()
    for entry in raw["edits"]:
        if (not isinstance(entry, dict) or set(entry) != {"id", "old", "new"}
                or not all(isinstance(entry[key], str) for key in entry)):
            return None
        target = by_id.pop(entry["id"], None)
        old, new = entry["old"], entry["new"]
        if (target is None or old != target.old or exact_span(text, old) != (target.start, target.end)
                or old == new or not new.strip() or re.search(r"[\r\n]", new)
                or any(0xD800 <= ord(char) <= 0xDFFF for char in new)):
            return None
        new_exempt = []
        if target.expected is not None:
            if new != target.expected:
                return None
        else:
            substitutions = _style_substitutions(target, new)
            if substitutions is None:
                return None
            changes = [(i1, i2, j2 - j1) for tag, i1, i2, j1, j2 in
                       SequenceMatcher(None, old, new, autojunk=False).get_opcodes() if tag != "equal"]
            if (sum(max(i2 - i1, width) for i1, i2, width in changes) > len(old) * 0.35
                    or _TIME_NEGATION.findall(new) != _TIME_NEGATION.findall(old)):
                return None
            for index, (a, b) in enumerate(target.editable_spans, 1):
                if (a, b) in target.idiom_spans and substitutions[index] != old[a:b]:
                    exempt.add(target.start + a)
                    new_exempt.append(substitutions.start(index))
        edits.append((target.start, target.end, new, new_exempt))
    pieces, result_exempt, offset, cursor = [], set(), 0, 0
    for start, end, new, new_exempt in sorted(edits):
        if start < cursor:
            return None
        pieces.extend((text[cursor:start], new))
        result_exempt.update(start + offset + index for index in new_exempt)
        offset += len(new) - (end - start)
        cursor = end
    result = "".join(pieces) + text[cursor:]
    style_edit = any(target.expected is None for target in targets)
    if (style_edit and _STYLE_DIALOGUE.findall(result) != _STYLE_DIALOGUE.findall(text)
            or re.findall(r'[“”「」『』"‘’＂]', result) != re.findall(r'[“”「」『』"‘’＂]', text)):
        return None
    if names:
        pattern = re.compile("|".join(re.escape(name) for name in names))
        if pattern.findall(result) != pattern.findall(text):
            return None
    if any(text.count(quote) != result.count(quote) for quote in evidence if quote):
        return None
    words = count_chinese_words(result)
    if style_edit:
        if (words < count_chinese_words(text)
                or list(_style_numbers(result, result_exempt)) != list(_style_numbers(text, exempt))
                or _TIME_NEGATION.findall(result) != _TIME_NEGATION.findall(text)):
            return None
    if words < min_words or max_words is not None and words > max_words:
        return None
    return result


def build_patch_prompt(stage, text, targets, issues, *, authority=None):
    material = []
    for target in targets:
        before = text[max(0, target.start - 240):target.start].rstrip()
        after = text[target.end:target.end + 240].lstrip()
        if target.expected is None:
            preceding = list(re.finditer(r"[。！？!?\n]", before))
            if len(preceding) >= 2:
                before = before[preceding[-2].end():]
            following = re.search(r"[。！？!?\n]", after)
            if following:
                after = after[:following.end()]
        else:
            before = before.rsplit("\n", 1)[-1]
            after = after.split("\n", 1)[0]
        row = {"id": target.id, "old": target.old, "before": before, "after": after}
        if target.expected is not None:
            row["authorizedNew"] = target.expected
        else:
            row["editableSpans"] = target.editable_spans
            row["safeReplacements"] = target.safe_replacements
        material.append(row)
    return {
        "system": (f"[TASK:{stage.upper()}]\n仅编辑指定原文，照录 id 和 old，new 保留对白、人物、非冲突数值、"
                   "单位、否定和时序。只返回严格 JSON 对象：{\"edits\":[{\"id\":\"1\",\"old\":\"原文\",\"new\":\"修订\"}]}。"
                   "不得增加、遗漏或移动条目。有 editableSpans 时只修改 old 中这些字符区间，其他字符原样保留。"
                   "每个区间仅可原样保留或从 safeReplacements 中同序的候选列表选一个完整替换。"),
        "prompt": json.dumps({"sha256": body_hash(text), "targets": material, "issues": issues,
                              "authority": authority}, ensure_ascii=False),
    }
