"""Bounded search over manuscript fields, with disposable regex workers."""

import asyncio
import json
import multiprocessing
import re
import struct
import threading
import time


MAX_TEXT = 1_000_000
MAX_TERMS = 40
MAX_MATCHES = 10_000
MAX_OUTPUT = 16 * 1024
SNIPPETS_PER_PAGE = 12
STARTUP_SECONDS = 3.0
SCAN_SECONDS = 0.5
_slots = threading.BoundedSemaphore(2)


def _encode(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8", errors="backslashreplace")


def _mark(result, reason):
    return {**result, "已截断": True, "原因": reason, "计数为下界": True}


def _fields(book, *, regex):
    remaining = MAX_TEXT
    fields = []
    for chapter in sorted(n for n in book if type(n) is int):
        item = book[chapter]
        for field in ("title", "content"):
            value = str(item.get(field) or "")
            # Field boundaries matter even for zero-width regular expressions.
            if remaining <= 0 or len(fields) >= 20_000:
                return fields, "扫描输入超限，请缩小章节范围。"
            size = len(value)
            if size > remaining:
                # A synthetic end of input changes regex anchors and lookarounds.
                if not regex:
                    fields.append((chapter, field, value[:remaining]))
                return fields, "扫描输入超限，请缩小章节范围。"
            fields.append((chapter, field, value))
            remaining -= max(1, size)
    return fields, None


def _literal_spans(value, term, count):
    position = 0
    for _ in range(count):
        start = value.find(term, position)
        position = start + len(term)
        yield start, position


def _scan(fields, terms, page, limit, width, *, batch, regex, reason=None):
    patterns = []
    for term in terms:
        try:
            patterns.append(re.compile(term) if regex else None)
        except (re.error, OverflowError, RecursionError):
            return {"说明": f"无效的正则表达式：{term}"}

    first = (page - 1) * limit
    snippets, chapters, stats = [], set(), {}
    seen = 0
    # Reserve space for result keys, count growth and the truncation diagnostic.
    remaining = MAX_OUTPUT - 1024
    for chapter, field, value in fields:
        for term, pattern in zip(terms, patterns):
            entry = stats.get(term)
            if pattern is None:
                count = min(value.count(term), MAX_MATCHES - seen)
                if not count:
                    continue
                if seen >= first + limit or seen + count <= first:
                    hits = iter(((None, None, count),))
                else:
                    hits = ((start, end, 1) for start, end in _literal_spans(value, term, min(count, first + limit - seen)))
                    hits = _with_remainder(hits, count - min(count, first + limit - seen))
            else:
                hits = ((start, end, 1) for start, end in (match.span() for match in pattern.finditer(value)))
            for start, end, count in hits:
                cost = 0
                new_chapter = chapter not in chapters
                new_term_chapter = batch and (entry is None or not entry["章"] or entry["章"][-1] != chapter)
                if new_chapter:
                    cost += len(_encode(chapter)) + 1
                if batch and entry is None:
                    cost += len(_encode(term)) + 40
                if new_term_chapter:
                    cost += len(_encode(chapter)) + 1
                snippet = None
                if start is not None and first <= seen < first + limit:
                    begin = max(0, start - width)
                    snippet = {"章": chapter, "位置": "标题" if field == "title" else "正文",
                               "引文": value[begin:min(end + width, begin + 160)]}
                    if batch:
                        snippet.update({"关键词": term, "命中": value[start:min(end, start + 40)]})
                    cost += len(_encode(snippet)) + 1
                if cost > remaining:
                    reason = "序列化结果超限，请缩小检索范围。"
                    break
                remaining -= cost
                chapters.add(chapter)
                if batch:
                    if entry is None:
                        entry = stats[term] = {"次数": 0, "章": []}
                    if new_term_chapter:
                        entry["章"].append(chapter)
                    entry["次数"] += count
                if snippet is not None:
                    snippets.append(snippet)
                seen += count
                if seen == MAX_MATCHES:
                    reason = "已达到 10000 次匹配上限。"
                    break
            else:
                continue
            break
        else:
            continue
        break

    result = {"总命中次数" if batch else "共出现": seen, "命中章数": len(chapters),
              "命中章": sorted(chapters), "页码": page, "命中片段": snippets}
    if batch:
        result["按词统计"] = dict(sorted(stats.items(), key=lambda item: -item[1]["次数"]))
    return _mark(result, reason) if reason else result


def _with_remainder(hits, remainder):
    yield from hits
    if remainder:
        yield None, None, remainder


def _regex_worker(output, shared_fields, terms, page, limit, width, reason):
    with output:
        fields = json.loads(bytes(shared_fields))
        output.send_bytes(struct.pack("!d", time.monotonic()))
        output.send_bytes(_encode(_scan(fields, terms, page, limit, width, batch=True, regex=True, reason=reason)))


def _poll_result(receiver, deadline, cancel_event):
    while cancel_event is None or not cancel_event.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if receiver.poll(remaining if cancel_event is None else min(remaining, 0.025)):
            return cancel_event is None or not cancel_event.is_set()
    return False


async def run_cancellable_search(function, *args):
    cancel_event = threading.Event()
    task = asyncio.create_task(asyncio.to_thread(function, *args, cancel_event=cancel_event))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        cancel_event.set()
        cleanup = asyncio.gather(task, return_exceptions=True)
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        raise


def _regex_search(fields, terms, page, limit, width, reason, cancel_event):
    if not _slots.acquire(blocking=False):
        return _mark({"说明": "检索繁忙，请稍后重试。"}, "正则工作进程已满。")
    try:
        context = multiprocessing.get_context("spawn")
        # Pass a shared handle so Windows spawn does not have to push the text
        # through the bootstrap pipe before the parent can enforce its deadline.
        payload = _encode(fields)
        shared_fields = context.RawArray("B", len(payload))
        memoryview(shared_fields).cast("B")[:] = payload
        receiver, sender = context.Pipe(duplex=False)
        with receiver, sender:
            process = context.Process(target=_regex_worker, args=(sender, shared_fields, terms, page, limit, width, reason))
            started_at = time.monotonic()
            received = False
            try:
                if cancel_event is not None and cancel_event.is_set():
                    return _mark({"说明": "检索已取消。"}, "请求已取消。")
                process.start()
                sender.close()
                startup_deadline = started_at + STARTUP_SECONDS
                if _poll_result(receiver, startup_deadline, cancel_event):
                    scanning_at, = struct.unpack("!d", receiver.recv_bytes(8))
                    scan_deadline = min(startup_deadline + SCAN_SECONDS, scanning_at + SCAN_SECONDS)
                    if scanning_at <= startup_deadline and _poll_result(receiver, scan_deadline, cancel_event):
                        payload = receiver.recv_bytes(MAX_OUTPUT)
                        if time.monotonic() <= scan_deadline:
                            received = True
                            return json.loads(payload)
                if cancel_event is not None and cancel_event.is_set():
                    return _mark({"说明": "检索已取消。"}, "请求已取消。")
                return _mark({"说明": "正则检索超时，请缩小范围或简化表达式。"}, "超过正则检索时限。")
            except (EOFError, OSError, ValueError, struct.error):
                return _mark({"说明": "正则检索中断，请重试。"}, "工作进程未返回有效结果。")
            finally:
                if process.pid is not None:
                    process.join(0.05 if received else 0)
                    if process.is_alive():
                        process.terminate()
                        process.join(0.1)
                        if process.is_alive():
                            process.kill()
                            process.join()
                process.close()
    finally:
        _slots.release()


def search(book, query="", queries=None, *, regex=False, page=1, limit=SNIPPETS_PER_PAGE, batch_width=55, cancel_event=None):
    listed = isinstance(queries, list) and bool(queries)
    raw = queries if listed else [query]
    max_length = 80 if listed else 160
    if len(raw) > MAX_TERMS or any(isinstance(term, str) and len(term) > max_length for term in raw):
        return _mark({"说明": "关键词过多或过长，请缩小检索范围。"}, "关键词输入超限。"), set()
    terms = list(dict.fromkeys(term.strip() for term in raw if isinstance(term, str) and term.strip()))
    if not terms:
        return {"说明": "请提供非空关键词列表。" if listed else "请提供 query 或 queries 关键词。"}, set()
    limit = min(max(1, limit), SNIPPETS_PER_PAGE)
    fields, reason = _fields(book, regex=regex)
    if regex:
        result = _regex_search(fields, terms, page, limit, batch_width, reason, cancel_event)
    else:
        result = _scan(fields, terms, page, limit, batch_width if listed else 65,
                       batch=listed, regex=False, reason=reason)
    return result, {row["章"] for row in result.get("命中片段", [])}
