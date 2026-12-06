"""Validation and prompt projections for rolling story arcs."""

import re
import unicodedata
from itertools import islice


CANON_LOCKS_MARKER = "[BOOK_PLAN_CANON_LOCKS]"
SKELETON_CODES: dict[str, str] = {
    "betrayal": "内部背叛",
    "deadline": "限时危机",
    "investigation": "调查解谜",
    "confrontation": "正面对决",
    "negotiation": "交易博弈",
    "showcase": "公开展示/打脸",
    "acquisition": "获取资源情报",
    "reward": "结算收益升级",
    "reveal": "秘密身份揭露",
    "pursuit": "追逃潜入",
    "relationship": "情感羁绊",
    "loss": "代价挫败",
    "scheme": "布局反转",
    "respite": "日常喘息",
    "expansion": "舞台势力扩张",
    "trial": "审讯对质",
}
_CHAPTER_TITLE = re.compile(r"^(?:#{1,6}\s*)?第\s*\d+\s*章[\s:：—-]*")
_CJK_RUN = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff]+")
_GENERIC_THEMES = {"主角", "反派", "人物", "故事", "冲突", "反转", "危机", "揭示", "调查", "对决",
                   "剧情推进", "主线推进", "危机升级", "关键线索", "发现线索", "揭开真相", "终局收束"}


_EXIT_PLANS = {
    "retain": "retain",
    "keep": "retain",
    "保留": "retain",
    "留存": "retain",
    "继续": "retain",
    "exit": "exit",
    "退场": "exit",
    "下线": "exit",
    "败亡": "exit",
    "清除": "exit",
    "background": "background",
    "转幕后": "background",
    "幕后": "background",
    "潜伏": "background",
}


def _text(value):
    return " ".join(value.split()) if isinstance(value, str) else ""


def _clip(value, limit):
    text = _text(value)
    if len(text) <= limit:
        return text
    return text[:limit].rstrip("，,、；;：:（(")


def _key(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", value)).casefold().rstrip("。.!！")


def normalize_character_name(value):
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", _text(value))).casefold()


def character_name_registry(book_plan, facts, *, before_chapter=None):
    """Group known identities by full name, keeping deliberately repeated cast names."""
    plan = book_plan if isinstance(book_plan, dict) else {}
    facts = facts if isinstance(facts, dict) else {}
    result = {}
    cast = plan.get("mainCharacters")
    for row in cast if isinstance(cast, list) else ():
        if isinstance(row, dict) and (key := normalize_character_name(row.get("name"))):
            result.setdefault(key, []).append(row)
    stored = facts.get("characters")
    for name, value in stored.items() if isinstance(stored, dict) else ():
        row = value if isinstance(value, dict) else {}
        source = row.get("sourceChapter")
        if (before_chapter is not None and type(source) is int and source >= before_chapter):
            continue
        label = row.get("name") or name
        if (key := normalize_character_name(label)) and key not in result:
            result[key] = [{**row, "name": label}]
    return result


def normalize_canon_locks(raw):
    if not isinstance(raw, dict):
        return None
    remaining, seen, result = 420, set(), {}

    def take(value, limit):
        nonlocal remaining
        text = _text(value)
        limit = min(limit, remaining)
        if len(text) > limit:
            end = max((stop.end() for stop in re.finditer(r"[。！？!?][”’」』]?", text) if stop.end() <= limit),
                      default=0)
            text = text[:end]
        identity = _key(text)
        if not identity or identity in seen:
            return None
        seen.add(identity)
        remaining -= len(text)
        return text

    for name in ("powerScale", "currencyAndEra"):
        if text := take(raw.get(name), 100):
            result[name] = text
    for name, count, limit in (("worldTaboos", 3, 45), ("keyAssets", 4, 50)):
        values = raw.get(name)
        if not isinstance(values, list):
            continue
        entries = []
        for value in values:
            if text := take(value, limit):
                entries.append(text)
                if len(entries) == count:
                    break
        if entries:
            result[name] = entries
    return result or None


def arc_chapter_span(start, total):
    remaining = total - start + 1
    if not 1 <= start <= total:
        raise ValueError("起始章超出全书范围。")
    return (remaining, remaining) if remaining <= 6 else (3, min(6, remaining - 3))


def normalize_skeleton(raw) -> list[str]:
    result = []
    for value in raw if isinstance(raw, list) else ():
        code = _text(value)
        if code in SKELETON_CODES and (not result or code != result[-1]):
            result.append(code)
            if len(result) == 5:
                break
    return result


def skeleton_similarity(a, b) -> float:
    if not a or not b:
        return 0.0
    left, right = set(a), set(b)
    lcs = [0] * (len(b) + 1)
    for code in a:
        diagonal = 0
        for index, other in enumerate(b, 1):
            previous = lcs[index]
            lcs[index] = diagonal + 1 if code == other else max(lcs[index - 1], previous)
            diagonal = previous
    return 0.5 * len(left & right) / len(left | right) + 0.5 * lcs[-1] / max(len(a), len(b))


def derive_arc_themes(row, arc_plan=None) -> list[str]:
    raw = row.get("themes")
    if isinstance(raw, list) and raw and all(_text(value) for value in raw):
        return raw
    return list(dict.fromkeys(tag[:20] for tag in _arc_theme_evidence(row, arc_plan)))


def _arc_theme_evidence(row, arc_plan=None):
    raw = row.get("themes")
    points = (entry.get("text") for key in ("usedBeats", "turningPoints")
              if isinstance(rows := row.get(key), list)
              for entry in rows if isinstance(entry, dict) and _text(entry.get("text")))
    titles = ((arc_plan or {}).get("arcTitle"), row.get("arcTitle"))
    explicit = raw if isinstance(raw, list) else ()
    return list(dict.fromkeys(tag for value in (*explicit, *titles, *points, row.get("mainline")) if (tag := _text(value))))


def _theme_tags(themes):
    for row in themes:
        for tag in row["tags"]:
            key = _key(tag)
            if len(key) >= 2 and key not in _GENERIC_THEMES:
                yield f"{row['range']}:{tag}", key


def _matches_theme(tag, context, width):
    if tag in context:
        return True
    grams = {run[index:index + width] for run in _CJK_RUN.findall(tag) for index in range(len(run) - width + 1)}
    return any(gram in context for gram in grams - _GENERIC_THEMES)


def theme_hits(themes, context_text, *, limit=4) -> list[str]:
    context = _key(_text(context_text))
    return list(islice((label for label, tag in _theme_tags(themes) if _matches_theme(tag, context, 2)), limit))


_ACTION_WORDS = (
    ("sale", r"兜售|推销|出售|售卖|倒卖|贩卖|转卖|开卖|销售|卖出"),
    ("replace", r"改用|替换|换成|换用|改成|改"),
    ("seize", r"没收|夺取|缴获|抢夺|收缴|抢占|夺回"),
    ("destroy", r"销毁|烧毁|焚毁|摧毁|击碎|砸毁"),
    ("expose", r"公布|公开|曝光|揭露|揭穿|揭开|披露"),
    ("verify", r"核验|核对|查明|验明|查验|验证"),
    ("defeat", r"击败|战胜|打倒|挫败|打败|击溃"),
    ("seal", r"封存|封印|封禁|查封"),
    ("deliver", r"交割|移交|交付|交还|归还"),
    ("rescue", r"救出|营救|解救|救回"),
    ("claim", r"收购|买下|购入|购得|买进"),
    ("arrest", r"抓获|拘捕|缉拿|抓捕|逮捕"),
)
_ACTION = re.compile("|".join(f"(?P<{name}>{pattern})" for name, pattern in _ACTION_WORDS))
_PREVENTION = r"阻止|阻挠|拦下|制止|禁止|防止|避免|拒绝让"
_CLAUSE_REVERSAL = r"最终还是|结果还是|但是|然而|仍然|还是|反而|终于|转而|却|但"
_ACTION_REVERSAL = rf"{_CLAUSE_REVERSAL}|最终|不得不|不能不|只好|只得|被迫|只能|终究|终归"
_MODIFIER_STOP = (
    rf"{_ACTION_REVERSAL}"
    r"|的(?!面前|身边|身旁|眼前|手中|手里|院[中里]|房[中里]|屋[中里]|门[口前]|家中|背后|身后)"
    r"|便|就|才|后(?![院门山厨台方面边堂屋室殿街巷窗墙])|然后|接着"
)
# An immediately following 随后 can modify the same negated action.
_ACTION_MODIFIERS = rf"(?=.{{0,16}}$)(?:[ \t]*随后)?(?:(?!{_MODIFIER_STOP})[\u3400-\u9fff\t ])*$"
_NON_EVENT_PREFIX = re.compile(
    rf"(?!{_ACTION_REVERSAL})(?:不愿(?:意)?|不想|不肯|不敢|不会|不再|不能|不打算|没打算|没有打算|并无打算|无意|无心|拒绝|"
    rf"否认|反对|抵制|放弃|{_PREVENTION}|免于|未曾|尚未|并未|没有|还没|还未|岂肯|岂会|绝不|决不|"
    r"暂不|暂未|未能|没能|从未|打算|计划|意欲|拟|准备|试图|企图|尝试|想要|"
    r"曾经|昔日|回忆|复盘|吸取|善后|不曾|险些|差点(?:儿)?|"
    r"没(?=在|于|从|向|对|给|跟|和|同|把|将|当众|亲自|亲手|偷偷|立刻|马上|再次|继续))"
    rf"{_ACTION_MODIFIERS}"
    r"|(?<![毫绝岂能得无莫不])(?:未|不|没)(?:曾|再|会|能|去|被)?$"
)
_PREVENTED_ACTION = re.compile(
    rf"(?P<failed>未能|没能|无法|不能|从未|未曾|尚未|并未|没有)?(?:{_PREVENTION})"
    rf"{_ACTION_MODIFIERS}"
)
_EVENT_CLAUSES = re.compile(r"[，、,：:。；;！？!?\n]")
_ACTION_LINK = re.compile(r"^(?:\s|再|又|并且|并|接着|然后|还|继而|把|将)*$")
_PURPOSE = re.compile(r"(?:以便|用来|为了|以|来|好)(?:\s|再次|重新|彻底)*$")
_NEXT_ACTION = re.compile(r"(?:以便|用来|为了|然后|接着|继而|而后|并且|以|来|好|再|又|并|让|把|将)$")
_OBJECT_END = re.compile(
    rf"之后|以后|之前|以前|随后|然后|接着|随即|并且|进而|以便|用来|为了|从而|导致|致使|因此|于是|以致|{_CLAUSE_REVERSAL}"
    # Single-character connectives also occur inside nouns. Guard their word
    # edges, then accept the following clause without guessing its verb.
    r"|(?:(?<=.{2})(?<![背此事以之然随而最先前身幕脑午日今往])后"
    r"(?!(?:的|之|果|续|患|遗症|勤|盾|援|宫|备|期|半段|排|座)|[人代者](?=$|[的之中里世辈间内]))"
    r"|(?<![之以此当目先最眼面从向朝门窗车])前(?![方面边线锋景台门院途程排座任辈夜夕提兆往的])"
    r"|(?<![合兼归])并(?![购联列发集行轨])|再(?![版生审现会见])|又|(?<![人天英口文])才(?![能华艺智干])"
    r"|(?<![方随顺简轻])便(?![利签条笺车装当])|就(?![业职任绪])"
    r"|(?<![可得难足予所加给])以(?![上下载内外往来至及])"
    r"|(?<![未原后向由往从归下上进出起回])来(?![源历路信文客访头往年龙的]))(?=[ \t]*[\u3400-\u9fff])"
)
_ACTION_NOUN = re.compile(r"记录|报告|鉴定|清单|资料|笔录|凭证")
_RETROSPECTIVE = re.compile(r"回忆|回想|复盘|追述|提起当年|曾经|昔日")
_REPLAY_CUE = re.compile(r"(?:重新|再次|重演)(?:\s|开始|尝试|亲自|亲手|彻底)*$")
_ENTITY_SUFFIX = re.compile(r"[\u3400-\u9fff]{2,14}(?:集团|公司|工厂|商会|公会|学院|研究所|车站|老宅|码头)")
_GENERIC_ENTITIES = {"集团", "公司", "组织", "部门", "协会", "商会", "工厂", "公会", "学院", "研究所",
                     "车站", "老宅", "码头", "机构", "团队", "行动", "调查", "处理", "善后", "合作", "争斗"}


def arc_entity_names(book_plan, facts, archives=()):
    names = set()
    book_plan = book_plan or {}
    for row in (row for group in character_name_registry(book_plan, facts).values() for row in group):
        names.add(_text(row.get("name")))
        for key in ("aliases", "alias", "realName", "publicName", "nickname"):
            value = row.get(key)
            for name in value if isinstance(value, list) else (value,):
                names.add(_text(name))
    names.add(_text(book_plan.get("title")))
    for field in ("locations", "organizations"):
        rows = (facts or {}).get(field)
        if isinstance(rows, dict):
            names.update(_text(name) for name in rows)
    worldview = book_plan.get("worldview")
    if isinstance(worldview, dict):
        for field in ("setting", "factions", "locations", "organizations", "terminology"):
            entries = worldview.get(field)
            if isinstance(entries, dict):
                names.update(_text(name) for name in entries)
            elif isinstance(entries, list):
                names.update(_text(row.get("name") if isinstance(row, dict) else row) for row in entries)
            elif isinstance(entries, str):
                names.update(re.findall(r"[「《“]([^」》”]{2,24})[」》”]", entries))
    locks = book_plan.get("canonLocks")
    if isinstance(locks, dict):
        for row in locks.get("identityAliases") or ():
            if isinstance(row, dict):
                names.add(_text(row.get("alias")))
    occurrences = {}
    for row in archives:
        source = _chapter_range(row)
        for _, entity in re.findall(r"([「《“])([^」》”]{2,24})[」》”]", str(row.get("mainline") or "")):
            if _ENTITY_SUFFIX.fullmatch(entity) and not _ACTION.search(entity):
                occurrences.setdefault(entity, set()).add(source)
    names.update(name for name, sources in occurrences.items() if len(sources) >= 2)
    return sorted((name for name in names if name and name not in _GENERIC_ENTITIES and not _ACTION.fullmatch(name)),
                  key=lambda value: (-len(value), value))


def _mask_entities(text, pattern):
    return pattern.sub(lambda match: " " * len(match[0]), text) if pattern else text


def _events(text, entity_pattern=None):
    for clause in _EVENT_CLAUSES.split(text):
        masked = _mask_entities(clause, entity_pattern)
        actions = []
        for action in _ACTION.finditer(masked):
            if (actions and _ACTION_NOUN.match(masked, action.end())
                    and not _NEXT_ACTION.search(masked[actions[-1].end():action.start()])):
                continue
            actions.append(action)
        negated, prior_end = False, 0
        for index, action in enumerate(actions):
            before = masked[prior_end:action.start()]
            fronted = re.search(r"[把将](.{2,30})$", clause[prior_end:action.start()])
            prefix = before[:fronted.start()] if fronted else before
            after = clause[action.end():actions[index + 1].start() if index + 1 < len(actions) else len(clause)]
            prior_end = action.end()
            # A shared negation can cover adjacent synonyms, but ends when the
            # first action has an object and the next action has its own clause.
            prevented = _PREVENTED_ACTION.search(prefix)
            if prevented:
                negated = prevented["failed"] is None
            else:
                negated = bool(_NON_EVENT_PREFIX.search(prefix) or (negated and _ACTION_LINK.fullmatch(before)))
            if (negated or _RETROSPECTIVE.search(prefix) or _PURPOSE.search(prefix)
                    or re.search(r"的(?:教训|后果|善后)", after)):
                continue
            # A connective immediately before the next known action still has
            # a following clause, even though `after` stops before that verb.
            next_head = clause[actions[index + 1].start()] if index + 1 < len(actions) else ""
            if (boundary := _OBJECT_END.search(after + next_head)) and boundary.start() < len(after):
                if boundary[0] in ("前", "之前", "以前"):
                    continue
                after = after[:boundary.start()]
            if index + 1 < len(actions):
                after = _NEXT_ACTION.sub("", after)
            obj = re.sub(r"^(?:了|过|掉|使用|为|成)+", "", after.strip())
            if action.lastgroup == "replace" and obj.endswith("的生意"):
                obj = obj.removesuffix("的生意")
            if len(_key(obj)) < 2 and fronted:
                obj = fronted[1].strip()
            if len(_key(obj)) >= 2:
                yield action.lastgroup, obj, bool(_REPLAY_CUE.search(prefix))


def _same_object(old, new):
    def noun_phrase(value):
        return re.sub(r"^(?:这|那)(?:份|张|本|个|件|枚|条)", "", _key(value))

    # Preserve the head at the right edge and its identifying modifiers. An object
    # embedded in a longer noun phrase can describe a different object altogether.
    old, new = noun_phrase(old), noun_phrase(new)
    return len(old) >= 2 and old == new


def theme_collision_evidence(candidate_arc, themes, *, entities=()):
    pattern = re.compile("|".join(re.escape(value) for value in entities)) if entities else None
    fields = [(None, field, _text(candidate_arc.get(field))) for field in ("arcTitle", "arcGoal")]
    for index, row in enumerate(candidate_arc.get("chapters", ()), 1):
        number = row.get("chapterNumber", index)
        fields.extend((number, field, _text(row.get(field))) for field in ("title", "goal", "summary", "hook"))
        fields.extend((number, "keyEvents", _text(event)) for event in row.get("keyEvents") or ())
    proposals = [(number, field, action, obj, replay) for number, field, value in fields
                 for action, obj, replay in _events(value, pattern) if len(_key(_mask_entities(obj, pattern))) >= 2]
    hits = {}
    for row in themes:
        for tag in row["tags"]:
            if _key(_mask_entities(tag, pattern)) in _GENERIC_THEMES:
                continue
            events = [(action, obj) for action, obj, _ in _events(tag, pattern)]
            nominal_tag = not _ACTION.search(_mask_entities(tag, pattern))
            for number, field, action, obj, replay_cue in proposals:
                matched = any(old_action == action and _same_object(old_obj, obj) for old_action, old_obj in events)
                # Some older memories stored only the object. An explicit replay cue adds evidence.
                replay = (nominal_tag and replay_cue and len(_key(obj)) >= 4 and (_same_object(tag, obj) or
                          action == "sale" and _key(tag).endswith(_key(obj))
                          and _key(_mask_entities(obj, pattern)) == _key(obj)))
                identity = number, row["range"]
                if not (matched or replay) or hits.get(identity, {}).get("confidence") == "strong":
                    continue
                if matched or identity not in hits:
                    hits[identity] = {"sourceRange": row["range"], "oldEvent": tag, "action": action, "object": obj,
                                      "chapterNumber": number, "field": field,
                                      "confidence": "strong" if matched else "legacy"}
    return sorted(hits.values(), key=lambda item: item["confidence"] != "legacy")


def find_theme_collisions(candidate_arc, themes, *, entities=()) -> list[str]:
    evidence = theme_collision_evidence(candidate_arc, themes, entities=entities)
    strong_ranges = {row["sourceRange"] for row in evidence if row["confidence"] == "strong"}
    # Old commodity tags can corroborate a replay within the same archived unit.
    return [
        f"{'单元' if row['chapterNumber'] is None else '第' + str(row['chapterNumber']) + '章'}"
        f"复用已解决主题 {row['sourceRange']}:{row['oldEvent']}"
        for row in evidence
        if row["confidence"] == "strong" or (row["action"] == "sale" and row["sourceRange"] in strong_ranges)
    ]


def arc_plan_soft_feedback(candidate, *, rhythm=None, themes=()):
    skeleton = candidate.get("skeleton")
    if rhythm and rhythm.get("repeatSkeletonActive") and skeleton:
        recent = set(rhythm["recent4Codes"])
        if (skeleton_similarity(skeleton, rhythm["bannedSkeleton"]) >= 0.6
                or (len(recent) < len(SKELETON_CODES) and not set(skeleton) - recent)):
            return "叙事骨架与近期单元重复，请切换功能顺序并采用近期未用过的功能代码。"
    if collisions := find_theme_collisions(candidate, themes):
        return "；".join(collisions[:4]) + "。请改用新议题，旧主题只承接后果。"
    return ""


def legacy_outline_placeholder(entry, number):
    return (entry.get("title") == f"第{number}章 危机递进"
            and entry.get("summary") == f"第{number}章承接前文规则线索展开冲突并留下章末悬念。"
            and entry.get("keyEvents") == [f"第{number}章关键事件"])


def _title_key(title):
    return _key(_CHAPTER_TITLE.sub("", _text(title)))


def validate_arc_plan(raw, *, arc_index, start=None, total=None, recent_titles=(),
                      start_chapter=None, total_chapters=None, allowed_lengths=None, rhythm=None, themes=(), soft=True):
    start = start if start_chapter is None else start_chapter
    total = total if total_chapters is None else total_chapters
    if not isinstance(raw, dict):
        raise ValueError("需要包含单元元信息和 chapters 的完整 JSON 对象。")
    title, goal = _clip(raw.get("arcTitle"), 80), _clip(raw.get("arcGoal"), 240)
    if not title or not goal:
        raise ValueError("arcTitle 和 arcGoal 必须非空，分别不超过 80 字和 240 字。")
    chips = raw.get("villainChips")
    if chips is None:
        chips = []
    if not isinstance(chips, list):
        raise ValueError("villainChips 应为数组，无反派时用空数组 []。")
    villains = []
    for row in chips[:4]:
        if not isinstance(row, dict):
            raise ValueError("villainChips 条目须为包含 villain、newChips、exitPlan 的对象。")
        name = _clip(row.get("villain"), 50)
        if not name:
            raise ValueError("villainChips 条目缺少非空 villain 名称。")
        raw_new = row.get("newChips")
        if raw_new is None:
            raw_new = []
        elif isinstance(raw_new, str):
            raw_new = [raw_new]
        if not isinstance(raw_new, list):
            raise ValueError(f"villainChips 条目「{name}」的 newChips 须为字符串数组。")
        new_chips = [_clip(value, 160) for value in raw_new if _text(value)][:3]
        raw_exit = _text(row.get("exitPlan"))
        exit_plan = _EXIT_PLANS.get(raw_exit.lower())
        if exit_plan is None:
            raise ValueError(f"villainChips 条目「{name}」的 exitPlan={raw_exit!r} 无效，须为 retain、exit 或 background。")
        villains.append({"villain": name, "newChips": new_chips, "exitPlan": exit_plan})

    minimum, maximum = arc_chapter_span(start, total)
    chapters = raw.get("chapters")
    if allowed_lengths is not None and (not isinstance(chapters, list) or len(chapters) not in allowed_lengths):
        raise ValueError(f"从第 {start} 章起只允许以下章数：{'、'.join(map(str, allowed_lengths))}。")
    if not isinstance(chapters, list) or not minimum <= len(chapters) <= maximum:
        raise ValueError(f"从第 {start} 章起必须返回 {minimum}–{maximum} 章。")
    seen = {_title_key(value) for value in recent_titles}
    normalized = []
    for number, entry in enumerate(chapters, start):
        if not isinstance(entry, dict) or type(entry.get("chapterNumber")) is not int or entry["chapterNumber"] != number:
            raise ValueError(f"chapters 必须按章号连续排列，此处应为整数章号 {number}。")
        chapter = {"chapterNumber": number, **{field: _text(entry.get(field)) for field in
                                               ("title", "goal", "summary", "hook")}}
        key = _title_key(chapter["title"])
        events = entry.get("keyEvents")
        if (not key or not chapter["goal"] or not chapter["summary"]
                or not isinstance(events, list) or not events or any(not _text(event) for event in events)
                or not isinstance(entry.get("hook"), str) or number < total and not chapter["hook"]
                or legacy_outline_placeholder(entry, number)):
            raise ValueError(f"第 {number} 章需要有效标题、剧情目标、摘要、关键事件和章末收束，不能使用占位章纲。")
        if key in seen:
            raise ValueError(f"第 {number} 章标题「{chapter['title']}」与单元内或近期章标题重复。")
        seen.add(key)
        normalized.append({**chapter, "keyEvents": [_text(event) for event in events]})
    arc = {"arcIndex": arc_index, "startChapter": start, "endChapter": normalized[-1]["chapterNumber"],
           "arcTitle": title, "arcGoal": goal, "villainChips": villains}
    if skeleton := normalize_skeleton(raw.get("skeleton")):
        arc["skeleton"] = skeleton
    if soft and (rhythm or themes):
        if feedback := arc_plan_soft_feedback({**arc, "chapters": normalized}, rhythm=rhythm, themes=themes):
            raise ValueError(feedback)
    return arc, normalized


def prior_arc_summaries(facts, before):
    rows = facts.get("arcSummaries")
    return sorted((row for row in (rows if isinstance(rows, list) else [])
                   if isinstance(row, dict) and type(row.get("startChapter")) is int
                   and type(row.get("endChapter")) is int and 0 < row["startChapter"] <= row["endChapter"] < before),
                  key=lambda row: row["endChapter"], reverse=True)


def saved_arc_plans(job):
    rows = job.get("arcPlans")
    if not isinstance(rows, list):
        return []
    return sorted((row for row in rows if isinstance(row, dict)
                   and all(type(row.get(key)) is int for key in ("arcIndex", "startChapter", "endChapter"))
                   and 0 < row["arcIndex"] and 0 < row["startChapter"] <= row["endChapter"]),
                  key=lambda row: row["startChapter"])


def compact_used_beats(archives, limit=None):
    seen, result = set(), []
    for row in archives:
        beats = row.get("usedBeats")
        if not isinstance(beats, list):
            continue
        for entry in reversed(beats):
            if not isinstance(entry, dict) or type(entry.get("chapter")) is not int:
                continue
            text = _text(entry.get("text"))
            key = _key(text)
            if not key or key in seen:
                continue
            seen.add(key)
            result.append({"chapter": entry["chapter"], "text": text})
            if limit is not None and len(result) == limit:
                return result
    return result


def compact_arc_summaries(archives, limit=2, *, include_beats=True):
    return [
        {"startChapter": row["startChapter"], "endChapter": row["endChapter"], "mainline": row.get("mainline", ""),
         **({"volumeProgress": row["volumeProgress"]} if "volumeProgress" in row else {}),
         "turningPoints": [{"chapter": point.get("chapter"), "text": point.get("text")}
                           for point in (row.get("turningPoints") or [])[:2] if isinstance(point, dict)],
         **({"usedBeats": compact_used_beats([row])} if include_beats else {}),
         "usedHooks": [{key: hook[key] for key in ("chapter", "text") if key in hook}
                       for hook in (row.get("usedHooks") or []) if isinstance(hook, dict)],
         "villainStatus": row.get("villainStatus", ""),
         **({"needsReviewChapters": row["needsReviewChapters"]} if row.get("needsReviewChapters") else {})}
        for row in archives[:limit]
    ]


def _chapter_range(row):
    return row["startChapter"], row["endChapter"]


def horizon_memory(facts, arc_plans, start_chapter, *, near=2, capsule_limit=12, volume_limit=20, theme_limit=80):
    all_arcs = prior_arc_summaries(facts, start_chapter)
    near_arcs = all_arcs[:near]
    near_ids = {_chapter_range(row) for row in near_arcs}
    plan_by_arc = {row["arcIndex"]: row for row in saved_arc_plans({"arcPlans": list(arc_plans)})
                   if row["endChapter"] < start_chapter}
    volumes = prior_volume_summaries(facts, start_chapter - 23)
    v_end = volumes[0]["endChapter"] if volumes else 0
    middle = [row for row in all_arcs if _chapter_range(row) not in near_ids and row["endChapter"] > v_end][:capsule_limit]
    occupied = [_chapter_range(row) for row in (*near_arcs, *middle)]
    # Keep complete arc records when an independent ten-chapter archive straddles their boundary.
    volumes = [row for row in volumes if not any(start <= row["endChapter"] and row["startChapter"] <= end
                                               for start, end in occupied)][:volume_limit]
    compact_volumes = [
        {"volume": row.get("volume", row["endChapter"] // 10),
         "range": f"{row['startChapter']}-{row['endChapter']}",
         "mainline": _clip(row.get("mainline"), 160 if index < 3 else 60),
         **({"turningPoints": [{"chapter": point.get("chapter"), "text": _clip(point.get("text"), 90)}
                              for point in (row.get("turningPoints") or [])[:2] if isinstance(point, dict)]}
            if index < 3 else {})}
        for index, row in enumerate(volumes)
    ]
    capsules = []
    for row in middle:
        plan = plan_by_arc.get(row.get("arc"))
        progress = row.get("volumeProgress")
        escalation = _clip(progress.get("escalation"), 40) if isinstance(progress, dict) else ""
        capsules.append({
            "range": f"{row['startChapter']}-{row['endChapter']}",
            "arcTitle": _clip((plan or {}).get("arcTitle") or row.get("arcTitle"), 80),
            "mainline": _clip(row.get("mainline"), 90),
            "themes": derive_arc_themes(row, plan),
            "shape": _clip(row.get("shape"), 40),
            **({"escalation": escalation} if escalation else {}),
        })
    themes, evidence, seen = [], [], set()
    for row in all_arcs:
        if len(themes) >= theme_limit and len(evidence) >= theme_limit:
            break
        plan = plan_by_arc.get(row.get("arc"))
        source = f"{row['startChapter']}-{row['endChapter']}"
        tags = []
        for tag in derive_arc_themes(row, plan):
            if (key := _key(tag)) and key not in seen:
                seen.add(key)
                tags.append(tag)
        if tags and len(themes) < theme_limit:
            themes.append({"range": source, "tags": tags})
        if len(evidence) < theme_limit and (full := _arc_theme_evidence(row, plan)):
            evidence.append({"range": source, "tags": full})
    return {"near": near_arcs, "capsules": capsules, "volumes": compact_volumes, "themes": themes,
            "themeEvidence": evidence,
            "recentBeats": compact_used_beats(near_arcs, limit=12)}


def prior_volume_summaries(facts, before):
    rows = facts.get("volumeSummaries")
    return sorted((row for row in (rows if isinstance(rows, list) else []) if isinstance(row, dict)
                   and type(row.get("startChapter")) is int and type(row.get("endChapter")) is int
                   and 0 < row["startChapter"] <= row["endChapter"] < before),
                  key=lambda row: row["endChapter"], reverse=True)


def arc_rhythm(arc_plans, arc_rows, *, start_chapter, total_chapters):
    minimum, maximum = arc_chapter_span(start_chapter, total_chapters)
    terminal = total_chapters - start_chapter + 1 <= 6
    archives = prior_arc_summaries({"arcSummaries": list(arc_rows)}, start_chapter)
    plans = prior_arc_summaries({"arcSummaries": list(arc_plans)}, start_chapter)
    ranges = sorted({_chapter_range(row) for row in (*archives, *plans)}, key=lambda span: (span[1], span[0]))[-6:]
    lengths = [end - start + 1 for start, end in ranges]
    allowed = list(range(minimum, maximum + 1))
    if not terminal and len(allowed) > 1:
        if len(lengths) >= 3 and lengths[-3:] == [lengths[-1]] * 3:
            allowed = [length for length in allowed if length != lengths[-1]] or allowed
        if len(lengths) == 6 and sum(length <= 3 for length in lengths) >= 5:
            allowed = [length for length in allowed if length >= 4] or allowed

    skeletons = [normalize_skeleton(row.get("skeleton")) for row in archives[:6]]
    counts = {code: sum(code in skeleton for skeleton in skeletons) for code in SKELETON_CODES}
    counts = {code: count for code, count in counts.items() if count}
    cooldown = [code for code, count in counts.items() if count >= 4]
    repeated = len(skeletons) >= 2 and skeleton_similarity(*skeletons[:2]) >= 0.6
    banned = skeletons[0] if repeated else []
    recent_codes = [code for code in SKELETON_CODES if any(code in skeleton for skeleton in skeletons[:4])]
    directive = f"近期单元章数：{lengths}；可选章数：{allowed}。"
    if cooldown:
        directive += f"降频代码：{'、'.join(cooldown)}。"
    if repeated:
        directive += f"近期骨架重复（{' → '.join(banned)}），调整叙事结构并引入近四单元未用代码。"
    return {"recentLengths": lengths, "allowedLengths": allowed, "codeCounts": counts, "cooldownCodes": cooldown,
            "repeatSkeletonActive": repeated, "bannedSkeleton": banned, "recent4Codes": recent_codes,
            "directive": directive}
