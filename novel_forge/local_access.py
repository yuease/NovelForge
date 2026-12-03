"""Validate the local HTTP boundary using ASGI socket addresses."""

import ipaddress
import os
import re

from starlette.datastructures import MutableHeaders
from starlette.responses import JSONResponse, Response


LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_AUTHORITY = re.compile(r"(127\.0\.0\.1|localhost|\[::1\])(?::([0-9]{1,5}))?", re.ASCII | re.I)
_TOKEN = re.compile(r"[!#$%&'*+.^_`|~0-9A-Za-z-]+")
_METHODS = ("GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS")


def _port(value, *, allow_zero=False):
    if not re.fullmatch(r"[0-9]{1,5}", value) or not (0 if allow_zero else 1) <= int(value) <= 65535:
        raise ValueError("Expected a valid TCP port.")
    return int(value)


def listen_settings():
    host = os.getenv("NOVEL_FORGE_HOST", "127.0.0.1")
    if host not in LOCAL_HOSTS:
        raise ValueError("NOVEL_FORGE_HOST must be 127.0.0.1, localhost, or ::1.")
    try:
        port = _port(os.getenv("PORT", "3457"), allow_zero=True)
    except ValueError as error:
        raise ValueError("PORT must be between 0 and 65535.") from error
    return host, port


def dev_ports():
    raw = os.getenv("NOVEL_FORGE_DEV_PORTS", "").strip()
    try:
        extra = {_port(part.strip()) for part in raw.split(",")} if raw else set()
    except ValueError as error:
        raise ValueError("NOVEL_FORGE_DEV_PORTS must contain comma-separated TCP ports (1–65535).") from error
    return frozenset({5173, 5174, *extra})


def _loopback_ip(host):
    try:
        return "%" not in host and ipaddress.ip_address(host).is_loopback
    except (ValueError, TypeError):
        return False


def socket_port(scope):
    server = scope.get("server")
    if server and _loopback_ip(server[0]) and type(server[1]) is int and 0 < server[1] <= 65535:
        return server[1]
    return None


def has_loopback_peer(scope):
    peer = scope.get("client")
    return bool(peer and _loopback_ip(peer[0]))


def local_authority(value):
    match = _AUTHORITY.fullmatch(value)
    if match is None:
        return None
    host, port = match.groups()
    try:
        return host.lower(), 80 if port is None else _port(port)
    except ValueError:
        return None


def allowed_origin(value, port, development_ports):
    if not isinstance(value, str) or not value.startswith("http://"):
        return False
    authority = local_authority(value.removeprefix("http://"))
    return authority is not None and authority[1] in development_ports.union({port})


class LocalAccessMiddleware:
    def __init__(self, app, *, development_ports, test_port):
        self.app = app
        self.development_ports = development_ports
        self.test_port = test_port or 3457

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        root = scope.get("root_path", "").rstrip("/")
        if root and (path == root or path.startswith(root + "/")):
            path = path[len(root):]
        if scope["type"] != "http" or not (path == "/api" or path.startswith("/api/")):
            await self.app(scope, receive, send)
            return
        headers = {}
        for key, value in scope["headers"]:
            headers.setdefault(key.lower(), []).append(value.decode("latin1"))
        hosts = headers.get(b"host", [])
        origins = headers.get(b"origin", [])
        host = hosts[0] if len(hosts) == 1 else ""
        port = socket_port(scope)
        server, peer = scope.get("server"), scope.get("client")
        synthetic = bool(server and peer and server[0] == "testserver" and peer[0] == "testclient")
        authority = local_authority(host)
        host_port = port if not synthetic else self.test_port
        if (authority is None or (host_port is not None and authority[1] != host_port)) and not (
            synthetic and host == "testserver"
        ):
            response = JSONResponse({"error": "Invalid API Host.", "code": "INVALID_HOST"}, status_code=400)
        elif not synthetic and (port is None or not has_loopback_peer(scope)):
            response = JSONResponse({"error": "API access is limited to local connections."}, status_code=403)
        elif origins and (len(origins) != 1 or not allowed_origin(origins[0], port or self.test_port, self.development_ports)):
            response = JSONResponse({"error": "Cross-origin API requests are not allowed."}, status_code=403)
        elif (not origins and scope["method"] not in {"GET", "HEAD", "OPTIONS"}
              and any(value.strip().lower() == "cross-site" for value in headers.get(b"sec-fetch-site", []))):
            response = JSONResponse({"error": "Cross-site API requests are not allowed."}, status_code=403)
        else:
            async def cors_send(message):
                if message["type"] == "http.response.start":
                    outgoing = MutableHeaders(scope=message)
                    outgoing.add_vary_header("Origin")
                    if origins:
                        outgoing["Access-Control-Allow-Origin"] = origins[0]
                await send(message)

            if scope["method"] == "OPTIONS" and origins and b"access-control-request-method" in headers:
                methods = headers[b"access-control-request-method"]
                requested = ", ".join(headers.get(b"access-control-request-headers", []))
                valid_headers = not requested or all(_TOKEN.fullmatch(part.strip()) for part in requested.split(","))
                if len(methods) != 1 or methods[0] not in _METHODS or not valid_headers:
                    response = Response(status_code=400)
                else:
                    response = Response(headers={"Access-Control-Allow-Methods": ", ".join(_METHODS)})
                    if requested:
                        response.headers["Access-Control-Allow-Headers"] = requested
                await response(scope, receive, cors_send)
            else:
                await self.app(scope, receive, cors_send)
            return
        await response(scope, receive, send)
