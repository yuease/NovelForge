"""Bound wire and decompressed response sizes for non-streaming consumers."""

import zlib
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class BodyLimits:
    wire: int
    decoded: int


MODELS = BodyLimits(2 << 20, 2 << 20)
MODELS_TOTAL = BodyLimits(8 << 20, 8 << 20)
FEED = BodyLimits(4 << 20, 4 << 20)
GENERATION = BodyLimits(16 << 20, 16 << 20)
OAUTH = BodyLimits(256 << 10, 256 << 10)
ERROR = BodyLimits(64 << 10, 64 << 10)


class BodyTooLarge(RuntimeError):
    def __init__(self):
        super().__init__("Upstream response body exceeded its size limit.")


class InvalidBodyEncoding(RuntimeError):
    def __init__(self):
        super().__init__("Upstream response uses invalid or unsupported content encoding.")


async def read_bounded(response, *, max_wire_bytes, max_decoded_bytes) -> bytes:
    encoding = response.headers.get("content-encoding", "identity").strip().lower()
    if encoding not in {"", "identity", "gzip", "deflate"}:
        raise InvalidBodyEncoding()
    length = response.headers.get("content-length", "").strip()
    declared = int(length) if length.isascii() and length.isdecimal() and len(length) <= 20 else None
    if (length.isascii() and length.isdecimal() and declared is None
            or declared is not None and declared > max_wire_bytes):
        raise BodyTooLarge()
    if response.is_stream_consumed:
        # In-memory HTTPX transports can supply an already decoded body.
        content = response.content
        wire = max(response.num_bytes_downloaded, declared or 0,
                   len(content) if encoding in {"", "identity"} or declared is None else 0)
        if wire > max_wire_bytes or len(content) > max_decoded_bytes:
            raise BodyTooLarge()
        response.extensions["bounded_wire_bytes"] = wire
        return content

    data = bytearray()
    wire = 0
    decoder = None
    prefix = b""
    is_compressed = encoding in {"gzip", "deflate"}
    try:
        async for chunk in response.aiter_raw():
            wire += len(chunk)
            if wire > max_wire_bytes:
                raise BodyTooLarge()
            if not is_compressed:
                if len(chunk) > max_decoded_bytes - len(data):
                    raise BodyTooLarge()
                data.extend(chunk)
                continue
            if decoder is None:
                if encoding == "deflate":
                    if len(prefix) + len(chunk) < 2:
                        prefix += chunk
                        continue
                    chunk = prefix + chunk
                    first, second = chunk[0], chunk[1]
                    wrapped = first & 15 == 8 and first >> 4 <= 7 and (first * 256 + second) % 31 == 0
                    decoder = zlib.decompressobj(zlib.MAX_WBITS if wrapped else -zlib.MAX_WBITS)
                else:
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
            while chunk:
                if decoder.eof:
                    if encoding != "gzip":
                        raise InvalidBodyEncoding()
                    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
                remaining = max_decoded_bytes - len(data)
                part = decoder.decompress(chunk, remaining + 1)
                if len(part) > remaining or decoder.unconsumed_tail:
                    raise BodyTooLarge()
                data.extend(part)
                chunk = decoder.unused_data
        if is_compressed and wire:
            if decoder is None or not decoder.eof:
                raise InvalidBodyEncoding()
            # A complete stream drains through decompress(), including its trailer.
            # Check pending output with the same cap: zlib.flush(size) is only a buffer hint.
            remaining = max_decoded_bytes - len(data)
            tail = decoder.decompress(b"", remaining + 1)
            if len(tail) > remaining:
                raise BodyTooLarge()
            data.extend(tail)
    except zlib.error:
        raise InvalidBodyEncoding() from None
    response.extensions["bounded_wire_bytes"] = wire
    return bytes(data)


async def send_bounded(client, request, *, limits, classify_statuses=frozenset()):
    request.headers["Accept-Encoding"] = "identity"
    response = await client.send(request, stream=True, auth=None, follow_redirects=False)
    failed = False
    try:
        active = limits if response.is_success else ERROR
        try:
            data = await read_bounded(response, max_wire_bytes=active.wire, max_decoded_bytes=active.decoded)
        except (BodyTooLarge, InvalidBodyEncoding):
            if response.status_code not in classify_statuses:
                raise
            data = b""
            response.extensions["bounded_body_discarded"] = True
        headers = httpx.Headers(response.headers)
        headers.pop("content-encoding", None)
        headers.pop("content-length", None)
        return httpx.Response(response.status_code, headers=headers, content=data, request=request,
                              extensions=response.extensions)
    except BaseException:
        failed = True
        raise
    finally:
        try:
            await response.aclose()
        except Exception:
            if not failed:
                raise
