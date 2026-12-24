"""Tests for ``fabricgate bridge``: the loopback HTTP + WebSocket bridge to a Jupyter server.

The upstream is a mock Jupyter server built on asyncio streams. It speaks enough of
the kernel API, the ``/login`` form and the WebSocket protocol to check what the
bridge sends upstream, and it records every request it receives so the tests can
assert that a refused request never reached it.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import http.client
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Coroutine
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import pytest
from click.testing import CliRunner

from fabricgate.bridge import (
    BridgeConfigError,
    BridgeServer,
    UpstreamError,
    build_config,
    parse_allowed_origin,
    parse_target,
)
from fabricgate.bridge.http import MAX_BODY_BYTES, MAX_HEADER_BYTES
from fabricgate.bridge.pairing import (
    MAX_PAIRING_FAILURES,
    MAX_PENDING_TICKETS,
    TICKET_TTL_SECONDS,
    PairingRefusal,
    PairingRefusedError,
    PairingState,
)
from fabricgate.bridge.server import Endpoint, match_route
from fabricgate.cli.main import main

ORIGIN = "https://fabricgate.dev"
TOKEN = "test-token"
PASSWORD = "test-password"
SESSION_COOKIE = "username-127-0-0-1"
SESSION_VALUE = "valid-session"
XSRF = "xsrf-value"
KERNEL = "k1"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# WebSocket frames (test side)
# ---------------------------------------------------------------------------


def ws_frame(payload: bytes, *, masked: bool, opcode: int = 0x1) -> bytes:
    assert len(payload) < 126
    if not masked:
        return bytes([0x80 | opcode, len(payload)]) + payload
    key = os.urandom(4)
    return bytes([0x80 | opcode, 0x80 | len(payload)]) + key + bytes(b ^ key[i % 4] for i, b in enumerate(payload))


async def read_ws_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    first, second = await reader.readexactly(2)
    length = second & 0x7F
    assert length < 126
    key = await reader.readexactly(4) if second & 0x80 else None
    payload = await reader.readexactly(length)
    if key is not None:
        payload = bytes(b ^ key[i % 4] for i, b in enumerate(payload))
    return first & 0x0F, payload


def ws_accept(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()


# ---------------------------------------------------------------------------
# Mock Jupyter server
# ---------------------------------------------------------------------------


@dataclass
class Seen:
    method: str
    target: str
    headers: dict[str, str]
    body: bytes

    @property
    def path(self) -> str:
        return self.target.partition("?")[0]


class MockJupyter:
    """A Jupyter server with token auth, password login or no auth at all."""

    def __init__(self, *, token: str | None = None, password: str | None = None) -> None:
        self.token = token
        self.password = password
        self.seen: list[Seen] = []
        self.revoked = False  # answer 403 to everything, as after the session expired
        self.bad_accept = False  # answer the WebSocket handshake with a wrong Sec-WebSocket-Accept
        self.ws_closed = 0
        self.port = 0
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._on_connection, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        assert self._server is not None
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        await self._server.wait_closed()

    def api_calls(self) -> list[tuple[str, str]]:
        """Every request but the ones the bridge makes at startup (``/login`` and the first kernel list)."""
        calls = [(s.method, s.target) for s in self.seen if s.path != "/login"]
        return calls[1:]

    def _authorized(self, seen: Seen, *, websocket: bool) -> bool:
        if self.revoked:
            return False
        if self.token is not None:
            return seen.headers.get("authorization") == f"token {self.token}"
        if self.password is not None:
            cookies = dict(c.strip().split("=", 1) for c in seen.headers.get("cookie", "").split(";") if "=" in c)
            if cookies.get(SESSION_COOKIE) != SESSION_VALUE:
                return False
            return seen.method == "GET" or websocket or seen.headers.get("x-xsrftoken") == cookies.get("_xsrf")
        return True

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._tasks.add(task)
        try:
            await self._serve(reader, writer)
        except (ConnectionError, asyncio.IncompleteReadError):
            pass
        finally:
            self._tasks.discard(task)
            writer.close()

    @staticmethod
    def _respond(
        writer: asyncio.StreamWriter, status: int, payload: object = None, headers: tuple[str, ...] = ()
    ) -> None:
        body = b"" if payload is None else json.dumps(payload).encode()
        lines = [f"HTTP/1.1 {status} Mock", f"Content-Length: {len(body)}", "Connection: close", *headers]
        if body:
            lines.append("Content-Type: application/json")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode() + body)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = (await reader.readuntil(b"\r\n\r\n")).decode()
        request_line, *lines = head[:-4].split("\r\n")
        method, target, _ = request_line.split(" ")
        headers = {name.strip().lower(): value.strip() for name, value in (line.split(":", 1) for line in lines)}
        body = await reader.readexactly(int(headers.get("content-length", "0")))
        seen = Seen(method, target, headers, body)
        self.seen.append(seen)
        path = seen.path

        if path == "/login":
            if method == "GET":
                self._respond(writer, 200, headers=(f"Set-Cookie: _xsrf={XSRF}; Path=/",))
                return
            form = parse_qs(body.decode())
            cookie_xsrf = f"_xsrf={XSRF}" in headers.get("cookie", "")
            if form.get("password") == [self.password] and form.get("_xsrf") == [XSRF] and cookie_xsrf:
                cookie = f"Set-Cookie: {SESSION_COOKIE}={SESSION_VALUE}; Path=/; HttpOnly"
                self._respond(writer, 302, headers=("Location: /tree", cookie))
            else:
                self._respond(writer, 401)
            return

        websocket = headers.get("upgrade", "").lower() == "websocket"
        if not self._authorized(seen, websocket=websocket):
            self._respond(writer, 403, {"message": "Forbidden"})
            return
        if websocket and path == f"/api/kernels/{KERNEL}/channels":
            await self._websocket(reader, writer, headers)
        elif (method, path) == ("GET", "/api/kernels"):
            self._respond(writer, 200, [{"id": KERNEL, "name": "python3"}])
        elif (method, path) == ("POST", "/api/kernels"):
            name = json.loads(body)["name"] if body else "python3"
            self._respond(writer, 201, {"id": KERNEL, "name": name})
        elif (method, path) == ("GET", f"/api/kernels/{KERNEL}"):
            self._respond(writer, 200, {"id": KERNEL, "name": "python3"})
        elif (method, path) == ("DELETE", f"/api/kernels/{KERNEL}"):
            self._respond(writer, 204)
        elif (method, path) == ("POST", f"/api/kernels/{KERNEL}/interrupt"):
            self._respond(writer, 204)
        elif (method, path) == ("POST", f"/api/kernels/{KERNEL}/restart"):
            self._respond(writer, 200, {"id": KERNEL, "name": "python3", "restarted": True})
        else:
            self._respond(writer, 404, {"message": "Not found"})

    async def _websocket(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: dict[str, str]
    ) -> None:
        accept = "wrong" if self.bad_accept else ws_accept(headers["sec-websocket-key"])
        lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: Upgrade"]
        lines.append(f"Sec-WebSocket-Accept: {accept}")
        offered = [p.strip() for p in headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
        if offered:
            lines.append(f"Sec-WebSocket-Protocol: {offered[0]}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        writer.write(ws_frame(b"ready", masked=False))  # the server speaks first
        try:
            while True:
                opcode, payload = await read_ws_frame(reader)
                if opcode == 0x8:
                    writer.write(ws_frame(b"", masked=False, opcode=0x8))
                    await writer.drain()
                    return
                writer.write(ws_frame(b"echo:" + payload, masked=False))
        finally:
            self.ws_closed += 1


# ---------------------------------------------------------------------------
# Browser side
# ---------------------------------------------------------------------------


@dataclass
class Reply:
    status: int
    headers: dict[str, str]
    body: bytes
    header_lines: list[str] = field(default_factory=list)

    def json(self) -> Any:
        return json.loads(self.body)


def _parse_reply(raw: bytes) -> Reply:
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line, *lines = head.decode().split("\r\n")
    headers = {name.strip().lower(): value.strip() for name, value in (line.split(":", 1) for line in lines)}
    return Reply(int(status_line.split(" ")[1]), headers, body, lines)


async def send_raw(port: int, data: bytes) -> Reply:
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(data)
        await writer.drain()
        return _parse_reply(await asyncio.wait_for(reader.read(-1), 10))
    finally:
        writer.close()


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@dataclass
class Env:
    server: BridgeServer
    jupyter: MockJupyter

    @property
    def port(self) -> int:
        return self.server.port

    async def request(
        self,
        method: str,
        path: str,
        *,
        origin: str | None = ORIGIN,
        host: str | None = None,
        bearer: str | None = None,
        payload: object = None,
        headers: dict[str, str] | None = None,
    ) -> Reply:
        lines = [f"{method} {path} HTTP/1.1", f"Host: {host or f'127.0.0.1:{self.port}'}"]
        if origin is not None:
            lines.append(f"Origin: {origin}")
        if bearer is not None:
            lines.append(f"Authorization: Bearer {bearer}")
        body = b""
        if payload is not None:
            body = json.dumps(payload).encode()
            lines.append("Content-Type: application/json")
        if method == "POST":
            lines.append(f"Content-Length: {len(body)}")
        lines.extend(f"{name}: {value}" for name, value in (headers or {}).items())
        return await send_raw(self.port, ("\r\n".join(lines) + "\r\n\r\n").encode() + body)

    async def pair(self) -> str:
        reply = await self.request("POST", "/bridge/pair", payload={"code": self.server.pairing_code})
        assert reply.status == 200, reply.body
        token = reply.json()["token"]
        assert isinstance(token, str)
        return token

    async def ticket(self, bearer: str, kernel_id: str = KERNEL) -> str:
        reply = await self.request("POST", "/bridge/ws-ticket", bearer=bearer, payload={"kernel_id": kernel_id})
        assert reply.status == 200, reply.body
        assert reply.json()["expires_in"] == TICKET_TTL_SECONDS
        ticket = reply.json()["ticket"]
        assert isinstance(ticket, str)
        return ticket

    async def ws_open(
        self,
        path: str,
        *,
        origin: str | None = ORIGIN,
        host: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> tuple[Reply, asyncio.StreamReader, asyncio.StreamWriter]:
        """Send a WebSocket handshake; return the reply head and the open streams."""
        key = base64.b64encode(os.urandom(16)).decode()
        fields = {
            "Host": host or f"127.0.0.1:{self.port}",
            "Upgrade": "websocket",
            "Connection": "keep-alive, Upgrade",
            "Sec-WebSocket-Key": key,
            "Sec-WebSocket-Version": "13",
        }
        if origin is not None:
            fields["Origin"] = origin
        fields.update(headers or {})
        key = fields["Sec-WebSocket-Key"]
        lines = [f"GET {path} HTTP/1.1", *(f"{name}: {value}" for name, value in fields.items() if value)]
        reader, writer = await asyncio.open_connection("127.0.0.1", self.port)
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
        reply = _parse_reply(head)
        if reply.status == 101:
            assert reply.headers["sec-websocket-accept"] == ws_accept(key)
        return reply, reader, writer

    async def ws_status(self, path: str, **kwargs: Any) -> int:
        reply, _, writer = await self.ws_open(path, **kwargs)
        writer.close()
        return reply.status


@contextlib.asynccontextmanager
async def bridge(
    *,
    token: str | None = TOKEN,
    password: str | None = None,
    origins: tuple[str, ...] = (ORIGIN,),
    **server_kwargs: Any,
) -> AsyncIterator[Env]:
    jupyter = MockJupyter(token=token, password=password)
    await jupyter.start()
    config = build_config(
        target=f"http://127.0.0.1:{jupyter.port}", token=token, password=password, allow_origins=origins, timeout=5.0
    )
    server = BridgeServer(config, **server_kwargs)
    try:
        await server.start()
        try:
            yield Env(server, jupyter)
        finally:
            await server.close()
    finally:
        await jupyter.close()


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


def test_parse_target_accepts_http_https_base_path_and_ipv6() -> None:
    target = parse_target("http://PYNQ.local:9090")
    assert (target.scheme, target.host, target.port, target.base_path) == ("http", "pynq.local", 9090, "")
    assert target.authority == "pynq.local:9090"
    assert target.origin == "http://pynq.local:9090"

    hub = parse_target("https://lab.example/user/alice/")
    assert (hub.port, hub.base_path, hub.authority) == (443, "/user/alice", "lab.example")
    assert hub.base_url == "https://lab.example/user/alice"
    assert hub.secure

    assert parse_target("http://[::1]:8888").authority == "[::1]:8888"


@pytest.mark.parametrize(
    "url",
    [
        "",
        "pynq.local:9090",
        "ftp://pynq.local",
        "ws://pynq.local:9090",
        "http://",
        "http://user:secret@pynq.local:9090",
        "http://token@pynq.local",
        "http://pynq.local:9090/?token=abc",
        "http://pynq.local:9090/#frag",
        "http://pynq.local:0",
        "http://pynq.local:99999",
        "http://pynq.local:port",
        "http://pynq .local",
        "http://pynq.local/a b",
        "http://pynq.local/../etc",
        "http://pynq_board\n.local",
        "http://-bad-.local",
    ],
)
def test_parse_target_refuses(url: str) -> None:
    with pytest.raises(BridgeConfigError):
        parse_target(url)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("https://fabricgate.dev", "https://fabricgate.dev"),
        ("https://Fabricgate.DEV:443", "https://fabricgate.dev"),
        ("https://staging.example:8443", "https://staging.example:8443"),
        ("http://localhost:5173", "http://localhost:5173"),
        ("http://127.0.0.1:3000", "http://127.0.0.1:3000"),
        ("http://localhost", "http://localhost"),
    ],
)
def test_parse_allowed_origin_accepts(value: str, expected: str) -> None:
    assert parse_allowed_origin(value) == expected


@pytest.mark.parametrize(
    "value",
    [
        "",
        "*",
        "null",
        "NULL",
        "https://*",
        "https://*.fabricgate.dev",
        "https://fabricgate.dev/",
        "https://fabricgate.dev/playground",
        "https://fabricgate.dev?x=1",
        "https://fabricgate.dev#x",
        "https://user@fabricgate.dev",
        "http://fabricgate.dev",
        "http://192.168.1.10:8000",
        "http://localhost.evil.example",
        "ftp://fabricgate.dev",
        "fabricgate.dev",
        "https://",
        "https://fabricgate.dev:0",
        "https://fabricgate.dev:port",
        "https://fabricgate.dev https://evil.example",
    ],
)
def test_parse_allowed_origin_refuses(value: str) -> None:
    with pytest.raises(BridgeConfigError):
        parse_allowed_origin(value)


def test_build_config_defaults_and_refusals() -> None:
    config = build_config(target="http://pynq.local:9090")
    assert config.allowed_origins == (ORIGIN,)
    assert (config.port, config.timeout, config.token, config.password) == (0, 30.0, None, None)

    with pytest.raises(BridgeConfigError, match="cannot be used together"):
        build_config(target="http://pynq.local", token=TOKEN, password=PASSWORD)
    for bad in (
        {"port": -1},
        {"port": 65536},
        {"timeout": 0.0},
        {"timeout": float("inf")},
        {"timeout": float("nan")},
        {"token": "with space"},
        {"token": "line\r\nInjected: 1"},
        {"password": "line\nbreak"},
    ):
        with pytest.raises(BridgeConfigError):
            build_config(target="http://pynq.local", **bad)  # type: ignore[arg-type]

    # An empty variable such as FG_BRIDGE_TOKEN="" counts as not set.
    assert build_config(target="http://pynq.local", token="", password=PASSWORD).token is None


def test_config_repr_hides_credentials() -> None:
    assert TOKEN not in repr(build_config(target="http://pynq.local", token=TOKEN))
    assert PASSWORD not in repr(build_config(target="http://pynq.local", password=PASSWORD))


# ---------------------------------------------------------------------------
# Pairing state
# ---------------------------------------------------------------------------


def test_pairing_code_shape_and_single_use() -> None:
    state = PairingState()
    code = state.code
    assert code is not None and len(code) == 9 and code[4] == "-"
    assert code != PairingState().code
    assert not state.paired

    token = state.pair(f"  {code.lower()} ")  # case, whitespace and the hyphen are forgiven
    assert len(token) >= 43
    assert state.paired and state.code is None
    assert state.check_authorization(f"Bearer {token}")
    assert state.check_authorization(f"bearer {token}")
    assert not state.check_authorization(None)
    assert not state.check_authorization(token)
    assert not state.check_authorization(f"Bearer {token}x")
    assert not state.check_authorization("Bearer ")

    with pytest.raises(PairingRefusedError) as refused:
        state.pair(code)
    assert refused.value.reason is PairingRefusal.ALREADY_PAIRED


def test_pairing_locks_after_repeated_failures() -> None:
    state = PairingState()
    code = state.code
    assert code is not None
    for _ in range(MAX_PAIRING_FAILURES):
        with pytest.raises(PairingRefusedError) as refused:
            state.pair("AAAA-AAAA" if code != "AAAA-AAAA" else "BBBB-BBBB")
        assert refused.value.reason is PairingRefusal.INVALID_CODE
    with pytest.raises(PairingRefusedError) as locked:
        state.pair(code)
    assert locked.value.reason is PairingRefusal.LOCKED
    assert not state.paired
    assert not state.check_authorization("Bearer ")


def test_tickets_are_single_use_bound_to_kernel_and_expire() -> None:
    clock = FakeClock()
    state = PairingState(clock=clock)

    ticket = state.issue_ticket("k1")
    assert state.consume_ticket(ticket, "k1")
    assert not state.consume_ticket(ticket, "k1")  # used

    other = state.issue_ticket("k1")
    assert not state.consume_ticket(other, "k2")  # another kernel
    assert not state.consume_ticket(other, "k1")  # and the attempt used it up

    on_time = state.issue_ticket("k1")
    clock.now += TICKET_TTL_SECONDS
    assert state.consume_ticket(on_time, "k1")

    late = state.issue_ticket("k1")
    clock.now += TICKET_TTL_SECONDS + 0.01
    assert not state.consume_ticket(late, "k1")

    assert not state.consume_ticket("", "k1")
    assert not state.consume_ticket("unknown", "k1")


def test_pending_tickets_are_capped() -> None:
    state = PairingState(clock=FakeClock())
    tickets = [state.issue_ticket("k1") for _ in range(MAX_PENDING_TICKETS + 1)]
    assert not state.consume_ticket(tickets[0], "k1")  # the oldest was dropped
    assert state.consume_ticket(tickets[-1], "k1")


# ---------------------------------------------------------------------------
# Path allowlist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path", "endpoint"),
    [
        ("GET", "/bridge/health", Endpoint.HEALTH),
        ("POST", "/bridge/pair", Endpoint.PAIR),
        ("POST", "/bridge/ws-ticket", Endpoint.WS_TICKET),
        ("GET", "/api/kernels", Endpoint.KERNELS),
        ("POST", "/api/kernels", Endpoint.KERNELS),
        ("GET", "/api/kernels/abc-DEF_123", Endpoint.KERNEL),
        ("DELETE", "/api/kernels/abc-DEF_123", Endpoint.KERNEL),
        ("POST", "/api/kernels/k1/interrupt", Endpoint.KERNEL_ACTION),
        ("POST", "/api/kernels/k1/restart", Endpoint.KERNEL_ACTION),
        ("GET", "/api/kernels/k1/channels", Endpoint.CHANNELS),
    ],
)
def test_match_route_allows(method: str, path: str, endpoint: Endpoint) -> None:
    assert match_route(method, path).endpoint is endpoint


BLOCKED_PATHS = [
    "/",
    "/api",
    "/api/contents",
    "/api/contents/notebook.ipynb",
    "/api/sessions",
    "/api/kernelspecs",
    "/api/terminals",
    "/terminals/1",
    "/terminals/websocket/1",
    "/files/secret.txt",
    "/tree",
    "/login",
    "/api/kernels/",
    "/api/kernels/..",
    "/api/kernels/../contents",
    "/api/kernels/k1/../../contents",
    "/api/kernels/k1/channels/../../../contents",
    "/api/kernels/%2e%2e/contents",
    "/api/kernels/a%2fb",
    "/api/kernels/a%2Fb/channels",
    "/api/kernels/k1/shutdown",
    "/api/kernels/k1/interrupt/",
    "/api/kernels//interrupt",
    "/api/kernels/k1;x",
    "/api/kernels/" + "a" * 129,
    "/API/kernels",
    "//api/kernels",
    "/bridge",
    "/bridge/health/",
    "/bridge/pair/x",
]


@pytest.mark.parametrize("path", BLOCKED_PATHS)
def test_match_route_blocks(path: str) -> None:
    from fabricgate.bridge.http import HttpError

    for method in ("GET", "POST", "DELETE"):
        with pytest.raises(HttpError) as refused:
            match_route(method, path)
        assert refused.value.status == 404


def test_blocked_paths_never_reach_upstream() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            for path in BLOCKED_PATHS:
                for method in ("GET", "POST", "DELETE"):
                    reply = await env.request(method, path, bearer=bearer)
                    assert reply.status == 404, (method, path)
            assert (await env.request("PUT", "/api/kernels", bearer=bearer)).status == 405
            assert (await env.request("DELETE", "/api/kernels", bearer=bearer)).status == 405
            assert (await env.request("GET", f"/api/kernels/{KERNEL}/restart", bearer=bearer)).status == 405
            assert (await env.request("GET", "/api/kernels?path=/etc", bearer=bearer)).status == 400
            assert env.jupyter.api_calls() == []

    run(scenario())


# ---------------------------------------------------------------------------
# Host and Origin gates, CORS
# ---------------------------------------------------------------------------


def test_health_and_cors_headers() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            reply = await env.request("GET", "/bridge/health")
            assert reply.status == 200
            assert reply.json() == {"ok": True, "protocol": "fabricgate-bridge/v1", "paired": False}
            assert reply.headers["access-control-allow-origin"] == ORIGIN
            assert reply.headers["vary"] == "Origin"
            assert reply.headers["access-control-allow-methods"] == "GET, POST, DELETE, OPTIONS"
            assert reply.headers["access-control-allow-headers"] == "Authorization, Content-Type"
            assert reply.headers["access-control-max-age"] == "600"
            assert reply.headers["connection"] == "close"
            assert "access-control-allow-credentials" not in reply.headers
            assert "access-control-allow-private-network" not in reply.headers

            await env.pair()
            assert (await env.request("GET", "/bridge/health")).json()["paired"] is True

    run(scenario())


def test_preflight() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            asked = {"Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "authorization"}
            reply = await env.request("OPTIONS", "/api/kernels", headers=asked)
            assert reply.status == 204
            assert reply.body == b""
            assert reply.headers["access-control-allow-origin"] == ORIGIN
            assert reply.headers["access-control-allow-methods"] == "GET, POST, DELETE, OPTIONS"
            assert reply.headers["connection"] == "close"
            assert "access-control-allow-private-network" not in reply.headers

            private = await env.request(
                "OPTIONS", "/bridge/pair", headers={**asked, "Access-Control-Request-Private-Network": "true"}
            )
            assert private.headers["access-control-allow-private-network"] == "true"
            assert env.jupyter.api_calls() == []

    run(scenario())


def test_each_allowed_origin_is_echoed_exactly() -> None:
    async def scenario() -> None:
        local = "http://localhost:5173"
        async with bridge(origins=(ORIGIN, local)) as env:
            for origin in (ORIGIN, local):
                reply = await env.request("GET", "/bridge/health", origin=origin)
                assert reply.headers["access-control-allow-origin"] == origin

    run(scenario())


def test_host_header_is_checked_against_dns_rebinding() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            port = env.port
            accepted = (f"127.0.0.1:{port}", f"localhost:{port}", f"LOCALHOST:{port}")
            for host in accepted:
                assert (await env.request("GET", "/bridge/health", host=host)).status == 200, host

            refused = (
                "evil.example",
                f"evil.example:{port}",
                "127.0.0.1",
                "localhost",
                f"127.0.0.1:{port + 1}",
                f"127.0.0.1.evil.example:{port}",
                f"[::1]:{port}",
                f"0.0.0.0:{port}",
                f"127.0.0.1:{port}.",
            )
            for host in refused:
                for method in ("GET", "OPTIONS", "POST"):
                    reply = await env.request(method, "/bridge/health", host=host)
                    assert reply.status == 403, (method, host)
                    assert reply.json()["error"] == "forbidden_host"
                    assert "access-control-allow-origin" not in reply.headers
                assert await env.ws_status(f"/api/kernels/{KERNEL}/channels?ticket=x", host=host) == 403

            no_host = await send_raw(port, f"GET /bridge/health HTTP/1.1\r\nOrigin: {ORIGIN}\r\n\r\n".encode())
            assert no_host.status == 403

    run(scenario())


@pytest.mark.parametrize(
    "origin",
    [
        None,
        "null",
        "*",
        "https://evil.example",
        "https://fabricgate.dev.evil.example",
        "https://fabricgate.dev:8443",
        "http://fabricgate.dev",
        "https://FABRICGATE.dev",
        "https://fabricgate.dev/",
        f"{ORIGIN}, https://evil.example",
    ],
)
def test_origin_is_required_and_exact(origin: str | None) -> None:
    async def scenario() -> None:
        async with bridge() as env:
            for method, path in (("GET", "/bridge/health"), ("OPTIONS", "/api/kernels"), ("POST", "/bridge/pair")):
                payload = {"code": env.server.pairing_code} if method == "POST" else None
                reply = await env.request(method, path, origin=origin, payload=payload)
                assert reply.status == 403, (method, path)
                assert reply.json()["error"] == "forbidden_origin"
                assert "access-control-allow-origin" not in reply.headers
            assert await env.ws_status(f"/api/kernels/{KERNEL}/channels?ticket=x", origin=origin) == 403
            # The refused pairing attempt did not use the code up.
            assert (await env.request("GET", "/bridge/health")).json()["paired"] is False
            assert env.jupyter.api_calls() == []

    run(scenario())


def test_wildcard_origin_cannot_be_configured() -> None:
    for value in ("*", "null"):
        with pytest.raises(BridgeConfigError):
            build_config(target="http://pynq.local", allow_origins=(value,))


# ---------------------------------------------------------------------------
# Pairing and session token over HTTP
# ---------------------------------------------------------------------------


def test_pairing_happy_path_and_code_reuse() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            code = env.server.pairing_code
            assert code is not None
            first = await env.request("POST", "/bridge/pair", payload={"code": code})
            assert first.status == 200
            bearer = first.json()["token"]
            assert set(first.json()) == {"token"}
            assert env.server.pairing_code is None

            again = await env.request("POST", "/bridge/pair", payload={"code": code})
            assert again.status == 403
            assert again.json()["error"] == "already_paired"

            assert (await env.request("GET", "/api/kernels", bearer=bearer)).status == 200

    run(scenario())


def test_pairing_brute_force_lockout() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            code = env.server.pairing_code
            for _ in range(MAX_PAIRING_FAILURES):
                wrong = await env.request("POST", "/bridge/pair", payload={"code": "0000-0000"})
                assert wrong.status == 403
                assert wrong.json()["error"] == "invalid_code"
            locked = await env.request("POST", "/bridge/pair", payload={"code": code})
            assert locked.status == 403
            assert locked.json()["error"] == "pairing_locked"
            assert (await env.request("GET", "/bridge/health")).json()["paired"] is False

    run(scenario())


@pytest.mark.parametrize("payload", [{}, {"code": 12345678}, {"code": None}, ["code"], "code"])
def test_pairing_refuses_malformed_bodies(payload: object) -> None:
    async def scenario() -> None:
        async with bridge() as env:
            assert (await env.request("POST", "/bridge/pair", payload=payload)).status == 400
            # A malformed body is not a guess: the code still works.
            await env.pair()

    run(scenario())


def test_session_token_is_required() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            protected = [
                ("GET", "/api/kernels", None),
                ("POST", "/api/kernels", None),
                ("GET", f"/api/kernels/{KERNEL}", None),
                ("DELETE", f"/api/kernels/{KERNEL}", None),
                ("POST", f"/api/kernels/{KERNEL}/interrupt", None),
                ("POST", f"/api/kernels/{KERNEL}/restart", None),
                ("POST", "/bridge/ws-ticket", {"kernel_id": KERNEL}),
            ]
            for bearer in (None, "guess"):  # before pairing
                for method, path, payload in protected:
                    reply = await env.request(method, path, bearer=bearer, payload=payload)
                    assert reply.status == 401, (method, path)
                    assert reply.headers["www-authenticate"] == "Bearer"
            good = await env.pair()
            for bearer in (None, "guess", good + "x", good[:-1], TOKEN):  # after pairing
                for method, path, payload in protected:
                    reply = await env.request(method, path, bearer=bearer, payload=payload)
                    assert reply.status == 401, (method, path, bearer)
            basic = await env.request("GET", "/api/kernels", headers={"Authorization": f"Basic {good}"})
            assert basic.status == 401
            assert env.jupyter.api_calls() == []

    run(scenario())


# ---------------------------------------------------------------------------
# Parser limits
# ---------------------------------------------------------------------------


def _head(port: int, method: str = "GET", path: str = "/bridge/health", *extra: str) -> bytes:
    lines = [f"{method} {path} HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Origin: {ORIGIN}", *extra]
    return ("\r\n".join(lines) + "\r\n\r\n").encode()


def test_header_size_limit() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            fits = _head(env.port, "GET", "/bridge/health", "X-Pad: " + "a" * (MAX_HEADER_BYTES - 200))
            assert len(fits) <= MAX_HEADER_BYTES
            assert (await send_raw(env.port, fits)).status == 200

            too_big = _head(env.port, "GET", "/bridge/health", "X-Pad: " + "a" * (MAX_HEADER_BYTES + 1024))
            reply = await send_raw(env.port, too_big)
            assert reply.status == 431
            assert reply.headers["connection"] == "close"

            endless = await send_raw(
                env.port, b"GET /bridge/health HTTP/1.1\r\nX-Pad: " + b"a" * (4 * MAX_HEADER_BYTES)
            )
            assert endless.status == 431

    run(scenario())


def test_body_size_limit_and_transfer_encoding() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            json_type = "Content-Type: application/json"
            declared = _head(env.port, "POST", "/bridge/pair", json_type, f"Content-Length: {MAX_BODY_BYTES + 1}")
            reply = await send_raw(env.port, declared)
            assert reply.status == 413
            assert reply.headers["connection"] == "close"

            at_limit = json.dumps({"code": "x" * (MAX_BODY_BYTES - 12)}).encode()
            assert len(at_limit) == MAX_BODY_BYTES
            head = _head(env.port, "POST", "/bridge/pair", json_type, f"Content-Length: {len(at_limit)}")
            assert (await send_raw(env.port, head + at_limit)).status == 403  # read in full, then a wrong code

            chunked = _head(env.port, "POST", "/bridge/pair", json_type, "Transfer-Encoding: chunked")
            body = b"5\r\nhello\r\n0\r\n\r\n"
            assert (await send_raw(env.port, chunked + body)).status == 501
            both = _head(env.port, "POST", "/bridge/pair", json_type, "Content-Length: 5", "Transfer-Encoding: chunked")
            assert (await send_raw(env.port, both + b"hello")).status == 501
            assert (
                await send_raw(env.port, _head(env.port, "GET", "/bridge/health", "Transfer-Encoding: identity"))
            ).status == 501

            assert (await send_raw(env.port, _head(env.port, "POST", "/bridge/pair", json_type))).status == 411

    run(scenario())


@pytest.mark.parametrize(
    "raw",
    [
        "GET /bridge/health HTTP/1.0\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health HTTP/2\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "get /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET http://{host}/bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health  HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nHost: {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\n folded: x\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost : {host}\r\nOrigin: {origin}\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nX-Bad: caf\u00e9\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nX-Bad: a\x00b\r\n\r\n",
        "GET /bridge/health HTTP/1.1\nHost: {host}\nOrigin: {origin}\n\r\n\r\n",
        "GET /bridge/health HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nContent-Length: 5\r\n\r\nhello",
        "POST /bridge/pair HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nContent-Length: +5\r\n\r\nhello",
        "POST /bridge/pair HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nContent-Length: 5, 5\r\n\r\nhello",
        "POST /bridge/pair HTTP/1.1\r\nHost: {host}\r\nOrigin: {origin}\r\nContent-Length: 50\r\n\r\nshort",
    ],
)
def test_malformed_requests_are_refused(raw: str) -> None:
    async def scenario() -> None:
        async with bridge() as env:
            data = raw.format(host=f"127.0.0.1:{env.port}", origin=ORIGIN).encode("utf-8")
            reader, writer = await asyncio.open_connection("127.0.0.1", env.port)
            writer.write(data)
            writer.write_eof()
            reply = _parse_reply(await asyncio.wait_for(reader.read(-1), 10))
            writer.close()
            assert reply.status == 400
            assert reply.headers["connection"] == "close"

    run(scenario())


def test_malformed_header_is_refused_in_linear_time() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            started = time.perf_counter()
            # Whitespace before a refused character must not make the header parser backtrack.
            reply = await send_raw(env.port, _head(env.port, "GET", "/bridge/health", "X-A:" + " " * 1500 + "\x7f"))
            assert reply.status == 400
            assert time.perf_counter() - started < 1.0

    run(scenario())


def test_pairing_code_with_a_lone_surrogate_counts_as_a_failure() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            for _ in range(MAX_PAIRING_FAILURES):
                reply = await env.request("POST", "/bridge/pair", payload={"code": "\ud800"})
                assert (reply.status, reply.json()["error"]) == (403, "invalid_code")
            reply = await env.request("POST", "/bridge/pair", payload={"code": env.server.pairing_code})
            assert (reply.status, reply.json()["error"]) == (403, "pairing_locked")

    run(scenario())


def test_nonstandard_upstream_status_is_relayed(monkeypatch: pytest.MonkeyPatch) -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()

            async def serve(self: MockJupyter, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
                await reader.readuntil(b"\r\n\r\n")
                self._respond(writer, 520, {"message": "from a proxy"})

            monkeypatch.setattr(MockJupyter, "_serve", serve)
            reply = await env.request("GET", "/api/kernels", bearer=bearer)
            assert reply.status == 520
            assert reply.json() == {"message": "from a proxy"}

    run(scenario())


def test_json_content_type_is_required() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            body = json.dumps({"code": env.server.pairing_code}).encode()
            head = _head(env.port, "POST", "/bridge/pair", "Content-Type: text/plain", f"Content-Length: {len(body)}")
            assert (await send_raw(env.port, head + body)).status == 415
            assert (await env.request("GET", "/bridge/health")).json()["paired"] is False

    run(scenario())


def test_one_request_per_connection() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            reply = await send_raw(env.port, _head(env.port) + _head(env.port))
            assert reply.status == 200
            assert b"HTTP/1.1" not in reply.body  # the second request was not answered

    run(scenario())


def test_slow_request_times_out() -> None:
    async def scenario() -> None:
        async with bridge(request_timeout=0.2) as env:
            reply = await send_raw(env.port, b"GET /bridge/health HTTP/1.1\r\nHost: ")
            assert reply.status == 408

    run(scenario())


# ---------------------------------------------------------------------------
# REST relay
# ---------------------------------------------------------------------------


async def _exercise_rest(env: Env) -> None:
    bearer = await env.pair()

    listed = await env.request("GET", "/api/kernels", bearer=bearer)
    assert listed.status == 200
    assert listed.json() == [{"id": KERNEL, "name": "python3"}]
    assert listed.headers["content-type"] == "application/json"
    assert listed.headers["access-control-allow-origin"] == ORIGIN
    assert listed.headers["connection"] == "close"

    started = await env.request("POST", "/api/kernels", bearer=bearer)
    assert started.status == 201
    assert started.json() == {"id": KERNEL, "name": "python3"}

    named = await env.request("POST", "/api/kernels", bearer=bearer, payload={"name": "python3.11"})
    assert named.status == 201
    assert named.json()["name"] == "python3.11"

    assert (await env.request("GET", f"/api/kernels/{KERNEL}", bearer=bearer)).json()["id"] == KERNEL

    interrupted = await env.request("POST", f"/api/kernels/{KERNEL}/interrupt", bearer=bearer)
    assert (interrupted.status, interrupted.body) == (204, b"")
    assert "content-length" not in interrupted.headers

    restarted = await env.request("POST", f"/api/kernels/{KERNEL}/restart", bearer=bearer)
    assert restarted.status == 200
    assert restarted.json()["restarted"] is True

    deleted = await env.request("DELETE", f"/api/kernels/{KERNEL}", bearer=bearer)
    assert (deleted.status, deleted.body) == (204, b"")

    missing = await env.request("GET", "/api/kernels/unknown", bearer=bearer)
    assert missing.status == 404  # the upstream's own answer is passed on
    assert missing.json() == {"message": "Not found"}

    assert env.jupyter.api_calls() == [
        ("GET", "/api/kernels"),
        ("POST", "/api/kernels"),
        ("POST", "/api/kernels"),
        ("GET", f"/api/kernels/{KERNEL}"),
        ("POST", f"/api/kernels/{KERNEL}/interrupt"),
        ("POST", f"/api/kernels/{KERNEL}/restart"),
        ("DELETE", f"/api/kernels/{KERNEL}"),
        ("GET", "/api/kernels/unknown"),
    ]
    calls = [s for s in env.jupyter.seen if s.path != "/login"][1:]
    assert calls[1].body == b""
    assert json.loads(calls[2].body) == {"name": "python3.11"}
    for call in calls:
        assert call.headers["host"] == f"127.0.0.1:{env.jupyter.port}"
        assert "origin" not in call.headers  # the browser's Origin is not forwarded
        assert bearer not in json.dumps(call.headers)  # nor is the bridge session token


def test_rest_relay_with_token_auth() -> None:
    async def scenario() -> None:
        async with bridge(token=TOKEN) as env:
            await _exercise_rest(env)
            for call in env.jupyter.seen:
                assert call.headers["authorization"] == f"token {TOKEN}"
                assert "cookie" not in call.headers
            assert all(s.path != "/login" for s in env.jupyter.seen)

    run(scenario())


def test_rest_relay_with_password_login() -> None:
    async def scenario() -> None:
        async with bridge(token=None, password=PASSWORD) as env:
            login = [(s.method, s.path) for s in env.jupyter.seen[:2]]
            assert login == [("GET", "/login"), ("POST", "/login")]
            assert env.jupyter.seen[1].headers["content-type"] == "application/x-www-form-urlencoded"
            await _exercise_rest(env)
            for call in env.jupyter.seen[2:]:
                assert f"{SESSION_COOKIE}={SESSION_VALUE}" in call.headers["cookie"]
                assert f"_xsrf={XSRF}" in call.headers["cookie"]
                assert call.headers["x-xsrftoken"] == XSRF
                assert "authorization" not in call.headers

    run(scenario())


def test_rest_relay_without_upstream_auth() -> None:
    async def scenario() -> None:
        async with bridge(token=None) as env:
            bearer = await env.pair()
            assert (await env.request("GET", "/api/kernels", bearer=bearer)).status == 200
            assert "authorization" not in env.jupyter.seen[-1].headers

    run(scenario())


@pytest.mark.parametrize(
    "payload",
    [{"name": "../../etc"}, {"name": 5}, {"name": "ok", "path": "/home"}, {"path": "/home"}, [], {"name": "a b"}],
)
def test_kernel_start_body_is_validated(payload: object) -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            assert (await env.request("POST", "/api/kernels", bearer=bearer, payload=payload)).status == 400
            body = json.dumps({"x": 1}).encode()
            head = _head(
                env.port,
                "POST",
                f"/api/kernels/{KERNEL}/interrupt",
                f"Authorization: Bearer {bearer}",
                "Content-Type: application/json",
                f"Content-Length: {len(body)}",
            )
            assert (await send_raw(env.port, head + body)).status == 400
            assert env.jupyter.api_calls() == []

    run(scenario())


def test_upstream_auth_failure_is_not_reported_as_401() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            env.jupyter.revoked = True
            reply = await env.request("GET", "/api/kernels", bearer=bearer)
            assert reply.status == 502
            assert reply.json()["error"] == "upstream_auth_failed"
            assert reply.headers["access-control-allow-origin"] == ORIGIN

    run(scenario())


def test_upstream_down_after_start_is_502() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            ticket = await env.ticket(bearer)
            await env.jupyter.close()
            reply = await env.request("GET", "/api/kernels", bearer=bearer)
            assert reply.status == 502
            assert reply.json()["error"] == "upstream_unreachable"
            assert await env.ws_status(f"/api/kernels/{KERNEL}/channels?ticket={ticket}") == 502
            await env.jupyter.start()  # so the fixture can close it again

    run(scenario())


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_start_fails_when_upstream_is_unreachable_or_refuses() -> None:
    async def start(jupyter: MockJupyter | None, **credentials: str) -> None:
        port = jupyter.port if jupyter is not None else _closed_port()
        server = BridgeServer(build_config(target=f"http://127.0.0.1:{port}", timeout=5.0, **credentials))
        with pytest.raises(UpstreamError) as failed:
            await server.start()
        assert server.port == 0
        for secret in credentials.values():
            assert secret not in str(failed.value)

    async def scenario() -> None:
        await start(None, token=TOKEN)

        token_server = MockJupyter(token=TOKEN)
        await token_server.start()
        await start(token_server, token="wrong-token")
        await start(token_server)  # no credentials at all
        await token_server.close()

        password_server = MockJupyter(password=PASSWORD)
        await password_server.start()
        await start(password_server, password="wrong-password")
        await start(password_server, token=TOKEN)
        await password_server.close()

    run(scenario())


# ---------------------------------------------------------------------------
# WebSocket relay
# ---------------------------------------------------------------------------


async def _exercise_websocket(env: Env) -> Seen:
    bearer = await env.pair()
    ticket = await env.ticket(bearer)
    path = f"/api/kernels/{KERNEL}/channels?session_id=sess-1&ticket={ticket}"
    reply, reader, writer = await env.ws_open(
        path, headers={"Sec-WebSocket-Protocol": "v1.kernel.websocket.jupyter.org"}
    )
    assert reply.status == 101
    assert reply.headers["upgrade"].lower() == "websocket"
    assert reply.headers["sec-websocket-protocol"] == "v1.kernel.websocket.jupyter.org"
    assert "connection: close" not in [line.lower() for line in reply.header_lines]

    assert await asyncio.wait_for(read_ws_frame(reader), 10) == (0x1, b"ready")  # upstream to browser
    for message in (b"execute-1", b"execute-2"):
        writer.write(ws_frame(message, masked=True))  # browser to upstream
        assert await asyncio.wait_for(read_ws_frame(reader), 10) == (0x1, b"echo:" + message)

    writer.write(ws_frame(b"", masked=True, opcode=0x8))
    assert (await asyncio.wait_for(read_ws_frame(reader), 10))[0] == 0x8
    assert await asyncio.wait_for(reader.read(), 10) == b""  # the upstream closed, so the bridge closed
    writer.close()

    upgrade = env.jupyter.seen[-1]
    assert upgrade.target == f"/api/kernels/{KERNEL}/channels?session_id=sess-1"  # the ticket is stripped
    assert ticket not in json.dumps(upgrade.headers)
    assert bearer not in json.dumps(upgrade.headers)
    assert upgrade.headers["host"] == f"127.0.0.1:{env.jupyter.port}"
    assert upgrade.headers["origin"] == f"http://127.0.0.1:{env.jupyter.port}"
    assert upgrade.headers["sec-websocket-version"] == "13"
    assert upgrade.headers["sec-websocket-protocol"] == "v1.kernel.websocket.jupyter.org"
    assert "sec-websocket-extensions" not in upgrade.headers
    return upgrade


def test_websocket_relay_with_token_auth() -> None:
    async def scenario() -> None:
        async with bridge(token=TOKEN) as env:
            upgrade = await _exercise_websocket(env)
            assert upgrade.headers["authorization"] == f"token {TOKEN}"
            assert "cookie" not in upgrade.headers

    run(scenario())


def test_websocket_relay_with_password_login() -> None:
    async def scenario() -> None:
        async with bridge(token=None, password=PASSWORD) as env:
            upgrade = await _exercise_websocket(env)
            assert f"{SESSION_COOKIE}={SESSION_VALUE}" in upgrade.headers["cookie"]
            assert upgrade.headers["x-xsrftoken"] == XSRF
            assert "authorization" not in upgrade.headers

    run(scenario())


def test_websocket_key_is_not_forwarded_upstream() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            ticket = await env.ticket(await env.pair())
            key = base64.b64encode(b"0123456789abcdef").decode()
            reply, _, writer = await env.ws_open(
                f"/api/kernels/{KERNEL}/channels?ticket={ticket}", headers={"Sec-WebSocket-Key": key}
            )
            writer.close()
            assert reply.status == 101
            assert reply.headers["sec-websocket-accept"] == ws_accept(key)
            assert "sec-websocket-protocol" not in reply.headers
            assert env.jupyter.seen[-1].headers["sec-websocket-key"] != key

    run(scenario())


def test_websocket_ticket_is_single_use_and_bound_to_kernel() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            channels = f"/api/kernels/{KERNEL}/channels"

            ticket = await env.ticket(bearer)
            assert await env.ws_status(f"{channels}?ticket={ticket}") == 101
            assert await env.ws_status(f"{channels}?ticket={ticket}") == 403  # reuse

            other = await env.ticket(bearer, "other-kernel")
            assert await env.ws_status(f"{channels}?ticket={other}") == 403  # issued for another kernel
            assert await env.ws_status(f"/api/kernels/other-kernel/channels?ticket={other}") == 403  # and now used

            assert await env.ws_status(channels) == 403
            assert await env.ws_status(f"{channels}?ticket=") == 403
            assert await env.ws_status(f"{channels}?ticket=guess") == 403
            assert await env.ws_status(f"{channels}?ticket={bearer}") == 403  # the session token is not a ticket
            fresh = await env.ticket(bearer)
            assert await env.ws_status(f"{channels}?ticket={fresh}&ticket={fresh}") == 400
            assert await env.ws_status(f"{channels}?ticket={fresh}&token=x") == 400
            assert await env.ws_status(f"{channels}?ticket={fresh}&session_id=../x") == 400
            # A Bearer header does not replace the ticket.
            authorized = {"Authorization": f"Bearer {bearer}"}
            assert await env.ws_status(channels, headers=authorized) == 403

            upgrades = [s for s in env.jupyter.seen if s.headers.get("upgrade")]
            assert len(upgrades) == 1

    run(scenario())


def test_websocket_ticket_expires() -> None:
    async def scenario() -> None:
        clock = FakeClock()
        async with bridge(clock=clock) as env:
            bearer = await env.pair()
            channels = f"/api/kernels/{KERNEL}/channels"

            late = await env.ticket(bearer)
            clock.now += TICKET_TTL_SECONDS + 1
            assert await env.ws_status(f"{channels}?ticket={late}") == 403

            on_time = await env.ticket(bearer)
            clock.now += TICKET_TTL_SECONDS - 1
            assert await env.ws_status(f"{channels}?ticket={on_time}") == 101

    run(scenario())


def test_websocket_ticket_request_is_validated() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            for payload in ({}, {"kernel_id": "../x"}, {"kernel_id": 1}, {"kernel_id": ""}, {"kernel_id": "a/b"}):
                reply = await env.request("POST", "/bridge/ws-ticket", bearer=bearer, payload=payload)
                assert reply.status == 400, payload

    run(scenario())


def test_websocket_handshake_is_validated() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            path = f"/api/kernels/{KERNEL}/channels?ticket={await env.ticket(bearer)}"

            plain_get = await env.request("GET", path, bearer=bearer)
            assert plain_get.status == 426
            assert await env.ws_status(path, headers={"Upgrade": "h2c"}) == 426
            assert await env.ws_status(path, headers={"Connection": "keep-alive"}) == 426
            old = await env.ws_open(path, headers={"Sec-WebSocket-Version": "8"})
            old[2].close()
            assert old[0].status == 426
            assert old[0].headers["sec-websocket-version"] == "13"
            assert await env.ws_status(path, headers={"Sec-WebSocket-Key": ""}) == 400
            assert await env.ws_status(path, headers={"Sec-WebSocket-Key": "dG9vLXNob3J0"}) == 400
            assert await env.ws_status(path, headers={"Sec-WebSocket-Protocol": "bad proto"}) == 400

            # None of these used the ticket up or reached the upstream.
            assert not [s for s in env.jupyter.seen if s.headers.get("upgrade")]
            assert await env.ws_status(path) == 101

    run(scenario())


def test_upstream_websocket_accept_is_verified() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            bearer = await env.pair()
            env.jupyter.bad_accept = True
            ticket = await env.ticket(bearer)
            reply, _, writer = await env.ws_open(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            writer.close()
            assert reply.status == 502

    run(scenario())


def test_idle_websocket_is_closed() -> None:
    async def scenario() -> None:
        async with bridge(ws_idle_timeout=0.3) as env:
            ticket = await env.ticket(await env.pair())
            reply, reader, writer = await env.ws_open(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            assert reply.status == 101
            assert await read_ws_frame(reader) == (0x1, b"ready")
            assert await asyncio.wait_for(reader.read(), 5) == b""  # closed by the bridge
            writer.close()
            for _ in range(50):
                if env.jupyter.ws_closed:
                    break
                await asyncio.sleep(0.02)
            assert env.jupyter.ws_closed == 1  # and the upstream side with it

    run(scenario())


def test_close_ends_active_websockets_and_stops_listening() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            port = env.port
            ticket = await env.ticket(await env.pair())
            reply, reader, writer = await env.ws_open(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            assert reply.status == 101
            assert await read_ws_frame(reader) == (0x1, b"ready")

            await env.server.close()
            assert await asyncio.wait_for(reader.read(), 5) == b""
            writer.close()
            for _ in range(50):
                if env.jupyter.ws_closed:
                    break
                await asyncio.sleep(0.02)
            assert env.jupyter.ws_closed == 1
            with pytest.raises(OSError):
                await asyncio.open_connection("127.0.0.1", port)

    run(scenario())


def test_close_does_not_wait_for_a_browser_that_stopped_reading(monkeypatch: pytest.MonkeyPatch) -> None:
    async def flood(
        self: MockJupyter, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, headers: dict[str, str]
    ) -> None:
        lines = ["HTTP/1.1 101 Switching Protocols", "Upgrade: websocket", "Connection: Upgrade"]
        lines.append(f"Sec-WebSocket-Accept: {ws_accept(headers['sec-websocket-key'])}")
        writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
        while True:
            writer.write(b"x" * 65536)
            await writer.drain()

    monkeypatch.setattr(MockJupyter, "_websocket", flood)
    transports: list[asyncio.WriteTransport] = []
    serve = BridgeServer._serve_connection

    async def recording_serve(self: BridgeServer, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        transports.append(writer.transport)
        await serve(self, reader, writer)

    monkeypatch.setattr(BridgeServer, "_serve_connection", recording_serve)

    async def scenario() -> None:
        async with bridge() as env:
            ticket = await env.ticket(await env.pair())
            reply, _, writer = await env.ws_open(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            assert reply.status == 101
            await asyncio.sleep(0.5)  # the browser reads nothing more, so the bridge's send buffer fills up
            assert transports[-1].get_write_buffer_size() > 0
            try:
                await asyncio.wait_for(env.server.close(), 5)
                # Not only the time: before Python 3.12 Server.wait_closed() did not wait for connections.
                assert transports[-1].get_write_buffer_size() == 0
            finally:
                writer.transport.abort()

    run(scenario())


# ---------------------------------------------------------------------------
# Listener and logging
# ---------------------------------------------------------------------------


def test_listens_on_loopback_only() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            server = env.server._server
            assert server is not None
            addresses = [sock.getsockname()[0] for sock in server.sockets]
            assert addresses == ["127.0.0.1"]
            assert env.server.url == f"http://127.0.0.1:{env.port}"

    run(scenario())


def test_fixed_port_in_use_fails_to_start() -> None:
    async def scenario() -> None:
        async with bridge() as env:
            config = build_config(target=f"http://127.0.0.1:{env.jupyter.port}", token=TOKEN, port=env.port)
            with pytest.raises(OSError):
                await BridgeServer(config).start()

    run(scenario())


def test_secrets_are_never_logged(caplog: pytest.LogCaptureFixture) -> None:
    secrets_seen: list[str] = []

    async def scenario() -> None:
        async with bridge(token=None, password=PASSWORD) as env:
            code = env.server.pairing_code
            assert code is not None
            await env.request("POST", "/bridge/pair", payload={"code": "0000-0000"})
            bearer = await env.pair()
            ticket = await env.ticket(bearer)
            await env.request("GET", "/api/kernels", bearer=bearer)
            await env.request("GET", "/api/contents", bearer=bearer)
            await env.ws_status(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            await env.ws_status(f"/api/kernels/{KERNEL}/channels?ticket={ticket}")
            secrets_seen.extend([code, bearer, ticket, PASSWORD, SESSION_VALUE, XSRF])

    # The root logger, so that the records of the HTTP client library count as well.
    with caplog.at_level(logging.DEBUG):
        run(scenario())
    assert "GET /api/kernels -> 200" in caplog.text
    for secret in secrets_seen:
        assert secret not in caplog.text


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


class ThreadedJupyter:
    """A :class:`MockJupyter` on its own event loop, for tests that block the main thread."""

    def __init__(self, **kwargs: Any) -> None:
        self.jupyter = MockJupyter(**kwargs)
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)

    def __enter__(self) -> MockJupyter:
        self._thread.start()
        asyncio.run_coroutine_threadsafe(self.jupyter.start(), self._loop).result(10)
        return self.jupyter

    def __exit__(self, *_exc: object) -> None:
        asyncio.run_coroutine_threadsafe(self.jupyter.close(), self._loop).result(10)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(10)
        self._loop.close()


@pytest.fixture
def cli_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    for name in ("FG_BRIDGE_TARGET", "FG_BRIDGE_TOKEN", "FG_BRIDGE_PASSWORD"):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.usefixtures("cli_env")
@pytest.mark.parametrize(
    "args",
    [
        ["--target", "http://pynq.local:9090", "--token", TOKEN, "--password", PASSWORD],
        ["--target", "ftp://pynq.local"],
        ["--target", "http://user:secret@pynq.local:9090"],
        ["--target", "pynq.local"],
        ["--target", "http://pynq.local:9090", "--port", "70000"],
        ["--target", "http://pynq.local:9090", "--port", "-1"],
        ["--target", "http://pynq.local:9090", "--timeout", "0"],
        ["--target", "http://pynq.local:9090", "--allow-origin", "*"],
        ["--target", "http://pynq.local:9090", "--allow-origin", "null"],
        ["--target", "http://pynq.local:9090", "--allow-origin", "https://fabricgate.dev/playground"],
        ["--target", "http://pynq.local:9090", "--allow-origin", "http://example.com"],
        ["--target", "http://pynq.local:9090", "--allow-origin", ORIGIN, "--allow-origin", "https://*.example"],
    ],
)
def test_cli_invalid_values_exit_3(args: list[str]) -> None:
    result = CliRunner().invoke(main, ["bridge", *args])
    assert result.exit_code == 3, result.output
    assert "Error:" in result.output
    assert TOKEN not in result.output
    assert PASSWORD not in result.output
    assert "secret" not in result.output


@pytest.mark.usefixtures("cli_env")
def test_cli_token_and_password_from_environment_exit_3(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FG_BRIDGE_TARGET", "http://pynq.local:9090")
    monkeypatch.setenv("FG_BRIDGE_TOKEN", TOKEN)
    monkeypatch.setenv("FG_BRIDGE_PASSWORD", PASSWORD)
    result = CliRunner().invoke(main, ["bridge"])
    assert result.exit_code == 3
    assert "cannot be used together" in result.output


@pytest.mark.usefixtures("cli_env")
def test_cli_usage_errors_exit_2() -> None:
    assert CliRunner().invoke(main, ["bridge"]).exit_code == 2  # --target is required
    assert CliRunner().invoke(main, ["bridge", "--target", "http://pynq.local", "--port", "abc"]).exit_code == 2


@pytest.mark.usefixtures("cli_env")
def test_cli_unreachable_upstream_exits_4() -> None:
    result = CliRunner().invoke(main, ["bridge", "--target", f"http://127.0.0.1:{_closed_port()}", "--token", TOKEN])
    assert result.exit_code == 4, result.output
    assert "cannot reach" in result.output
    assert TOKEN not in result.output


@pytest.mark.usefixtures("cli_env")
def test_cli_upstream_auth_failure_exits_4() -> None:
    with ThreadedJupyter(token=TOKEN) as jupyter:
        target = f"http://127.0.0.1:{jupyter.port}"
        wrong = CliRunner().invoke(main, ["bridge", "--target", target, "--token", "wrong-token"])
        assert wrong.exit_code == 4, wrong.output
        assert "refused the credentials" in wrong.output
        assert "wrong-token" not in wrong.output

    with ThreadedJupyter(password=PASSWORD) as jupyter:
        target = f"http://127.0.0.1:{jupyter.port}"
        wrong = CliRunner().invoke(main, ["bridge", "--target", target, "--password", "wrong-password"])
        assert wrong.exit_code == 4, wrong.output
        assert "refused the password" in wrong.output
        assert "wrong-password" not in wrong.output


@pytest.mark.usefixtures("cli_env")
def test_cli_port_in_use_exits_4() -> None:
    with ThreadedJupyter(token=TOKEN) as jupyter, socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen(1)
        port = busy.getsockname()[1]
        args = ["bridge", "--target", f"http://127.0.0.1:{jupyter.port}", "--token", TOKEN, "--port", str(port)]
        result = CliRunner().invoke(main, args)
        assert result.exit_code == 4, result.output
        assert "cannot listen" in result.output


def _spawn_bridge(tmp_path: Path, *args: str, **env: str) -> subprocess.Popen[str]:
    environment = {k: v for k, v in os.environ.items() if not k.startswith(("FG_", "FABRICGATE_"))}
    environment.update({"HOME": str(tmp_path), "PYTHONUNBUFFERED": "1", **env})
    return subprocess.Popen(
        [sys.executable, "-m", "fabricgate.cli.main", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=environment,
    )


def _health(port: int) -> dict[str, Any]:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        connection.request("GET", "/bridge/health", headers={"Origin": ORIGIN})
        response = connection.getresponse()
        assert response.status == 200
        payload = json.loads(response.read())
        assert isinstance(payload, dict)
        return payload
    finally:
        connection.close()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
@pytest.mark.parametrize("signum", [signal.SIGINT, signal.SIGTERM])
def test_cli_serves_and_stops_cleanly_on_signal(tmp_path: Path, signum: signal.Signals) -> None:
    with ThreadedJupyter(token=TOKEN) as jupyter:
        target = f"http://127.0.0.1:{jupyter.port}"
        process = _spawn_bridge(tmp_path, "--json", "bridge", "--target", target, FG_BRIDGE_TOKEN=TOKEN)
        watchdog = threading.Timer(30, process.kill)
        watchdog.start()
        try:
            assert process.stdout is not None
            summary = json.loads(process.stdout.readline())
            assert summary["protocol"] == "fabricgate-bridge/v1"
            assert summary["url"] == f"http://127.0.0.1:{summary['port']}"
            assert summary["target"] == target
            assert summary["allowed_origins"] == [ORIGIN]
            assert len(summary["pairing_code"]) == 9
            assert _health(summary["port"]) == {"ok": True, "protocol": "fabricgate-bridge/v1", "paired": False}

            process.send_signal(signum)
            stdout, stderr = process.communicate(timeout=20)
        finally:
            watchdog.cancel()
            process.kill()
        assert process.returncode == 0, stderr
        assert "Bridge stopped." in stderr
        assert TOKEN not in stdout + stderr + json.dumps(summary)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")
def test_cli_text_banner_shows_code_but_no_credentials(tmp_path: Path) -> None:
    with ThreadedJupyter(password=PASSWORD) as jupyter:
        target = f"http://127.0.0.1:{jupyter.port}"
        process = _spawn_bridge(
            tmp_path,
            "bridge",
            "--target",
            target,
            "--allow-origin",
            "http://localhost:5173",
            "--allow-origin",
            ORIGIN,
            FG_BRIDGE_PASSWORD=PASSWORD,
        )
        watchdog = threading.Timer(30, process.kill)
        watchdog.start()
        try:
            assert process.stdout is not None
            banner = [process.stdout.readline() for _ in range(5)]
            process.send_signal(signal.SIGTERM)
            _, stderr = process.communicate(timeout=20)
        finally:
            watchdog.cancel()
            process.kill()
        text = "".join(banner)
        assert process.returncode == 0, stderr
        assert "listening on http://127.0.0.1:" in banner[0]
        assert target in text
        assert f"http://localhost:5173, {ORIGIN}" in text
        assert "Pairing code:" in text
        for secret in (PASSWORD, SESSION_VALUE, XSRF):
            assert secret not in text + stderr
