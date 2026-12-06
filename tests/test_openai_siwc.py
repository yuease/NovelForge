import asyncio
import base64
import gzip
import hashlib
import json
import logging
import os
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
import jwt
from cryptography.hazmat.primitives.asymmetric import rsa

from novel_forge.__main__ import RedactingAccessFilter
from novel_forge.app import create_app
from novel_forge.editor_desk import EditorDesk
from novel_forge.http_bounds import BodyLimits
from novel_forge.llm import LLMError, call_llm, reset_provider_circuit_state, reset_quota_blocks
from novel_forge import openai_responses
from novel_forge.openai_siwc import COOKIE, DISCOVERY, ENDPOINTS, ISSUER, OpenAISiwc, PREFIX, RESOURCE, SCOPES, SiwcError
from novel_forge.revision_checks import fingerprint
from novel_forge.workflow import WorkerError


PORT = 43957
BASE = f"http://127.0.0.1:{PORT}"
UI = f"http://localhost:{PORT}"
MODEL = "gpt-fiction"


def events(*items):
    return b"".join(b"data: " + json.dumps(item, ensure_ascii=False).encode() + b"\r\n\r\n" for item in items)


def completed(text, *, output=None):
    resp = {
        "status": "completed",
        "usage": {"input_tokens": 11, "output_tokens": 12, "total_tokens": 23,
                  "output_tokens_details": {"reasoning_tokens": 4},
                  "input_tokens_details": {"cached_tokens": 3}},
    }
    if output is not None:
        resp["output"] = output
    ev_list = []
    if text:
        ev_list.extend([
            {"type": "response.output_text.delta", "delta": text},
            {"type": "response.output_text.done", "text": text},
        ])
    ev_list.append({"type": "response.completed", "response": resp})
    return events(*ev_list)


class SegmentedStream(httpx.AsyncByteStream):
    def __init__(self, contents):
        self.contents = contents
        self.closed = False

    async def __aiter__(self):
        for index in range(0, len(self.contents), 13):
            yield self.contents[index:index + 13]

    async def aclose(self):
        self.closed = True


class SiwcTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.public_key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key()))
        cls.public_key.update(kid="test-key", alg="RS256", use="sig")

    async def asyncSetUp(self):
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {
            "PORT": "0", "NOVEL_FORGE_HOST": "127.0.0.1", "NOVEL_FORGE_OPENAI_SIWC": "1",
            "NOVEL_FORGE_OPENAI_SIWC_ALL_STAGES": "0", "NOVEL_FORGE_BACKGROUND_FEEDS": "0",
            "NOVEL_FORGE_AUTO_RECOVER": "0",
        }))
        reset_provider_circuit_state()
        self.addCleanup(reset_provider_circuit_state)
        reset_quota_blocks()
        self.addCleanup(reset_quota_blocks)
        self.received = []
        self.streams = []
        self.access = "first-access-token"
        self.refresh = "first-refresh-token"
        self.subject = "test-subject"
        self.token_scopes = SCOPES
        self.token_lifetime = 3600
        self.signed_nonce = None
        self.allow_refresh = True
        self.reject_old_token = False
        self.revocation_status = 200
        self.allow_native_tools = False
        self.stream_content_type = "text/event-stream"
        self.stream_contents = completed("收到。")
        self.upstream = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(self.upstream_request)))
        self.app = create_app(self.directory, client=self.upstream)
        await self.enterAsyncContext(self.app.router.lifespan_context(self.app))

        async def local_socket(scope, receive, send):
            # HTTPX's in-process transport fills the server field with the URL host.
            await self.app({**scope, "server": ("127.0.0.1", PORT)}, receive, send)

        self.http = await self.enterAsyncContext(httpx.AsyncClient(
            transport=httpx.ASGITransport(app=local_socket, client=("127.0.0.1", 51870)),
            base_url=BASE, follow_redirects=False,
        ))
        self.store = self.app.state.store
        self.service = self.store.openai_siwc

    def tokens(self, *, client_id="oaiapp_test", nonce=None):
        body = {"access_token": self.access, "refresh_token": self.refresh, "token_type": "Bearer",
                "scope": self.token_scopes, "expires_in": self.token_lifetime}
        if nonce is not None:
            body["id_token"] = jwt.encode({
                "iss": ISSUER, "aud": client_id, "sub": self.subject, "exp": int(time.time()) + 300,
                "nonce": nonce, "email": "account@example.test",
            }, self.key, algorithm="RS256", headers={"kid": "test-key"})
        return body

    async def upstream_request(self, request):
        path = str(request.url)
        self.received.append(request)
        if path == DISCOVERY:
            return httpx.Response(200, json={"issuer": ISSUER, **ENDPOINTS})
        if path == ENDPOINTS["jwks_uri"]:
            return httpx.Response(200, json={"keys": [self.public_key]})
        if path == ENDPOINTS["token_endpoint"]:
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                self.assertNotIn("client_secret", form)
                self.assertNotIn("ext_agent_host_id", form)
                return httpx.Response(200, json=self.tokens(client_id=form["client_id"][0], nonce=self.signed_nonce))
            self.assertEqual(form["refresh_token"], [self.refresh])
            self.assertNotIn("scope", form)
            if not self.allow_refresh:
                return httpx.Response(400, json={"error": "refresh_token_reused"})
            await asyncio.sleep(0.01)
            self.access, self.refresh = "rotated-access-token", "rotated-refresh-token"
            self.token_lifetime = 3600
            return httpx.Response(200, json=self.tokens())
        if path == ENDPOINTS["revocation_endpoint"]:
            self.assertEqual(parse_qs(request.content.decode())["token_type_hint"], ["refresh_token"])
            return httpx.Response(self.revocation_status)
        if request.headers.get("Authorization") == "Bearer first-access-token" and self.reject_old_token:
            return httpx.Response(401, json={"detail": "credential rejected"})
        self.assertEqual(request.headers["Authorization"], "Bearer " + self.access)
        self.assertNotIn("chatgpt-account-id", request.headers)
        if path == RESOURCE + "/models":
            return httpx.Response(200, json={"models": [
                {"slug": MODEL, "display_name": "Writing Model", "visibility": "list"},
                {"slug": "hidden", "display_name": "Hidden", "visibility": "private"},
                {"slug": "image", "visibility": "list", "output_modalities": ["image"]},
            ]})
        if path == RESOURCE + "/responses":
            body = json.loads(request.content)
            self.assertIs(body["store"], False)
            self.assertIs(body["stream"], True)
            self.assertEqual(body["model"], MODEL)
            self.assertTrue(isinstance(body["input"], list))
            forbidden = {"max_output_tokens", "temperature", "previous_response_id"}
            if not self.allow_native_tools:
                forbidden |= {"reasoning", "tools"}
            self.assertFalse(forbidden & body.keys())
            raw = self.stream_contents(body) if callable(self.stream_contents) else self.stream_contents
            if isinstance(raw, httpx.Response):
                return raw
            stream = raw if isinstance(raw, httpx.AsyncByteStream) else SegmentedStream(raw)
            self.streams.append(stream)
            headers = {"Content-Type": self.stream_content_type} if self.stream_content_type is not None else {}
            return httpx.Response(200, stream=stream, headers=headers)
        self.fail(f"Unexpected upstream endpoint {path}")

    async def begin(self, mode="login"):
        started = await self.http.post(UI + PREFIX + "/start", json={"mode": mode, "returnOrigin": UI}, headers={
            "Origin": UI, "X-Forwarded-Host": "malicious.example", "X-Forwarded-Port": "7777",
        })
        self.assertEqual(started.status_code, 200, started.text)
        self.assertNotIn(COOKIE, started.cookies)
        url = started.json()["url"]
        self.assertTrue(url.startswith(BASE + PREFIX + "/begin?ticket="))
        self.assertEqual((await self.http.get(url.replace(BASE, UI))).status_code, 403)
        begun = await self.http.get(url)
        self.assertEqual(begun.status_code, 302, begun.text)
        self.assertIn("HttpOnly", begun.headers["set-cookie"])
        self.assertIn("SameSite=lax", begun.headers["set-cookie"])
        self.assertEqual((await self.http.get(url)).status_code, 400)
        auth = parse_qs(urlsplit(begun.headers["location"]).query)
        self.signed_nonce = auth["nonce"][0]
        self.assertEqual(auth["redirect_uri"], [BASE + PREFIX + "/callback"])
        self.assertEqual(auth["scope"], [SCOPES])
        self.assertTrue(auth["ext_agent_host_id"][0].startswith("urn:uuid:"))
        return auth

    async def finish(self, auth, **params):
        return await self.http.get(BASE + PREFIX + "/callback", params={
            "state": auth["state"][0], "code": "one-time-code",
            **({"client_id": "oaiapp_test"} if auth["client_id"] == ["dynamic_agent_client"] else {}),
            **params,
        }, headers={"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Site": "cross-site"})

    async def connect(self):
        auth = await self.begin()
        response = await self.finish(auth)
        self.assertEqual(response.headers.get("location"), UI + "/#/models?siwc=connected")
        result = await self.http.post("/api/model-catalog/openai-siwc/discover")
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["provider"]["models"], [MODEL])
        return auth

    async def test_oauth_metadata_and_authorized_catalog_bound_decoded_streams(self):
        await self.connect()
        streams = []

        def oversized(request):
            self.assertIn(str(request.url), (DISCOVERY, RESOURCE + "/models"))
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            stream = SegmentedStream(gzip.compress(b"token-like-fixture" * 12_000))
            streams.append(stream)
            return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

        upstream = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(oversized)))
        with (patch.object(self.service, "client", upstream),
              patch("novel_forge.openai_siwc.OAUTH", BodyLimits(2048, 128)),
              patch("novel_forge.openai_siwc.MODELS", BodyLimits(2048, 128))):
            with self.assertRaises(SiwcError) as metadata:
                await self.service._send("GET", DISCOVERY)
            catalog = await self.http.post("/api/model-catalog/openai-siwc/discover")
        self.assertEqual(metadata.exception.code, "UPSTREAM_BODY_TOO_LARGE")
        self.assertEqual((catalog.status_code, catalog.json()["code"]), (502, "UPSTREAM_BODY_TOO_LARGE"))
        self.assertNotIn("token-like-fixture", catalog.text)
        self.assertEqual(self.service.models, {MODEL: "Writing Model"})
        self.assertEqual(len(streams), 2)
        self.assertTrue(all(stream.closed for stream in streams))
        self.assertFalse(upstream.is_closed)

    async def test_authorized_error_amplification_preserves_rate_classification(self):
        await self.connect()
        stream = SegmentedStream(gzip.compress((self.access * 15_000).encode()))

        def rate_limited(request):
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            return httpx.Response(429, headers={"Content-Encoding": "gzip", "Retry-After": "8"}, stream=stream)

        upstream = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(rate_limited)))
        with patch.object(self.service, "client", upstream), self.assertRaises(SiwcError) as limited:
            async with self.service.authorized("POST", RESOURCE + "/responses",
                                               epoch=self.service.epoch, body={"stream": True}):
                self.fail("Rejected responses must never reach the SSE parser.")
        self.assertEqual((limited.exception.code, limited.exception.retry_after_ms), ("SIWC_RATE_LIMIT", 8000))
        self.assertFalse(limited.exception.retryable)
        self.assertNotIn(self.access, str(limited.exception))
        self.assertTrue(stream.closed)

    async def test_dcr_pkce_cookie_return_and_logout_are_bound_to_local_host(self):
        before = await self.http.post(UI + PREFIX + "/start", headers={"Origin": "https://example.test"}, json={})
        self.assertEqual(before.status_code, 403)
        self.assertEqual((await self.http.post(UI + PREFIX + "/start", headers={
            "Sec-Fetch-Site": "cross-site",
        }, json={})).status_code, 403)
        self.assertEqual((await self.http.post(UI + PREFIX + "/start", json={
            "returnOrigin": "http://localhost:9999",
        })).status_code, 400)
        self.assertEqual((await self.http.post(UI + PREFIX + "/start", headers={"Origin": "http://localhost:5173"}, json={
            "returnOrigin": "http://localhost:5174",
        })).status_code, 400)
        auth = await self.begin()
        self.assertEqual(auth["client_id"], ["dynamic_agent_client"])
        self.assertEqual(auth["agent_name_hint"], ["NovelForge"])
        self.assertEqual(auth["code_challenge_method"], ["S256"])
        self.assertEqual((await self.finish(auth, state="wrong")).status_code, 400)
        cookie = self.http.cookies.get(COOKIE)
        self.http.cookies.clear()
        self.assertEqual((await self.finish(auth)).status_code, 400)
        self.http.cookies.set(COOKIE, cookie, domain="127.0.0.1", path=PREFIX)
        final = await self.finish(auth, scope="bogus")
        self.assertEqual(final.status_code, 303)
        self.assertEqual(final.headers["location"], UI + "/#/models?siwc=connected")
        self.assertEqual((await self.finish(auth)).status_code, 400)
        token_request = next(req for req in self.received if str(req.url) == ENDPOINTS["token_endpoint"])
        form = parse_qs(token_request.content.decode())
        self.assertEqual(form["client_id"], ["oaiapp_test"])
        self.assertEqual(form["resource"], [RESOURCE])
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"][0].encode()).digest())
        self.assertEqual(challenge.decode().rstrip("="), auth["code_challenge"][0])
        self.assertEqual(form["redirect_uri"], auth["redirect_uri"])
        self.assertTrue(self.service.vault.path.is_relative_to(self.directory))
        disk = self.service.vault.path.read_text(encoding="utf-8")
        if os.name == "nt":
            self.assertIn("dpapi:", disk)
            self.assertNotIn(self.access, disk)
            self.assertNotIn(self.refresh, disk)
        else:
            self.assertEqual(self.service.vault.path.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.service.vault.read()["profile"]["access_token"], self.access)
        signed_out = await self.http.post("/api/auth/openai-siwc/sign-out")
        self.assertTrue(signed_out.json()["revocationConfirmed"])
        self.assertNotIn("refresh_token", self.service.vault.read()["profile"])
        again = await self.begin()
        self.assertEqual(again["client_id"], ["oaiapp_test"])
        self.assertNotIn("agent_name_hint", again)
        self.assertEqual(again["ext_agent_host_id"], auth["ext_agent_host_id"])

    async def test_denial_bad_identity_and_missing_scope_do_not_enable_inference(self):
        auth = await self.begin()
        denied = await self.finish(auth, error="access_denied")
        self.assertTrue(denied.headers["location"].endswith("siwc=denied"))
        self.assertFalse(any(req.url == ENDPOINTS["token_endpoint"] for req in self.received))
        auth = await self.begin()
        self.signed_nonce = "not-the-issued-nonce"
        self.assertTrue((await self.finish(auth)).headers["location"].endswith("siwc=failed"))
        self.assertFalse(self.service.status()["configured"])
        auth = await self.begin()
        self.token_scopes = SCOPES.replace("chatgpt.tokens.use.direct", "")
        self.assertTrue((await self.finish(auth)).headers["location"].endswith("siwc=permission_required"))
        with self.assertRaisesRegex(LLMError, "补授权"):
            await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor")
        consent = await self.begin("consent")
        self.assertEqual(consent["prompt"], ["consent"])

    async def test_refresh_rotation_serializes_and_terminal_error_preserves_registration(self):
        self.token_lifetime = 30
        auth = await self.begin()
        await self.finish(auth)
        result = await asyncio.gather(*(self.service.bearer(self.service.epoch) for _ in range(5)))
        self.assertEqual({token for token, _ in result}, {"rotated-access-token"})
        forms = [req.content for req in self.received if str(req.url) == ENDPOINTS["token_endpoint"]]
        self.assertEqual(sum(b"grant_type=refresh_token" in item for item in forms), 1)
        self.assertEqual(self.service.vault.read()["profile"]["refresh_token"], "rotated-refresh-token")
        self.allow_refresh = False
        with self.assertRaisesRegex(RuntimeError, "重新登录"):
            await self.service.bearer(self.service.epoch, failed_version=self.service.rotate)
        self.assertEqual(self.service.status()["state"], "reauthorize")
        self.assertEqual(self.service.vault.read()["profile"]["client_id"], "oaiapp_test")

    async def test_expired_ticket_and_account_switch_cannot_reuse_stale_session(self):
        await self.connect()
        version = self.service.epoch
        profile = self.service.status()["profileId"]
        start = await self.http.post(UI + PREFIX + "/start", json={"returnOrigin": UI})
        url = start.json()["url"]
        next(iter(self.service.tickets.values())).expires = time.monotonic() - 1
        self.assertEqual((await self.http.get(url)).status_code, 400)
        auth = await self.begin("switch")
        self.assertEqual(auth["client_id"], ["dynamic_agent_client"])
        self.subject = "new-subject"
        self.assertEqual((await self.finish(auth, client_id="oaiapp_other")).status_code, 303)
        self.assertNotEqual(self.service.status()["profileId"], profile)
        self.assertEqual(self.service.catalog()["modelLabels"], {})
        with self.assertRaisesRegex(RuntimeError, "重新登录"):
            await self.service.bearer(version)
        with self.assertRaises(LLMError) as caught:
            await call_llm(provider="openai-siwc", model=MODEL, store=self.store,
                           siwc_context="chief-editor", siwc_profile=profile)
        self.assertEqual(caught.exception.code, "SIWC_LOGIN_REQUIRED")
        self.revocation_status = 503
        logout = (await self.http.post("/api/auth/openai-siwc/sign-out")).json()
        self.assertFalse(logout["revocationConfirmed"])
        self.assertEqual(logout["state"], "signed_out")
        self.assertNotIn("access_token", self.service.vault.read()["profile"])

    async def test_catalog_and_public_api_hide_all_internal_credentials(self):
        await self.connect()
        for route in ("/api/model-catalog", "/api/config/providers?provider=openai-siwc", PREFIX + "/status", "/api/jobs"):
            body = (await self.http.get(route)).text
            self.assertNotIn(self.access, body)
            self.assertNotIn(self.refresh, body)
            self.assertNotIn("oaiapp_test", body)
        catalog = (await self.http.get("/api/model-catalog")).json()
        entry = next(value for value in catalog["providers"] if value["providerId"] == "openai-siwc")
        self.assertEqual(entry["modelLabels"], {MODEL: "Writing Model"})
        self.assertFalse(entry["allStages"])
        self.assertNotEqual(catalog["activeProvider"], "openai-siwc")
        for route in ("/api/config/providers", "/api/model-catalog/openai-siwc"):
            payload = {"provider": "openai-siwc", "apiKey": "fake"} if route.endswith("providers") else {"apiKey": "fake"}
            self.assertEqual((await self.http.put(route, json=payload)).status_code, 400)
        await self.http.post("/api/providers/test", json={"provider": "openai-siwc", "model": MODEL})
        self.assertTrue(self.streams[-1].closed)

    async def test_sse_completed_uses_visible_text_only_and_counts_thought_tokens_once(self):
        await self.connect()
        self.reject_old_token = True
        result = await call_llm(provider="openai-siwc", model=MODEL, system="系统指令", prompt="测试",
                                store=self.store, siwc_context="chief-editor", retries=0)
        self.assertEqual(result["text"], "收到。")
        self.assertEqual(result["usage"], {
            "promptTokens": 11, "completionTokens": 12, "totalTokens": 23,
            "cacheHitTokens": 3, "thoughtsTokens": 4,
        })
        self.assertEqual(sum(req.url == RESOURCE + "/responses" for req in self.received), 2)
        self.assertTrue(all(stream.closed for stream in self.streams))

    async def test_sse_errors_discard_partial_text_and_do_not_repeat_quota_or_truncation(self):
        await self.connect()
        fragment = {"type": "response.output_text.delta", "delta": '{"broken":'}
        for cases, expected in (
            ([fragment], "SIWC_STREAM_INTERRUPTED"),
            ([fragment, {"type": "response.incomplete", "response": {
                "incomplete_details": {"reason": "max_output_tokens"}}}], "OUTPUT_TRUNCATED"),
            ([fragment, {"type": "response.failed", "response": {
                "error": {"code": "subscription_sharing_usage_limit_exceeded"}}}], "SIWC_USAGE_LIMIT"),
            ([fragment, {"type": "error", "code": "chatpass_v2_scope_not_authorized"}], "SIWC_PERMISSION_REQUIRED"),
        ):
            self.stream_contents = events(*cases)
            count = len(self.streams)
            with self.assertRaises(LLMError) as caught:
                await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor")
            self.assertEqual(caught.exception.code, expected)
            self.assertEqual(len(self.streams), count + 1)
            self.assertTrue(self.streams[-1].closed)
            reset_quota_blocks()
        self.stream_contents = completed("省略响应头也能正常接收。")
        self.stream_content_type = None
        ok = await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor")
        self.assertEqual(ok["text"], "省略响应头也能正常接收。")
        self.stream_content_type = "application/json"
        with self.assertRaises(LLMError) as caught:
            await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor")
        self.assertEqual(caught.exception.code, "SIWC_INVALID_STREAM")
        self.stream_content_type = "text/event-stream"

    async def test_sse_terminal_errors_report_actual_usage_once_without_replay(self):
        await self.connect()
        usage = {"input_tokens": 120, "output_tokens": 100, "total_tokens": 220,
                 "input_tokens_details": {"cached_tokens": 30}, "output_tokens_details": {"reasoning_tokens": 45}}
        for event, response, expected in (
            ("response.incomplete", {"incomplete_details": {"reason": "max_output_tokens"}}, "OUTPUT_TRUNCATED"),
            ("response.incomplete", {"incomplete_details": {"reason": "content_filter"}}, "SIWC_INCOMPLETE"),
            ("response.completed", {"status": "completed", "output": []}, "SIWC_EMPTY_OUTPUT"),
        ):
            with self.subTest(event=event, expected=expected):
                self.stream_contents = events({"type": event, "response": {**response, "usage": usage}})
                attempts, count = [], len(self.streams)
                with self.assertRaises(LLMError) as caught:
                    await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor",
                                   on_attempt=lambda *charge: attempts.append(charge))
                self.assertEqual(caught.exception.code, expected)
                self.assertTrue(caught.exception.no_replay)
                self.assertEqual(len(self.streams), count + 1)
                (charged, _, model), = attempts
                self.assertEqual(model, MODEL)
                self.assertEqual(charged, {"promptTokens": 120, "completionTokens": 100, "totalTokens": 220,
                                          "cacheHitTokens": 30, "thoughtsTokens": 45})

    async def test_cancelled_stream_closes_and_does_not_leak_partial_output(self):
        await self.connect()
        waiting = asyncio.Event()

        class InFlight(SegmentedStream):
            async def __aiter__(self):
                yield self.contents
                waiting.set()
                await asyncio.Event().wait()

        self.stream_contents = InFlight(events({"type": "response.output_text.delta", "delta": "半截正文"}))
        request = asyncio.create_task(call_llm(
            provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor",
        ))
        await asyncio.wait_for(waiting.wait(), 5)
        request.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await request
        self.assertTrue(self.stream_contents.closed)

    async def test_accepted_stream_timeout_prevents_replay(self):
        await self.connect()

        class StalledStream(SegmentedStream):
            async def __aiter__(self):
                yield self.contents
                await asyncio.Event().wait()

        self.stream_contents = StalledStream(events({"type": "response.output_text.delta", "delta": "半截"}))
        with self.assertRaises(LLMError) as caught:
            await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor",
                           retries=1, timeout_ms=1000)
        self.assertEqual(caught.exception.code, "TIMEOUT")
        self.assertTrue(caught.exception.no_replay)
        self.assertFalse(caught.exception.retryable)
        self.assertEqual(len(self.streams), 1)
        self.assertTrue(self.stream_contents.closed)

    async def test_timeout_before_response_headers_allows_retry(self):
        await self.connect()
        requests = []

        async def upstream(request):
            requests.append(request)
            if len(requests) == 1:
                await asyncio.Event().wait()
            return await self.upstream_request(request)

        client = await self.enterAsyncContext(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
        with patch.object(self.service, "client", client), patch("novel_forge.llm._backoff", return_value=0):
            result = await call_llm(provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor",
                                    retries=1, timeout_ms=1000)
        self.assertEqual(result["text"], "收到。")
        self.assertEqual(len(requests), 2)

    async def test_close_failure_preserves_stream_cancellation(self):
        await self.connect()
        for mode in ("attempt_timeout", "outer_timeout", "task_cancel"):
            for close_error in (TimeoutError, httpx.ReadTimeout):
                with self.subTest(mode=mode, close_error=close_error):
                    reading = asyncio.Event()

                    class Stalled(SegmentedStream):
                        async def __aiter__(self):
                            reading.set()
                            yield self.contents
                            await asyncio.Event().wait()

                        async def aclose(self):
                            self.closed = True
                            raise close_error("close")

                    self.stream_contents = Stalled(events({"type": "response.output_text.delta", "delta": "partial"}))
                    count = len(self.streams)
                    request = asyncio.create_task(call_llm(
                        provider="openai-siwc", model=MODEL, store=self.store, siwc_context="chief-editor",
                        timeout_ms=1000 if mode == "attempt_timeout" else 10000, retries=1,
                    ))
                    await asyncio.wait_for(reading.wait(), 3)
                    if mode == "attempt_timeout":
                        with self.assertRaises(LLMError) as caught:
                            await request
                        self.assertEqual(caught.exception.code, "TIMEOUT")
                        self.assertFalse(caught.exception.retryable)
                        self.assertTrue(caught.exception.no_replay)
                    elif mode == "outer_timeout":
                        with self.assertRaises(TimeoutError) as caught:
                            async with asyncio.timeout(0):
                                await request
                        self.assertTrue(caught.exception.__cause__.no_replay)
                    else:
                        request.cancel()
                        with self.assertRaises(asyncio.CancelledError) as caught:
                            await request
                        self.assertTrue(caught.exception.no_replay)
                    self.assertEqual(len(self.streams), count + 1)
                    self.assertTrue(self.stream_contents.closed)
                    self.assertFalse(self.service._streams)

    async def test_close_failure_after_completed_stream_prevents_replay(self):
        await self.connect()
        for close_error, expected in ((TimeoutError, "TIMEOUT"), (httpx.ReadTimeout, "TIMEOUT"),
                                      (OSError, "NETWORK_ERROR")):
            with self.subTest(close_error=close_error):
                class BadClose(SegmentedStream):
                    async def aclose(self):
                        raise close_error("close")

                self.stream_contents = BadClose(completed("正文"))
                count = len(self.streams)
                with self.assertRaises(LLMError) as caught:
                    await call_llm(provider="openai-siwc", model=MODEL, store=self.store,
                                   siwc_context="chief-editor", retries=1)
                self.assertEqual(caught.exception.code, expected)
                self.assertTrue(caught.exception.no_replay)
                self.assertFalse(caught.exception.retryable)
                self.assertEqual(len(self.streams), count + 1)

    async def test_line_limit_counts_bare_cr_but_excludes_crlf(self):
        class Chunks(httpx.AsyncByteStream):
            def __init__(self, chunks):
                self.chunks = chunks

            async def __aiter__(self):
                for chunk in self.chunks:
                    yield chunk

        line = b"data: {}"
        with patch.object(openai_responses, "_LINE_LIMIT", len(line)):
            for chunks, expected in (
                ([line + b"\n\n"], [{}]), ([line + b"\r\n\r\n"], [{}]),
                ([line, b"\r", b"\n\r", b"\n"], [{}]),
                ([b"data:\r{}", b"\r", b"\n\n"], [{}]),
                ([line, b"\r"], None), ([line, b"\r", b"x"], None),
                ([line + b"\r", b"\r\n\n"], None), ([b"x" * 7 + b"\r"], []),
            ):
                with self.subTest(chunks=chunks):
                    response = httpx.Response(200, stream=Chunks(chunks))
                    self.addAsyncCleanup(response.aclose)
                    if expected is None:
                        with self.assertRaises(openai_responses.SiwcError) as caught:
                            _ = [event async for event in openai_responses._events(response)]
                        self.assertEqual(caught.exception.code, "SIWC_STREAM_LIMIT")
                    else:
                        self.assertEqual([event async for event in openai_responses._events(response)], expected)

    async def test_sse_line_limit_and_fragmented_multiline_event(self):
        # The parser must count bytes across chunks and reset its limit on each newline.
        line = b'data: {"value":'
        value = 'data: "' + '文' * 15 + '"}'
        limit = len(value.encode())
        contents = line + b"\r\n" + value.encode() + b"\n\ndata: [DONE]\n\n"
        with patch.object(openai_responses, "_LINE_LIMIT", limit):
            response = httpx.Response(200, stream=SegmentedStream(contents))
            self.addAsyncCleanup(response.aclose)
            self.assertEqual([item async for item in openai_responses._events(response)], [{"value": "文" * 15}])
            for data in (b"x" * (limit + 1), b"x" * (limit + 1) + b"\n\n"):
                with self.subTest(terminated=data.endswith(b"\n")):
                    response = httpx.Response(200, stream=SegmentedStream(data))
                    self.addAsyncCleanup(response.aclose)
                    with self.assertRaises(openai_responses.SiwcError) as caught:
                        _ = [item async for item in openai_responses._events(response)]
                    self.assertEqual(caught.exception.code, "SIWC_STREAM_LIMIT")

    async def test_reasoning_rejection_retries_once_without_optional_fields(self):
        await self.connect()
        self.allow_native_tools = True
        bodies = []

        def respond(body):
            bodies.append(body)
            if "reasoning" in body:
                return httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability"}})
            return completed("完成")

        self.stream_contents = respond
        config = {"provider": "openai-siwc", "model": MODEL, "stageThinking": {"full_audit": "high"}}
        pipeline = self.app.state.pipeline
        with patch.dict(os.environ, {"NOVEL_FORGE_OPENAI_SIWC_ALL_STAGES": "1"}), patch.object(pipeline, "_record_usage"):
            result = await pipeline._llm("test-job", "full_audit", config, {"prompt": "核对全书"}, 0)
        self.assertEqual(result["text"], "完成")
        initial, fallback = bodies
        self.assertEqual(initial["reasoning"], {"effort": "high"})
        self.assertEqual(initial["include"], ["reasoning.encrypted_content"])
        self.assertEqual(fallback, {k: v for k, v in initial.items() if k not in ("reasoning", "include", "prompt_cache_key")})

    async def test_chief_editor_runs_real_evidence_tools_with_mock_responses(self):
        await self.connect()
        self.allow_native_tools = True
        created = await self.http.post("/api/jobs/import-txt", json={"text": "她借了三十元。", "title": "原稿"})
        job_id = created.json()["job"]["id"]
        endpoint = f"/api/jobs/{job_id}/editor-desk"
        selection = await self.http.put(endpoint + "/settings", json={"model": {"provider": "openai-siwc", "model": MODEL}})
        self.assertEqual(selection.status_code, 200, selection.text)
        self.assertEqual(selection.json()["model"]["siwcProfileId"], self.service.status()["profileId"])
        rows = self.store.get_chapters(job_id)
        revisions = self.app.state.revisions
        revisions.store.create("run", job_id, {"chapters": rows, "report": {}, "title": "原稿"}, {
            "workflowVersion": 2, "sourceVersion": fingerprint(rows), "chapterCount": 1, "isMock": False,
        })
        revisions.commit("run", status="ready", ledgerVersion=1, candidateTurn=0, hasCandidate=True, products=[
            ("v2-ledger", 1, {"rules": []}),
            ("v2-result", 0, {"candidate": rows, "candidateHash": fingerprint(rows), "ledgerVersion": 1,
                              "outcomes": [], "findings": []}),
        ])
        seen_bodies = []
        round1_output = [
            {"type": "reasoning", "id": "rs_1", "encrypted_content": "opaque-encrypted-cot-1", "summary": []},
            {"type": "function_call", "id": "fc_1", "call_id": "call_1", "name": "read",
             "arguments": json.dumps({"version": "original", "chapter": 1})},
            {"type": "function_call", "id": "fc_2", "call_id": "call_2", "name": "search",
             "arguments": json.dumps({"version": "candidate", "query": "三十元"})},
        ]
        round2_output = [
            {"type": "function_call", "id": "fc_3", "call_id": "call_3", "name": "submit_revision_plan",
             "arguments": json.dumps({"chapters": [1], "note": "按作者建议修改金额。"}, ensure_ascii=False)},
        ]

        def reply(body):
            step = len(seen_bodies)
            seen_bodies.append(body)
            self.assertTrue(body.get("tools"))
            self.assertEqual(body.get("reasoning"), {"effort": "medium"})
            self.assertEqual(body.get("include"), ["reasoning.encrypted_content"])
            self.assertTrue(body.get("prompt_cache_key", "").startswith("nf-editor-"))
            if step == 0:
                return completed("", output=round1_output)
            if step == 1:
                # Prefix stability + encrypted reasoning replay + tool outputs intact
                self.assertEqual(body["input"][0], seen_bodies[0]["input"][0])
                self.assertEqual(body["instructions"], seen_bodies[0]["instructions"])
                self.assertEqual(body["tools"], seen_bodies[0]["tools"])
                self.assertIn(round1_output[0], body["input"])
                tool_outputs = [item for item in body["input"] if item.get("type") == "function_call_output"]
                self.assertEqual(len(tool_outputs), 2)
                self.assertIn("借了三十元", tool_outputs[0]["output"])
                return completed("", output=round2_output)
            plan_outputs = [item for item in body["input"]
                            if item.get("type") == "function_call_output" and item.get("call_id") == "call_3"]
            self.assertEqual(len(plan_outputs), 1)
            self.assertTrue(json.loads(plan_outputs[0]["output"])["ok"])
            return completed("原稿写的是三十元（E1、E2），已经帮你拟好返修单。")

        self.stream_contents = reply
        response = await self.http.post(endpoint + "/chat", json={"message": "第一章借了多少钱？"})
        self.assertEqual(response.status_code, 200, response.text)
        answer = response.json()["turn"]["answer"]
        self.assertEqual(answer["reply"], "原稿写的是三十元（E1、E2），已经帮你拟好返修单。")
        self.assertEqual([item["id"] for item in answer["evidence"]], ["E1", "E2"])
        self.assertEqual(answer["evidence"][0]["data"]["正文"], "她借了三十元。")
        self.assertIn(".", answer["plan"]["token"])
        rejected = await self.http.post(endpoint + "/dispatch", json={"token": answer["plan"]["token"] + "0"})
        self.assertGreaterEqual(rejected.status_code, 400)
        self.assertEqual(revisions.store.get("run")["candidateTurn"], 0)

        # Verify optional reasoning/include/prompt_cache_key 400 rejection gracefully retries without them.
        seen_fallback = []

        def reject_optional_once(body):
            seen_fallback.append(body)
            if "reasoning" in body:
                return httpx.Response(400, json={"error": {"code": "subscription_sharing_unsupported_capability"}})
            return completed("已自动降级参数并正常回复。")

        self.stream_contents = reject_optional_once
        ok_fallback = await self.http.post(endpoint + "/chat", json={"message": "再说一遍。"})
        self.assertEqual(ok_fallback.status_code, 200, ok_fallback.text)
        self.assertEqual(len(seen_fallback), 2)
        self.assertIn("reasoning", seen_fallback[0])
        self.assertNotIn("reasoning", seen_fallback[1])
        self.assertNotIn("include", seen_fallback[1])
        self.assertNotIn("prompt_cache_key", seen_fallback[1])

        self.stream_contents = events({"type": "response.failed", "response": {
            "error": {"code": "subscription_sharing_usage_limit_exceeded"},
        }})
        limited = await self.http.post(endpoint + "/chat", json={"message": "请再核对一遍。"})
        self.assertEqual(limited.status_code, 429, limited.text)
        self.assertEqual(limited.json()["code"], "SIWC_USAGE_LIMIT")
        self.assertIn("settings/usage", EditorDesk.failed_diagnosis(WorkerError("quota", 429, "SIWC_USAGE_LIMIT")))
        self.assertIn("重新登录", EditorDesk.failed_diagnosis(WorkerError("auth", 401, "SIWC_LOGIN_REQUIRED")))
        self.allow_native_tools = False
        with self.assertRaises(LLMError) as caught:
            await call_llm(provider="openai-siwc", model=MODEL, store=self.store)
        self.assertEqual(caught.exception.code, "SIWC_DISABLED")
        with patch.dict(os.environ, {"NOVEL_FORGE_OPENAI_SIWC": "0"}):
            self.assertFalse(any(entry["providerId"] == "openai-siwc" for entry in
                                 (await self.http.get("/api/model-catalog")).json()["providers"]))
            disabled = await self.http.post(endpoint + "/chat", json={"message": "继续诊断。"})
            self.assertEqual(disabled.json()["code"], "SIWC_DISABLED")

    async def test_siwc_proxy_persistence_validation_and_env_fallback(self):
        # Can save proxy before login; trailing slash normalized
        saved = await self.http.put("/api/model-catalog/openai-siwc", json={"proxyUrl": "  http://127.0.0.1:7890/  "})
        self.assertEqual(saved.status_code, 200, saved.text)
        self.assertEqual(saved.json()["provider"]["proxyUrl"], "http://127.0.0.1:7890")

        # Persists on disk and survives login + sign-out
        reloaded = OpenAISiwc(self.directory)
        self.assertEqual(reloaded.resolve_proxy(DISCOVERY), "http://127.0.0.1:7890")
        await self.connect()
        self.assertEqual(self.service.catalog()["proxyUrl"], "http://127.0.0.1:7890")
        await self.http.post("/api/auth/openai-siwc/sign-out")
        self.assertEqual(self.service.catalog()["proxyUrl"], "http://127.0.0.1:7890")

        # Saved proxy takes precedence over OPENAI_PROXY and NO_PROXY
        with patch.dict(os.environ, {"OPENAI_PROXY": "http://proxy_user:super_secret@127.0.0.1:9999", "NO_PROXY": "*"}):
            self.assertEqual(self.service.resolve_proxy(DISCOVERY), "http://127.0.0.1:7890")
            # Env proxy display hides credentials and honors NO_PROXY
            self.assertEqual(self.service.catalog()["envProxyUrl"], "")

        with patch.dict(os.environ, {"OPENAI_PROXY": "http://proxy_user:super_secret@127.0.0.1:9999", "NO_PROXY": ""}):
            for route in ("/api/model-catalog", "/api/config/providers?provider=openai-siwc"):
                body = (await self.http.get(route)).text
                self.assertNotIn("proxy_user", body)
                self.assertNotIn("super_secret", body)
            catalog = (await self.http.get("/api/model-catalog")).json()
            entry = next(value for value in catalog["providers"] if value["providerId"] == "openai-siwc")
            self.assertEqual(entry["proxyUrl"], "http://127.0.0.1:7890")
            self.assertEqual(entry["envProxyUrl"], "http://127.0.0.1:9999")

        # Atomic rejection when combined with invalid selectedModel does not overwrite saved proxy
        bad_combo = await self.http.put(
            "/api/model-catalog/openai-siwc",
            json={"proxyUrl": "http://127.0.0.1:7891", "selectedModel": "not-a-model"},
        )
        self.assertEqual(bad_combo.status_code, 401)
        self.assertEqual(self.service.catalog()["proxyUrl"], "http://127.0.0.1:7890")

        # Invalid proxy inputs rejected with 400 SIWC_PROXY
        for invalid in (
            123,
            "127.0.0.1:7890",
            "ftp://127.0.0.1:7890",
            "http://user:pass@127.0.0.1:7890",
            "http://127.0.0.1:7890/path",
            "http://127.0.0.1:7890?a=1",
            "http://127.0.0.1:7890#frag",
            "http://127.0.0.1:7890 bad",
        ):
            res = await self.http.put("/api/model-catalog/openai-siwc", json={"proxyUrl": invalid})
            self.assertEqual(res.status_code, 400, f"Expected 400 for {invalid!r}")
            self.assertEqual(res.json()["code"], "SIWC_PROXY")

        # Unexpected or empty payloads still rejected with SIWC_OAUTH_ONLY
        for bad_payload in ({}, {"baseUrl": "https://example.com"}, {"proxyUrl": "http://127.0.0.1:7890", "apiKey": "x"}):
            res = await self.http.put("/api/model-catalog/openai-siwc", json=bad_payload)
            self.assertEqual(res.status_code, 400)
            self.assertEqual(res.json()["code"], "SIWC_OAUTH_ONLY")

        # OpenAISiwc.http() wires saved proxy to httpx.AsyncClient, then falls back to env when cleared
        seen_proxies = []

        class DummyClient:
            def __init__(self, **kwargs):
                seen_proxies.append(kwargs.get("proxy"))

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

        fresh = OpenAISiwc(self.directory)
        with patch("novel_forge.openai_siwc.httpx.AsyncClient", DummyClient):
            async with fresh.http(DISCOVERY):
                pass
        self.assertEqual(seen_proxies[-1], "http://127.0.0.1:7890")

        cleared = await self.http.put("/api/model-catalog/openai-siwc", json={"proxyUrl": ""})
        self.assertEqual(cleared.status_code, 200)
        self.assertEqual(cleared.json()["provider"]["proxyUrl"], "")
        fresh_after_clear = OpenAISiwc(self.directory)
        with patch.dict(os.environ, {"OPENAI_PROXY": "http://127.0.0.1:8888", "NO_PROXY": ""}, clear=False), \
             patch("novel_forge.openai_siwc.httpx.AsyncClient", DummyClient):
            async with fresh_after_clear.http(DISCOVERY):
                pass
        self.assertEqual(seen_proxies[-1], "http://127.0.0.1:8888")

        with patch.dict(os.environ, {"OPENAI_PROXY": "http://127.0.0.1:8888", "NO_PROXY": "openai.com"}, clear=False), \
             patch("novel_forge.openai_siwc.httpx.AsyncClient", DummyClient):
            async with fresh_after_clear.http(DISCOVERY):
                pass
        self.assertIsNone(seen_proxies[-1])


class SiwcAccessLoggingTests(unittest.TestCase):
    def test_redacts_ticket_code_and_state_on_all_response_statuses(self):
        for route in ("begin", "callback"):
            for status in (200, 302, 303, 400, 500):
                record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, "%s %s %s %s %s",
                                           ("peer", "GET", f"{PREFIX}/{route}?code=secret&state=secret", "1.1", status), None)
                self.assertTrue(RedactingAccessFilter().filter(record))
                self.assertEqual(record.args[2], f"{PREFIX}/{route}?[redacted]")
                self.assertNotIn("secret", record.getMessage())
