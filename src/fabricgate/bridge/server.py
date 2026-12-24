"""The loopback HTTP + WebSocket server of ``fabricgate bridge``.

Every request passes the same gates, in this order, before anything else happens:

1. the parser limits of :mod:`fabricgate.bridge.http`;
2. ``Host`` is ``127.0.0.1:<port>`` or ``localhost:<port>`` (DNS rebinding guard);
3. ``Origin`` is one of the allowed origins, exactly;
4. the path and method are on the allowlist (``/bridge/*`` and the kernel API);
5. the session token, or for a WebSocket a single-use ticket.

Only then is the upstream Jupyter server contacted. Tokens, passwords, pairing
codes, tickets and cookies are never logged; the log names the method, the path
without its query, and the status.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from urllib.parse import parse_qsl

from fabricgate.bridge.config import PROTOCOL, BridgeConfig
from fabricgate.bridge.http import (
    MAX_HEADER_BYTES,
    ConnectionClosedError,
    HttpError,
    Request,
    Response,
    json_response,
    parse_json_object,
    read_request,
    validate_websocket_upgrade,
    websocket_accept,
)
from fabricgate.bridge.pairing import TICKET_TTL_SECONDS, PairingRefusedError, PairingState
from fabricgate.bridge.upstream import Upstream, UpstreamError, UpstreamTimeoutError

logger = logging.getLogger(__name__)

LOOPBACK_HOST = "127.0.0.1"
DEFAULT_WS_IDLE_TIMEOUT = 300.0
DEFAULT_REQUEST_TIMEOUT = 10.0
MAX_CONNECTIONS = 64

CORS_ALLOW_METHODS = "GET, POST, DELETE, OPTIONS"
CORS_ALLOW_HEADERS = "Authorization, Content-Type"
CORS_MAX_AGE = "600"

_ID = r"[A-Za-z0-9_-]{1,128}"
_KERNEL_ID = re.compile(_ID)
_KERNEL_PATH = re.compile(rf"/api/kernels/({_ID})(?:/(interrupt|restart|channels))?")
_KERNEL_NAME = re.compile(r"[A-Za-z0-9._-]{1,64}")
_RELAY_CHUNK = 64 * 1024
_LINGER_SECONDS = 1.0
_LINGER_BYTES = 1024 * 1024
_FLUSH_SECONDS = 2.0


class Endpoint(Enum):
    HEALTH = "health"
    PAIR = "pair"
    WS_TICKET = "ws-ticket"
    KERNELS = "kernels"
    KERNEL = "kernel"
    KERNEL_ACTION = "kernel-action"
    CHANNELS = "channels"


@dataclass(frozen=True)
class Route:
    endpoint: Endpoint
    kernel_id: str | None = None
    action: str | None = None


_METHODS: dict[Endpoint, tuple[str, ...]] = {
    Endpoint.HEALTH: ("GET",),
    Endpoint.PAIR: ("POST",),
    Endpoint.WS_TICKET: ("POST",),
    Endpoint.KERNELS: ("GET", "POST"),
    Endpoint.KERNEL: ("GET", "DELETE"),
    Endpoint.KERNEL_ACTION: ("POST",),
    Endpoint.CHANNELS: ("GET",),
}
_FIXED_PATHS = {
    "/bridge/health": Endpoint.HEALTH,
    "/bridge/pair": Endpoint.PAIR,
    "/bridge/ws-ticket": Endpoint.WS_TICKET,
    "/api/kernels": Endpoint.KERNELS,
}


def match_route(method: str, path: str) -> Route:
    """Return the allowlisted route for *method* and the raw request *path*.

    The path is compared as sent, never percent-decoded, so ``..``, ``%2f`` and any
    path outside the list end in ``404``. A listed path with another method is ``405``.
    """
    route: Route | None = None
    endpoint = _FIXED_PATHS.get(path)
    if endpoint is not None:
        route = Route(endpoint)
    else:
        match = _KERNEL_PATH.fullmatch(path)
        if match is not None:
            kernel_id, suffix = match.group(1), match.group(2)
            if suffix is None:
                route = Route(Endpoint.KERNEL, kernel_id)
            elif suffix == "channels":
                route = Route(Endpoint.CHANNELS, kernel_id)
            else:
                route = Route(Endpoint.KERNEL_ACTION, kernel_id, suffix)
    if route is None:
        raise HttpError(404, "not_found", "this path is not served by the bridge")
    allowed = _METHODS[route.endpoint]
    if method not in allowed:
        raise HttpError(405, "method_not_allowed", "method not allowed for this path", (("Allow", ", ".join(allowed)),))
    return route


def _channels_query(query: str | None) -> tuple[str, str | None]:
    """Return ``(ticket, session_id)`` from the query of a channels request; nothing else is accepted."""
    try:
        pairs = parse_qsl(query or "", keep_blank_values=True, strict_parsing=True)
    except ValueError:
        pairs = []
    params = dict(pairs)
    if len(params) != len(pairs) or not set(params) <= {"ticket", "session_id"}:
        raise HttpError(400, "bad_request", "only ticket and session_id are accepted in the query")
    session_id = params.get("session_id")
    if session_id is not None and _KERNEL_ID.fullmatch(session_id) is None:
        raise HttpError(400, "bad_request", "malformed session_id")
    ticket = params.get("ticket")
    if not ticket:
        raise HttpError(403, "invalid_ticket", "a WebSocket ticket is required")
    return ticket, session_id


class BridgeServer:
    """One bridge: a loopback listener in front of one upstream Jupyter server."""

    def __init__(
        self,
        config: BridgeConfig,
        *,
        ws_idle_timeout: float = DEFAULT_WS_IDLE_TIMEOUT,
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._ws_idle_timeout = ws_idle_timeout
        self._request_timeout = request_timeout
        self._pairing = PairingState(clock=clock)
        self._upstream = Upstream(config)
        self._server: asyncio.Server | None = None
        self._port = 0
        self._connections: set[asyncio.Task[None]] = set()

    @property
    def port(self) -> int:
        """The bound loopback port (0 before :meth:`start`)."""
        return self._port

    @property
    def url(self) -> str:
        return f"http://{LOOPBACK_HOST}:{self._port}"

    @property
    def pairing_code(self) -> str | None:
        """The pairing code to show the user, or ``None`` once it was used."""
        return self._pairing.code

    async def start(self) -> None:
        """Check the upstream server, then listen on ``127.0.0.1``.

        Raises :class:`UpstreamError` when the upstream check fails and ``OSError``
        when the port cannot be bound.
        """
        try:
            await self._upstream.start()
            self._server = await asyncio.start_server(
                self._on_connection, host=LOOPBACK_HOST, port=self._config.port, limit=MAX_HEADER_BYTES
            )
        except BaseException:
            await self._upstream.aclose()
            raise
        self._port = self._server.sockets[0].getsockname()[1]

    async def close(self) -> None:
        """Stop listening and close every browser and upstream connection."""
        if self._server is not None:
            self._server.close()
        connections = list(self._connections)
        for task in connections:
            task.cancel()
        await asyncio.gather(*connections, return_exceptions=True)
        if self._server is not None:
            await self._server.wait_closed()
            self._server = None
        await self._upstream.aclose()

    # -- connection handling ------------------------------------------------------------------

    async def _on_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        assert task is not None
        self._connections.add(task)
        try:
            await self._serve_connection(reader, writer)
        except (ConnectionError, TimeoutError):
            pass  # the browser went away
        finally:
            try:
                await self._close_writer(writer)
            finally:
                self._connections.discard(task)

    @staticmethod
    async def _close_writer(writer: asyncio.StreamWriter) -> None:
        """Close *writer*, dropping what a peer that stopped reading has not taken in time.

        Without the limit such a peer would keep the connection open for good, and with it
        :meth:`close`: from Python 3.12 on ``Server.wait_closed()`` waits for every connection.
        """
        writer.close()
        try:
            with contextlib.suppress(OSError):  # TimeoutError included
                async with asyncio.timeout(_FLUSH_SECONDS):
                    await writer.wait_closed()
        finally:
            writer.transport.abort()

    async def _serve_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if len(self._connections) > MAX_CONNECTIONS:
            await self._send(reader, writer, HttpError(503, "busy", "too many connections").to_response(), linger=True)
            return
        try:
            request = await asyncio.wait_for(read_request(reader), self._request_timeout)
        except ConnectionClosedError:
            return
        except TimeoutError:
            error = HttpError(408, "request_timeout", "the request was not received in time")
            await self._send(reader, writer, error.to_response(), linger=True)
            return
        except HttpError as exc:
            logger.debug("refused a malformed request -> %d", exc.status)
            await self._send(reader, writer, exc.to_response(), linger=True)
            return
        response = await self._process(request, reader, writer)
        if response is not None:
            logger.debug("%s %s -> %d", request.method, request.path, response.status)
            await self._send(reader, writer, response)

    @staticmethod
    async def _send(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter, response: Response, *, linger: bool = False
    ) -> None:
        writer.write(response.encode())
        await writer.drain()
        if not linger:
            return
        # The request was not read to its end. Closing now would reset the connection and the
        # client could lose the response, so stop sending and discard what it still sends, briefly.
        if writer.can_write_eof():
            writer.write_eof()

        async def discard() -> None:
            remaining = _LINGER_BYTES
            while remaining > 0 and (data := await reader.read(_RELAY_CHUNK)):
                remaining -= len(data)

        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(discard(), _LINGER_SECONDS)

    # -- gates --------------------------------------------------------------------------------

    def _check_host(self, request: Request) -> None:
        host = request.headers.get("host", "").lower()
        if host not in (f"{LOOPBACK_HOST}:{self._port}", f"localhost:{self._port}"):
            raise HttpError(403, "forbidden_host", "Host must be the bridge's loopback address")

    def _check_origin(self, request: Request) -> str:
        origin = request.headers.get("origin")
        if origin is None or origin not in self._config.allowed_origins:
            raise HttpError(403, "forbidden_origin", "this Origin is not allowed")
        return origin

    @staticmethod
    def _cors_headers(request: Request, origin: str) -> list[tuple[str, str]]:
        headers = [
            ("Access-Control-Allow-Origin", origin),
            ("Vary", "Origin"),
            ("Access-Control-Allow-Methods", CORS_ALLOW_METHODS),
            ("Access-Control-Allow-Headers", CORS_ALLOW_HEADERS),
            ("Access-Control-Max-Age", CORS_MAX_AGE),
        ]
        # Chromium's private network access preflight, sent when a public page calls a loopback address.
        if request.headers.get("access-control-request-private-network", "").lower() == "true":
            headers.append(("Access-Control-Allow-Private-Network", "true"))
        return headers

    def _require_session(self, request: Request) -> None:
        if not self._pairing.check_authorization(request.headers.get("authorization")):
            raise HttpError(401, "unauthorized", "a valid session token is required", (("WWW-Authenticate", "Bearer"),))

    async def _process(
        self, request: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> Response | None:
        """Run the gates and the endpoint; return the response, or ``None`` after a WebSocket relay."""
        try:
            self._check_host(request)
            origin = self._check_origin(request)
        except HttpError as exc:
            return exc.to_response()  # no CORS headers: the caller is not an allowed origin
        response: Response | None
        try:
            if request.method == "OPTIONS":
                response = Response(204)
            else:
                response = await self._dispatch(request, reader, writer)
        except HttpError as exc:
            response = exc.to_response()
        except UpstreamTimeoutError as exc:
            response = HttpError(504, "upstream_timeout", str(exc)).to_response()
        except UpstreamError as exc:
            response = HttpError(502, "upstream_unreachable", str(exc)).to_response()
        if response is not None:
            response.headers.extend(self._cors_headers(request, origin))
        return response

    # -- endpoints ----------------------------------------------------------------------------

    async def _dispatch(
        self, request: Request, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> Response | None:
        route = match_route(request.method, request.path)
        if route.endpoint is Endpoint.CHANNELS:
            assert route.kernel_id is not None
            await self._websocket(request, route.kernel_id, reader, writer)
            return None
        if request.query is not None:
            raise HttpError(400, "bad_request", "this endpoint takes no query")
        if route.endpoint is Endpoint.HEALTH:
            return json_response(200, {"ok": True, "protocol": PROTOCOL, "paired": self._pairing.paired})
        if route.endpoint is Endpoint.PAIR:
            return self._pair(request)
        self._require_session(request)
        if route.endpoint is Endpoint.WS_TICKET:
            return self._ws_ticket(request)
        return await self._relay_rest(request, route)

    def _pair(self, request: Request) -> Response:
        code = parse_json_object(request).get("code")
        if not isinstance(code, str):
            raise HttpError(400, "bad_request", 'body must be {"code": "..."}')
        try:
            token = self._pairing.pair(code)
        except PairingRefusedError as exc:
            raise HttpError(403, exc.reason.value, "pairing refused") from None
        return json_response(200, {"token": token})

    def _ws_ticket(self, request: Request) -> Response:
        kernel_id = parse_json_object(request).get("kernel_id")
        if not isinstance(kernel_id, str) or _KERNEL_ID.fullmatch(kernel_id) is None:
            raise HttpError(400, "bad_request", 'body must be {"kernel_id": "<id>"}')
        ticket = self._pairing.issue_ticket(kernel_id)
        return json_response(200, {"ticket": ticket, "expires_in": TICKET_TTL_SECONDS})

    @staticmethod
    def _kernel_start_body(request: Request) -> bytes | None:
        """The body to send upstream for ``POST /api/kernels``: nothing, or ``{"name": ...}`` rebuilt."""
        if not request.body:
            return None
        payload = parse_json_object(request)
        name = payload.get("name")
        if set(payload) - {"name"} or (name is not None and not isinstance(name, str)):
            raise HttpError(400, "bad_request", 'body may only be {"name": "<kernel name>"}')
        if name is None:
            return None
        if _KERNEL_NAME.fullmatch(name) is None:
            raise HttpError(400, "bad_request", "malformed kernel name")
        return json_response(200, {"name": name}).body

    async def _relay_rest(self, request: Request, route: Route) -> Response:
        body: bytes | None = None
        if route.endpoint is Endpoint.KERNELS:
            path = "/api/kernels"
            if request.method == "POST":
                body = self._kernel_start_body(request)
        else:
            if request.body:
                raise HttpError(400, "bad_request", "this endpoint takes no body")
            path = f"/api/kernels/{route.kernel_id}"
            if route.action is not None:
                path = f"{path}/{route.action}"
        status, payload = await self._upstream.request(request.method, path, body)
        if status in (401, 403) or 300 <= status < 400:
            # Not passed on as 401/403: the browser would take it for a rejected bridge session.
            raise HttpError(502, "upstream_auth_failed", f"the Jupyter server refused the bridge (HTTP {status})")
        if status == 204 or not payload:
            return Response(status)
        return Response(status, [("Content-Type", "application/json")], payload)

    async def _websocket(
        self, request: Request, kernel_id: str, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        key, protocols = validate_websocket_upgrade(request)
        ticket, session_id = _channels_query(request.query)
        if not self._pairing.consume_ticket(ticket, kernel_id):
            raise HttpError(
                403, "invalid_ticket", "the WebSocket ticket is unknown, used, expired or for another kernel"
            )
        path = f"/api/kernels/{kernel_id}/channels"
        if session_id is not None:
            path = f"{path}?session_id={session_id}"
        upstream = await self._upstream.open_websocket(path, protocols)
        try:
            lines = [
                "HTTP/1.1 101 Switching Protocols",
                "Upgrade: websocket",
                "Connection: Upgrade",
                f"Sec-WebSocket-Accept: {websocket_accept(key)}",
            ]
            if upstream.protocol is not None:
                lines.append(f"Sec-WebSocket-Protocol: {upstream.protocol}")
            writer.write(("\r\n".join(lines) + "\r\n\r\n").encode("ascii"))
            await writer.drain()
            logger.debug("GET %s -> 101", request.path)
            await self._relay(reader, writer, upstream.reader, upstream.writer)
        finally:
            upstream.writer.close()

    async def _relay(
        self,
        browser_reader: asyncio.StreamReader,
        browser_writer: asyncio.StreamWriter,
        upstream_reader: asyncio.StreamReader,
        upstream_writer: asyncio.StreamWriter,
    ) -> None:
        """Copy bytes both ways until a side closes or nothing moved for the idle timeout."""
        loop = asyncio.get_running_loop()
        last_activity = loop.time()

        async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
            nonlocal last_activity
            while data := await source.read(_RELAY_CHUNK):
                last_activity = loop.time()
                sink.write(data)
                await sink.drain()

        pumps = {
            asyncio.create_task(pump(browser_reader, upstream_writer)),
            asyncio.create_task(pump(upstream_reader, browser_writer)),
        }
        try:
            while True:
                remaining = last_activity + self._ws_idle_timeout - loop.time()
                if remaining <= 0:
                    logger.debug("closing an idle WebSocket")
                    break
                done, _ = await asyncio.wait(pumps, timeout=remaining, return_when=asyncio.FIRST_COMPLETED)
                if done:
                    break
        finally:
            for task in pumps:
                task.cancel()
            await asyncio.gather(*pumps, return_exceptions=True)
