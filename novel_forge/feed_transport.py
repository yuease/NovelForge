"""Resolve and pin public feed requests before any connection is opened."""

import asyncio
import ipaddress
import re
import socket
from contextlib import suppress
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from .http_bounds import FEED, send_bounded


_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", re.ASCII | re.I)
_NUMERIC = re.compile(r"(?:[0-9]+|0x[0-9a-f]+)(?:\.(?:[0-9]+|0x[0-9a-f]+))*", re.ASCII | re.I)
_IPV6_GLOBAL_UNICAST = ipaddress.IPv6Network("2000::/3")
_IPV6_EXCLUDED = tuple(map(ipaddress.IPv6Network, ("2001::/32", "2002::/16", "3fff::/20")))
_AZURE_PLATFORM_IP = ipaddress.IPv4Address("168.63.129.16")


class FeedURLForbidden(RuntimeError):
    status = 400
    code = "FEED_URL_FORBIDDEN"

    def __init__(self):
        super().__init__("Feed URLs must identify a public HTTP or HTTPS server and cannot redirect.")


@dataclass(frozen=True)
class _Target:
    url: httpx.URL
    authority: str
    host: str
    port: int
    literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None


def _target(raw):
    if not isinstance(raw, str) or not raw or "#" in raw or "\\" in raw or any(
        ord(char) < 33 or ord(char) == 127 or char.isspace() for char in raw
    ):
        raise FeedURLForbidden()
    try:
        parts = urlsplit(raw)
        if parts.scheme not in {"http", "https"} or not parts.hostname or not parts.netloc.isascii():
            raise FeedURLForbidden()
        if "@" in parts.netloc or "%" in parts.netloc:
            raise FeedURLForbidden()
        host = parts.hostname
        default_port = 443 if parts.scheme == "https" else 80
        port = parts.port if parts.port is not None else default_port
        prefix = f"[{host}]" if ":" in host else host
        authority = parts.netloc
        suffix = authority[len(prefix):]
        if (authority[:len(prefix)].lower() != prefix or not 1 <= port <= 65535
                or (suffix and not re.fullmatch(r":[0-9]{1,5}", suffix))):
            raise FeedURLForbidden()
        host = host.removesuffix(".")
        try:
            literal = ipaddress.ip_address(host)
        except ValueError:
            literal = None
        if literal is None:
            if len(host) > 253 or "." not in host or _NUMERIC.fullmatch(host) or not all(
                _LABEL.fullmatch(label) for label in host.split(".")
            ):
                raise FeedURLForbidden()
        elif parts.hostname.endswith("."):
            raise FeedURLForbidden()
        return _Target(httpx.URL(raw), authority, host, port, literal)
    except (ValueError, httpx.InvalidURL):
        raise FeedURLForbidden() from None


def feed_source_key(raw):
    target = _target(raw)
    if "?" in raw:
        raise FeedURLForbidden()
    return str(target.url.copy_with(host=target.host)).rstrip("/")


def _public_address(value):
    try:
        address = ipaddress.ip_address(value)
    except ValueError:
        raise FeedURLForbidden() from None
    if (not address.is_global or address.is_multicast or address.is_reserved or address.is_private
            or address.is_link_local or address.is_loopback or address.is_unspecified or address == _AZURE_PLATFORM_IP):
        raise FeedURLForbidden()
    if isinstance(address, ipaddress.IPv6Address) and (
        address.scope_id or address.ipv4_mapped is not None or address not in _IPV6_GLOBAL_UNICAST
        or any(address in network for network in _IPV6_EXCLUDED)
    ):
        raise FeedURLForbidden()
    return address


async def _resolve(host, port):
    records = await asyncio.get_running_loop().getaddrinfo(
        host + ".", port, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP,
    )
    return [record[4][0] for record in records]


class _PinnedTransport(httpx.AsyncBaseTransport):
    def __init__(self, target, address, transport):
        self.target = target
        self.address = address
        self.transport = transport

    async def handle_async_request(self, request):
        request.headers["Host"] = self.target.authority
        request.url = request.url.copy_with(host=str(self.address))
        if request.url.scheme == "https":
            request.extensions["sni_hostname"] = self.target.host
        response = await self.transport.handle_async_request(request)
        # Reject the status before HTTPX tries to interpret Location.
        if response.is_redirect:
            with suppress(Exception):
                await response.aclose()
            raise FeedURLForbidden()
        return response


class FeedPolicy:
    """One transport per request keeps TLS connections isolated by logical origin."""

    def __init__(self, *, resolver=_resolve, transport=None):
        self.resolver = resolver
        self.transport = transport

    async def get(self, url, *, headers=None):
        target = _target(url)
        try:
            answers = [target.literal] if target.literal is not None else await self.resolver(target.host, target.port)
        except socket.gaierror:
            raise httpx.ConnectError("Could not resolve the feed server.") from None
        addresses = [_public_address(answer) for answer in answers]
        if not addresses:
            raise httpx.ConnectError("No feed addresses were resolved.")
        transport = self.transport
        if transport is None:
            async with httpx.AsyncHTTPTransport(trust_env=False) as owned:
                return await self._get(target, addresses, headers, owned)
        return await self._get(target, addresses, headers, transport)

    @staticmethod
    async def _get(target, addresses, headers, transport):
        unique = list(dict.fromkeys(addresses))
        for index, address in enumerate(unique):
            pinned = _PinnedTransport(target, address, transport)
            async with httpx.AsyncClient(transport=pinned, trust_env=False, timeout=15) as client:
                try:
                    return await send_bounded(
                        client, client.build_request("GET", target.url, headers=headers),
                        limits=FEED, classify_statuses={429},
                    )
                except (httpx.ConnectError, httpx.ConnectTimeout):
                    if index == len(unique) - 1:
                        raise


PUBLIC_FEEDS = FeedPolicy()
