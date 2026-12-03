import asyncio
import gzip
import unittest
import zlib

import httpx

from novel_forge.http_bounds import BodyLimits, BodyTooLarge, InvalidBodyEncoding, send_bounded


class ObservedStream(httpx.AsyncByteStream):
    def __init__(self, *chunks):
        self.chunks = chunks
        self.read = 0
        self.closed = False

    async def __aiter__(self):
        for chunk in self.chunks:
            self.read += 1
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self):
        self.closed = True


class HttpBoundsTests(unittest.IsolatedAsyncioTestCase):
    async def send(self, stream, *, status=200, headers=None, limits=BodyLimits(100, 16), classify_statuses=()):
        def upstream(request):
            self.assertEqual(request.headers["Accept-Encoding"], "identity")
            return httpx.Response(status, headers=headers, stream=stream)

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), follow_redirects=True) as client:
            try:
                return await send_bounded(client, client.build_request("GET", "https://model.test"),
                                          limits=limits, classify_statuses=classify_statuses)
            finally:
                self.assertFalse(client.is_closed)
                self.assertTrue(stream.closed)

    async def test_declared_and_chunked_wire_limits_close_before_reading_more(self):
        stream = ObservedStream(b"x")
        with self.assertRaises(BodyTooLarge):
            await self.send(stream, headers={"Content-Length": "101"})
        self.assertEqual(stream.read, 0)
        stream = ObservedStream(b"123", b"456", b"unused")
        with self.assertRaises(BodyTooLarge):
            await self.send(stream, limits=BodyLimits(5, 16))
        self.assertEqual(stream.read, 2)

    async def test_gzip_and_fragmented_wrapped_and_raw_deflate(self):
        body = b"exactly 16 bytes"
        encodings = {"gzip": gzip.compress(body[:8]) + gzip.compress(body[8:]),
                     "deflate": zlib.compress(body), "raw": zlib.compress(body, wbits=-zlib.MAX_WBITS)}
        for name, wire in encodings.items():
            with self.subTest(name=name):
                response = await self.send(ObservedStream(*(bytes([byte]) for byte in wire)),
                                           headers={"Content-Encoding": "gzip" if name == "gzip" else "deflate"})
                self.assertEqual(response.content, body)
                self.assertEqual(response.extensions["bounded_wire_bytes"], len(wire))

    async def test_decoded_amplification_corrupt_trailer_and_unknown_encoding(self):
        stream = ObservedStream(gzip.compress(b"a" * 1_000_000), b"unread")
        with self.assertRaises(BodyTooLarge):
            await self.send(stream, headers={"Content-Encoding": "gzip"}, limits=BodyLimits(4096, 16))
        self.assertEqual(stream.read, 1)
        for encoding, wire in (("gzip", gzip.compress(b"small")[:-3]), ("br", b"small"),
                               ("deflate", zlib.compress(b"small") + b"x")):
            with self.subTest(encoding=encoding), self.assertRaises(InvalidBodyEncoding):
                await self.send(ObservedStream(wire), headers={"Content-Encoding": encoding})

    async def test_discarded_error_still_has_status_and_retry_headers(self):
        stream = ObservedStream(gzip.compress(b"sensitive" * 10_000))
        response = await self.send(stream, status=429, headers={"Content-Encoding": "gzip", "Retry-After": "9"},
                                   classify_statuses={429})
        self.assertEqual((response.status_code, response.headers["Retry-After"], response.content), (429, "9", b""))
        self.assertTrue(response.extensions["bounded_body_discarded"])

    async def test_cancellation_and_read_failure_close_stream(self):
        for error in (asyncio.CancelledError(), httpx.ReadError("broken")):
            with self.subTest(error=type(error)), self.assertRaises(type(error)):
                await self.send(ObservedStream(b"ok", error))

    async def test_mock_buffered_body_and_no_redirect_following(self):
        def upstream(request):
            self.assertEqual(request.url.path, "/")
            return httpx.Response(302, headers={"Location": "/next"}, content=b"redirect")

        async with httpx.AsyncClient(transport=httpx.MockTransport(upstream), follow_redirects=True) as client:
            response = await send_bounded(client, client.build_request("GET", "https://model.test"),
                                          limits=BodyLimits(2, 2))
            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.content, b"redirect")
        async with httpx.AsyncClient(transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=b"oversized")
        )) as client:
            with self.assertRaises(BodyTooLarge):
                await send_bounded(client, client.build_request("GET", "https://model.test"),
                                   limits=BodyLimits(100, 4))
