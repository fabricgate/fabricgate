"""HTTP client for FabricGate Registry API."""

from __future__ import annotations

import functools
import hashlib
import io
import ipaddress
import json
import logging
import re
import ssl
import traceback
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic
from typing import TYPE_CHECKING, Any, ParamSpec, Protocol, TypeVar, runtime_checkable
from urllib.parse import quote

import httpcore2  # httpx2's own transport layer, installed with it at the same version
import httpx2
from pydantic import BaseModel, ValidationError

from fabricgate.client._files import replacing
from fabricgate.client.errors import FailureKind
from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
from fabricgate.models.api.requests import PLAYGROUND_SCHEMA, PlaygroundCell
from fabricgate.models.api.responses import (
    ApiKeyCreateResponse,
    ApiKeyListResponse,
    ArtifactUploadResponse,
    ArtifactUploadTicket,
    BatchDeprecateResponse,
    BatchResultItem,
    BatchYankResponse,
    DependenciesResponse,
    DeprecateResponse,
    DesignDetailResponse,
    DesignReadmeResponse,
    DesignStatsResponse,
    LicenseCheckResponse,
    LoginResponse,
    NamespaceListResponse,
    NamespaceResponse,
    NamespaceStatsResponse,
    OAuthTokenResponse,
    PlatformAddResponse,
    PlaygroundCellsResponse,
    PublishResponse,
    QuotaResponse,
    SearchResponse,
    ShellResponse,
    VersionDetailResponse,
    VersionDiffResponse,
    VersionStatsResponse,
    WebhookCreateResponse,
    WebhookDeliveriesResponse,
    WebhookListResponse,
    WebhookTestResponse,
    YankResponse,
)


class RegistryError(Exception):
    """Raised when the registry returns an error response."""

    error: ErrorResponse | None
    retry_after: str | None = None
    """Raw ``Retry-After`` header of the response, if any (seconds or HTTP-date)."""

    def __init__(self, status_code: int, error: ErrorResponse, retry_after: str | None = None) -> None:
        self.status_code = status_code
        self.error = error
        self.retry_after = retry_after
        super().__init__(f"[{status_code}] {error.error.code}: {error.error.message}")

    @property
    def kind(self) -> FailureKind:
        """Semantic failure kind for this error (ADR-008, command-agnostic).

        Distilled from HTTP status + wire error code. Single source of truth;
        the SDK and CLI read this rather than re-deriving classification.
        """
        error_code = self.error.error.code if self.error else ""
        if self.status_code in (401, 403):
            return FailureKind.PERMISSION
        if self.status_code == 404:
            return FailureKind.NOT_FOUND
        # The registry sends SHELL_NOT_FOUND with 422.
        if self.status_code in (409, 422) and error_code == "SHELL_NOT_FOUND":
            return FailureKind.SHELL_NOT_FOUND
        if self.status_code == 409:
            if error_code == "DEPENDENCY_UNRESOLVABLE":
                return FailureKind.UNRESOLVABLE
            return FailureKind.INVALID
        if self.status_code in (400, 413, 415, 422, 429):
            return FailureKind.INVALID
        if self.status_code >= 500:
            return FailureKind.INFRA
        return FailureKind.GENERIC


class NetworkError(RegistryError):
    """Raised when a transport-layer failure prevents reaching the registry.

    Wraps an ``httpx2`` transport error (connection refused, DNS failure,
    timeout) so callers only ever handle the :class:`RegistryError` hierarchy
    and ``httpx2`` stays confined to this client layer.  Carries no HTTP status
    (``status_code = 0``, ``error = None``); its ``kind`` is ``FailureKind.INFRA``.
    """

    def __init__(self, message: str) -> None:
        self.status_code = 0
        self.error = None
        Exception.__init__(self, message)

    @property
    def kind(self) -> FailureKind:
        # Transport failure has no HTTP status (status_code == 0); classify
        # directly rather than falling through the base classifier to GENERIC.
        return FailureKind.INFRA


class InvalidRegistryURLError(RegistryError):
    """Raised when the registry URL (``--registry`` / ``FG_REGISTRY`` / config) cannot be used.

    Either it is not a URL, or it is plain ``http://`` to another host while a token would be sent, or a proxy
    setting (``HTTP_PROXY``, ``HTTPS_PROXY``, ``ALL_PROXY`` or the system's) cannot be used to reach it.

    It is invalid configuration, not a transport failure: ``kind`` is ``FailureKind.INVALID``.
    """

    def __init__(self, message: str) -> None:
        self.status_code = 0
        self.error = None
        Exception.__init__(self, message)

    @property
    def kind(self) -> FailureKind:
        return FailureKind.INVALID


class InvalidTokenError(RegistryError):
    """Raised when the token cannot be sent: it has characters that are not ASCII, which httpx2 cannot put in a header.

    It is invalid configuration, not a transport failure: ``kind`` is ``FailureKind.INVALID``. The message does not
    quote the token.
    """

    def __init__(self, message: str) -> None:
        self.status_code = 0
        self.error = None
        Exception.__init__(self, message)

    @property
    def kind(self) -> FailureKind:
        return FailureKind.INVALID


class IncompatibleResponseError(RegistryError):
    """Raised when the registry answers with JSON that this client's models do not accept.

    The registry is reachable and speaks JSON, but in a shape this client does not know
    (typically a newer registry): ``kind`` is ``FailureKind.INVALID``, not a transport failure.
    """

    def __init__(self, message: str) -> None:
        self.status_code = 0
        self.error = None
        Exception.__init__(self, message)

    @property
    def kind(self) -> FailureKind:
        return FailureKind.INVALID


class ResponseTooLargeError(RegistryError):
    """Raised when a download is larger than :data:`MAX_DOWNLOAD_BYTES`.

    A limit, not a transport failure: ``kind`` is ``FailureKind.INVALID``.
    """

    def __init__(self, message: str) -> None:
        self.status_code = 0
        self.error = None
        Exception.__init__(self, message)

    @property
    def kind(self) -> FailureKind:
        return FailureKind.INVALID


MAX_DOWNLOAD_BYTES = 512 * 1024 * 1024
"""Largest artifact a download accepts: the registry's default limit for an external artifact URL."""

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
"""Largest JSON or Platform Manifest response the client reads.

A generous bound on reading either. The specs limit a Platform Manifest to 16 KiB on upload
(docs/specs/client-behavior.md §3.3) and set no size for a JSON response; the largest bounded field
in one is the 1 MB README in a version or design detail, which stays under this limit even with
every character escaped.
"""

_MAX_ERROR_BODY_BYTES = 64 * 1024
"""How much of an error response the client reads; a longer body is not an error envelope."""

_STORAGE_ERROR_CODE = re.compile(rb"(?:\xef\xbb\xbf)?(?:<\?xml[^>]*>)?\s*<Error>\s*<Code>([A-Za-z0-9]{1,64})</Code>")
"""The error code in storage's XML answer to an upload (S3's ``<Code>``), the only part of that answer shown.

Matched from the start of the answer: only a ``<Code>`` that is the first element in the root ``<Error>`` counts, not
one in a comment, a CDATA section or another element, which can quote the request.
"""

RESPONSE_READ_SECONDS = 120.0
"""How long the client waits for and reads a JSON response, Platform Manifest or error body, or storage's answer to
an artifact upload, before it gives up (a NetworkError).

Counted from when it starts waiting for the response, so the response headers count too (see :class:`_Deadline`);
the ``timeout`` of :class:`RegistryClient` still bounds each read.
"""

DOWNLOAD_GRACE_SECONDS = 60.0
MIN_DOWNLOAD_RATE = 8 * 1024
"""Bytes per second an artifact download must average: it is given up (a NetworkError) after
:data:`DOWNLOAD_GRACE_SECONDS` plus its Content-Length (or :data:`MAX_DOWNLOAD_BYTES`) at this rate.

Counted like :data:`RESPONSE_READ_SECONDS`, across redirects: the response headers must all arrive within
:data:`DOWNLOAD_GRACE_SECONDS`."""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _plain_http_refused(url: httpx2.URL) -> InvalidRegistryURLError | None:
    """The error for sending credentials to *url* over plain http, which is allowed only for the local machine."""
    if url.scheme == "http" and not _is_loopback(url.host):
        return InvalidRegistryURLError(
            f"Refusing to send credentials over plain http to {url.host}. "
            "Use an https:// registry URL (plain http is allowed only for localhost)."
        )
    return None


def _incompatible_response(resp: httpx2.Response, expected: str, detail: str) -> IncompatibleResponseError:
    return IncompatibleResponseError(
        f"The registry's response (HTTP {resp.status_code}, {len(resp.content)} bytes) "
        f"does not match {expected}: {detail}. Is fabricgate up to date?"
    )


def _check_batch_results(what: str, sent: list[str], results: list[BatchResultItem]) -> None:
    """Raise unless *results* names each version in *sent* exactly once, in any order (#328)."""
    got = Counter(item.version for item in results)
    if got == Counter(sent):
        return
    problems = [
        f"{label}: {', '.join(versions)}"
        for label, versions in (
            ("missing", [v for v in sent if v not in got]),
            ("not sent", [v for v in got if v not in sent]),
            ("listed more than once", [v for v, n in got.items() if n > 1]),
        )
        if versions
    ]
    raise IncompatibleResponseError(
        f"The registry's {what} response does not list each version sent exactly once "
        f"({'; '.join(problems) or f'{len(results)} results for {len(sent)} versions'}). "
        "The request may have been applied: check the state of each version before retrying."
    )


def _unexpected_response(resp: httpx2.Response, expected: str) -> NetworkError:
    """The error for a response that is not the API's: a proxy, captive portal or SSO page answered."""
    content_type = resp.headers.get("Content-Type", "no content type")
    return NetworkError(
        f"Unexpected response from the registry (HTTP {resp.status_code}, {content_type}, "
        f"{len(resp.content)} bytes), not {expected}. "
        "Check the registry URL; a proxy or login page may be answering."
    )


class _Deadline:
    """One request's time limit: *seconds* of waiting for and reading the response, the headers included.

    The clock starts on the first read off the connection and stands still while the client connects or sends
    (a publish can be large), also through a proxy and across redirects; without a connection (a mock transport)
    it starts at the body.
    """

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self._start: float | None = None

    def left(self) -> float:
        """Seconds left, negative once passed; the first call starts the clock."""
        if self._start is None:
            self._start = monotonic()
        return self._start + self.seconds - monotonic()

    def message(self) -> str:
        return f"the response took longer than {self.seconds:.0f} seconds"

    @contextmanager
    def paused(self) -> Iterator[None]:
        """Leave the time spent in the block out of the deadline."""
        began = monotonic()
        try:
            yield
        finally:
            if self._start is not None:
                self._start += monotonic() - began


_deadline: ContextVar[_Deadline | None] = ContextVar("fabricgate_request_deadline", default=None)


def _not_counted() -> AbstractContextManager[None]:
    """Leave connecting or sending, in the block, out of the current request's :class:`_Deadline`."""
    deadline = _deadline.get()
    return nullcontext() if deadline is None else deadline.paused()


@contextmanager
def _within(seconds: float) -> Iterator[None]:
    """Hold the requests this thread sends in the block to one :class:`_Deadline` of *seconds*."""
    token = _deadline.set(_Deadline(seconds))
    try:
        yield
    finally:
        _deadline.reset(token)


class _DeadlineStream(httpcore2.NetworkStream):
    """A connection whose reads stop at the current request's :class:`_Deadline`, the response headers' too.

    httpcore2 reads the headers in a loop with the read timeout for each read, and has no limit on the whole.
    """

    def __init__(self, stream: httpcore2.NetworkStream) -> None:
        self._stream = stream

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        deadline = _deadline.get()
        if deadline is None:
            return self._stream.read(max_bytes, timeout)
        left = deadline.left()
        if left > 0 and timeout is not None and timeout < left:
            return self._stream.read(max_bytes, timeout)
        if left > 0:
            try:
                return self._stream.read(max_bytes, left)
            except httpcore2.ReadTimeout:
                pass
        # Outside the except: a read cut short by the deadline is reported as the deadline.
        raise httpcore2.ReadTimeout(deadline.message())

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        with _not_counted():
            self._stream.write(buffer, timeout)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self, ssl_context: ssl.SSLContext, server_hostname: str | None = None, timeout: float | None = None
    ) -> httpcore2.NetworkStream:
        with _not_counted():
            return _DeadlineStream(self._stream.start_tls(ssl_context, server_hostname, timeout))

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _DeadlineBackend(httpcore2.NetworkBackend):
    """Opens :class:`_DeadlineStream` connections through *backend*."""

    def __init__(self, backend: httpcore2.NetworkBackend) -> None:
        self._backend = backend

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> httpcore2.NetworkStream:
        with _not_counted():
            return _DeadlineStream(self._backend.connect_tcp(host, port, timeout, local_address, socket_options))

    def connect_unix_socket(
        self, path: str, timeout: float | None = None, socket_options: Iterable[Any] | None = None
    ) -> httpcore2.NetworkStream:
        with _not_counted():
            return _DeadlineStream(self._backend.connect_unix_socket(path, timeout, socket_options))

    def sleep(self, seconds: float) -> None:
        self._backend.sleep(seconds)


def _hold_to_deadline(client: httpx2.Client) -> httpx2.Client:
    """Open *client*'s connections through :class:`_DeadlineBackend`: the backend of each pool it built, the proxies'.

    A transport= of our own would turn off the proxies from the environment; without the private attributes, the
    body deadline alone remains.
    """
    for transport in (getattr(client, "_transport", None), *getattr(client, "_mounts", {}).values()):
        pool: Any = getattr(transport, "_pool", None)
        if isinstance(getattr(pool, "_network_backend", None), httpcore2.NetworkBackend):
            pool._network_backend = _DeadlineBackend(pool._network_backend)
    return client


def _storage_client(timeout: float) -> httpx2.Client:
    """A client for an artifact upload, held to the deadline like RegistryClient's but without its headers (the token).

    No write deadline: a 256MB artifact on a slow uplink takes far longer than *timeout*, and the upload is a single
    PUT that cannot be resumed if it is cut off.
    """
    return _hold_to_deadline(httpx2.Client(timeout=httpx2.Timeout(timeout, write=None)))


_presigned: ContextVar[bool] = ContextVar("fabricgate_presigned_urls", default=False)


class _PresignedURLFilter(logging.Filter):
    """Cuts the URLs in httpx2's records down to scheme, host and path inside :func:`_presigned_urls`.

    httpx2 logs each request's URL at INFO, and a presigned URL carries its signature in the query. Records of other
    requests, the caller's own included, pass as they are.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        if _presigned.get() and isinstance(record.args, tuple):
            record.args = tuple(
                arg.copy_with(userinfo=b"", query=None, fragment=None) if isinstance(arg, httpx2.URL) else arg
                for arg in record.args
            )
        return True


_PRESIGNED_URL_FILTER = _PresignedURLFilter()

_HTTPCORE_LOGGERS = (
    "httpcore2",
    "httpcore2.http11",
    "httpcore2.http2",
    "httpcore2.connection",
    "httpcore2.proxy",
    "httpcore2.socks",
)


class _PresignedCoreFilter(logging.Filter):
    """Drops httpcore2's trace records inside :func:`_presigned_urls`.

    At DEBUG, httpcore2 logs response headers (including a redirect's ``Location``, which carries the presigned URL)
    and exceptions already formatted into the message. Records of other requests pass as they are.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        return not _presigned.get()


_PRESIGNED_CORE_FILTER = _PresignedCoreFilter()


@contextmanager
def _presigned_urls() -> Iterator[None]:
    """Keep presigned URLs in the block out of httpx2's and httpcore2's logs."""
    logging.getLogger("httpx2").addFilter(_PRESIGNED_URL_FILTER)  # on first use, not at import; again is a no-op
    for name in _HTTPCORE_LOGGERS:
        logging.getLogger(name).addFilter(_PRESIGNED_CORE_FILTER)
    token = _presigned.set(True)
    try:
        yield
    finally:
        _presigned.reset(token)


_unlogged: ContextVar[bool] = ContextVar("fabricgate_unlogged_requests", default=False)


class _UnloggedFilter(logging.Filter):
    """Drops httpx2's and httpcore2's records inside :func:`_unlogged_requests`."""

    def filter(self, record: logging.LogRecord) -> bool:
        return not _unlogged.get()


_UNLOGGED_FILTER = _UnloggedFilter()


@contextmanager
def _unlogged_requests() -> Iterator[None]:
    """Keep the requests in the block out of httpx2's and httpcore2's logs, whatever the server answers.

    For a request whose body is a secret: the status line (httpx2's INFO record) and the response headers (httpcore2's
    DEBUG trace) come from the server and could echo it.
    """
    for name in ("httpx2", *_HTTPCORE_LOGGERS):
        logging.getLogger(name).addFilter(_UNLOGGED_FILTER)  # on first use, not at import; again is a no-op
    token = _unlogged.set(True)
    try:
        yield
    finally:
        _unlogged.reset(token)


class _ReadDeadline(httpx2.SyncByteStream):
    """A response body that fails as a read timeout once its request's :class:`_Deadline` has passed.

    Checked on every chunk off the wire, so also when the chunks decode to nothing (empty compressed blocks).
    """

    def __init__(self, stream: httpx2.SyncByteStream, deadline: _Deadline) -> None:
        self._stream = stream
        self._deadline = deadline

    def __iter__(self) -> Iterator[bytes]:
        self._deadline.left()  # starts the clock if nothing was read off a connection yet
        for chunk in self._stream:
            if self._deadline.left() < 0:
                raise httpx2.ReadTimeout(self._deadline.message())
            yield chunk

    def close(self) -> None:
        self._stream.close()


def _read_within(resp: httpx2.Response, seconds: float) -> None:
    """Make reading streamed *resp*'s body fail as a read timeout once its request has taken *seconds*.

    Counted as :class:`_Deadline` does inside :func:`_within`, else from the start of the body.
    """
    assert isinstance(resp.stream, httpx2.SyncByteStream)  # the client is synchronous
    deadline = _deadline.get() or _Deadline(seconds)
    deadline.seconds = seconds
    resp.stream = _ReadDeadline(resp.stream, deadline)


def _read_prefix(resp: httpx2.Response, limit: int) -> bytes:
    """Read streamed *resp*'s body until it is longer than *limit*; a longer result means it was cut off.

    Decoded bytes are counted, so a small compressed body cannot expand past the limit. Reading takes at most
    :data:`RESPONSE_READ_SECONDS`.
    """
    _read_within(resp, RESPONSE_READ_SECONDS)
    body = bytearray()
    for chunk in resp.iter_bytes():
        body += chunk
        if len(body) > limit:
            break
    return bytes(body)


def _with_body(resp: httpx2.Response, body: bytes) -> httpx2.Response:
    """A read response with streamed *resp*'s status and headers and the already decoded *body*."""
    headers = [
        (k, v)
        for k, v in resp.headers.multi_items()
        if k.lower() not in ("content-encoding", "content-length", "transfer-encoding")
    ]
    return httpx2.Response(
        resp.status_code, headers=headers, content=body, request=resp.request, extensions=resp.extensions
    )


def _read_error(resp: httpx2.Response) -> httpx2.Response:
    """Read streamed error *resp* for :func:`_raise_for_status`; a body past the limit is dropped, not parsed."""
    body = _read_prefix(resp, _MAX_ERROR_BODY_BYTES)
    # A cut-off prefix can still be valid JSON (an envelope followed by whitespace).
    return _with_body(resp, body if len(body) <= _MAX_ERROR_BODY_BYTES else b"")


_Model = TypeVar("_Model", bound=BaseModel)


def _json(resp: httpx2.Response, expected: str) -> Any:
    """*resp*'s JSON body; a body that is not JSON comes from something in front of the registry (exit 4).

    So is a body nested too deeply for json (a RecursionError). The error is raised outside the ``except``:
    the decode error keeps the whole body (``doc``, or ``object`` for bytes that are not UTF-8), which can
    carry a token, so it is neither the cause nor the context.
    """
    try:
        return json.loads(resp.content)
    except (ValueError, RecursionError):
        pass
    raise _unexpected_response(resp, expected)


def _parse(model: type[_Model], resp: httpx2.Response) -> _Model:
    """Validate *resp*'s JSON body as *model*.

    A body that is not JSON comes from something in front of the registry (exit 4); JSON
    that *model* rejects is a registry this client does not understand (exit 3). That one is
    reported by the field and the error type alone, raised outside the ``except``: pydantic's
    error and its message can quote the body, which can carry a token.
    """
    _json(resp, f"the expected {model.__name__}")
    try:
        return model.model_validate_json(resp.content)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_context=False, include_input=False)[0]
    where = ".".join(str(part) for part in first["loc"]) or "body"
    raise _incompatible_response(resp, f"the expected {model.__name__}", f"{where}: {first['type']}")


def _seg(value: str | int) -> str:
    """Percent-encode one URL path segment.

    ``quote`` leaves ``.`` and ``..`` as they are and httpx2 removes them as dot
    segments, so they would move the request to another route; reject them.
    """
    text = str(value)
    if text in ("", ".", ".."):
        raise ValueError(f"Invalid URL path segment: {text!r}")
    return quote(text, safe="")


def _oauth_error_response(resp: httpx2.Response) -> ErrorResponse | None:
    """Map a raw OAuth error body (RFC 6749 §5.2) onto the registry error envelope.

    ``{"error": "authorization_pending"}`` becomes code ``AUTHORIZATION_PENDING``,
    so a proxy that does not wrap OAuth errors cannot stall the device-flow poll.
    """
    try:
        body = resp.json()
    except (ValueError, RecursionError):  # not JSON, or nested too deeply for json
        return None
    if not isinstance(body, dict) or not isinstance(body.get("error"), str):
        return None
    description = body.get("error_description")
    return ErrorResponse(
        error=ErrorDetail(
            code=body["error"].upper(),
            message=description if isinstance(description, str) and description else body["error"],
        )
    )


def _raise_for_status(resp: httpx2.Response) -> None:
    """Raise :class:`RegistryError` for a 4xx / 5xx response (its body must be read).

    A redirect is not followed: the API does not redirect, so a 3xx comes from something
    in front of it (an SSO or captive portal sending the client to a login page).
    """
    if 300 <= resp.status_code < 400:
        location = resp.headers.get("Location", "no location")
        raise NetworkError(
            f"Unexpected redirect from the registry (HTTP {resp.status_code} to {location}). "
            "Check the registry URL; a proxy or login page may be answering."
        )
    if resp.status_code < 400:
        return
    err: ErrorResponse | None
    try:
        err = ErrorResponse.model_validate_json(resp.content)
    except Exception:
        err = None
    if err is None:
        # Outside the except, so nothing it raises chains pydantic's error, which quotes the body.
        err = _oauth_error_response(resp)
    if err is None:
        # A proxy or CDN page (HTML / plain text): keep the status so 401 / 404 / 429
        # are classified as such instead of collapsing into a network error.
        err = ErrorResponse(
            error=ErrorDetail(code=f"HTTP_{resp.status_code}", message=resp.reason_phrase or "HTTP error")
        )
    raise RegistryError(resp.status_code, err, retry_after=resp.headers.get("Retry-After"))


_PLAIN_ERRORS = (
    httpx2.TimeoutException,
    httpx2.NetworkError,
    httpx2.ProxyError,
    httpx2.UnsupportedProtocol,
    httpx2.DecodingError,
    OSError,
)
"""Errors whose text comes from the OS, TLS, a proxy's status line or this client, never from a header or URL."""


def _network_error(exc: httpx2.HTTPError | OSError, doing: str = "") -> NetworkError:
    """The NetworkError for transport failure *exc*: its type, the host and, if it is one of _PLAIN_ERRORS, its text.

    Raise it outside the ``except``, ``from None``: *exc*'s ``request`` holds the token (``Authorization``) or a
    presigned upload URL, so *exc* must be neither the cause nor the context.
    """
    try:
        request = getattr(exc, "request", None)
    except RuntimeError:  # an httpx2 error with no request attached
        request = None
    # raw_host, not host: decoding an xn-- label can fail, and a failure here would chain *exc* as the context.
    where = f" ({request.url.raw_host.decode('ascii', 'replace')})" if isinstance(request, httpx2.Request) else ""
    if isinstance(exc, _PLAIN_ERRORS):
        detail = str(exc)
    elif isinstance(exc, httpx2.LocalProtocolError):  # h11 quotes the header, which may be the token
        detail = "a request header has an invalid value, such as a token with whitespace or a newline"
    elif isinstance(exc, httpx2.RemoteProtocolError):  # h11 can quote what the server sent
        detail = "the connection closed early, or the response is not HTTP"
    else:
        detail = ""
    message = f"Network error{doing}: {type(exc).__name__}{where}"
    return NetworkError(f"{message}: {detail}" if detail else message)


def _unusable_url(base_url: str, exc: Exception) -> InvalidRegistryURLError:
    """The error for an ``httpx2.Client()`` that refused *base_url* or a proxy setting with *exc*.

    httpx2 parses the registry URL first. A proxy URL can carry a password, and httpx2's text quotes a part of the
    URL, so the message for a proxy quotes neither.
    """
    try:
        httpx2.URL(base_url)
    except (httpx2.InvalidURL, ValueError):
        return InvalidRegistryURLError(f"Invalid registry URL {base_url!r}: {exc}")
    if isinstance(exc, ImportError):
        return _proxy_settings_error("a SOCKS proxy needs the socksio package, which is not installed")
    return _proxy_settings_error(
        "a proxy URL is not a valid http, https, socks5 or socks5h URL "
        "(percent-encode special characters in its user name or password)"
    )


def _proxy_settings_error(detail: str) -> InvalidRegistryURLError:
    """The error for a proxy setting that cannot be used. It names the settings and quotes no part of a proxy URL."""
    return InvalidRegistryURLError(
        f"Cannot use the proxy settings: {detail}. Check HTTP_PROXY, HTTPS_PROXY and ALL_PROXY, also in lowercase, "
        "or the system's proxy settings if none of them is set."
    )


def _idna_encodes(url: httpx2.URL) -> bool:
    """Whether *url*'s host passes the IDNA encoding the socket layer applies when connecting."""
    try:
        url.raw_host.decode("ascii").encode("idna")
    except UnicodeError:
        return False
    return True


def _raised_resolving_a_host(exc: BaseException) -> bool:
    """Whether *exc* came from ``socket.getaddrinfo``, which encodes the host name with IDNA when connecting.

    Not from the type or the text: Python 3.11, 3.12 and 3.13 each raise a different one for the same host.
    """
    return any(
        frame.f_code.co_name == "getaddrinfo" and frame.f_globals.get("__name__") == "socket"
        for frame, _ in traceback.walk_tb(exc.__traceback__)
    )


_P = ParamSpec("_P")
_T = TypeVar("_T")


def _transport_errors(method: Callable[_P, _T]) -> Callable[_P, _T]:
    """Make *method* raise httpx2's errors as RegistryErrors, so httpx2 stays confined to this layer.

    A transport failure (connect, DNS, timeout, a cut-off response) becomes a NetworkError (``FailureKind.INFRA``).
    Error responses, with or without a parseable body, raise RegistryError and pass through.
    """

    @functools.wraps(method)
    def wrapper(*args: _P.args, **kwargs: _P.kwargs) -> _T:
        try:
            return method(*args, **kwargs)
        except (httpx2.InvalidURL, UnicodeError) as exc:
            # A host IDNA cannot encode fails only when connecting, in getaddrinfo: if not the registry's host,
            # then a proxy's. Other UnicodeErrors (a file name with a lone surrogate, the progress callback) stay below.
            client = args[0] if args else None
            if (
                isinstance(exc, UnicodeError)
                and _raised_resolving_a_host(exc)
                and isinstance(client, RegistryClient)
                and _idna_encodes(client._client.base_url)
            ):
                failure: RegistryError = _proxy_settings_error(
                    "a proxy host name cannot be encoded with IDNA, such as one with an empty label "
                    "or a label longer than 63 characters"
                )
            else:
                failure = InvalidRegistryURLError(f"Invalid registry URL: {exc}")
        except httpx2.HTTPError as exc:
            failure = _network_error(exc)
        raise failure from None

    return wrapper


def _platform_part(field_name: str) -> list[str]:
    """Split a ``platform:{pid}:...`` part name after the platform ID into the kind and the file name.

    Returns ``["manifest"]``, ``[kind, filename]``, or ``[]`` for a part that is not
    ``platform:``. Parts are classified by this kind, never by the name's suffix or a
    substring: the file name may itself be ``manifest`` or contain ``:artifact-url:``.
    Platform IDs never contain ":".
    """
    if not field_name.startswith("platform:"):
        return []
    return field_name.split(":", 3)[2:]


def _part_content_type(field_name: str) -> str:
    """Return the appropriate MIME type for a multipart field."""
    if field_name == "readme":
        return "text/markdown"
    # A bare "manifest" is the Add Platform request's manifest part.
    if field_name in ("index", "manifest") or _platform_part(field_name) == ["manifest"]:
        return "application/x-yaml"
    return "application/octet-stream"


def _artifact_chunks(
    resp: httpx2.Response, filename: str, on_progress: Callable[[int, int | None], None] | None
) -> Iterator[bytes]:
    """The decoded body of artifact response *resp*, held to :data:`MAX_DOWNLOAD_BYTES` and a minimum rate.

    *on_progress* is called before the first chunk and each time the caller is done with one.
    """
    too_large = ResponseTooLargeError(f"{filename} is larger than {MAX_DOWNLOAD_BYTES} bytes; refusing to download it.")
    length = resp.headers.get("Content-Length")
    total = int(length) if length is not None and length.isdigit() else None
    if total is not None and total > MAX_DOWNLOAD_BYTES:
        raise too_large
    expected = MAX_DOWNLOAD_BYTES if total is None else total
    _read_within(resp, DOWNLOAD_GRACE_SECONDS + expected / MIN_DOWNLOAD_RATE)
    if on_progress is not None:
        on_progress(0, total)
    size = 0
    for chunk in resp.iter_bytes():
        # Decoded bytes are counted, so a small compressed body cannot expand past the limit.
        size += len(chunk)
        if size > MAX_DOWNLOAD_BYTES:
            raise too_large
        yield chunk
        if on_progress is not None:
            # Bytes on the wire, which is what Content-Length counts (also when compressed).
            on_progress(resp.num_bytes_downloaded, total)
    if on_progress is not None:
        # The last chunk on the wire can decode to nothing (a gzip trailer), so report the end once more.
        on_progress(resp.num_bytes_downloaded, total)


class RegistryClient:
    """Synchronous HTTP client for the FabricGate Registry API."""

    def __init__(
        self,
        base_url: str = "https://registry.fabricgate.dev/api/v1",
        token: str | None = None,
        timeout: float = 30.0,
        *,
        credentials: bool = False,
    ) -> None:
        if token and not token.isascii():
            # httpx2 encodes headers as ASCII, and its UnicodeEncodeError holds the whole header, token included.
            raise InvalidTokenError(
                "The token contains characters that are not ASCII, so it cannot be sent. "
                "Check where it comes from: the token passed in, FABRICGATE_TOKEN or the stored credentials."
            )
        headers: dict[str, str] = {}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        self._timeout = timeout
        try:
            self._client = httpx2.Client(
                base_url=base_url,
                headers=headers,
                timeout=timeout,
            )
        except OSError as exc:
            # The SSL context is built here, so an SSL_CERT_FILE that does not exist
            # fails before any request; report it like other transport failures.
            failure: RegistryError | None = _network_error(exc)
        except (httpx2.InvalidURL, ValueError, ImportError) as exc:
            # A typo in the port or a host that cannot be encoded as IDNA is invalid configuration, in the registry
            # URL or in a proxy URL httpx2 reads from the environment here.
            failure = _unusable_url(base_url, exc)
        else:
            failure = None
        if failure is not None:
            raise failure from None
        url = self._client.base_url
        if url.scheme not in ("http", "https"):
            # httpx2 also speaks ws (plain http) and wss, which the http/https checks below would miss.
            self._client.close()
            raise InvalidRegistryURLError(
                f"Invalid registry URL: unsupported scheme {url.scheme!r}. Use an https:// registry URL."
            )
        # credentials=True: no token is sent yet, but one is received (the login device flow).
        refused = _plain_http_refused(url) if token or credentials else None
        if refused is not None:
            self._client.close()
            raise refused
        _hold_to_deadline(self._client)

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> RegistryClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    # ---- helpers ----

    @_transport_errors
    def _request(self, method: str, path: str, **kwargs: Any) -> httpx2.Response:
        """Send a request and read its body with a bound: :data:`MAX_RESPONSE_BYTES`, or an error's prefix."""
        with _within(RESPONSE_READ_SECONDS), self._client.stream(method, path, **kwargs) as resp:
            if not resp.is_success:
                _raise_for_status(_read_error(resp))
            body = _read_prefix(resp, MAX_RESPONSE_BYTES)
            if len(body) > MAX_RESPONSE_BYTES:
                # A registry sends nothing this large: a wrong --registry or a broken server is answering.
                raise NetworkError(
                    f"The registry's response to {method} {path} is larger than {MAX_RESPONSE_BYTES} bytes; "
                    "refusing to read it. Check the registry URL."
                )
            return _with_body(resp, body)

    # ---- Discovery ----

    def search_designs(
        self,
        q: str | None = None,
        platform: str | None = None,
        board: str | None = None,
        device_family: str | None = None,
        runtime: str | None = None,
        tag: str | None = None,
        page: int = 1,
        per_page: int = 20,
        namespace: str | None = None,
    ) -> SearchResponse:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if namespace:
            params["namespace"] = namespace
        if q:
            params["q"] = q
        if platform:
            params["platform"] = platform
        if board:
            params["board"] = board
        if device_family:
            params["device_family"] = device_family
        if runtime:
            params["runtime"] = runtime
        if tag:
            params["tag"] = tag
        resp = self._request("GET", "/designs", params=params)
        return _parse(SearchResponse, resp)

    def get_design(self, namespace: str, design: str) -> DesignDetailResponse:
        resp = self._request("GET", f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}")
        return _parse(DesignDetailResponse, resp)

    def get_version(
        self,
        namespace: str,
        design: str,
        version: str,
    ) -> VersionDetailResponse:
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}",
        )
        return _parse(VersionDetailResponse, resp)

    def get_platform_manifest_bytes(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
    ) -> bytes:
        """Download a Platform Manifest as raw bytes."""
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/platforms/{_seg(board_id)}/{_seg(runtime)}",
        )
        return resp.content

    @_transport_errors
    def download_artifact(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        filename: str,
        *,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> bytes:
        """Download an artifact file (follows redirects, but not from https to plain http).

        The whole artifact is held in memory; :meth:`download_artifact_to_file` does not.
        A body larger than :data:`MAX_DOWNLOAD_BYTES` raises :class:`ResponseTooLargeError`.

        *on_progress* is called with ``(bytes_received, total_bytes)`` before the
        body arrives and after each chunk; *total_bytes* is the Content-Length, or
        ``None`` when the response has none.
        """
        # BytesIO, not a list or a bytearray: getvalue() hands over its buffer, so there is never a second copy.
        body = io.BytesIO()
        with self._artifact_response(namespace, design, version, board_id, runtime, filename) as resp:
            for chunk in _artifact_chunks(resp, filename, on_progress):
                body.write(chunk)
        return body.getvalue()

    @_transport_errors
    def download_artifact_to_file(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        filename: str,
        dest: Path,
        *,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> tuple[int, str]:
        """Download an artifact into *dest* without holding it in memory; return its size and SHA-256 (hex).

        The same checks, limits and *on_progress* calls as :meth:`download_artifact`. The body goes to a temporary
        file in *dest*'s directory, which must exist, and replaces *dest* only once it is complete; on any error the
        temporary file is removed. The digest is returned, not checked. A file system error is an ``OSError``.
        """
        digest = hashlib.sha256()
        size = 0
        with (
            self._artifact_response(namespace, design, version, board_id, runtime, filename) as resp,
            replacing(dest) as f,
        ):
            for chunk in _artifact_chunks(resp, filename, on_progress):
                f.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        return size, digest.hexdigest()

    @contextmanager
    def _artifact_response(
        self, namespace: str, design: str, version: str, board_id: str, runtime: str, filename: str
    ) -> Iterator[httpx2.Response]:
        """The successful response to an artifact download, redirects followed, its body not yet read.

        Read the body with :func:`_artifact_chunks` inside the block, which holds the download's deadline.
        """
        path = (
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}"
            f"/platforms/{_seg(board_id)}/{_seg(runtime)}/artifacts/{_seg(filename)}"
        )
        # One deadline across the redirects: the response headers within the grace, the body by its length.
        with _within(DOWNLOAD_GRACE_SECONDS):
            # The registry may answer with a 3xx whose Location is a presigned URL, which httpcore2 logs at DEBUG.
            with _presigned_urls():
                resp = self._client.send(self._client.build_request("GET", path), stream=True, follow_redirects=False)
            try:
                # Redirects are followed by hand so a hop from https to plain http is refused before it is
                # requested; next_request already drops the Authorization header for another origin.
                for _ in range(self._client.max_redirects):
                    failure: NetworkError | None = None
                    try:
                        next_request = resp.next_request
                        if next_request is None:
                            break
                        if resp.url.scheme == "https" and next_request.url.scheme != "https":
                            # The host only: the URL may carry a presigned signature.
                            raise NetworkError(
                                f"Refusing a redirect from https to plain http ({next_request.url.host}) "
                                f"while downloading {filename}."
                            )
                        resp.close()
                        # Only the send: on_progress, the caller's code, runs later in this thread.
                        with _presigned_urls():
                            resp = self._client.send(next_request, stream=True, follow_redirects=False)
                    except (httpx2.InvalidURL, UnicodeError):
                        # A host IDNA cannot encode fails only when connecting, as a UnicodeError; the bad URL
                        # came from the redirect Location, not the user's registry URL.
                        # Not quoted: httpx2's text can quote a part of the URL, which carries a presigned signature.
                        failure = NetworkError(
                            f"Refusing to download {filename}: the registry redirected to a URL that is not valid."
                        )
                    if failure is not None:
                        raise failure from None
                if 300 <= resp.status_code < 400:
                    # A 3xx left here (no usable Location, or too many hops) is an error, never an empty artifact.
                    # Not via _raise_for_status: it quotes Location, which here carries a presigned signature.
                    raise NetworkError(
                        f"Unexpected redirect from {resp.url.host} (HTTP {resp.status_code}) "
                        f"while downloading {filename}. A proxy or login page may be answering."
                    )
                if not resp.is_success:
                    # Only the error envelope is parsed: read a bounded prefix, never an endless body.
                    _raise_for_status(_read_error(resp))
                yield resp
            finally:
                resp.close()

    # ---- Auth ----

    def device_authorization(self) -> dict[str, Any]:
        resp = self._request("POST", "/oauth/device_authorization")
        result = _json(resp, "a device authorization response")
        required = ("device_code", "user_code", "verification_uri")
        if not isinstance(result, dict) or not all(isinstance(result.get(key), str) for key in required):
            detail = f"needs string {', '.join(required)}"
            raise _incompatible_response(resp, "a device authorization response (RFC 8628)", detail)
        return result

    def token_exchange(self, **kwargs: str) -> LoginResponse:
        """Exchange a grant for a token.

        Accepts the OAuth token response the registry returns
        (``access_token`` / ``expires_in`` / ``scope``) and, as a tolerant
        reader, the flat ``{token, expires_at, scopes}`` shape.
        """
        resp = self._request("POST", "/oauth/token", json=kwargs)
        body = _json(resp, "a token response")
        if not (isinstance(body, dict) and "access_token" in body):
            return _parse(LoginResponse, resp)
        # Without expires_in (RFC 6749 only RECOMMENDS it) the token's lifetime is unknown:
        # an incompatible response rather than a guessed expiry.
        oauth = _parse(OAuthTokenResponse, resp)
        # A negative lifetime, or one past what timedelta or datetime can hold (OverflowError), is not usable.
        # Raised outside the except, like the other errors for a token response.
        expires_at: datetime | None = None
        if oauth.expires_in >= 0:
            try:
                expires_at = datetime.now(tz=UTC) + timedelta(seconds=oauth.expires_in)
            except OverflowError:
                pass
        if expires_at is None:
            raise _incompatible_response(
                resp, "the expected OAuthTokenResponse", "expires_in: not a usable number of seconds"
            )
        return LoginResponse(
            token=oauth.access_token,
            expires_at=expires_at,
            scopes=oauth.scope.split(),
            refresh_token=oauth.refresh_token,
        )

    def revoke_token(self, refresh_token: str) -> None:
        """Revoke *refresh_token* at the auth broker (``POST /oauth/revoke``, RFC 7009). No authentication is needed.

        Only the refresh token stops working: an access token stays valid until it expires. An answer other than 200
        raises :class:`RegistryError`: an error response, also the broker's own passed through, or another 2xx
        (:class:`NetworkError`). Plain http to a host that is not the local machine raises
        :class:`InvalidRegistryURLError` before anything is sent, also for a client built without ``credentials=True``.
        httpx2 and httpcore2 log nothing of this request: what the server answers could echo the token.
        """
        refused = _plain_http_refused(self._client.base_url)
        if refused is not None:
            raise refused
        with _unlogged_requests():
            resp = self._request(
                "POST", "/oauth/revoke", json={"token": refresh_token, "token_type_hint": "refresh_token"}
            )
        if resp.status_code != 200:
            # RFC 7009 §2.2 answers 200 for a revoked token, also one the broker does not know; another 2xx confirms
            # nothing.
            raise _unexpected_response(resp, "200 OK")

    # ---- Publish ----

    def create_artifact_uploads(
        self,
        namespace: str,
        design: str,
        artifacts: list[dict[str, Any]],
    ) -> ArtifactUploadResponse:
        """Ask the registry for presigned PUT URLs for *artifacts*.

        Each item is ``{"filename": str, "sha256": str, "size": int}``. A
        ticket with ``url=None`` means the registry already stores that
        content and the upload can be skipped.
        """
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/uploads",
            json={"artifacts": artifacts},
        )
        return _parse(ArtifactUploadResponse, resp)

    def upload_artifact(self, ticket: ArtifactUploadTicket, data: bytes) -> None:
        """PUT one artifact straight to object storage.

        Deliberately not routed through ``_request``: the URL is absolute and
        belongs to the storage provider, not the registry, and its errors are
        XML rather than the registry's JSON envelope.
        """
        if ticket.url is None:
            return
        if self._client.base_url.scheme == "https" and not ticket.url.lower().startswith("https://"):
            # The URL itself is not quoted: it carries a presigned signature.
            raise NetworkError(
                f"Refusing to upload {ticket.filename}: the registry handed out a URL that is not https."
            )
        if not all(name.isascii() and value.isascii() for name, value in ticket.headers.items()):
            # httpx2 encodes headers as ASCII, and its UnicodeEncodeError holds the value, which may be a key.
            raise NetworkError(
                f"Refusing to upload {ticket.filename}: the registry handed out a header that is not ASCII."
            )
        try:
            # One deadline from the wait for storage's answer to the end of an error body; sending is not counted.
            with (
                _storage_client(self._timeout) as storage,
                _presigned_urls(),
                _within(RESPONSE_READ_SECONDS),
                storage.stream("PUT", ticket.url, content=data, headers=ticket.headers) as resp,
            ):
                if resp.is_success:
                    return
                # Read a bounded prefix, never an endless body, and cut it at the limit: a chunk can run past it.
                # Only the code is shown: an S3 error can carry the access key ID and the string that was signed.
                code = _STORAGE_ERROR_CODE.match(_read_prefix(resp, _MAX_ERROR_BODY_BYTES)[:_MAX_ERROR_BODY_BYTES])
        except (httpx2.InvalidURL, UnicodeError):
            # A lone surrogate fails as a UnicodeError, and a host IDNA cannot encode only when connecting.
            # Not quoted: httpx2's text can quote a part of the URL, which carries a presigned signature.
            failure = NetworkError(
                f"Refusing to upload {ticket.filename}: the registry handed out a URL that is not valid."
            )
        except (httpx2.HTTPError, OSError) as exc:
            # Building the storage client can hit the same OSError as ``__init__``.
            failure = _network_error(exc, f" uploading {ticket.filename}")
        else:
            # The storage client does not follow redirects, so a 3xx means nothing was stored.
            # 400 BadDigest means the bytes did not match the signed digest.
            message = f"Upload of {ticket.filename} failed with {resp.status_code}"
            failure = NetworkError(f"{message}: {code[1].decode()}" if code else message)
        raise failure from None

    def publish_version(
        self,
        namespace: str,
        design: str,
        version: str,
        files: dict[str, bytes],
    ) -> PublishResponse:
        """Publish a new version via multipart upload.

        ``platform:{pid}:artifact-url:{filename}`` entries carry a URL and go out
        as plain text fields; every other entry is a file part.
        """
        url_fields = {
            k: v.decode() for k, v in files.items() if len(p := _platform_part(k)) == 2 and p[0] == "artifact-url"
        }
        multipart_files = [(k, (k, v, _part_content_type(k))) for k, v in files.items() if k not in url_fields]
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}",
            data=url_fields,
            files=multipart_files,
        )
        return _parse(PublishResponse, resp)

    def add_platform(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        files: dict[str, bytes],
    ) -> PlatformAddResponse:
        """Add the platform ``{board_id}/{runtime}`` to a version that is already published.

        *files* is keyed by part name without the ``platform:{pid}:`` prefix: ``manifest``,
        ``artifact:{filename}``, ``artifact-url:{filename}`` and ``attestation:{bundle}``.
        ``artifact-url:`` entries carry a URL and go out as plain text fields; every other
        entry is a file part. The response's ``published_at`` is when the version was published.
        """
        url_fields = {
            k: v.decode() for k, v in files.items() if len(p := k.split(":", 1)) == 2 and p[0] == "artifact-url"
        }
        multipart_files = [(k, (k, v, _part_content_type(k))) for k, v in files.items() if k not in url_fields]
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}"
            f"/platforms/{_seg(board_id)}/{_seg(runtime)}",
            data=url_fields,
            files=multipart_files,
        )
        return _parse(PlatformAddResponse, resp)

    # ---- Yank ----

    def yank_version(
        self,
        namespace: str,
        design: str,
        version: str,
        reason: str = "",
    ) -> YankResponse:
        resp = self._request(
            "DELETE",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}",
            json={"reason": reason},
        )
        return _parse(YankResponse, resp)

    def deprecate_version(
        self,
        namespace: str,
        design: str,
        version: str,
        message: str = "",
        successor: str | None = None,
    ) -> DeprecateResponse:
        """Set a design version to deprecated state."""
        body: dict[str, Any] = {"deprecation_message": message}
        if successor:
            body["successor"] = successor
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/deprecate",
            json=body,
        )
        return _parse(DeprecateResponse, resp)

    def undeprecate_version(
        self,
        namespace: str,
        design: str,
        version: str,
    ) -> DeprecateResponse:
        """Clear deprecated state from a design version."""
        resp = self._request(
            "DELETE",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/deprecate",
        )
        return _parse(DeprecateResponse, resp)

    def batch_yank_versions(
        self,
        namespace: str,
        design: str,
        versions: list[str],
        reason: str = "",
    ) -> BatchYankResponse:
        """Yank several versions in one request: all of them change, or none."""
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/batch-yank",
            json={"versions": versions, "reason": reason},
        )
        batch = _parse(BatchYankResponse, resp)
        _check_batch_results("batch-yank", versions, batch.results)
        return batch

    def batch_deprecate_versions(
        self,
        namespace: str,
        design: str,
        versions: list[str],
        message: str = "",
        successor: str | None = None,
    ) -> BatchDeprecateResponse:
        """Deprecate several versions in one request: all of them change, or none."""
        body: dict[str, Any] = {"versions": versions, "deprecation_message": message}
        if successor:
            body["successor"] = successor
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/batch-deprecate",
            json=body,
        )
        batch = _parse(BatchDeprecateResponse, resp)
        _check_batch_results("batch-deprecate", versions, batch.results)
        return batch

    # ---- Design content (README, playground cells) ----

    def update_design_readme(self, namespace: str, design: str, readme: str) -> DesignReadmeResponse:
        """Set the design's README by hand; a publish then leaves it as it is, until it is reset."""
        resp = self._request(
            "PUT",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/readme",
            json={"readme": readme},
        )
        return _parse(DesignReadmeResponse, resp)

    def reset_design_readme(self, namespace: str, design: str) -> DesignReadmeResponse:
        """Give the design's README back to its versions: it becomes the latest version's, or ``None``."""
        resp = self._request("DELETE", f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/readme")
        return _parse(DesignReadmeResponse, resp)

    def get_playground_cells(self, namespace: str, design: str, runtime: str) -> PlaygroundCellsResponse:
        """The notebook's initial cells the design has for *runtime*; a ``RegistryError`` (404) when it has none."""
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/playground-cells/{_seg(runtime)}",
        )
        return _parse(PlaygroundCellsResponse, resp)

    def update_playground_cells(
        self,
        namespace: str,
        design: str,
        runtime: str,
        cells: Sequence[PlaygroundCell | Mapping[str, Any]],
        schema: str = PLAYGROUND_SCHEMA,
    ) -> PlaygroundCellsResponse:
        """Set the design's initial cells for *runtime*, replacing any it had.

        A cell is a ``PlaygroundCell`` or a mapping with its ``kind`` and ``source``. The registry
        validates the request (``PlaygroundCellsRequest``); nothing is checked before it is sent.
        """
        body: dict[str, Any] = {
            "schema": schema,
            "runtime": runtime,
            "cells": [
                cell.model_dump(mode="json") if isinstance(cell, PlaygroundCell) else dict(cell) for cell in cells
            ],
        }
        resp = self._request(
            "PUT",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/playground-cells/{_seg(runtime)}",
            json=body,
        )
        return _parse(PlaygroundCellsResponse, resp)

    def delete_playground_cells(self, namespace: str, design: str, runtime: str) -> None:
        """Delete the design's initial cells for *runtime*; no error when it had none."""
        self._request(
            "DELETE",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/playground-cells/{_seg(runtime)}",
        )

    # ---- Namespace ----

    def list_namespaces(self, q: str | None = None, page: int = 1, per_page: int = 20) -> NamespaceListResponse:
        params: dict[str, Any] = {"page": page, "per_page": per_page}
        if q:
            params["q"] = q
        resp = self._request("GET", "/namespaces", params=params)
        return _parse(NamespaceListResponse, resp)

    def get_namespace(self, namespace: str) -> NamespaceResponse:
        resp = self._request("GET", f"/namespaces/{_seg(namespace)}")
        return _parse(NamespaceResponse, resp)

    # ---- Dependencies ----

    def get_dependencies(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        *,
        include_optional: bool = False,
    ) -> DependenciesResponse:
        """Fetch resolved dependency tree for a platform."""
        params: dict[str, Any] = {}
        if include_optional:
            params["include_optional"] = "true"
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/platforms/{_seg(board_id)}/{_seg(runtime)}/dependencies",
            params=params,
        )
        return _parse(DependenciesResponse, resp)

    # ---- Shell ----

    def get_shell(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
    ) -> ShellResponse:
        """Fetch the static shell design for a partial bitstream."""
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/platforms/{_seg(board_id)}/{_seg(runtime)}/shell",
        )
        return _parse(ShellResponse, resp)

    # ---- API Keys ----

    def create_api_key(
        self,
        name: str,
        scopes: list[str],
        expires_at: str | None = None,
    ) -> ApiKeyCreateResponse:
        """Create a new API key."""
        body: dict[str, Any] = {"name": name, "scopes": scopes}
        if expires_at:
            body["expires_at"] = expires_at
        resp = self._request("POST", "/users/me/api-keys", json=body)
        return _parse(ApiKeyCreateResponse, resp)

    def list_api_keys(self) -> ApiKeyListResponse:
        """List all API keys for the current user."""
        resp = self._request("GET", "/users/me/api-keys")
        return _parse(ApiKeyListResponse, resp)

    def delete_api_key(self, key_id: int) -> None:
        """Revoke an API key."""
        self._request("DELETE", f"/users/me/api-keys/{_seg(key_id)}")

    # ---- Webhooks ----

    def create_webhook(
        self,
        namespace: str,
        url: str,
        events: list[str],
        design: str | None = None,
    ) -> WebhookCreateResponse:
        """Create a new webhook."""
        body: dict[str, Any] = {
            "url": url,
            "events": events,
        }
        if design:
            body["design"] = design
        resp = self._request("POST", f"/namespaces/{_seg(namespace)}/webhooks", json=body)
        return _parse(WebhookCreateResponse, resp)

    def list_webhooks(self, namespace: str) -> WebhookListResponse:
        """List all webhooks for a namespace."""
        resp = self._request("GET", f"/namespaces/{_seg(namespace)}/webhooks")
        return _parse(WebhookListResponse, resp)

    def delete_webhook(self, namespace: str, webhook_id: int) -> None:
        """Delete a webhook."""
        self._request("DELETE", f"/namespaces/{_seg(namespace)}/webhooks/{_seg(webhook_id)}")

    def test_webhook(self, namespace: str, webhook_id: int) -> WebhookTestResponse:
        """Send a test delivery to a webhook."""
        resp = self._request(
            "POST",
            f"/namespaces/{_seg(namespace)}/webhooks/{_seg(webhook_id)}/test",
        )
        return _parse(WebhookTestResponse, resp)

    def list_webhook_deliveries(
        self,
        namespace: str,
        webhook_id: int,
        limit: int | None = None,
    ) -> WebhookDeliveriesResponse:
        """List delivery logs for a webhook."""
        params: dict[str, Any] = {}
        if limit is not None:
            params["limit"] = limit
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/webhooks/{_seg(webhook_id)}/deliveries",
            params=params,
        )
        return _parse(WebhookDeliveriesResponse, resp)

    # ---- Version Diff ----

    def get_version_diff(
        self,
        namespace: str,
        design: str,
        version: str,
        base: str,
        platform: str | None = None,
    ) -> VersionDiffResponse:
        """Fetch metadata diff between two versions of a design."""
        params: dict[str, Any] = {"base": base}
        if platform:
            params["platform"] = platform
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/diff",
            params=params,
        )
        return _parse(VersionDiffResponse, resp)

    # ---- License Check ----

    def license_check(
        self,
        namespace: str,
        design: str,
        version: str,
        tool: list[str] | None = None,
        edition: str | None = None,
    ) -> LicenseCheckResponse:
        """Check tool requirements for a design version."""
        params: dict[str, Any] = {}
        if tool:
            params["tool"] = tool
        if edition:
            params["edition"] = edition
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/license-check",
            params=params,
        )
        return _parse(LicenseCheckResponse, resp)

    # ---- Download Stats ----

    def get_design_stats(
        self,
        namespace: str,
        design: str,
        *,
        period: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> DesignStatsResponse:
        """Fetch aggregated download stats for a design."""
        params: dict[str, Any] = {}
        if period:
            params["period"] = period
        if from_date:
            params["from"] = from_date
        if to_date:
            params["to"] = to_date
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/stats",
            params=params,
        )
        return _parse(DesignStatsResponse, resp)

    def get_version_stats(
        self,
        namespace: str,
        design: str,
        version: str,
        *,
        period: str | None = None,
        from_date: str | None = None,
        to_date: str | None = None,
    ) -> VersionStatsResponse:
        """Fetch aggregated download stats for a design version."""
        params: dict[str, Any] = {}
        if period:
            params["period"] = period
        if from_date:
            params["from"] = from_date
        if to_date:
            params["to"] = to_date
        resp = self._request(
            "GET",
            f"/namespaces/{_seg(namespace)}/designs/{_seg(design)}/versions/{_seg(version)}/stats",
            params=params,
        )
        return _parse(VersionStatsResponse, resp)

    def get_namespace_stats(self, namespace: str) -> NamespaceStatsResponse:
        """Fetch namespace-level download summary."""
        resp = self._request("GET", f"/namespaces/{_seg(namespace)}/stats")
        return _parse(NamespaceStatsResponse, resp)

    def get_namespace_quota(self, namespace: str) -> QuotaResponse:
        """Fetch namespace quota usage."""
        resp = self._request("GET", f"/namespaces/{_seg(namespace)}/quota")
        return _parse(QuotaResponse, resp)


@runtime_checkable
class RegistryClientProtocol(Protocol):
    """Stable client boundary for pull/push (G3).

    The minimum surface fabricgate's pull/push orchestration depends on
    (see docs/specs/client-behavior.md "client API boundary"). Any conformant
    object -- a test fake, or a future native/PyO3 client -- may be passed
    wherever a client is expected. Implementations MUST raise ``RegistryError``
    on HTTP error responses and ``NetworkError`` on transport failures, with
    the fields documented on those classes.
    """

    def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse: ...

    def get_dependencies(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        *,
        include_optional: bool = False,
    ) -> DependenciesResponse: ...

    def get_shell(self, namespace: str, design: str, version: str, board_id: str, runtime: str) -> ShellResponse: ...

    def get_platform_manifest_bytes(
        self, namespace: str, design: str, version: str, board_id: str, runtime: str
    ) -> bytes: ...

    def download_artifact(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        filename: str,
        *,
        on_progress: Callable[[int, int | None], None] | None = None,
    ) -> bytes: ...

    def create_artifact_uploads(
        self, namespace: str, design: str, artifacts: list[dict[str, Any]]
    ) -> ArtifactUploadResponse: ...

    def upload_artifact(self, ticket: ArtifactUploadTicket, data: bytes) -> None: ...

    def publish_version(
        self, namespace: str, design: str, version: str, files: dict[str, bytes]
    ) -> PublishResponse: ...

    def get_namespace_quota(self, namespace: str) -> QuotaResponse: ...


if TYPE_CHECKING:
    # Static conformance: RegistryClient must satisfy RegistryClientProtocol.
    # mypy errors here (caught by `task verify`'s `mypy src`) if the concrete
    # client drifts from the boundary contract.
    def _assert_registry_client_conformance(
        c: RegistryClient,
    ) -> RegistryClientProtocol:
        return c
