import asyncio
import json
import os
import socket
import sqlite3
import ssl
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import httpcore
import httpx

from novel_forge import hotspots, memes
from novel_forge.feed_transport import FeedPolicy, FeedURLForbidden
from novel_forge.http_bounds import BodyLimits
from novel_forge.llm import DEFAULT_MAX_TOKENS, LLMError, reset_provider_circuit_state
from novel_forge.storage import Store


NOW = "2026-11-17T12:00:00Z"
FRESH = "2026-11-16T10:10:00Z"
LOCAL = "http://127.0.0.1:7083"
FEED_ORIGIN = "https://feeds.example"


async def public_fixture_address(*_):
    return ["1.1.1.1"]


def fixture_policy(handler, *, resolver=public_fixture_address):
    return FeedPolicy(resolver=resolver, transport=httpx.MockTransport(handler))


def _board(items):
    return {"success": True, "data": {"cards": [{"component": "novel_list", "content": [{"content": items}]}]}}


def _remote_meme(slug, title=None, *, updated_at="2026-11-17T11:00:00Z"):
    return {"slug": slug, "title": title or slug, "updated_at": updated_at,
            "summary": "反差与吐槽结构示例", "tags": ["都市", "反差"],
            "spreadRecords": [{"creator": "甲", "url": "https://example.test/first", "publishedAt": FRESH},
                              {"creator": "乙", "url": "https://example.test/second", "publishedAt": FRESH}]}


class HotspotTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reset_provider_circuit_state()
        self.addCleanup(reset_provider_circuit_state)

    async def client(self, handler):
        return await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    async def test_nested_baidu_30_items_and_failure_preserves_durable_cache(self):
        valid = True
        entries = [{
            "index": i, "title": "绍宋" if i == 1 else f"榜单小说{i}",
            "desc": [f"作者：作家{i}", "历史 | 完结"], "hotScore": {"value": str(103_555 - (i - 1) * 500)},
            "url": f"https://example.test/{i}",
        } for i in range(1, 32)]

        def handle(request):
            self.assertIn("NovelForge", request.headers["User-Agent"])
            return httpx.Response(200, json=_board(entries if valid else [{"desc": ["无标题"]}]))

        feed = hotspots.HotspotsFeed(self.directory, feed_policy=fixture_policy(handle))
        first = await feed.refresh_hotspots_feed(source_url=FEED_ORIGIN + "/board", source_name="测试小说榜", now=NOW)
        self.assertTrue(first["ok"])
        self.assertEqual(len(first["liveItems"]), 30)
        item = first["liveItems"][0]
        self.assertEqual((item["title"], item["author"], item["genre"], item["hotScore"]), ("绍宋", "作家1", "历史", 103555))
        valid = False
        failed = await feed.refresh_hotspots_feed(source_url=FEED_ORIGIN + "/board", now=NOW)
        self.assertFalse(failed["ok"])
        self.assertTrue(failed["usingCache"])
        self.assertEqual(failed["liveItems"], first["liveItems"])
        self.assertEqual(failed["feedMeta"]["feedVersion"], 1)
        self.assertEqual(failed["feedMeta"]["lastSuccessAt"], first["feedMeta"]["lastSuccessAt"])
        from_disk = await hotspots.HotspotsFeed(self.directory).get_hotspots(query="绍宋")
        self.assertEqual(from_disk["liveItems"], [item])
        self.assertTrue(from_disk["feedMeta"]["usingCache"])
        self.assertTrue(from_disk["fallbackTemplates"])

    async def test_default_realtime_fallback_and_corrupt_cache_recovery(self):
        (self.directory / "hotspots_cache.json").write_text(
            '{"liveItems":[{"title":"热点选题1","summary":"[object Object]"}]}', encoding="utf-8",
        )
        urls = []

        def handle(request):
            urls.append(str(request.url.copy_with(host=request.headers["host"])))
            return httpx.Response(200, json=_board([] if len(urls) == 1 else [{"word": "新实时条目", "hot": 100}]))

        feed = hotspots.HotspotsFeed(self.directory, feed_policy=fixture_policy(handle))
        self.assertEqual((await feed.get_hotspots())["liveItems"], [])
        refreshed = await feed.refresh_hotspots_feed(now=NOW)
        self.assertTrue(refreshed["ok"])
        self.assertEqual(urls, [hotspots.DEFAULT_FEED_URL, hotspots.FALLBACK_FEED_URL])
        self.assertEqual(refreshed["liveItems"][0]["title"], "新实时条目")

    async def test_author_lock_live_cache_scoring_protected_budget_and_manual_fallback(self):
        feed = hotspots.HotspotsFeed(self.directory)
        await feed.refresh_hotspots_feed(custom_items=[{"title": "热门长篇", "genre": "都市", "desc": "内容"}], now=NOW)
        meme_store = memes.MemeStore(self.directory)
        await meme_store.sync_memes(custom_items=[_remote_meme("test", "结构测试梗")], now=NOW)
        prompts = []
        config = {"provider": "openai", "baseUrl": LOCAL, "apiKey": "sample-key", "maxRetries": 0}

        def handle(request):
            body = json.loads(request.content)
            prompts.append((body["max_tokens"], body["messages"][1]["content"]))
            text = json.dumps({"candidates": [
                {"title": "低分候选", "premise": "低分梗概", "genreFit": 40, "novelty": 50, "longFormPotential": 60},
                {"title": "高分候选", "premise": "高分梗概", "genreFit": 98, "novelty": 96, "longFormPotential": 90},
                {"title": "中等候选", "premise": "中等梗概", "genreFit": 80, "novelty": 80, "longFormPotential": 80},
            ]}, ensure_ascii=False)
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

        client = await self.client(handle)
        options = {"llm_config": config, "feed": feed, "meme_store": meme_store, "client": client, "now": NOW,
                   "meme_level": "rich", "genre": "都市"}
        locked = await hotspots.select_or_generate_concept(**options, premise="作者写好的梗概")
        self.assertEqual(locked["inspirationMode"], "user_premise")
        self.assertEqual(prompts, [])
        with patch.dict(os.environ, {"NOVEL_FORGE_OUTPUT_GUARD": "1", "NOVEL_FORGE_MIN_OUTPUT_TOKENS": ""}):
            generated = await hotspots.select_or_generate_concept(**options)
        self.assertEqual((generated["inspirationMode"], generated["title"]), ("live_feed", "高分候选"))
        self.assertEqual([candidate["title"] for candidate in generated["candidates"]], ["高分候选", "中等候选", "低分候选"])
        self.assertEqual(generated["sourceRefs"][0]["title"], "热门长篇")
        self.assertEqual(prompts[0][0], DEFAULT_MAX_TOKENS)
        self.assertIn("结构测试梗", prompts[0][1])
        with patch.dict(os.environ, {"NOVEL_FORGE_OUTPUT_GUARD": "0"}):
            reopened = await hotspots.select_or_generate_concept(**{**options, "feed": hotspots.HotspotsFeed(self.directory)})
        self.assertEqual(reopened["inspirationMode"], "cached_feed")
        self.assertEqual(prompts[1][0], 10_000)
        freeform = await hotspots.select_or_generate_concept(prefer_freeform=True, now=NOW)
        self.assertEqual(freeform["inspirationMode"], "model_freeform")
        self.assertEqual(len(freeform["candidates"]), 3)
        manual = await hotspots.generate_concept(keywords="雾港钥匙")
        self.assertIn("雾港钥匙", manual["premise"])
        self.assertIn("pacingTemplate", manual)

    async def test_topic_local_parse_fallback_and_circuit_does_not_fallback(self):
        config = {"provider": "openai", "baseUrl": LOCAL, "maxRetries": 0}
        client = await self.client(lambda _: httpx.Response(200, json={"choices": [{"message": {"content": "{bad json"}}]}))
        result = await hotspots.select_or_generate_concept(llm_config=config, now=NOW, client=client)
        self.assertEqual(result["inspirationMode"], "fallback_templates")
        self.assertEqual(len(result["candidates"]), 1)
        calls = 0

        def unavailable(_):
            nonlocal calls
            calls += 1
            return httpx.Response(503)

        with patch.dict(os.environ, {"NOVEL_FORGE_PROVIDER_CIRCUIT": "1"}):
            client = await self.client(unavailable)
            with self.assertRaises(LLMError) as caught:
                await hotspots.select_or_generate_concept(llm_config={**config, "maxRetries": 5}, client=client, now=NOW)
            self.assertEqual(caught.exception.code, "CIRCUIT_OPEN")
            self.assertEqual(calls, 3)

    async def test_manual_concept_uses_saved_connection_and_preserves_template_metadata(self):
        store = Store(self.directory)
        store.save_provider_config({"provider": "openai", "baseUrl": LOCAL, "apiKey": "fixture-secret", "model": "fixture"})

        def handle(request):
            self.assertEqual(request.headers.get("authorization"), "Bearer fixture-secret")
            self.assertIn("新的题材词", json.loads(request.content)["messages"][1]["content"])
            text = json.dumps({"title": "实测题目", "premise": "实测梗概"}, ensure_ascii=False)
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

        selected = next(item for item in hotspots.HOTSPOT_TROPES if item.get("pacingTemplate"))
        result = await hotspots.generate_concept(trope_id=selected["id"], keywords="新的题材词",
                                                 llm_config={"provider": "openai"}, store=store,
                                                 client=await self.client(handle))
        self.assertEqual(result["title"], "实测题目")
        self.assertEqual(result["sourceTropeId"], selected["id"])
        self.assertEqual(result["pacingTemplate"]["id"], selected["pacingTemplate"])

    async def test_new_hotspot_templates_platform_aliases_and_concept_prompt(self):
        feed = hotspots.HotspotsFeed(self.directory)
        tomato = await feed.get_hotspots(platform="tomato")
        by_id = {item["id"]: item for item in tomato["tropes"]}
        expected_ids = (
            "trope_tomato_ancient_auditor",
            "trope_tomato_1983_industry",
            "trope_tomato_flood_salvage",
            "trope_tomato_zombie_breakout",
        )
        pacing_ids = {item["id"] for item in hotspots.PACING_TEMPLATES}
        for tid in expected_ids:
            self.assertIn(tid, by_id)
            entry = by_id[tid]
            self.assertEqual(entry["platform"], "番茄小说")
            self.assertEqual(len(entry["goldenThreeChapters"]), 3)
            self.assertIn(entry["pacingTemplate"], pacing_ids)
            self.assertTrue(entry["samplePremise"])
            self.assertTrue(entry["hookFormula"])
        for keyword, tid in (("查账", "trope_tomato_ancient_auditor"), ("1983", "trope_tomato_1983_industry"),
                             ("大洪水", "trope_tomato_flood_salvage"), ("丧尸", "trope_tomato_zombie_breakout")):
            matched = await feed.get_hotspots(query=keyword)
            self.assertIn(tid, [item["id"] for item in matched["tropes"]])

        prompts = []

        def handle(request):
            prompts.append(json.loads(request.content)["messages"][1]["content"])
            text = json.dumps({"title": "海上浮城测试", "premise": "沉城打捞梗概", "genre": "末世求生",
                               "pov": "第三人称限知", "goldenThreeChapters": ["一", "二", "三"]}, ensure_ascii=False)
            return httpx.Response(200, json={"choices": [{"message": {"content": text}}]})

        store = Store(self.directory)
        store.save_provider_config({"provider": "openai", "baseUrl": LOCAL, "apiKey": "fixture-secret", "model": "fixture"})
        generated = await hotspots.generate_concept(
            trope_id="trope_tomato_flood_salvage", platform="tomato",
            llm_config={"provider": "openai"}, store=store, client=await self.client(handle),
        )
        self.assertEqual(generated["sourceTropeId"], "trope_tomato_flood_salvage")
        self.assertIn("海上漂浮城", prompts[0])
        self.assertIn("海平面阶梯暴涨", prompts[0])


class MemeAdmissionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))

    async def test_strict_dual_admission_ignores_updated_at_dedupes_sources_and_future_dates(self):
        entry = _remote_meme("new")
        self.assertEqual(memes.evaluate_meme_admission(entry, now=NOW)["status"], "active")
        self.assertEqual(memes.evaluate_meme_admission({
            **entry, "earliestSpreadAt": "2025-01-01T00:00:00Z",
        }, now=NOW)["status"], "rejected_old")
        self.assertEqual(memes.evaluate_meme_admission({**entry, "spreadRecords": []}, now=NOW)["status"], "pending_verification")
        future = "2026-11-17T12:01:00Z"
        self.assertEqual(memes.evaluate_meme_admission({
            **entry, "spreadRecords": [{**item, "publishedAt": future} for item in entry["spreadRecords"]],
            "hotListRecords": [{"publishedAt": future}],
        }, now=NOW)["status"], "pending_verification")
        single_family = [
            {"creator": "甲", "sourceMaterialId": "A", "publishedAt": FRESH},
            {"creator": "甲", "sourceMaterialId": "other", "publishedAt": FRESH},
            {"creator": "搬运甲", "repostOf": "A", "sourceMaterialId": "B", "publishedAt": FRESH},
            {"creator": "搬运乙", "repostOf": "B", "publishedAt": FRESH},
            {"url": "https://example.test/uncredited", "publishedAt": FRESH},
        ]
        merged = memes.evaluate_meme_admission({**entry, "spreadRecords": single_family}, now=NOW)
        self.assertEqual((merged["status"], merged["independentCreatorsCount"]), ("pending_verification", 1))
        board = memes.evaluate_meme_admission({
            **entry, "spreadRecords": single_family, "hotListRecords": [{"date": FRESH, "url": "https://example.test/hot"}],
        }, now=NOW)
        self.assertEqual(board["status"], "active")
        self.assertTrue(board["hasHotListRecord"])
        exact = {**entry, "earliestSpreadAt": "2026-11-10T12:00:00Z"}
        self.assertEqual(memes.evaluate_meme_admission(exact, now=NOW)["status"], "active")
        self.assertEqual(memes.evaluate_meme_admission({
            **exact, "wasActive": True,
        }, now="2026-11-17T12:00:01Z")["status"], "expired")

    async def test_multi_page_overlap_429_alias_merge_and_cache_after_network_failure(self):
        first = True
        addresses = []
        rejected = False

        def handle(request):
            nonlocal rejected
            addresses.append((request.url.path, dict(request.url.params)))
            self.assertEqual(request.headers["user-agent"], memes.CNMEME_USER_AGENT)
            if not rejected:
                rejected = True
                return httpx.Response(429, headers={"Retry-After": "0"})
            offset = int(request.url.params["offset"])
            if first:
                return httpx.Response(200, json={"items": [
                    _remote_meme("one", "同一个梗", updated_at="2026-11-17T11:54:00Z"),
                ], "has_more": False})
            if offset == 0:
                return httpx.Response(200, json={"items": [
                    _remote_meme("alias", "同一个梗", updated_at="2026-11-17T11:59:00Z"),
                    _remote_meme("shifted", "窗口内闪回", updated_at="2026-11-17T11:32:00Z"),
                ], "has_more": True})
            return httpx.Response(200, json={"items": [
                _remote_meme("shifted", "窗口内闪回", updated_at="2026-11-17T11:32:00Z"),
                _remote_meme("old_page", "窗口外", updated_at="2026-11-17T11:15:00Z"),
            ], "has_more": True})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(handle))
        options = {"base_url": FEED_ORIGIN, "limit": 2, "verify_details": False, "backoff_base_ms": 1, "now": NOW}
        created = await store.sync_memes(**options)
        self.assertEqual(created["syncMeta"]["retryCount"], 1)
        first = False
        synced = await store.sync_memes(**options)
        self.assertTrue(synced["ok"])
        index = {entry["slug"]: entry for entry in synced["items"]}
        self.assertEqual(set(index), {"one", "shifted"})
        self.assertEqual(index["one"]["mergedSlugs"], ["one", "alias"])
        self.assertEqual(index["one"]["independentCreatorsCount"], 2)
        self.assertEqual([params["offset"] for _, params in addresses], ["0", "0", "0", "1"])
        self.assertEqual(synced["syncMeta"]["lastSyncedUpdatedAt"], "2026-11-17T11:59:00.000Z")
        cached = await store.sync_memes(now="2026-11-24T12:00:00Z", simulate_failure=True)
        self.assertFalse(cached["ok"])
        self.assertTrue(cached["usingCache"])
        self.assertTrue(all(item["status"] == "expired" for item in cached["items"]))
        reopened = await memes.MemeStore(self.directory).get_memes(status="active", now="2026-11-24T12:00:00Z")
        self.assertEqual(reopened["items"], [])
        self.assertEqual(reopened["syncMeta"]["lastSyncedUpdatedAt"], synced["syncMeta"]["lastSyncedUpdatedAt"])

    async def test_detail_fetched_on_demand_and_source_dates_parsed(self):
        paths = []

        def handler(request):
            paths.append(request.url.path)
            if request.url.path.endswith("/memes"):
                # An update timestamp alone only advances the sync cursor.
                return httpx.Response(200, json={"items": [{
                    "slug": "detail", "title": "详情候选", "updated_at": "2026-11-17T11:00:00Z",
                }], "has_more": False})
            return httpx.Response(200, json={"item": {"content_html": "原帖日期 2026年11月16日： https://example.test/news.",
                                                      "hotListRecords": [{"date": FRESH}]}})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(handler))
        first = await store.sync_memes(base_url=FEED_ORIGIN, now=NOW)
        item = first["items"][0]
        self.assertEqual(item["status"], "active")
        self.assertIn("https://example.test/news", item["heatEvidenceUrls"])
        self.assertTrue(item["earliestSpreadAt"].startswith("2026-11-16"))
        await store.sync_memes(base_url=FEED_ORIGIN, now=NOW)
        self.assertEqual(paths, ["/api/v1/public/memes", "/api/v1/public/memes/detail", "/api/v1/public/memes"])

    async def test_detail_dns_failure_retries_and_keeps_the_list_entry(self):
        resolved = []
        requests = []

        async def resolve(host, port):
            resolved.append((host, port))
            if len(resolved) > 1:
                raise socket.gaierror(socket.EAI_AGAIN, "temporary test DNS failure")
            return ["1.1.1.1"]

        def upstream(request):
            requests.append(request.url.path)
            return httpx.Response(200, json={"items": [_remote_meme("list-only")], "has_more": False})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream, resolver=resolve))
        result = await store.sync_memes(base_url=FEED_ORIGIN, now=NOW, max_retries=2, backoff_base_ms=0)
        self.assertTrue(result["ok"])
        self.assertEqual(resolved, [("feeds.example", 443)] * 3)
        self.assertEqual(requests, ["/api/v1/public/memes"])
        self.assertEqual(result["syncMeta"]["retryCount"], 1)
        self.assertEqual([entry["slug"] for entry in result["items"]], ["list-only"])
        self.assertIsNone(result["items"][0]["detailFetchedAt"])

    async def test_readonly_archive_import_alias_lock_pagination_and_opt_in_samples(self):
        path = self.directory / "历史梗档案.db"
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("CREATE TABLE meta(key TEXT, value TEXT)")
            db.execute("INSERT INTO meta VALUES(?, ?)", ("built_at", "2026-11-05 12:48:06"))
            db.execute("CREATE TABLE memes(title TEXT, slug TEXT, tags TEXT, usage TEXT, origin TEXT, other TEXT, summary TEXT, aliases TEXT)")
            db.executemany("INSERT INTO memes VALUES(?, ?, ?, ?, ?, ?, ?, ?)", [
                ("旧梗甲", "old", "反差;都市", "反转用法", "2025年8月9日 https://example.test/old", "", "句式模板与反差", '["旧名"]'),
                ("旧梗乙", "old2", "反转|都市", "反转用法", "", "", "另一种反差", ""),
                ("历史重名", "live", "反差", "", "", "", "旧梗", ""),
            ])
        original = path.read_bytes()
        store = memes.MemeStore(self.directory)
        await store.sync_memes(custom_items=[_remote_meme("live", "新梗")], now=NOW)
        with patch.dict(os.environ, {memes.ARCHIVE_PATH_ENV: str(path)}):
            imported = await store.import_memes_from_sqlite(now=NOW)
        self.assertEqual((imported["imported"], imported["skippedNonArchive"], imported["activeCount"]), (2, 1, 1))
        self.assertEqual(path.read_bytes(), original)
        updated = await store.sync_memes(custom_items=[_remote_meme("changed", "旧名")], now=NOW)
        self.assertEqual({item["slug"]: item["status"] for item in updated["items"]},
                         {"live": "active", "old": "rejected_old", "old2": "rejected_old"})
        page = await store.get_memes(status="rejected_old", tag="都市", q="反差", now=NOW, limit=1, offset=1)
        self.assertEqual((page["total"], len(page["items"])), (2, 1))
        samples = await store.get_meme_inspiration_samples(meme_source_mode="include_archive_elements", now=NOW)
        self.assertEqual([item["isArchivePattern"] for item in samples], [False])
        later = "2026-11-24T12:00:00Z"
        self.assertEqual(await store.get_meme_inspiration_samples(now=later), [])
        patterns = await store.get_meme_inspiration_samples(meme_source_mode="include_archive_elements", now=later)
        self.assertEqual([item["isArchivePattern"] for item in patterns], [True, True])

    async def test_cancelled_sync_keeps_cursor_and_all_reopened_entries(self):
        seed = fixture_policy(lambda _: httpx.Response(200, json={
            "items": [_remote_meme("original")], "has_more": False,
        }))
        await memes.MemeStore(self.directory, feed_policy=seed).sync_memes(verify_details=False, now=NOW)
        entered = asyncio.Event()

        async def wait(_):
            entered.set()
            await asyncio.Future()

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(wait))
        task = asyncio.create_task(store.sync_memes(now=NOW))
        await asyncio.wait_for(entered.wait(), 2)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        current = await memes.MemeStore(self.directory).get_memes(now=NOW)
        self.assertEqual([entry["slug"] for entry in current["items"]], ["original"])
        self.assertEqual(current["syncMeta"]["lastSyncedUpdatedAt"], "2026-11-17T11:00:00.000Z")

    async def test_invalid_list_response_preserves_previous_success(self):
        policy = fixture_policy(lambda _: httpx.Response(200, json={"unrelated": "no items"}))
        store = memes.MemeStore(self.directory, feed_policy=policy)
        initial = await store.sync_memes(custom_items=[_remote_meme("original")], now=NOW)
        failed = await store.sync_memes(now=NOW)
        self.assertFalse(failed["ok"])
        self.assertEqual(failed["syncMeta"]["lastSuccessAt"], initial["syncMeta"]["lastSuccessAt"])
        self.assertEqual(failed["items"], initial["items"])

    async def test_sync_busy_keeps_previous_snapshot_available_and_timeout_preserves_disk(self):
        # Seed independently of the short budget used to test the upstream.
        await memes.MemeStore(self.directory).sync_memes(custom_items=[_remote_meme("old")], now=NOW)
        path = self.directory / "memes_store.json"
        before = path.read_bytes()
        waiting = asyncio.Event()
        calls = []

        async def throttled(request):
            calls.append(request.url.path)
            waiting.set()
            return httpx.Response(429, headers={"Retry-After": "20"})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(throttled), sync_budget=0.06)
        task = asyncio.create_task(store.sync_memes(now=NOW))
        await asyncio.wait_for(waiting.wait(), 2)
        with self.assertRaises(memes.MemeSyncBusy):
            await store.sync_memes(custom_items=[], now=NOW)
        with self.assertRaises(memes.MemeSyncBusy):
            await store.import_memes_from_sqlite("not-opened")
        page = await asyncio.wait_for(store.get_memes(now=NOW, limit=1), 1)
        self.assertEqual((page["items"][0]["slug"], page["counts"]["all"]), ("old", 1))
        result = await task
        self.assertEqual((result["ok"], result["usingCache"], result["code"]), (False, True, "MEME_SYNC_TIMEOUT"))
        self.assertEqual(len(calls), 1)
        self.assertEqual(path.read_bytes(), before)
        store.sync_budget = 10
        self.assertTrue((await store.sync_memes(custom_items=[], now=NOW))["ok"])

    async def test_timeout_reuses_prepared_immutable_snapshot_without_transforming_it(self):
        store = memes.MemeStore(self.directory)
        saved = await store.sync_memes(custom_items=[_remote_meme("committed")], now=NOW)
        saved["items"][0]["slug"] = "caller edit"
        store.sync_budget = 0
        conversions = []

        def slow(*_args, **_kwargs):
            conversions.append(True)
            time.sleep(0.1)
            raise AssertionError("Timed out sync must never convert its fallback.")

        with patch.object(memes, "_public_values", slow):
            result = await store.sync_memes(custom_items=[], now=NOW)
        self.assertEqual(conversions, [])
        self.assertEqual((result["code"], result["counts"]["all"], result["items"][0]["slug"]),
                         ("MEME_SYNC_TIMEOUT", 1, "committed"))
        with self.assertRaises(TypeError):
            result["items"][0]["slug"] = "cannot edit the committed snapshot"
        with self.assertRaises(TypeError):
            result["syncMeta"]["sourceWatermarks"]["example"] = "cannot edit the committed watermark"

    async def test_cold_timeout_reports_unknown_cache_and_following_read_finds_durable_entries(self):
        await memes.MemeStore(self.directory).sync_memes(custom_items=[_remote_meme("on-disk")], now=NOW)
        store = memes.MemeStore(self.directory, sync_budget=0.01)
        release = threading.Event()
        original_read = store._cache._read

        def slow_read():
            release.wait(1)
            return original_read()

        with patch.object(store._cache, "_read", side_effect=slow_read):
            try:
                result = await asyncio.wait_for(store.sync_memes(custom_items=[], now=NOW), 0.5)
            finally:
                release.set()
            self.assertEqual((result["code"], result["cacheState"]), ("MEME_SYNC_TIMEOUT", "unloaded"))
            self.assertIsNone(result["usingCache"])
            self.assertIsNone(result["counts"])
            self.assertIsNone(result["syncMeta"]["totalEntries"])
            cached = await store.get_memes(now=NOW)
        self.assertEqual(cached["counts"]["all"], 1)
        self.assertEqual([entry["slug"] for entry in cached["items"]], ["on-disk"])

        empty = memes.MemeStore(self.directory / "empty", sync_budget=0)
        await empty.warm_cache()
        exhausted = await empty.sync_memes(custom_items=[], now=NOW)
        self.assertEqual((exhausted["usingCache"], exhausted["counts"]["all"]), (False, 0))
        self.assertNotIn("cacheState", exhausted)

    async def test_reverification_thread_stops_at_next_entry_on_timeout_or_cancellation(self):
        store = memes.MemeStore(self.directory)
        await store.sync_memes(custom_items=[_remote_meme(f"row-{i}", f"fixture {i}") for i in range(8)], now=NOW)
        real_evaluate, real_reverify = memes.evaluate_meme_admission, memes._reverify
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                entered, release, finished = threading.Event(), threading.Event(), threading.Event()
                visited = []

                def slow(entry, **options):
                    visited.append(entry["slug"])
                    if len(visited) == 1:
                        entered.set()
                        release.wait(2)
                    return real_evaluate(entry, **options)

                def observe(*args, **kwargs):
                    try:
                        return real_reverify(*args, **kwargs)
                    finally:
                        finished.set()

                store.sync_budget = 10 if cancel else 0.25
                with (patch.object(memes, "evaluate_meme_admission", slow),
                      patch.object(memes, "_reverify", observe)):
                    task = asyncio.create_task(store.sync_memes(custom_items=[], now=NOW))
                    try:
                        self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                        if cancel:
                            task.cancel()
                            with self.assertRaises(asyncio.CancelledError):
                                await asyncio.wait_for(task, 1)
                        else:
                            result = await asyncio.wait_for(task, 1)
                            self.assertEqual((result["code"], result["counts"]["all"]), ("MEME_SYNC_TIMEOUT", 8))
                    finally:
                        release.set()
                    self.assertTrue(await asyncio.to_thread(finished.wait, 2))
                    self.assertEqual(visited, ["row-0"])

    async def test_pending_scan_resumes_after_reopen_and_includes_equal_cutoff(self):
        rows = []
        requests = []

        def upstream(request):
            offset, limit = (int(request.url.params[key]) for key in ("offset", "limit"))
            requests.append((offset, limit))
            # Upstreams can return short pages while reporting that there is more.
            size = min(limit, 2 if offset == 0 else 3)
            return httpx.Response(200, json={"items": rows[offset:offset + size], "has_more": offset + size < len(rows)})

        policy = fixture_policy(upstream)
        options = {"now": NOW, "max_pages": 1, "limit": 3, "verify_details": False, "overlap_ms": 0}
        row = lambda slug, minute: _remote_meme(slug, slug, updated_at=f"2026-11-17T11:{minute}:00Z")
        rows[:] = [row("old", "30")]
        first = await memes.MemeStore(self.directory, feed_policy=policy).sync_memes(**options)
        base = first["syncMeta"]["lastSyncedUpdatedAt"]
        rows[:] = [None, row("head", "59"), row("body", "40"), row("equal", "30"), row("outside", "29")]
        partial = await memes.MemeStore(self.directory, feed_policy=policy).sync_memes(**options)
        pending = partial["syncMeta"]["pendingScan"]
        self.assertEqual((partial["syncMeta"]["lastSyncedUpdatedAt"], pending["nextOffset"], pending["anchorSlug"]),
                         (base, 2, "head"))
        other = await memes.MemeStore(self.directory).sync_memes(
            custom_items=[row("offline", "58")], base_url="not a URL", now=NOW,
        )
        self.assertEqual(other["syncMeta"]["pendingScan"], pending)
        next_page = await memes.MemeStore(self.directory, feed_policy=policy).sync_memes(**options)
        self.assertEqual(next_page["syncMeta"]["pendingScan"]["nextOffset"], 4)
        self.assertIn("equal", {item["slug"] for item in next_page["items"]})
        complete = await memes.MemeStore(self.directory, feed_policy=policy).sync_memes(**options)
        self.assertIsNone(complete["syncMeta"]["pendingScan"])
        self.assertEqual(complete["syncMeta"]["lastSyncedUpdatedAt"], "2026-11-17T11:59:00.000Z")
        self.assertNotIn("outside", {item["slug"] for item in complete["items"]})
        self.assertEqual(requests, [(0, 3), (0, 3), (1, 4), (3, 4)])

    async def test_anchor_drift_restarts_and_switching_sources_keeps_watermarks_separate(self):
        root_a, root_b = "https://one.example", "https://two.example"
        rows = {
            "one.example": [_remote_meme("original", "原条目")],
            "two.example": [_remote_meme("other", "其他源", updated_at="2026-10-01T00:00:00Z")],
        }
        requests = []

        def upstream(request):
            offset = int(request.url.params["offset"])
            size = int(request.url.params["limit"])
            host = request.headers["host"]
            requests.append((host, offset))
            return httpx.Response(200, json={"items": rows[host][offset:offset + size],
                                             "has_more": offset + size < len(rows[host])})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream))
        options = {"now": NOW, "max_pages": 1, "limit": 1, "verify_details": False}
        first = await store.sync_memes(base_url=root_a, **options)
        base = first["syncMeta"]["lastSyncedUpdatedAt"]
        rows["one.example"].insert(0, _remote_meme("head", "此前页首", updated_at="2026-11-17T11:45:00Z"))
        await store.sync_memes(base_url=root_a, **options)
        rows["one.example"].insert(0, _remote_meme("new", "新增页首", updated_at="2026-11-17T11:59:00Z"))
        drifted = await store.sync_memes(base_url=root_a, **options)
        self.assertEqual(requests[-2:], [("one.example", 0), ("one.example", 0)])
        self.assertEqual(drifted["syncMeta"]["pendingScan"]["anchorSlug"], "new")
        self.assertEqual(drifted["syncMeta"]["lastSyncedUpdatedAt"], base)
        switched = await store.sync_memes(base_url=root_b, **options)
        self.assertEqual(switched["syncMeta"]["lastSyncedUpdatedAt"], "2026-10-01T00:00:00.000Z")
        returned = await store.sync_memes(base_url=root_a, **options)
        self.assertEqual(returned["syncMeta"]["lastSyncedUpdatedAt"], base)

    async def test_resume_collects_next_row_before_upstream_removes_the_boundary(self):
        newest = _remote_meme("a", "newest A", updated_at="2026-10-21T00:00:00Z")
        older = _remote_meme("b", "older B", updated_at="2026-10-20T00:00:00Z")
        rows = [newest, older]
        requests = []
        mutate = False

        def upstream(request):
            offset, size = (int(request.url.params[name]) for name in ("offset", "limit"))
            requests.append((offset, size))
            response = httpx.Response(200, json={"items": rows[offset:offset + size],
                                                  "has_more": offset + size < len(rows)})
            if mutate and rows and rows[0] == newest:
                rows.pop(0)
            return response

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream))
        options = {"max_pages": 1, "limit": 1, "overlap_ms": 0, "verify_details": False, "now": NOW}
        partial = await store.sync_memes(**options)
        self.assertIsNone(partial["syncMeta"]["lastSyncedUpdatedAt"])
        mutate = True
        resumed = await store.sync_memes(**options)
        self.assertEqual(requests, [(0, 1), (0, 2)])
        self.assertEqual({item["slug"] for item in resumed["items"]}, {"a", "b"})
        self.assertEqual(resumed["syncMeta"]["lastSyncedUpdatedAt"], "2026-10-21T00:00:00.000Z")
        self.assertIsNone(resumed["syncMeta"]["pendingScan"])
        next_run = await store.sync_memes(**options)
        self.assertEqual({item["slug"] for item in next_run["items"]}, {"a", "b"})

    async def test_anchor_only_tail_without_has_more_is_confirmed_and_advances_watermark(self):
        rows = [_remote_meme(slug, f"title {slug}", updated_at=f"2026-10-{day}T00:00:00Z")
                for slug, day in (("a", 21), ("b", 20))]
        calls = []

        def upstream(request):
            offset, size = (int(request.url.params[key]) for key in ("offset", "limit"))
            calls.append((offset, size))
            return httpx.Response(200, json={"items": rows[offset:offset + size]})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream))
        options = {"max_pages": 1, "limit": 1, "overlap_ms": 0, "verify_details": False, "now": NOW}
        first = await store.sync_memes(**options)
        second = await store.sync_memes(**options)
        self.assertEqual(first["syncMeta"]["pendingScan"]["nextOffset"], 1)
        self.assertEqual(second["syncMeta"]["pendingScan"]["nextOffset"], 2)
        self.assertIsNone(second["syncMeta"]["lastSyncedUpdatedAt"])
        third = await store.sync_memes(**options)
        self.assertEqual(calls, [(0, 1), (0, 2), (1, 2), (2, 1), (1, 2)])
        self.assertIsNone(third["syncMeta"]["pendingScan"])
        self.assertEqual(third["syncMeta"]["lastSyncedUpdatedAt"], "2026-10-21T00:00:00.000Z")
        fourth = await store.sync_memes(**options)
        self.assertEqual(fourth["syncMeta"]["lastSyncedUpdatedAt"], third["syncMeta"]["lastSyncedUpdatedAt"])
        self.assertEqual({entry["slug"] for entry in fourth["items"]}, {"a", "b"})

    async def test_inferred_tail_restarts_if_boundary_disappears_during_lookahead(self):
        rows = [_remote_meme(slug, f"title {slug}", updated_at=f"2026-10-{day}T00:00:00Z")
                for slug, day in (("a", 21), ("b", 20))]
        calls = []

        def upstream(request):
            offset, size = (int(request.url.params[key]) for key in ("offset", "limit"))
            calls.append((offset, size))
            if (offset, size) == (2, 1):
                rows.pop(0)
            return httpx.Response(200, json={"items": rows[offset:offset + size]})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream))
        options = {"max_pages": 1, "limit": 1, "overlap_ms": 0, "verify_details": False, "now": NOW}
        await store.sync_memes(**options)
        await store.sync_memes(**options)
        restarted = await store.sync_memes(**options)
        self.assertEqual(calls[-4:], [(1, 2), (2, 1), (1, 2), (0, 1)])
        self.assertIsNone(restarted["syncMeta"]["lastSyncedUpdatedAt"])
        self.assertEqual(restarted["syncMeta"]["pendingScan"]["anchorSlug"], "b")
        finished = await store.sync_memes(**options)
        self.assertEqual(finished["syncMeta"]["lastSyncedUpdatedAt"], "2026-10-20T00:00:00.000Z")

    async def test_single_row_cap_reports_unresumable_and_preserves_the_checkpoint(self):
        rows = [_remote_meme(slug, f"title {slug}", updated_at=f"2026-10-{day}T00:00:00Z")
                for slug, day in (("a", 21), ("b", 20))]
        canonical = {"max_pages": 1, "limit": 1, "overlap_ms": 0, "verify_details": False, "now": NOW}
        for tail_flag in (True, False):
            with self.subTest(reports_has_more=tail_flag):
                calls = []

                def upstream(request):
                    offset, size = (int(request.url.params[key]) for key in ("offset", "limit"))
                    calls.append((offset, size))
                    page = {"items": rows[offset:offset + 1]}
                    if tail_flag:
                        page["has_more"] = offset + 1 < len(rows)
                    return httpx.Response(200, json=page)

                directory = self.directory / str(tail_flag)
                store = memes.MemeStore(directory, feed_policy=fixture_policy(upstream))
                first = await store.sync_memes(**canonical)
                pending = first["syncMeta"]["pendingScan"]
                path = directory / "memes_store.json"
                saved = path.read_bytes()
                for _ in range(3):
                    result = await store.sync_memes(**canonical)
                    self.assertEqual((result["ok"], result["code"], result["usingCache"]),
                                     (False, "MEME_SYNC_UNRESUMABLE", True))
                    self.assertIsNone(result["syncMeta"]["lastSyncedUpdatedAt"])
                    self.assertEqual(result["syncMeta"]["pendingScan"], pending)
                    self.assertEqual([entry["slug"] for entry in result["items"]], ["a"])
                    self.assertEqual(path.read_bytes(), saved)
                expected_resume = [(0, 2)] if tail_flag else [(0, 2), (1, 1), (0, 2)]
                self.assertEqual(calls, [(0, 1)] + expected_resume * 3)

    async def test_cnmeme_overlapping_page_honors_public_api_limit(self):
        rows = [_remote_meme(f"row-{index}", f"title {index}") for index in range(31)]
        calls = []

        def upstream(request):
            offset, size = (int(request.url.params[key]) for key in ("offset", "limit"))
            calls.append((offset, size))
            self.assertLessEqual(size, 30)
            return httpx.Response(200, json={"items": rows[offset:offset + size], "has_more": offset + size < len(rows)})

        store = memes.MemeStore(self.directory, feed_policy=fixture_policy(upstream))
        options = {"max_pages": 1, "limit": 500, "verify_details": False, "now": NOW}
        first = await store.sync_memes(**options)
        self.assertEqual(first["syncMeta"]["pendingScan"]["nextOffset"], 30)
        complete = await store.sync_memes(**options)
        self.assertEqual(calls, [(0, 30), (29, 30)])
        self.assertIsNone(complete["syncMeta"]["pendingScan"])
        self.assertEqual(complete["counts"]["all"], 31)

    async def test_distinct_source_videos_without_bvid_survive_alias_merge_and_reopen(self):
        store = memes.MemeStore(self.directory)
        record = {"slug": "video", "title": "同一词条"}
        for creator in ("甲", "乙", "乙"):
            await store.sync_memes(custom_items=[{**record, "source_video": {
                "creator_name": creator, "published_at": FRESH,
            }}], now=NOW)
        entry = (await memes.MemeStore(self.directory).get_memes(now=NOW))["items"][0]
        self.assertEqual(entry["independentCreatorsCount"], 2)
        self.assertEqual(entry["status"], "active")
        self.assertEqual([row["creator"] for row in entry["spreadRecords"]], ["甲", "乙"])

    async def test_history_views_preserve_original_dates_flags_and_bytes(self):
        store = memes.MemeStore(self.directory)
        await store.sync_memes(custom_items=[{
            "slug": "dated", "earliestSpreadAt": "2026-11-17T00:00:00Z", "hasHotListRecord": True,
            "summary": "见 https://example.test/earlier",
        }], now=NOW)
        await store.sync_memes(custom_items=[{
            "slug": "dated", "earliestSpreadAt": "2026-11-18T00:00:00Z", "summary": "更新后的摘要",
        }], now=NOW)
        path = self.directory / "memes_store.json"
        before = path.read_bytes()
        past = await store.reverify_cached_memes(now="2026-11-16T00:00:00Z")
        self.assertIsNone(past["entries"]["dated"]["earliestSpreadAt"])
        self.assertEqual(past["entries"]["dated"]["sourceEarliestSpreadAt"], "2026-11-17T00:00:00.000Z")
        self.assertEqual(await store.get_active_memes(now="2026-11-30T00:00:00Z"), [])
        current = (await memes.MemeStore(self.directory).get_active_memes(now=NOW))[0]
        self.assertTrue(current["sourceHasHotListRecord"])
        self.assertTrue(current["wasActive"])
        self.assertIn("https://example.test/earlier", current["heatEvidenceUrls"])
        self.assertEqual(current["earliestSpreadAt"], "2026-11-17T00:00:00.000Z")
        self.assertEqual(path.read_bytes(), before)

    async def test_legacy_evidence_is_backfilled_for_reads_without_rewriting_file(self):
        path = self.directory / "memes_store.json"
        path.write_text(json.dumps({"entries": {"legacy": {
            "slug": "legacy", "earliestSpreadAt": "2026-11-17", "status": "active", "hasHotListRecord": True,
            "sourceVideo": {"published_at": "2026-11-16T12:00:00Z"},
            "hotListRecords": [{"date": "2026-11-17"}], "contentHtml": "原帖于 2026年11月15日发布。",
        }}}), encoding="utf-8")
        before = path.read_bytes()
        entry = (await memes.MemeStore(self.directory).reverify_cached_memes(now=NOW))["entries"]["legacy"]
        self.assertEqual(entry["sourceEarliestSpreadAt"], "2026-11-15T00:00:00.000Z")
        self.assertEqual(entry["earliestSpreadAt"], entry["sourceEarliestSpreadAt"])
        self.assertEqual(entry["status"], "active")
        self.assertEqual(path.read_bytes(), before)


class PublicFeedTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_injected_ordinary_http_client_does_not_bypass_feed_policy(self):
        def unexpected(_):
            self.fail("A model client may never send subscription-feed requests.")

        async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected)) as client:
            with tempfile.TemporaryDirectory() as directory:
                feed = hotspots.HotspotsFeed(directory, client=client)
                store = memes.MemeStore(directory, client=client)
                for passed in ({}, {"client": client}):
                    with self.assertRaises(FeedURLForbidden):
                        await feed.refresh_hotspots_feed(source_url=LOCAL, **passed)
                    with self.assertRaises(FeedURLForbidden):
                        await store.sync_memes(base_url=LOCAL, **passed)
            self.assertFalse(client.is_closed)

    async def test_redirect_with_invalid_location_is_forbidden_and_closes_unread_body(self):
        class RedirectStream(httpx.AsyncByteStream):
            closed = False

            async def __aiter__(self):
                raise AssertionError("Redirect bodies must remain unread.")
                yield b""

            async def aclose(self):
                self.closed = True

        stream = RedirectStream()
        requests = []

        def redirect(request):
            requests.append(request.url.path)
            return httpx.Response(302, headers={"Location": "https://feeds.example:invalid/elsewhere"}, stream=stream)

        with tempfile.TemporaryDirectory() as directory:
            feed = hotspots.HotspotsFeed(directory, feed_policy=fixture_policy(redirect))
            await feed.refresh_hotspots_feed(custom_items=[{"title": "cache seed"}], now=NOW)
            with self.assertRaises(FeedURLForbidden) as rejected:
                await feed.refresh_hotspots_feed(source_url=FEED_ORIGIN + "/board", now=NOW)
            self.assertEqual((rejected.exception.status, rejected.exception.code), (400, "FEED_URL_FORBIDDEN"))
        self.assertEqual(requests, ["/board"])
        self.assertTrue(stream.closed)

    async def test_real_http_transport_dials_pinned_ip_and_validates_tls_for_domain(self):
        connections, tls, writes = [], [], []

        class FakeStream(httpcore.AsyncNetworkStream):
            async def start_tls(self, ssl_context, server_hostname=None, timeout=None):
                tls.append((server_hostname, ssl_context.check_hostname, ssl_context.verify_mode))
                return self

            async def write(self, buffer, timeout=None):
                writes.append(buffer)

            async def read(self, max_bytes, timeout=None):
                return b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}"

            async def aclose(self):
                pass

        class FakeNetwork(httpcore.AsyncNetworkBackend):
            async def connect_tcp(self, host, port, **_kwargs):
                connections.append((host, port))
                return FakeStream()

        async def resolve(*_):
            return ["1.1.1.1"]

        async with httpx.AsyncHTTPTransport(trust_env=False) as transport:
            transport._pool._network_backend = FakeNetwork()
            response = await FeedPolicy(resolver=resolve, transport=transport).get("https://feed.example:8443/board")
        self.assertEqual(response.json(), {})
        self.assertEqual(connections, [("1.1.1.1", 8443)])
        self.assertEqual(tls, [("feed.example", True, ssl.CERT_REQUIRED)])
        self.assertIn(b"Host: feed.example:8443\r\n", b"".join(writes))

    async def test_validates_all_answers_before_dial_and_pins_ip_with_original_tls_name(self):
        addresses = ["1.1.1.1", "127.0.0.1"]
        resolutions = []
        outbound = []

        async def resolve(host, port):
            resolutions.append((host, port))
            return addresses

        def upstream(request):
            outbound.append((request.url.host, request.headers["Host"], request.extensions.get("sni_hostname")))
            return httpx.Response(200, json={"items": []})

        policy = FeedPolicy(resolver=resolve, transport=httpx.MockTransport(upstream))
        with self.assertRaises(FeedURLForbidden):
            await policy.get("https://Feeds.Example:8443/news")
        self.assertEqual(outbound, [])
        addresses[:] = ["2606:4700:4700::1111", "1.1.1.1"]
        await policy.get("https://Feeds.Example:8443/news")
        self.assertEqual(outbound, [("2606:4700:4700::1111", "Feeds.Example:8443", "feeds.example")])
        self.assertEqual(resolutions, [("feeds.example", 8443), ("feeds.example", 8443)])

    async def test_forbidden_literals_and_url_forms_are_rejected_without_connecting(self):
        async def unused(*_):
            self.fail("Forbidden URLs must be rejected before DNS.")

        policy = FeedPolicy(resolver=unused, transport=httpx.MockTransport(unused))
        for url in ("file:///tmp/local", "http://127.0.0.1", "http://169.254.169.254", "http://2130706433",
                    "http://127.1", "http://0177.0.0.1", "http://0x7f000001", "http://224.0.0.1",
                    "http://168.63.129.16",
                    "http://[::ffff:1.1.1.1]", "http://[64:ff9b::7f00:1]", "http://[2002:7f00:1::]",
                    "http://[fe80::1%25eth0]", "https://x@feed.example", "https://feed.example#",
                    "https://feed.example:", "https://feed.example:0", "https://feed.example:65536",
                    "https://feed.example\\evil", "https://feed..example"):
            with self.subTest(url=url), self.assertRaises(FeedURLForbidden):
                await policy.get(url)

    async def test_hotspot_backup_and_meme_detail_redirects_bypass_cached_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            seen = []

            async def resolve(*_):
                return ["1.1.1.1"]

            def handle(request):
                host = request.headers["host"]
                seen.append((host, request.url.path))
                if request.url.path.endswith("/memes"):
                    return httpx.Response(200, json={"items": [_remote_meme("redirected")], "has_more": False})
                if len(seen) == 1:
                    return httpx.Response(200, json={"items": []})
                return httpx.Response(302, headers={"Location": "http://127.0.0.1"})

            policy = FeedPolicy(resolver=resolve, transport=httpx.MockTransport(handle))
            feed = hotspots.HotspotsFeed(directory, feed_policy=policy)
            await feed.refresh_hotspots_feed(custom_items=[{"title": "cached"}], now=NOW)
            with self.assertRaises(FeedURLForbidden):
                await feed.refresh_hotspots_feed(now=NOW)
            self.assertEqual(len(seen), 2)
            self.assertEqual((await feed.get_hotspots())["liveItems"][0]["title"], "cached")
            store = memes.MemeStore(directory, feed_policy=policy)
            with self.assertRaises(FeedURLForbidden):
                await store.sync_memes(now=NOW)
            self.assertEqual(len(seen), 4)
            self.assertEqual((await store.get_memes(now=NOW))["total"], 0)

    async def test_oversized_feed_bodies_preserve_committed_cache(self):
        with tempfile.TemporaryDirectory() as directory:
            async def resolve(*_):
                return ["1.1.1.1"]

            def oversized(request):
                self.assertEqual(request.headers["Accept-Encoding"], "identity")
                return httpx.Response(200, content=b"private-fixture" * 20)

            policy = FeedPolicy(resolver=resolve, transport=httpx.MockTransport(oversized))
            feed = hotspots.HotspotsFeed(directory, feed_policy=policy)
            store = memes.MemeStore(directory, feed_policy=policy)
            await feed.refresh_hotspots_feed(custom_items=[{"title": "cached"}], now=NOW)
            await store.sync_memes(custom_items=[_remote_meme("cached")], now=NOW)
            with patch("novel_forge.feed_transport.FEED", BodyLimits(100, 100)):
                hot = await feed.refresh_hotspots_feed(now=NOW)
                meme = await store.sync_memes(now=NOW)
            self.assertEqual((hot["ok"], hot["usingCache"], hot["liveItems"][0]["title"]), (False, True, "cached"))
            self.assertEqual((meme["ok"], meme["usingCache"], meme["items"][0]["slug"]), (False, True, "cached"))
            self.assertIsNone(meme["syncMeta"]["lastSyncedUpdatedAt"])
            self.assertNotIn("private-fixture", hot["error"] + meme["error"])
