"""A deliberately small HTTP/1.1 request parser and response writer for the bridge.

One connection carries one request. The parser accepts only what a browser
``fetch()`` or ``WebSocket`` sends to the bridge and refuses the rest: there is no
keep-alive, no chunked encoding, no header folding, no non-ASCII header bytes and
no repeated header. The request target is never percent-decoded, so the router
matches the bytes the client sent.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import json
import re
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any

MAX_HEADER_BYTES = 16 * 1024
MAX_BODY_BYTES = 64 * 1024

_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# The target is origin-form, printable ASCII, without "#".
_REQUEST_LINE = re.compile(r'([A-Z]{1,16}) (/[!-"$-~]*) HTTP/1\.1')
_TOKEN = r"[!#$%&'*+.^_`|~0-9A-Za-z-]+"
# The value keeps its surrounding whitespace: matching that here as well would backtrack in cubic time.
_HEADER_LINE = re.compile(rf"({_TOKEN}):([\t -~]*)")
_CONTENT_LENGTH = re.compile(r"[0-9]{1,10}")
_SUBPROTOCOL = re.compile(_TOKEN)
_MAX_SUBPROTOCOLS = 8


class ConnectionClosedError(Exception):
    """The peer closed the connection before sending anything."""


class HttpError(Exception):
    """A request the bridge answers with an error status instead of handling."""

    def __init__(self, status: int, code: str, message: str, headers: tuple[tuple[str, str], ...] = ()) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.headers = headers

    def to_response(self) -> Response:
        return json_response(self.status, {"error": self.code, "message": self.message}, self.headers)


@dataclass(frozen=True)
class Request:
    """A parsed request. Header names are lowercase; ``path`` and ``query`` are as sent."""

    method: str
    path: str
    query: str | None
    headers: dict[str, str]
    body: bytes = b""


@dataclass
class Response:
    status: int
    headers: list[tuple[str, str]] = field(default_factory=list)
    body: bytes = b""

    def encode(self) -> bytes:
        """The response on the wire. ``Connection: close`` is always sent."""
        try:
            phrase = HTTPStatus(self.status).phrase
        except ValueError:  # a relayed status outside the standard ones, such as a proxy's 520
            phrase = "Unknown"
        lines = [f"HTTP/1.1 {self.status} {phrase}"]
        headers = [*self.headers, ("Cache-Control", "no-store"), ("X-Content-Type-Options", "nosniff")]
        if self.status != HTTPStatus.NO_CONTENT:
            headers.append(("Content-Length", str(len(self.body))))
        headers.append(("Connection", "close"))
        lines.extend(f"{name}: {value}" for name, value in headers)
        return ("\r\n".join(lines) + "\r\n\r\n").encode("ascii") + self.body


def json_response(status: int, payload: object, headers: tuple[tuple[str, str], ...] = ()) -> Response:
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return Response(status, [("Content-Type", "application/json"), *headers], body)


def _parse_head(head: bytes) -> tuple[str, str, dict[str, str]]:
    try:
        text = head.decode("ascii")
    except UnicodeDecodeError:
        raise HttpError(400, "bad_request", "request head is not ASCII") from None
    request_line, *header_lines = text[:-4].split("\r\n")
    match = _REQUEST_LINE.fullmatch(request_line)
    if match is None:
        raise HttpError(400, "bad_request", "malformed request line")
    headers: dict[str, str] = {}
    for line in header_lines:
        header = _HEADER_LINE.fullmatch(line)
        if header is None:
            raise HttpError(400, "bad_request", "malformed header line")
        name = header.group(1).lower()
        if name in headers:
            raise HttpError(400, "bad_request", "repeated header")
        headers[name] = header.group(2).strip(" \t")
    return match.group(1), match.group(2), headers


def _body_length(method: str, headers: dict[str, str]) -> int:
    if "transfer-encoding" in headers:
        raise HttpError(501, "transfer_encoding_unsupported", "Transfer-Encoding is not supported; send Content-Length")
    raw = headers.get("content-length")
    if raw is None:
        if method == "POST":
            raise HttpError(411, "length_required", "POST requires Content-Length")
        return 0
    if _CONTENT_LENGTH.fullmatch(raw) is None:
        raise HttpError(400, "bad_request", "malformed Content-Length")
    length = int(raw)
    if length > MAX_BODY_BYTES:
        raise HttpError(413, "body_too_large", f"request body is limited to {MAX_BODY_BYTES} bytes")
    if length and method != "POST":
        raise HttpError(400, "bad_request", f"{method} must not carry a body")
    return length


async def read_request(reader: asyncio.StreamReader) -> Request:
    """Read one request from *reader*, whose stream limit must be ``MAX_HEADER_BYTES``.

    Raises :class:`HttpError` for a request that is refused and
    :class:`ConnectionClosedError` when the peer sent nothing.
    """
    try:
        head = await reader.readuntil(b"\r\n\r\n")
    except asyncio.IncompleteReadError as exc:
        if not exc.partial:
            raise ConnectionClosedError from None
        raise HttpError(400, "bad_request", "incomplete request head") from None
    except asyncio.LimitOverrunError:
        raise HttpError(431, "headers_too_large", f"request head is limited to {MAX_HEADER_BYTES} bytes") from None
    if len(head) > MAX_HEADER_BYTES:
        raise HttpError(431, "headers_too_large", f"request head is limited to {MAX_HEADER_BYTES} bytes")
    method, target, headers = _parse_head(head)
    length = _body_length(method, headers)
    try:
        body = await reader.readexactly(length) if length else b""
    except asyncio.IncompleteReadError:
        raise HttpError(400, "bad_request", "request body is shorter than Content-Length") from None
    path, sep, query = target.partition("?")
    return Request(method=method, path=path, query=query if sep else None, headers=headers, body=body)


def parse_json_object(request: Request) -> dict[str, Any]:
    """Return the JSON object in the body of *request* (``Content-Type: application/json`` required)."""
    media_type = request.headers.get("content-type", "").partition(";")[0].strip().lower()
    if media_type != "application/json":
        raise HttpError(415, "unsupported_media_type", "Content-Type must be application/json")
    try:
        payload = json.loads(request.body.decode("utf-8"))
    except (ValueError, RecursionError):
        raise HttpError(400, "bad_request", "body is not valid JSON") from None
    if not isinstance(payload, dict):
        raise HttpError(400, "bad_request", "body must be a JSON object")
    return payload


def header_tokens(value: str) -> list[str]:
    """The lowercase comma-separated tokens of a header value such as ``Connection``."""
    return [token.strip().lower() for token in value.split(",") if token.strip()]


def websocket_accept(key: str) -> str:
    """The ``Sec-WebSocket-Accept`` value for a ``Sec-WebSocket-Key`` (RFC 6455 section 4.2.2)."""
    return base64.b64encode(hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()).decode("ascii")


def validate_websocket_upgrade(request: Request) -> tuple[str, list[str]]:
    """Check the browser's WebSocket handshake; return its key and the subprotocols it offers."""
    headers = request.headers
    if headers.get("upgrade", "").lower() != "websocket" or "upgrade" not in header_tokens(
        headers.get("connection", "")
    ):
        raise HttpError(
            426, "upgrade_required", "this endpoint only accepts WebSocket upgrades", (("Upgrade", "websocket"),)
        )
    if headers.get("sec-websocket-version") != "13":
        raise HttpError(
            426, "unsupported_websocket_version", "Sec-WebSocket-Version must be 13", (("Sec-WebSocket-Version", "13"),)
        )
    key = headers.get("sec-websocket-key", "")
    try:
        valid_key = len(base64.b64decode(key, validate=True)) == 16
    except (binascii.Error, ValueError):
        valid_key = False
    if not valid_key:
        raise HttpError(400, "bad_request", "malformed Sec-WebSocket-Key")
    protocols = [p.strip() for p in headers.get("sec-websocket-protocol", "").split(",") if p.strip()]
    if len(protocols) > _MAX_SUBPROTOCOLS or any(_SUBPROTOCOL.fullmatch(p) is None for p in protocols):
        raise HttpError(400, "bad_request", "malformed Sec-WebSocket-Protocol")
    return key, protocols
