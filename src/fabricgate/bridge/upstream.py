"""The bridge's connection to the upstream Jupyter server.

REST calls go through one ``httpx2.AsyncClient``; kernel WebSockets are opened on a
plain asyncio stream after a checked handshake. Both connect directly (proxy
settings in the environment are not used) and, for ``https://`` targets, verify
the certificate with ``ssl.create_default_context()``.

No exception raised here carries the cause of an ``httpx2`` error: its request
holds the token or the session cookie. The requests are kept out of the logs of
``httpx2`` and ``httpcore2``, which at DEBUG include the ``Set-Cookie`` of the login.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import re
import secrets
import ssl
from dataclasses import dataclass

import httpx2

from fabricgate.bridge.config import BridgeConfig, BridgeError
from fabricgate.bridge.http import MAX_HEADER_BYTES, header_tokens, websocket_accept
from fabricgate.client.errors import FailureKind
from fabricgate.client.registry_client import _unlogged_requests

MAX_UPSTREAM_BODY_BYTES = 4 * 1024 * 1024

_STATUS_LINE = re.compile(r"HTTP/1\.[01] ([0-9]{3})(?: .*)?")
_HEADER_UNSAFE = re.compile(r"[\x00-\x1f\x7f]")
_REDIRECTS = frozenset({301, 302, 303, 307, 308})


class UpstreamError(BridgeError):
    """The upstream Jupyter server could not be reached or refused the bridge (``FailureKind.INFRA``)."""

    def __init__(self, message: str) -> None:
        super().__init__(message, FailureKind.INFRA)


class UpstreamTimeoutError(UpstreamError):
    """The upstream Jupyter server did not answer in time."""


@dataclass
class UpstreamWebSocket:
    """An upstream WebSocket after its handshake, with the subprotocol the server chose."""

    reader: asyncio.StreamReader
    writer: asyncio.StreamWriter
    protocol: str | None


class Upstream:
    """Authenticated access to the kernel API of one Jupyter server."""

    def __init__(self, config: BridgeConfig) -> None:
        self._target = config.target
        self._token = config.token
        self._password = config.password
        self._timeout = config.timeout
        self._ssl = ssl.create_default_context() if config.target.secure else None
        self._client = httpx2.AsyncClient(
            verify=self._ssl if self._ssl is not None else True,
            timeout=config.timeout,
            follow_redirects=False,
            trust_env=False,
        )

    async def start(self) -> None:
        """Log in when a password is set, then check that the kernel API answers.

        Raises :class:`UpstreamError` when the server is unreachable or refuses the credentials.
        """
        if self._password is not None:
            await self._login(self._password)
        status, _ = await self.request("GET", "/api/kernels")
        if status in (401, 403) or status in _REDIRECTS:
            raise UpstreamError(f"{self._target.authority} refused the credentials (HTTP {status} from /api/kernels)")
        if status != 200:
            raise UpstreamError(
                f"{self._target.authority} answered HTTP {status} to /api/kernels; is it a Jupyter server?"
            )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _cookies(self) -> dict[str, str]:
        return {cookie.name: cookie.value or "" for cookie in self._client.cookies.jar}

    def _auth_headers(self) -> dict[str, str]:
        """The credentials for one upstream request, besides the cookies the client sends itself."""
        if self._token is not None:
            return {"Authorization": f"token {self._token}"}
        xsrf = self._cookies().get("_xsrf")
        return {"X-XSRFToken": xsrf} if xsrf else {}

    def _unreachable(self, exc: Exception) -> UpstreamError:
        if isinstance(exc, TimeoutError | httpx2.TimeoutException):
            return UpstreamTimeoutError(f"{self._target.authority} did not answer within {self._timeout:g} s")
        return UpstreamError(f"cannot reach {self._target.authority} ({type(exc).__name__})")

    async def _login(self, password: str) -> None:
        url = f"{self._target.base_url}/login"
        error: UpstreamError | None = None
        status = 0
        try:
            with _unlogged_requests():
                async with asyncio.timeout(self._timeout):
                    await self._client.get(url)
                    form = {"password": password}
                    xsrf = self._cookies().get("_xsrf")
                    if xsrf:
                        form["_xsrf"] = xsrf
                    status = (await self._client.post(url, data=form)).status_code
        except (httpx2.HTTPError, OSError, TimeoutError) as exc:
            error = self._unreachable(exc)
        if error is not None:
            raise error
        if status not in _REDIRECTS:  # a successful login redirects; a wrong password renders the form again
            raise UpstreamError(f"{self._target.authority} refused the password (HTTP {status} from /login)")

    async def request(self, method: str, path: str, body: bytes | None = None) -> tuple[int, bytes]:
        """Send one kernel API request; return the status and body.

        *path* is relative to the target's base path. Raises :class:`UpstreamError`
        (:class:`UpstreamTimeoutError` on a timeout).
        """
        headers = self._auth_headers()
        if body is not None:
            headers["Content-Type"] = "application/json"
        error: UpstreamError | None = None
        status = 0
        chunks: list[bytes] = []
        try:
            with _unlogged_requests():
                url = f"{self._target.base_url}{path}"
                async with (
                    asyncio.timeout(self._timeout),
                    self._client.stream(method, url, headers=headers, content=body) as resp,
                ):
                    status = resp.status_code
                    size = 0
                    async for chunk in resp.aiter_bytes():
                        size += len(chunk)
                        if size > MAX_UPSTREAM_BODY_BYTES:
                            error = UpstreamError(f"{self._target.authority} sent a response that is too large")
                            break
                        chunks.append(chunk)
        except (httpx2.HTTPError, OSError, TimeoutError) as exc:
            error = self._unreachable(exc)
        if error is not None:
            raise error
        return status, b"".join(chunks)

    def _websocket_request(self, path: str, key: str, protocols: list[str]) -> bytes:
        lines = [
            f"GET {self._target.base_path}{path} HTTP/1.1",
            f"Host: {self._target.authority}",
            "Upgrade: websocket",
            "Connection: Upgrade",
            f"Sec-WebSocket-Key: {key}",
            "Sec-WebSocket-Version: 13",
            f"Origin: {self._target.origin}",
        ]
        if self._token is not None:
            lines.append(f"Authorization: token {self._token}")
        else:
            cookies = self._cookies()
            if cookies:
                lines.append("Cookie: " + "; ".join(f"{name}={value}" for name, value in cookies.items()))
            if "_xsrf" in cookies:
                lines.append(f"X-XSRFToken: {cookies['_xsrf']}")
        if protocols:
            lines.append("Sec-WebSocket-Protocol: " + ", ".join(protocols))
        if any(_HEADER_UNSAFE.search(line) for line in lines):
            raise UpstreamError("the upstream session holds a value that cannot be sent in a header")
        return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")

    def _check_websocket_response(self, head: bytes, key: str, protocols: list[str]) -> str | None:
        status_line, *header_lines = head.decode("latin-1")[:-4].split("\r\n")
        match = _STATUS_LINE.fullmatch(status_line)
        if match is None:
            raise UpstreamError(f"{self._target.authority} did not answer the WebSocket handshake with HTTP")
        if match.group(1) != "101":
            raise UpstreamError(f"{self._target.authority} refused the WebSocket (HTTP {match.group(1)})")
        headers: dict[str, str] = {}
        for line in header_lines:
            name, _, value = line.partition(":")
            headers.setdefault(name.strip().lower(), value.strip())
        accept_ok = hmac.compare_digest(
            headers.get("sec-websocket-accept", "").encode("latin-1"), websocket_accept(key).encode("ascii")
        )
        if (
            headers.get("upgrade", "").lower() != "websocket"
            or "upgrade" not in header_tokens(headers.get("connection", ""))
            or not accept_ok
        ):
            raise UpstreamError(f"{self._target.authority} sent an invalid WebSocket handshake")
        if "sec-websocket-extensions" in headers:
            raise UpstreamError(f"{self._target.authority} selected a WebSocket extension that was not offered")
        protocol = headers.get("sec-websocket-protocol")
        if protocol is not None and protocol not in protocols:
            raise UpstreamError(f"{self._target.authority} selected a WebSocket subprotocol that was not offered")
        return protocol

    async def open_websocket(self, path: str, protocols: list[str]) -> UpstreamWebSocket:
        """Open a WebSocket to *path* (relative to the base path, query included) offering *protocols*.

        The upstream ``101`` response and its ``Sec-WebSocket-Accept`` are verified.
        Raises :class:`UpstreamError`.
        """
        key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
        request = self._websocket_request(path, key, protocols)
        writer: asyncio.StreamWriter | None = None
        try:
            async with asyncio.timeout(self._timeout):
                reader, writer = await asyncio.open_connection(
                    self._target.host,
                    self._target.port,
                    ssl=self._ssl,
                    server_hostname=self._target.host if self._ssl is not None else None,
                    limit=MAX_HEADER_BYTES,
                )
                writer.write(request)
                await writer.drain()
                head = await reader.readuntil(b"\r\n\r\n")
            return UpstreamWebSocket(reader, writer, self._check_websocket_response(head, key, protocols))
        except BaseException as exc:
            if writer is not None:
                writer.close()
            if isinstance(exc, asyncio.IncompleteReadError | asyncio.LimitOverrunError):
                raise UpstreamError(f"{self._target.authority} sent an invalid WebSocket handshake") from None
            if isinstance(exc, OSError | TimeoutError):
                raise self._unreachable(exc) from None
            raise
