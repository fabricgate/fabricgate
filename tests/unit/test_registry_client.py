"""Tests for RegistryClient — HTTP client for the registry API."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import logging
import time
import traceback
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, TypeVar

import httpx2
import pytest
from pydantic import BaseModel, ValidationError

from fabricgate.client.registry_client import IncompatibleResponseError, NetworkError, RegistryClient, RegistryError
from fabricgate.models.api.requests import (
    ApiKeyCreateRequest,
    BatchDeprecateRequest,
    BatchYankRequest,
    DeprecateRequest,
    YankRequest,
)
from fabricgate.models.api.responses import PlatformAddResponse

_NOW = datetime.now(tz=UTC).isoformat()
_M = TypeVar("_M", bound=BaseModel)


def _transport(
    status: int = 200,
    body: dict | list | bytes = b"",
    content_type: str = "application/json",
) -> httpx2.MockTransport:
    """Create a mock transport returning a fixed response."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if isinstance(body, (dict, list)):
            return httpx2.Response(
                status,
                json=body,
                request=request,
                headers={"content-type": content_type},
            )
        return httpx2.Response(
            status,
            content=body,
            request=request,
            headers={"content-type": content_type},
        )

    return httpx2.MockTransport(_handler)


def _make_client(transport: httpx2.MockTransport, token: str | None = None) -> RegistryClient:
    """Build a RegistryClient with a mock transport injected.

    The token goes on the injected client only: RegistryClient refuses one for a plain-http host (#203).
    """
    client = RegistryClient(base_url="http://test/api/v1")
    client._client = httpx2.Client(
        base_url="http://test/api/v1",
        transport=transport,
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    return client


def _sent_body(request: httpx2.Request, model: type[_M]) -> _M:
    """Read the JSON body *request* sent, as the contract's request *model* (unknown keys fail)."""
    return model.model_validate_json(request.content)


def _patch_put(monkeypatch: pytest.MonkeyPatch, put) -> None:
    """Answer upload_artifact's storage PUT (sent through ``_storage_client``) with ``put(url, headers=, content=)``."""
    from fabricgate.client import registry_client

    def _handler(request: httpx2.Request) -> httpx2.Response:
        assert request.method == "PUT"
        return put(str(request.url), headers=request.headers, content=request.content)

    monkeypatch.setattr(
        registry_client, "_storage_client", lambda _timeout: httpx2.Client(transport=httpx2.MockTransport(_handler))
    )


def _assert_logged_without_signature(caplog: pytest.LogCaptureFixture, request_line: str) -> None:
    """httpx2 logged *request_line* (method, URL cut down to its path), and no record has ``_SIGNED``'s signature."""
    assert any(request_line in record.getMessage() for record in caplog.records)
    for record in caplog.records:
        assert "SECRET" not in record.getMessage()
        assert "SECRET" not in repr(record.args)  # a handler may store the arguments rather than the message


# ---------------------------------------------------------------------------
# Context manager
# ---------------------------------------------------------------------------


class TestClientContextManager:
    def test_enter_exit(self) -> None:
        body = {"designs": [], "total": 0, "page": 1, "per_page": 20}
        with _make_client(_transport(200, body)) as client:
            resp = client.search_designs()
            assert resp.total == 0


# ---------------------------------------------------------------------------
# Error handling
# ---------------------------------------------------------------------------


class TestErrorHandling:
    def test_raises_registry_error_on_400(self) -> None:
        err_body = {
            "error": {"code": "VALIDATION_ERROR", "message": "bad request"},
        }
        transport = _transport(400, err_body)
        client = _make_client(transport)

        with pytest.raises(RegistryError) as exc_info:
            client.search_designs()
        assert exc_info.value.status_code == 400
        assert "VALIDATION_ERROR" in str(exc_info.value)

    @pytest.mark.parametrize(
        ("status", "kind"),
        [
            (401, "PERMISSION"),
            (404, "NOT_FOUND"),
            (429, "INVALID"),
            (500, "INFRA"),
        ],
    )
    def test_unparseable_error_body_keeps_the_status(self, status: int, kind: str) -> None:
        """A 4xx/5xx whose body is not an ErrorResponse (a proxy's HTML page) keeps its
        status, so it is classified like a JSON error instead of a network error (#72)."""
        from fabricgate.client.errors import FailureKind

        def _handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(
                status, content=b"<html>nope</html>", headers={"content-type": "text/html", "Retry-After": "7"}
            )

        client = _make_client(httpx2.MockTransport(_handler))
        with pytest.raises(RegistryError) as exc_info:
            client.search_designs()
        err = exc_info.value
        assert not isinstance(err, NetworkError)
        assert err.status_code == status
        assert err.kind == FailureKind[kind]
        assert err.retry_after == "7"
        assert err.error is not None and err.error.error.code == f"HTTP_{status}"

    def test_raises_network_error_on_transport_error(self) -> None:
        """A transport-layer failure (connect/DNS/timeout) is translated into
        NetworkError inside _request, keeping httpx2 confined to this layer."""

        def _handler(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ConnectError("connection refused", request=request)

        client = _make_client(httpx2.MockTransport(_handler))

        with pytest.raises(NetworkError) as exc_info:
            client.search_designs()
        assert "Network error" in str(exc_info.value)
        assert exc_info.value.status_code == 0
        assert exc_info.value.error is None

    def test_illegal_token_header_does_not_leak_token(self) -> None:
        """A token with a trailing newline (e.g. FABRICGATE_TOKEN from a CI secret) makes the
        HTTP layer reject the Authorization header; the error must not echo the token."""
        import socket

        # A real listening socket: the header check happens in h11, which MockTransport bypasses.
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            port = server.getsockname()[1]
            with RegistryClient(base_url=f"http://127.0.0.1:{port}", token=_SECRET + "\n", timeout=5) as client:
                with pytest.raises(NetworkError) as exc_info:
                    client.search_designs()
        _assert_secret_absent(exc_info.value)
        assert "whitespace" in str(exc_info.value)
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None  # h11's error quotes the token

    def test_missing_ssl_cert_file_raises_network_error(self, monkeypatch, tmp_path) -> None:
        """Building the SSL context fails with OSError before any request (#105)."""
        from fabricgate.client.errors import FailureKind

        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))

        with pytest.raises(NetworkError) as exc_info:
            RegistryClient(base_url="https://test/api/v1")
        assert "Network error" in str(exc_info.value)
        assert exc_info.value.kind == FailureKind.INFRA
        assert exc_info.value.__cause__ is None
        assert exc_info.value.__context__ is None


# ---------------------------------------------------------------------------
# Discovery
# ---------------------------------------------------------------------------


class TestSearchDesigns:
    def test_returns_search_response(self) -> None:
        body = {"designs": [], "total": 0, "page": 1, "per_page": 20}
        client = _make_client(_transport(200, body))

        result = client.search_designs(q="test", page=1)

        assert result.total == 0
        assert result.designs == []

    def test_namespace_filter_is_sent_as_query_param(self) -> None:
        def _handler(request: httpx2.Request) -> httpx2.Response:
            assert request.url.path == "/api/v1/designs"
            params = dict(request.url.params)
            assert params["namespace"] == "alice"
            assert params["per_page"] == "100"
            return httpx2.Response(200, json={"designs": [], "total": 0, "page": 1, "per_page": 100}, request=request)

        client = _make_client(httpx2.MockTransport(_handler))
        result = client.search_designs(namespace="alice", per_page=100)
        assert result.total == 0


class TestGetDesign:
    def test_returns_design_detail(self) -> None:
        body = {
            "name": "demo/blink",
            "summary": "LED blink",
            "versions": [],
            "tags": [],
            "created_at": _NOW,
        }
        client = _make_client(_transport(200, body))

        result = client.get_design("demo", "blink")

        assert result.name == "demo/blink"


class TestGetVersion:
    def test_returns_version_detail(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "platforms": [],
            "published_at": _NOW,
            "yanked": False,
        }
        client = _make_client(_transport(200, body))

        result = client.get_version("demo", "blink", "1.0.0")

        assert result.version == "1.0.0"


class TestGetPlatformManifestBytes:
    def test_returns_raw_bytes(self) -> None:
        raw = b"manifest-content"
        client = _make_client(_transport(200, raw, content_type="application/octet-stream"))

        result = client.get_platform_manifest_bytes("demo", "blink", "1.0.0", "esp32", "espidf")

        assert result == raw


class TestDownloadArtifact:
    def test_returns_artifact_bytes(self) -> None:
        raw = b"artifact-binary"
        client = _make_client(_transport(200, raw, content_type="application/octet-stream"))

        result = client.download_artifact(
            "demo",
            "blink",
            "1.0.0",
            "esp32",
            "espidf",
            "main.bin",
        )

        assert result == raw

    def test_reports_progress_up_to_the_content_length(self) -> None:
        raw = b"x" * 5000

        def _handler(request: httpx2.Request) -> httpx2.Response:
            # Streamed like a network response, so the received byte count grows chunk by chunk.
            return httpx2.Response(
                200, content=iter([raw[:3000], raw[3000:]]), headers={"Content-Length": "5000"}, request=request
            )

        client = _make_client(httpx2.MockTransport(_handler))
        calls: list[tuple[int, int | None]] = []

        result = client.download_artifact(
            "ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", on_progress=lambda *a: calls.append(a)
        )

        assert result == raw
        assert calls == [(0, 5000), (3000, 5000), (5000, 5000), (5000, 5000)]

    def test_progress_total_is_none_without_content_length(self) -> None:
        def _handler(request: httpx2.Request) -> httpx2.Response:
            return httpx2.Response(200, content=iter([b"ab", b"cd"]), request=request)

        client = _make_client(httpx2.MockTransport(_handler))
        calls: list[tuple[int, int | None]] = []

        result = client.download_artifact(
            "ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", on_progress=lambda *a: calls.append(a)
        )

        assert result == b"abcd"
        assert calls[0] == (0, None)
        assert calls[-1] == (4, None)

    def test_counts_compressed_bytes_up_to_the_end(self) -> None:
        import gzip

        raw = bytes(range(256)) * 40
        wire = gzip.compress(raw)

        def _handler(request: httpx2.Request) -> httpx2.Response:
            # The 8-byte gzip trailer arrives last and decodes to nothing.
            return httpx2.Response(
                200,
                content=iter([wire[:-8], wire[-8:]]),
                headers={"Content-Length": str(len(wire)), "Content-Encoding": "gzip"},
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        calls: list[tuple[int, int | None]] = []

        result = client.download_artifact(
            "ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", on_progress=lambda *a: calls.append(a)
        )

        assert result == raw
        assert calls[-1] == (len(wire), len(wire))
        assert all(received <= len(wire) for received, _ in calls)

    def test_error_response_raises_registry_error(self) -> None:
        body = b'{"error": {"code": "NOT_FOUND", "message": "no such artifact"}}'

        def _handler(request: httpx2.Request) -> httpx2.Response:
            # Streamed, so the error body must be read before it is parsed.
            return httpx2.Response(
                404, content=iter([body]), headers={"content-type": "application/json"}, request=request
            )

        client = _make_client(httpx2.MockTransport(_handler))

        with pytest.raises(RegistryError) as exc_info:
            client.download_artifact("ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", on_progress=lambda *a: None)
        assert not isinstance(exc_info.value, NetworkError)
        assert exc_info.value.status_code == 404
        assert exc_info.value.error is not None and exc_info.value.error.error.code == "NOT_FOUND"

    def test_transport_error_raises_network_error(self) -> None:
        def _handler(request: httpx2.Request) -> httpx2.Response:
            raise httpx2.ReadTimeout("timed out", request=request)

        client = _make_client(httpx2.MockTransport(_handler))

        with pytest.raises(NetworkError, match="Network error"):
            client.download_artifact("ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit")


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


class TestDeviceAuthorization:
    def test_returns_dict(self) -> None:
        body = {"device_code": "abc", "user_code": "1234", "verification_uri": "https://r/device", "interval": 5}
        client = _make_client(_transport(200, body))

        result = client.device_authorization()

        assert result["device_code"] == "abc"


class TestTokenExchange:
    def test_returns_login_response(self) -> None:
        body = {"token": "tok123", "expires_at": _NOW, "scopes": ["publish"]}
        client = _make_client(_transport(200, body))

        result = client.token_exchange(grant_type="device_code", device_code="abc")

        assert result.token == "tok123"
        assert result.refresh_token is None

    def test_parses_oauth_token_response(self) -> None:
        body = {
            "access_token": "at-123",
            "refresh_token": "rt-456",
            "id_token": "id-789",
            "expires_in": 86400,
            "scope": "openid profile email offline_access",
            "token_type": "Bearer",
        }
        client = _make_client(_transport(200, body))

        before = datetime.now(tz=UTC)
        result = client.token_exchange(grant_type="device_code", device_code="abc")
        after = datetime.now(tz=UTC)

        assert result.token == "at-123"
        assert result.refresh_token == "rt-456"
        assert result.scopes == ["openid", "profile", "email", "offline_access"]
        assert before + timedelta(seconds=86400) <= result.expires_at <= after + timedelta(seconds=86400)

    def test_oauth_token_response_without_scope(self) -> None:
        body = {"access_token": "at-123", "expires_in": 60, "token_type": "Bearer"}
        client = _make_client(_transport(200, body))

        result = client.token_exchange(grant_type="device_code", device_code="abc")

        assert result.scopes == []

    @pytest.mark.parametrize(
        ("oauth_error", "code"),
        [("authorization_pending", "AUTHORIZATION_PENDING"), ("slow_down", "SLOW_DOWN")],
    )
    def test_raw_oauth_error_body_becomes_registry_error(self, oauth_error: str, code: str) -> None:
        body = {"error": oauth_error, "error_description": "waiting"}
        client = _make_client(_transport(403, body))

        with pytest.raises(RegistryError) as excinfo:
            client.token_exchange(grant_type="device_code", device_code="abc")

        assert not isinstance(excinfo.value, NetworkError)
        assert excinfo.value.status_code == 403
        assert excinfo.value.error is not None
        assert excinfo.value.error.error.code == code
        assert excinfo.value.error.error.message == "waiting"

    def test_raw_oauth_error_without_description_keeps_reason(self) -> None:
        client = _make_client(_transport(400, {"error": "access_denied"}))

        with pytest.raises(RegistryError) as excinfo:
            client.token_exchange(grant_type="device_code", device_code="abc")

        assert excinfo.value.error is not None
        assert excinfo.value.error.error.message == "access_denied"


class TestRevokeToken:
    @pytest.mark.parametrize("body", [b"", b"{}"])
    def test_sends_the_refresh_token_without_authentication(self, body: bytes) -> None:
        """#294: RevokeRequest with the refresh_token hint; the 200 body is not read."""
        sent: list[httpx2.Request] = []

        def _handler(request: httpx2.Request) -> httpx2.Response:
            sent.append(request)
            return httpx2.Response(200, content=body)

        _https_client(_handler, token=None).revoke_token("rt-456")

        (request,) = sent
        assert (request.method, request.url.path) == ("POST", "/api/v1/oauth/revoke")
        assert json.loads(request.content) == {"token": "rt-456", "token_type_hint": "refresh_token"}
        assert "authorization" not in request.headers

    @pytest.mark.parametrize("status", [202, 204])
    def test_another_2xx_does_not_confirm_the_revocation(self, status: int) -> None:
        """RFC 7009 §2.2 answers 200, also for a token the broker does not know."""
        with pytest.raises(NetworkError, match=f"HTTP {status}"):
            _https_client(lambda _r: httpx2.Response(status), token=None).revoke_token("rt-456")

    @pytest.mark.parametrize(
        ("status", "body", "code"),
        [
            (503, {"error": {"code": "SERVICE_UNAVAILABLE", "message": "no broker"}}, "SERVICE_UNAVAILABLE"),
            (500, {"error": "server_error", "error_description": "broker failed"}, "SERVER_ERROR"),
        ],
    )
    def test_an_error_response_raises_registry_error(self, status: int, body: dict, code: str) -> None:
        """The registry's own errors and the broker's passed-through body both raise."""
        with pytest.raises(RegistryError) as excinfo:
            _https_client(lambda _r: httpx2.Response(status, json=body), token=None).revoke_token("rt-456")

        assert excinfo.value.status_code == status
        assert excinfo.value.error is not None and excinfo.value.error.error.code == code

    def test_refuses_plain_http_to_another_host(self) -> None:
        """Also for a client built without credentials=True: the refresh token goes in the body."""
        from fabricgate.client.registry_client import InvalidRegistryURLError

        sent: list[httpx2.Request] = []

        def _handler(request: httpx2.Request) -> httpx2.Response:
            sent.append(request)
            return httpx2.Response(200)

        with pytest.raises(InvalidRegistryURLError, match="plain http to test"):
            _make_client(httpx2.MockTransport(_handler)).revoke_token("rt-456")
        assert sent == []

    @pytest.mark.parametrize(
        "head",
        ["302 Found\r\nLocation: https://sso.test/?t={secret}", "503 {secret}"],
        ids=["location", "reason-phrase"],
    )
    def test_keeps_the_request_out_of_httpx2_and_httpcore2_logs(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, head: str
    ) -> None:
        """The status line (httpx2's INFO record) and the response headers (httpcore2's DEBUG trace) come from the
        server and could echo the token. A real socket: MockTransport bypasses httpcore2."""

        def _serve(conn) -> None:
            conn.recv(65536)
            response = f"HTTP/1.1 {head.format(secret=_SECRET)}\r\nConnection: close\r\nContent-Length: 0\r\n\r\n"
            conn.sendall(response.encode())

        with (
            _server(_serve, monkeypatch) as registry_url,
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpcore2"),
            caplog.at_level(logging.DEBUG, logger="httpx2"),
            RegistryClient(base_url=registry_url, credentials=True, timeout=5) as client,
            pytest.raises(RegistryError),
        ):
            client.revoke_token(_SECRET)

        assert [record for record in caplog.records if record.name.startswith(("httpx2", "httpcore2"))] == []
        assert "HEAD" not in caplog.text
        # Only this request is left out.
        with caplog.at_level(logging.INFO), httpx2.Client(transport=_transport(200, {})) as other:
            other.get("https://example.test/after")
        assert any("GET https://example.test/after " in record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# Publish / Yank
# ---------------------------------------------------------------------------


class TestArtifactUploads:
    """Presigned direct upload path."""

    def test_create_artifact_uploads_returns_tickets(self) -> None:
        body = {
            "uploads": [
                {
                    "filename": "design.bit",
                    "sha256": "a" * 64,
                    "url": "https://storage.example.com/put",
                    "headers": {"x-amz-checksum-sha256": "b64"},
                    "expires_in": 900,
                }
            ]
        }
        client = _make_client(_transport(200, body))

        result = client.create_artifact_uploads(
            "demo", "blink", [{"filename": "design.bit", "sha256": "a" * 64, "size": 4}]
        )

        assert result.uploads[0].url == "https://storage.example.com/put"
        assert result.uploads[0].headers == {"x-amz-checksum-sha256": "b64"}

    def test_upload_artifact_sends_the_signed_checksum_header(self, monkeypatch) -> None:
        from fabricgate.models.api.responses import ArtifactUploadTicket

        seen: dict[str, object] = {}

        def _fake_put(url: str, **kwargs: object) -> httpx2.Response:
            seen["url"] = url
            seen["headers"] = kwargs.get("headers")
            seen["content"] = kwargs.get("content")
            return httpx2.Response(200, request=httpx2.Request("PUT", url))

        _patch_put(monkeypatch, _fake_put)
        ticket = ArtifactUploadTicket(
            filename="design.bit",
            sha256="a" * 64,
            url="https://storage.example.com/put",
            headers={"x-amz-checksum-sha256": "b64"},
        )

        _make_client(_transport(200, {})).upload_artifact(ticket, b"data")

        assert seen["url"] == "https://storage.example.com/put"
        assert seen["headers"]["x-amz-checksum-sha256"] == "b64"
        assert seen["content"] == b"data"

    def test_upload_artifact_skips_when_no_url(self, monkeypatch) -> None:
        from fabricgate.models.api.responses import ArtifactUploadTicket

        def _fail(*_args: object, **_kwargs: object) -> httpx2.Response:
            raise AssertionError("must not PUT when the object is already stored")

        _patch_put(monkeypatch, _fail)
        ticket = ArtifactUploadTicket(filename="design.bit", sha256="a" * 64)

        _make_client(_transport(200, {})).upload_artifact(ticket, b"data")

    def test_upload_artifact_raises_on_digest_rejection(self, monkeypatch) -> None:
        """Storage answers 400 BadDigest when the bytes do not match the signature."""
        from fabricgate.models.api.responses import ArtifactUploadTicket

        def _bad_digest(url: str, **_kwargs: object) -> httpx2.Response:
            return httpx2.Response(
                400,
                content=b"<Error><Code>BadDigest</Code></Error>",
                request=httpx2.Request("PUT", url),
            )

        _patch_put(monkeypatch, _bad_digest)
        ticket = ArtifactUploadTicket(
            filename="design.bit",
            sha256="a" * 64,
            url="https://storage.example.com/put",
            headers={"x-amz-checksum-sha256": "b64"},
        )

        with pytest.raises(NetworkError, match="BadDigest"):
            _make_client(_transport(200, {})).upload_artifact(ticket, b"tampered")

    def test_upload_artifact_keeps_the_signature_out_of_the_log(self, monkeypatch, caplog) -> None:
        """#266: httpx2 logs each request at INFO, so a program that turns that on must not get the presigned URL."""
        from fabricgate.models.api.responses import ArtifactUploadTicket

        _patch_put(monkeypatch, lambda url, **_kwargs: httpx2.Response(200, request=httpx2.Request("PUT", url)))
        ticket = ArtifactUploadTicket(
            filename="design.bit", sha256="a" * 64, url=f"https://user:pw@storage.example.com/put{_SIGNED}"
        )

        with caplog.at_level(logging.INFO):
            _make_client(_transport(200, {})).upload_artifact(ticket, b"data")

        _assert_logged_without_signature(caplog, 'PUT https://storage.example.com/put "')

    def test_other_requests_keep_their_url_in_the_log(self, monkeypatch, caplog) -> None:
        """#266: only the client's requests to storage are cut down, not those of other httpx2 clients."""
        from fabricgate.models.api.responses import ArtifactUploadTicket

        _patch_put(monkeypatch, lambda url, **_kwargs: httpx2.Response(200, request=httpx2.Request("PUT", url)))
        ticket = ArtifactUploadTicket(filename="design.bit", sha256="a" * 64, url="https://storage.example.com/put")
        _make_client(_transport(200, {})).upload_artifact(ticket, b"data")

        with caplog.at_level(logging.INFO), httpx2.Client(transport=_transport(200, {})) as other:
            other.get("https://example.test/search?q=kept")

        assert any("GET https://example.test/search?q=kept " in record.getMessage() for record in caplog.records)

    def test_upload_artifact_keeps_the_signature_out_of_debug_logs(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """#271: at DEBUG level, httpcore2 must not log a presigned upload URL or its headers."""
        from fabricgate.models.api.responses import ArtifactUploadTicket

        def _accept_put(conn) -> None:
            # Drain headers and body before closing: on Windows, closing while unread request
            # bytes remain sends TCP RST (WinError 10054) to the client before it reads 200 OK.
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                buf += chunk
            head, _, rest = buf.partition(b"\r\n\r\n")
            length = 0
            for line in head.decode("latin-1").split("\r\n")[1:]:
                if line.lower().startswith("content-length:"):
                    length = int(line.split(":", 1)[1].strip())
                    break
            while len(rest) < length:
                chunk = conn.recv(65536)
                if not chunk:
                    break
                rest += chunk
            conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")

        with _server(_accept_put, monkeypatch) as url:
            origin = url.removesuffix("/api/v1")
            ticket = ArtifactUploadTicket(
                filename="design.bit",
                sha256="a" * 64,
                url=f"{origin}/put{_SIGNED}",
                headers={"x-amz-checksum-sha256": "b64"},
            )
            with (
                caplog.at_level(logging.DEBUG),
                caplog.at_level(logging.DEBUG, logger="httpcore2"),
                caplog.at_level(logging.DEBUG, logger="httpx2"),
                RegistryClient(base_url=url, timeout=5) as client,
            ):
                client.upload_artifact(ticket, b"data")

        _assert_logged_without_signature(caplog, f'PUT {origin}/put "')
        assert "SECRET" not in caplog.text


class TestPublishVersion:
    def test_returns_publish_response(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "platforms": [],
            "published_at": _NOW,
        }
        client = _make_client(_transport(200, body))

        result = client.publish_version(
            "demo",
            "blink",
            "1.0.0",
            {"design_index.yaml": b"index-data"},
        )

        assert result.version == "1.0.0"


class TestYankVersion:
    def test_returns_yank_response(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "yanked": True,
            "yanked_reason": "broken",
        }
        sent: list[YankRequest] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            sent.append(_sent_body(request, YankRequest))
            return httpx2.Response(200, json=body, request=request)

        client = _make_client(httpx2.MockTransport(handler))

        result = client.yank_version("demo", "blink", "1.0.0", reason="broken")

        assert result.yanked is True
        assert sent == [YankRequest(reason="broken")]


class TestBatchLifecycle:
    """batch-yank / batch-deprecate: several versions in one request."""

    def test_batch_yank_posts_versions_and_reason(self) -> None:
        body = {
            "name": "demo/blink",
            "results": [{"version": "1.0.0", "status": "yanked"}, {"version": "1.1.0", "status": "skipped"}],
        }
        sent: list[BatchYankRequest] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/batch-yank"
            sent.append(_sent_body(request, BatchYankRequest))
            return httpx2.Response(200, json=body, request=request)

        client = _make_client(httpx2.MockTransport(handler))

        result = client.batch_yank_versions("demo", "blink", ["1.0.0", "1.1.0"], reason="cve")

        assert [(item.version, item.status) for item in result.results] == [("1.0.0", "yanked"), ("1.1.0", "skipped")]
        assert sent == [BatchYankRequest(versions=["1.0.0", "1.1.0"], reason="cve")]

    def test_batch_deprecate_posts_versions_message_and_successor(self) -> None:
        body = {"name": "demo/blink", "results": [{"version": "1.0.0", "status": "deprecated"}]}
        sent: list[BatchDeprecateRequest] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/batch-deprecate"
            sent.append(_sent_body(request, BatchDeprecateRequest))
            return httpx2.Response(200, json=body, request=request)

        client = _make_client(httpx2.MockTransport(handler))

        result = client.batch_deprecate_versions("demo", "blink", ["1.0.0"], message="old", successor="2.0.0")

        assert result.results[0].status == "deprecated"
        assert sent == [BatchDeprecateRequest(versions=["1.0.0"], deprecation_message="old", successor="2.0.0")]

    @pytest.mark.parametrize(
        ("listed", "problem"),
        [
            (["1.0.0"], "missing: 1.1.0"),
            ([], "missing: 1.0.0, 1.1.0"),
            (["1.0.0", "1.1.0", "1.0.0"], "listed more than once: 1.0.0"),
            (["1.0.0", "1.1.0", "2.0.0"], "not sent: 2.0.0"),
        ],
        ids=["short", "empty", "duplicate", "extra"],
    )
    @pytest.mark.parametrize("operation", ["yank", "deprecate"])
    def test_batch_response_must_list_each_version_sent_once(
        self, operation: str, listed: list[str], problem: str
    ) -> None:
        """#328: a result that is missing, repeated or not asked for is an error, not a silently shorter list."""
        status = "yanked" if operation == "yank" else "deprecated"
        body = {"name": "demo/blink", "results": [{"version": v, "status": status} for v in listed]}
        client = _make_client(httpx2.MockTransport(lambda request: httpx2.Response(200, json=body, request=request)))

        with pytest.raises(IncompatibleResponseError) as exc_info:
            if operation == "yank":
                client.batch_yank_versions("demo", "blink", ["1.0.0", "1.1.0"], reason="cve")
            else:
                client.batch_deprecate_versions("demo", "blink", ["1.0.0", "1.1.0"], message="old")
        message = str(exc_info.value)
        assert f"batch-{operation} response does not list each version sent exactly once" in message
        assert problem in message
        assert "The request may have been applied" in message

    def test_batch_response_may_list_the_versions_in_another_order(self) -> None:
        body = {
            "name": "demo/blink",
            "results": [{"version": "1.1.0", "status": "yanked"}, {"version": "1.0.0", "status": "skipped"}],
        }
        client = _make_client(httpx2.MockTransport(lambda request: httpx2.Response(200, json=body, request=request)))

        result = client.batch_yank_versions("demo", "blink", ["1.0.0", "1.1.0"])

        assert [item.version for item in result.results] == ["1.1.0", "1.0.0"]


class TestDeprecateVersion:
    def test_returns_deprecate_response(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "deprecated": True,
            "deprecation_message": "Upgrade to 2.0.0",
            "successor": "2.0.0",
        }
        sent: list[DeprecateRequest] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/versions/1.0.0/deprecate"
            sent.append(_sent_body(request, DeprecateRequest))
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.deprecate_version(
            "demo",
            "blink",
            "1.0.0",
            message="Upgrade to 2.0.0",
            successor="2.0.0",
        )

        assert result.deprecated is True
        assert result.deprecation_message == "Upgrade to 2.0.0"
        # #201: the message goes in `deprecation_message`, as DeprecateRequest names it.
        assert sent == [DeprecateRequest(deprecation_message="Upgrade to 2.0.0", successor="2.0.0")]

    def test_omits_successor_when_not_given(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "deprecated": True,
            "deprecation_message": "legacy",
            "successor": None,
        }
        sent: list[DeprecateRequest] = []

        def handler(request: httpx2.Request) -> httpx2.Response:
            sent.append(_sent_body(request, DeprecateRequest))
            return httpx2.Response(200, json=body, request=request)

        client = _make_client(httpx2.MockTransport(handler))

        client.deprecate_version("demo", "blink", "1.0.0", message="legacy")

        assert [b.model_dump(exclude_unset=True) for b in sent] == [{"deprecation_message": "legacy"}]


class TestUndeprecateVersion:
    def test_returns_undeprecate_response(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.0.0",
            "deprecated": False,
            "deprecation_message": None,
            "successor": None,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "DELETE"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/versions/1.0.0/deprecate"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.undeprecate_version("demo", "blink", "1.0.0")

        assert result.deprecated is False


# ---------------------------------------------------------------------------
# Namespace
# ---------------------------------------------------------------------------


class TestListNamespaces:
    def test_parses_the_paginated_object(self) -> None:
        """#166: GET /namespaces returns NamespaceListResponse (an object), with ISO datetimes."""
        seen: dict[str, str] = {}
        ns = {"name": "demo", "display_name": "Demo", "description": "", "status": "active", "created_at": _NOW}
        body = {"namespaces": [ns], "total": 1, "page": 2, "per_page": 5}

        def _handler(request: httpx2.Request) -> httpx2.Response:
            seen.update(request.url.params)
            return httpx2.Response(200, json=body)

        client = _make_client(httpx2.MockTransport(_handler))
        result = client.list_namespaces(q="de", page=2, per_page=5)
        assert seen == {"q": "de", "page": "2", "per_page": "5"}
        assert [n.name for n in result.namespaces] == ["demo"]
        assert result.total == 1


class TestGetNamespace:
    def test_returns_namespace(self) -> None:
        body = {
            "name": "demo",
            "display_name": "Demo",
            "description": "",
            "status": "active",
            "created_at": _NOW,
        }
        client = _make_client(_transport(200, body))

        result = client.get_namespace("demo")

        assert result.name == "demo"


# ---------------------------------------------------------------------------
# Dependencies (CLI-PULL-002)
# ---------------------------------------------------------------------------


class TestGetDependencies:
    def test_get_dependencies(self) -> None:
        """get_dependenciesの正常系。"""
        body = {
            "root": "demo/blink:1.0.0",
            "platform": "xc7z020/pynq",
            "dependencies": [
                {
                    "name": "dep-ns/dep-design",
                    "resolved_version": "0.1.0",
                    "platform": "xc7z020/pynq",
                    "optional": False,
                    "depth": 1,
                    "required_by": "demo/blink",
                }
            ],
        }
        client = _make_client(_transport(200, body))

        result = client.get_dependencies("demo", "blink", "1.0.0", "xc7z020", "pynq")

        assert result.root == "demo/blink:1.0.0"
        assert len(result.dependencies) == 1
        assert result.dependencies[0].name == "dep-ns/dep-design"
        assert result.dependencies[0].resolved_version == "0.1.0"
        assert result.dependencies[0].depth == 1


# ---------------------------------------------------------------------------
# Download Stats (CLI-STATS-001)
# ---------------------------------------------------------------------------


class TestGetDesignStats:
    def test_get_design_stats(self) -> None:
        body = {
            "name": "demo/blink",
            "total_downloads": 120,
            "period": "daily",
            "series": [
                {"date": "2026-03-25", "downloads": 12},
                {"date": "2026-03-26", "downloads": 18},
            ],
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/stats"
            params = dict(request.url.params)
            assert params["period"] == "daily"
            assert params["from"] == "2026-03-01"
            assert params["to"] == "2026-03-31"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.get_design_stats(
            "demo",
            "blink",
            period="daily",
            from_date="2026-03-01",
            to_date="2026-03-31",
        )

        assert result.name == "demo/blink"
        assert result.total_downloads == 120
        assert len(result.series) == 2


class TestGetVersionStats:
    def test_get_version_stats(self) -> None:
        body = {
            "name": "demo/blink",
            "version": "1.2.0",
            "total_downloads": 48,
            "period": "weekly",
            "series": [
                {"date": "2026-03-01", "downloads": 20},
                {"date": "2026-03-08", "downloads": 28},
            ],
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/demo/designs/blink/versions/1.2.0/stats"
            params = dict(request.url.params)
            assert params["period"] == "weekly"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.get_version_stats("demo", "blink", "1.2.0", period="weekly")

        assert result.name == "demo/blink"
        assert result.version == "1.2.0"
        assert result.total_downloads == 48


class TestGetNamespaceStats:
    def test_get_namespace_stats(self) -> None:
        body = {
            "namespace": "demo",
            "total_downloads": 512,
            "top_designs": [
                {"name": "demo/blink", "total_downloads": 300},
                {"name": "demo/uart", "total_downloads": 212},
            ],
            "period_downloads": {"last_7d": 80, "last_30d": 220},
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/demo/stats"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.get_namespace_stats("demo")

        assert result.namespace == "demo"
        assert result.total_downloads == 512
        assert result.period_downloads.last_7d == 80
        assert result.period_downloads.last_30d == 220


class TestGetNamespaceQuota:
    def test_get_namespace_quota(self) -> None:
        body = {
            "namespace": "demo",
            "storage": {"used_bytes": 1024, "limit_bytes": 10_240, "used_percent": 10.0},
            "versions_per_design": {"limit": 100},
            "designs": {"used": 3, "limit": 200},
            "file_size_limit_bytes": 524_288_000,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/demo/quota"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.get_namespace_quota("demo")

        assert result.namespace == "demo"
        assert result.storage.used_percent == 10.0
        assert result.designs.used == 3


# ---------------------------------------------------------------------------
# Shell (CLI-PULL-002)
# ---------------------------------------------------------------------------


class TestGetShell:
    def test_get_shell(self) -> None:
        """get_shellの正常系。"""
        body = {
            "shell": {
                "name": "shell-ns/shell-design",
                "version": "2.0.0",
                "board": "zcu104",
                "runtime": "pynq",
                "bitstream_type": "full",
                "artifacts": [
                    {"file": "shell.bit", "sha256": "a" * 64, "size": 1024},
                ],
                "pull_url": "https://example.com/pull/shell",
            }
        }
        client = _make_client(_transport(200, body))

        result = client.get_shell("demo", "blink", "1.0.0", "xc7z020", "pynq")

        assert result.shell.name == "shell-ns/shell-design"
        assert result.shell.version == "2.0.0"
        assert result.shell.board == "zcu104"
        assert len(result.shell.artifacts) == 1
        assert result.shell.artifacts[0].file == "shell.bit"


# ---------------------------------------------------------------------------
# API Keys (CLI-TOKEN-001)
# ---------------------------------------------------------------------------


class TestCreateApiKey:
    def test_create_api_key(self) -> None:
        """POST /users/me/api-keys の正常系。"""
        body = {
            "id": 42,
            "name": "ci-key",
            "key": "fgk_abc123secrettoken",
            "scopes": ["public:read"],
            "expires_at": _NOW,
            "created_at": _NOW,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/users/me/api-keys"
            sent = _sent_body(request, ApiKeyCreateRequest)
            assert sent.name == "ci-key"
            assert sent.scopes == ["public:read"]
            assert sent.expires_at == datetime.fromisoformat(_NOW)
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.create_api_key("ci-key", ["public:read"], _NOW)

        assert result.id == 42
        assert result.name == "ci-key"
        assert result.key == "fgk_abc123secrettoken"
        assert result.scopes == ["public:read"]


class TestListApiKeys:
    def test_list_api_keys(self) -> None:
        """GET /users/me/api-keys の正常系。"""
        body = {
            "api_keys": [
                {
                    "id": 1,
                    "name": "key-alpha",
                    "scopes": ["public:read"],
                    "expires_at": _NOW,
                    "last_used_at": _NOW,
                    "created_at": _NOW,
                },
                {
                    "id": 2,
                    "name": "key-beta",
                    "scopes": ["public:read", "ns:alice:write"],
                    "expires_at": None,
                    "last_used_at": None,
                    "created_at": _NOW,
                },
            ]
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/users/me/api-keys"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.list_api_keys()

        assert len(result.api_keys) == 2
        assert result.api_keys[0].name == "key-alpha"
        assert result.api_keys[1].name == "key-beta"


class TestDeleteApiKey:
    def test_delete_api_key(self) -> None:
        """DELETE /users/me/api-keys/{id} の正常系。"""

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "DELETE"
            assert request.url.path == "/api/v1/users/me/api-keys/42"
            return httpx2.Response(204, content=b"", request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        # Should not raise
        client.delete_api_key(42)


# ---------------------------------------------------------------------------
# Webhooks (CLI-WEBHOOK-001)
# ---------------------------------------------------------------------------


class TestCreateWebhook:
    def test_create_webhook(self) -> None:
        """POST /namespaces/{ns}/webhooks の正常系。"""
        body = {
            "id": 10,
            "url": "https://example.com/hook",
            "events": ["design.published", "design.yanked"],
            "design": None,
            "secret": "whsec_abcdef1234567890",
            "status": "active",
            "created_at": _NOW,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/namespaces/myns/webhooks"
            import json as _json

            req_body = _json.loads(request.content)
            assert req_body["url"] == "https://example.com/hook"
            assert req_body["events"] == ["design.published", "design.yanked"]
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.create_webhook("myns", "https://example.com/hook", ["design.published", "design.yanked"])

        assert result.id == 10
        assert result.url == "https://example.com/hook"
        assert result.events == ["design.published", "design.yanked"]
        assert result.secret == "whsec_abcdef1234567890"
        assert result.status == "active"


class TestListWebhooks:
    def test_list_webhooks(self) -> None:
        """GET /namespaces/{ns}/webhooks の正常系。"""
        body = {
            "webhooks": [
                {
                    "id": 10,
                    "url": "https://example.com/hook",
                    "events": ["design.published"],
                    "design": None,
                    "status": "active",
                    "last_delivered_at": _NOW,
                    "created_at": _NOW,
                },
                {
                    "id": 11,
                    "url": "https://example.com/hook2",
                    "events": ["design.published", "design.yanked"],
                    "design": "blink",
                    "status": "active",
                    "last_delivered_at": None,
                    "created_at": _NOW,
                },
            ]
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/myns/webhooks"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.list_webhooks("myns")

        assert len(result.webhooks) == 2
        assert result.webhooks[0].url == "https://example.com/hook"
        assert result.webhooks[1].url == "https://example.com/hook2"
        assert result.webhooks[1].design == "blink"


class TestDeleteWebhook:
    def test_delete_webhook(self) -> None:
        """DELETE /namespaces/{ns}/webhooks/{id} の正常系。"""

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "DELETE"
            assert request.url.path == "/api/v1/namespaces/myns/webhooks/10"
            return httpx2.Response(204, content=b"", request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        # Should not raise
        client.delete_webhook("myns", 10)


class TestTestWebhook:
    def test_test_webhook(self) -> None:
        """POST /namespaces/{ns}/webhooks/{id}/test の正常系。"""
        body = {
            "delivered": True,
            "status_code": 200,
            "duration_ms": 120,
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == "/api/v1/namespaces/myns/webhooks/10/test"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.test_webhook("myns", 10)

        assert result.delivered is True
        assert result.status_code == 200
        assert result.duration_ms == 120


class TestListWebhookDeliveries:
    def test_list_webhook_deliveries(self) -> None:
        """GET /namespaces/{ns}/webhooks/{id}/deliveries の正常系。"""
        body = {
            "deliveries": [
                {
                    "id": "d-001",
                    "event": "design.published",
                    "status_code": 200,
                    "duration_ms": 95,
                    "delivered_at": _NOW,
                    "redelivery": False,
                },
                {
                    "id": "d-002",
                    "event": "design.yanked",
                    "status_code": 502,
                    "duration_ms": 5000,
                    "delivered_at": _NOW,
                    "redelivery": True,
                },
            ]
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/myns/webhooks/10/deliveries"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport, token="tok")

        result = client.list_webhook_deliveries("myns", 10)

        assert len(result.deliveries) == 2
        assert result.deliveries[0].id == "d-001"
        assert result.deliveries[0].event == "design.published"
        assert result.deliveries[1].id == "d-002"
        assert result.deliveries[1].redelivery is True


# ===========================================================================
# CLI-LICENSE-001: license_check client tests
# ===========================================================================


class TestLicenseCheck:
    def test_license_check_no_params(self) -> None:
        """GET /namespaces/{ns}/designs/{d}/versions/{v}/license-check クエリパラメータなし。"""
        body = {
            "design": "alice/counter",
            "version": "1.0.0",
            "tool_requirements": [
                {
                    "tool": "vivado",
                    "min_version": "2023.1",
                    "edition": "enterprise",
                    "required": True,
                    "note": "Synthesis",
                }
            ],
            "check": None,
            "disclaimer": (
                "FabricGate provides toolchain metadata only."
                " License compliance is the publisher's and user's responsibility."
            ),
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/alice/designs/counter/versions/1.0.0/license-check"
            # No query params
            assert "tool" not in str(request.url.params)
            assert "edition" not in str(request.url.params)
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.license_check("alice", "counter", "1.0.0")

        assert result.design == "alice/counter"
        assert result.version == "1.0.0"
        assert len(result.tool_requirements) == 1
        assert result.tool_requirements[0].tool == "vivado"
        assert result.check is None

    def test_license_check_with_params(self) -> None:
        """GET /namespaces/{ns}/designs/{d}/versions/{v}/license-check tool/editionパラメータ付き。"""
        body = {
            "design": "alice/counter",
            "version": "1.0.0",
            "tool_requirements": [
                {
                    "tool": "vivado",
                    "min_version": "2023.1",
                    "edition": "enterprise",
                    "required": True,
                }
            ],
            "check": {
                "tool": "vivado",
                "edition": "enterprise",
                "meets_requirements": True,
                "notes": ["Vivado 2023.2 >= 2023.1"],
            },
            "disclaimer": (
                "FabricGate provides toolchain metadata only."
                " License compliance is the publisher's and user's responsibility."
            ),
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/alice/designs/counter/versions/1.0.0/license-check"
            assert "vivado" in str(request.url.params)
            assert "enterprise" in str(request.url.params)
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.license_check("alice", "counter", "1.0.0", tool=["vivado"], edition="enterprise")

        assert result.design == "alice/counter"
        assert result.check is not None
        assert result.check.meets_requirements is True
        assert result.check.tool == "vivado"


# ===========================================================================
# CLI-DIFF-001: diff client tests
# ===========================================================================


class TestGetVersionDiff:
    def test_get_version_diff_with_platform(self) -> None:
        body = {
            "base": "1.0.0",
            "head": "2.0.0",
            "summary": {
                "platforms_added": [],
                "platforms_removed": [],
                "platforms_changed": ["xczu7ev/pynq"],
            },
            "diff": [
                {
                    "platform": "xczu7ev/pynq",
                    "fields": [
                        {"field": "bitstream_type", "base": None, "head": "partial"},
                    ],
                }
            ],
        }

        def handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "GET"
            assert request.url.path == "/api/v1/namespaces/alice/designs/counter/versions/2.0.0/diff"
            assert request.url.params.get("base") == "1.0.0"
            assert request.url.params.get("platform") == "xczu7ev/pynq"
            return httpx2.Response(200, json=body, request=request)

        transport = httpx2.MockTransport(handler)
        client = _make_client(transport)

        result = client.get_version_diff("alice", "counter", "2.0.0", "1.0.0", "xczu7ev/pynq")

        assert result.base == "1.0.0"
        assert result.head == "2.0.0"
        assert result.summary.platforms_changed == ["xczu7ev/pynq"]


class TestPublishVersionArtifactUrl:
    def test_artifact_url_is_sent_as_text_field(self) -> None:
        """``artifact-url`` parts are plain form fields (no filename), other parts stay files."""
        seen: dict[str, bytes] = {}

        def _handler(request: httpx2.Request) -> httpx2.Response:
            seen["body"] = request.read()
            return httpx2.Response(
                200,
                json={"name": "demo/blink", "version": "1.0.0", "platforms": ["xc7z020/pynq"], "published_at": _NOW},
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        client.publish_version(
            "demo",
            "blink",
            "1.0.0",
            {
                "index": b"index-data",
                "platform:xc7z020/pynq:artifact-url:design.bit": b"https://github.com/acme/blink/design.bit",
            },
        )

        parts = seen["body"].split(b"\r\n--")
        url_part = next(p for p in parts if b'name="platform:xc7z020/pynq:artifact-url:design.bit"' in p)
        assert b"filename=" not in url_part
        assert b"https://github.com/acme/blink/design.bit" in url_part
        index_part = next(p for p in parts if b'name="index"' in p)
        assert b'filename="index"' in index_part

    def test_readme_is_sent_as_markdown(self) -> None:
        """The registry accepts the ``readme`` part only as text/markdown or text/plain."""
        seen: dict[str, bytes] = {}

        def _handler(request: httpx2.Request) -> httpx2.Response:
            seen["body"] = request.read()
            return httpx2.Response(
                200,
                json={"name": "demo/blink", "version": "1.0.0", "platforms": ["xc7z020/pynq"], "published_at": _NOW},
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        client.publish_version("demo", "blink", "1.0.0", {"index": b"index-data", "readme": b"# Blink\n"})

        readme_part = next(p for p in seen["body"].split(b"\r\n--") if b'name="readme"' in p)
        assert b"Content-Type: text/markdown" in readme_part
        assert b"# Blink\n" in readme_part

    @pytest.mark.parametrize(
        ("field", "content_type"),
        [
            ("index", b"application/x-yaml"),
            ("platform:xc7z020/pynq:manifest", b"application/x-yaml"),
            # Named "manifest", but not a manifest: the registry refuses them as YAML (415).
            ("platform:xc7z020/pynq:artifact:manifest", b"application/octet-stream"),
            ("platform:xc7z020/pynq:attestation:manifest", b"application/octet-stream"),
        ],
    )
    def test_part_content_type_follows_the_part_kind(self, field: str, content_type: bytes) -> None:
        seen: dict[str, bytes] = {}

        def _handler(request: httpx2.Request) -> httpx2.Response:
            seen["body"] = request.read()
            return httpx2.Response(
                200,
                json={"name": "demo/blink", "version": "1.0.0", "platforms": ["xc7z020/pynq"], "published_at": _NOW},
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        client.publish_version("demo", "blink", "1.0.0", {field: b"data"})

        part = next(p for p in seen["body"].split(b"\r\n--") if f'name="{field}"'.encode() in p)
        assert b"Content-Type: " + content_type in part

    @pytest.mark.parametrize(
        "field",
        [
            # The file name contains ":artifact-url:", but the kind is artifact / attestation.
            "platform:xc7z020/pynq:artifact:a:artifact-url:b.bit",
            "platform:xc7z020/pynq:attestation:a:artifact-url:b.sigstore",
            # No file name after the kind: not an artifact-url part (client-behavior §3.1).
            "platform:xc7z020/pynq:artifact-url",
        ],
    )
    def test_artifact_url_is_picked_by_the_part_kind(self, field: str) -> None:
        seen: dict[str, bytes] = {}

        def _handler(request: httpx2.Request) -> httpx2.Response:
            seen["body"] = request.read()
            return httpx2.Response(
                200,
                json={"name": "demo/blink", "version": "1.0.0", "platforms": ["xc7z020/pynq"], "published_at": _NOW},
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        # Not UTF-8: a text field would fail to decode.
        client.publish_version("demo", "blink", "1.0.0", {field: b"\xff\x00"})

        part = next(p for p in seen["body"].split(b"\r\n--") if f'name="{field}"'.encode() in p)
        assert f'filename="{field}"'.encode() in part
        assert b"Content-Type: application/octet-stream" in part


def _add_platform_parts(files: dict[str, bytes]) -> list[bytes]:
    """Send *files* with ``add_platform`` and return the multipart body split into parts."""
    seen: dict[str, bytes] = {}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen["body"] = request.read()
        return httpx2.Response(
            200,
            json={"name": "demo/blink", "version": "1.0.0", "platform": "tangnano9k/nanopynq", "published_at": _NOW},
            request=request,
        )

    client = _make_client(httpx2.MockTransport(_handler))
    client.add_platform("demo", "blink", "1.0.0", "tangnano9k", "nanopynq", files)
    return seen["body"].split(b"\r\n--")


class TestAddPlatform:
    def test_posts_to_the_platform_path_and_returns_the_response(self) -> None:
        def _handler(request: httpx2.Request) -> httpx2.Response:
            assert request.method == "POST"
            assert request.url.path == (
                "/api/v1/namespaces/demo/designs/blink/versions/1.0.0/platforms/tangnano9k/nanopynq"
            )
            return httpx2.Response(
                201,
                json={
                    "name": "demo/blink",
                    "version": "1.0.0",
                    "platform": "tangnano9k/nanopynq",
                    "published_at": _NOW,
                },
                request=request,
            )

        client = _make_client(httpx2.MockTransport(_handler))
        result = client.add_platform("demo", "blink", "1.0.0", "tangnano9k", "nanopynq", {"manifest": b"m"})

        assert isinstance(result, PlatformAddResponse)
        assert result.platform == "tangnano9k/nanopynq"

    def test_artifact_url_is_sent_as_text_field(self) -> None:
        parts = _add_platform_parts({"manifest": b"m", "artifact-url:design.bit": b"https://github.com/a/b/design.bit"})

        url_part = next(p for p in parts if b'name="artifact-url:design.bit"' in p)
        assert b"filename=" not in url_part
        assert b"https://github.com/a/b/design.bit" in url_part
        manifest_part = next(p for p in parts if b'name="manifest"' in p)
        assert b'filename="manifest"' in manifest_part

    @pytest.mark.parametrize(
        ("field", "content_type"),
        [
            ("manifest", b"application/x-yaml"),
            # Named "manifest", but not a manifest: the registry refuses it as YAML (415).
            ("artifact:manifest", b"application/octet-stream"),
            ("attestation:x.sigstore.json", b"application/octet-stream"),
        ],
    )
    def test_part_content_type_follows_the_part_kind(self, field: str, content_type: bytes) -> None:
        parts = _add_platform_parts({field: b"data"})

        part = next(p for p in parts if f'name="{field}"'.encode() in p)
        assert b"Content-Type: " + content_type in part

    @pytest.mark.parametrize(
        "field",
        [
            # The file name contains ":artifact-url:", but the kind is artifact.
            "artifact:a:artifact-url:b.bit",
            # No file name after the kind: not an artifact-url part.
            "artifact-url",
        ],
    )
    def test_artifact_url_is_picked_by_the_part_kind(self, field: str) -> None:
        # Not UTF-8: a text field would fail to decode.
        parts = _add_platform_parts({field: b"\xff\x00"})

        part = next(p for p in parts if f'name="{field}"'.encode() in p)
        assert f'filename="{field}"'.encode() in part
        assert b"Content-Type: application/octet-stream" in part


# ---------------------------------------------------------------------------
# URL path segments
# ---------------------------------------------------------------------------


def _capturing_client() -> tuple[RegistryClient, list[str]]:
    paths: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        paths.append(request.url.raw_path.decode())
        return httpx2.Response(204, request=request)

    return _make_client(httpx2.MockTransport(_handler)), paths


def test_path_parameters_cannot_leave_their_segment() -> None:
    client, paths = _capturing_client()
    client.delete_webhook("x/../../users/me/api-keys/7?", 1)
    assert paths == ["/api/v1/namespaces/x%2F..%2F..%2Fusers%2Fme%2Fapi-keys%2F7%3F/webhooks/1"]


def test_artifact_filename_is_percent_encoded() -> None:
    client, paths = _capturing_client()
    client.download_artifact("ns", "d", "1.0.0", "xc7z020", "pynq", "blink#2.bit")
    assert paths == ["/api/v1/namespaces/ns/designs/d/versions/1.0.0/platforms/xc7z020/pynq/artifacts/blink%232.bit"]


@pytest.mark.parametrize("segment", ["..", ".", ""])
def test_dot_and_empty_segments_are_rejected(segment: str) -> None:
    client, paths = _capturing_client()
    with pytest.raises(ValueError, match="Invalid URL path segment"):
        client.delete_webhook(segment, 1)
    assert paths == []


# ---------------------------------------------------------------------------
# Responses that are not the API's (#157) and unusable registry URLs (#158)
# ---------------------------------------------------------------------------

_LOGIN_PAGE = b"<html><body>Sign in</body></html>"


@pytest.mark.parametrize(
    ("call", "transport", "message"),
    [
        (
            lambda c: c.get_version("ns", "x", "1.0.0"),
            _transport(200, _LOGIN_PAGE, "text/html"),
            "not the expected VersionDetailResponse",
        ),
        (
            lambda c: c.get_version("ns", "x", "1.0.0"),
            httpx2.MockTransport(lambda r: httpx2.Response(302, headers={"Location": "https://sso/login"}, request=r)),
            "Unexpected redirect from the registry (HTTP 302 to https://sso/login)",
        ),
        (lambda c: c.device_authorization(), _transport(200, _LOGIN_PAGE, "text/html"), "not a device authorization"),
        (lambda c: c.token_exchange(grant_type="g"), _transport(200, _LOGIN_PAGE, "text/html"), "not a token response"),
    ],
    ids=["html-200", "redirect", "device-html", "token-html"],
)
def test_a_response_that_is_not_the_apis_is_an_infra_error(call, transport, message: str) -> None:
    """#157: a proxy, captive portal or SSO page answering is reported (exit 4), not a traceback."""
    from fabricgate.client.errors import FailureKind

    with pytest.raises(NetworkError) as exc_info:
        call(_make_client(transport))
    assert message in str(exc_info.value)
    assert exc_info.value.kind == FailureKind.INFRA


@pytest.mark.parametrize(
    ("call", "body", "message"),
    [
        # A newer registry: a nested field this client does not know.
        (lambda c: c.search_designs(), {"designs": [], "total": 0, "page": 1, "per_page": 20, "x": {"y": 1}}, None),
        (
            lambda c: c.get_version("ns", "x", "1.0.0"),
            {
                "schema": "fabricgate-index/v1",
                "name": "ns/x",
                "version": "1.0.0",
                "published_at": "2026-01-01T00:00:00Z",
                "platforms": [
                    {
                        "platform": "zcu104/pynq",
                        "digest": "sha256:" + "a" * 64,
                        "shell_dependency": {"name": "s/s", "version": "=1.0.0", "sha256": "a" * 64, "future": 1},
                    }
                ],
            },
            "VersionDetailResponse: platforms.0.shell_dependency.future",
        ),
        (lambda c: c.device_authorization(), {"device_code": "d"}, "device authorization response"),
        # RFC 6749 only RECOMMENDS expires_in; without it the token's lifetime is unknown.
        (
            lambda c: c.token_exchange(grant_type="g"),
            {"access_token": "t", "token_type": "Bearer"},
            "OAuthTokenResponse: expires_in",
        ),
    ],
    ids=["unknown-field-ok-at-top", "unknown-nested-field", "device-missing-keys", "token-no-expires-in"],
)
def test_json_this_client_does_not_accept_is_invalid(call, body, message: str | None) -> None:
    """#161: JSON that the models reject is a registry this client does not understand (exit 3), not a proxy."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import IncompatibleResponseError

    client = _make_client(_transport(200, body))
    if message is None:
        call(client)  # unknown top-level fields are ignored (ApiResponseModel)
        return
    with pytest.raises(IncompatibleResponseError, match="Is fabricgate up to date") as exc_info:
        call(client)
    assert message in str(exc_info.value)
    assert exc_info.value.kind == FailureKind.INVALID


def test_a_malformed_registry_url_is_invalid_configuration() -> None:
    """#158: a typo in the port is exit 3 (invalid), raised before any request."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    with pytest.raises(InvalidRegistryURLError, match="Invalid registry URL") as exc_info:
        RegistryClient(base_url="https://registry.example:80a/api/v1")
    assert exc_info.value.kind == FailureKind.INVALID


def _only_proxy(monkeypatch: pytest.MonkeyPatch, name: str, value: str) -> None:
    """Set one proxy variable, clear the others (the lowercase one wins), and make socksio missing."""
    import sys

    for each in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(each, raising=False)
        monkeypatch.delenv(each.lower(), raising=False)
    monkeypatch.setenv(name, value)
    monkeypatch.setitem(sys.modules, "socksio", None)


_BAD_URL = "a proxy URL is not a valid http, https, socks5 or socks5h URL"


@pytest.mark.parametrize(
    ("name", "value", "detail"),
    [
        ("ALL_PROXY", "socks://alice:Pw0rd@proxy.test:1080/", _BAD_URL),
        ("https_proxy", "ftp://alice:Pw0rd@proxy.test:21/", _BAD_URL),
        ("HTTPS_PROXY", "http://alice:Pw0rd/X@proxy.test:3128", _BAD_URL),
        ("HTTP_PROXY", "http://alice:Pw0rd@proxy.test:80a/", _BAD_URL),
        ("all_proxy", "http://alice:Pw0rd@xn--ls8hé.test/", _BAD_URL),
        ("HTTPS_PROXY", "socks5://alice:Pw0rd@proxy.test:1080/", "a SOCKS proxy needs the socksio package"),
    ],
    ids=["socks-scheme", "ftp-scheme", "slash-in-password", "bad-port", "bad-idna", "socksio-missing"],
)
def test_a_proxy_setting_httpx2_cannot_use_is_invalid_configuration(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str, detail: str
) -> None:
    """#296: no ValueError or ImportError, not blamed on the registry URL, and no part of the proxy URL quoted."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    _only_proxy(monkeypatch, name, value)

    with pytest.raises(InvalidRegistryURLError) as exc_info:
        RegistryClient(base_url="https://registry.test/api/v1")

    message = str(exc_info.value)
    assert message.startswith(f"Cannot use the proxy settings: {detail}")
    assert "HTTPS_PROXY" in message
    for part in ("alice", "Pw0rd", "proxy.test", "xn--", "registry.test"):
        assert part not in message
    assert exc_info.value.kind == FailureKind.INVALID
    # httpx2's error quotes the proxy URL; it must not stay reachable through the chain.
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_a_malformed_registry_url_is_reported_before_the_proxy_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    """httpx2 parses the registry URL first, so its error is about the registry URL, which is quoted as before."""
    from fabricgate.client.registry_client import InvalidRegistryURLError

    _only_proxy(monkeypatch, "ALL_PROXY", "socks://proxy.test:1080/")

    with pytest.raises(InvalidRegistryURLError) as exc_info:
        RegistryClient(base_url="https://registry.example:80a/api/v1")

    assert str(exc_info.value) == "Invalid registry URL 'https://registry.example:80a/api/v1': Invalid port: '80a'"


def _no_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Replace the resolver under ``socket.getaddrinfo`` with its IDNA encoding, which fails before any DNS request.

    ``socket.getaddrinfo`` itself stays, as when connecting: RegistryClient looks for it in the traceback.
    Any host that encodes fails the test.
    """
    import _socket

    def _encode_only(host: str, *args: object, **kwargs: object) -> None:
        host.encode("idna")
        pytest.fail(f"{host} was looked up")

    monkeypatch.setattr(_socket, "getaddrinfo", _encode_only)


@pytest.mark.parametrize("host", ["a..b", "a" * 64 + ".test"], ids=["empty-label", "long-label"])
def test_a_proxy_host_idna_cannot_encode_names_the_proxy_settings(monkeypatch: pytest.MonkeyPatch, host: str) -> None:
    """#298: it fails only when connecting, as a UnicodeError. The registry host encodes, so it is the proxy."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    _only_proxy(monkeypatch, "HTTPS_PROXY", f"http://alice:Pw0rd@{host}:3128")
    _no_dns(monkeypatch)

    with (
        RegistryClient(base_url="https://registry.test/api/v1") as client,
        pytest.raises(InvalidRegistryURLError) as exc_info,
    ):
        client.get_version("ns", "d", "1.0.0")

    message = str(exc_info.value)
    assert message.startswith("Cannot use the proxy settings: a proxy host name cannot be encoded with IDNA")
    for part in ("alice", "Pw0rd", host, "registry.test"):
        assert part not in message
    assert exc_info.value.kind == FailureKind.INVALID
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_a_registry_host_idna_cannot_encode_is_still_the_registry_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same failure for the registry's own host still names the registry URL."""
    from fabricgate.client.registry_client import InvalidRegistryURLError

    _only_proxy(monkeypatch, "NO_PROXY", "*")
    _no_dns(monkeypatch)

    with (
        RegistryClient(base_url="https://a..b/api/v1") as client,
        pytest.raises(InvalidRegistryURLError, match=r"^Invalid registry URL: "),
    ):
        client.get_version("ns", "d", "1.0.0")


def test_a_unicode_error_before_connecting_is_not_blamed_on_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A file name with a lone surrogate fails while the path is encoded, before any connection.

    The proxy is unusable too, but it is not what failed: the error stays as it was before #298.
    """
    from fabricgate.client.registry_client import InvalidRegistryURLError

    _only_proxy(monkeypatch, "HTTPS_PROXY", "http://a..b:3128")
    _no_dns(monkeypatch)

    with (
        RegistryClient(base_url="https://registry.test/api/v1") as client,
        pytest.raises(InvalidRegistryURLError, match=r"^Invalid registry URL: 'utf-8' codec can't encode"),
    ):
        client.download_artifact("ns", "d", "1.0.0", "xc7z020", "pynq", "design\ud800.bit")


@pytest.mark.parametrize(
    ("status", "body", "content_type", "expected"),
    [
        (200, b"", "application/json", "NetworkError"),
        (200, b"\xff\xfe", "application/json", "NetworkError"),
        (200, b"null", "application/json", "IncompatibleResponseError"),
        (200, b"[]", "application/json", "IncompatibleResponseError"),
        (502, b"<html>Bad Gateway</html>", "text/html", "RegistryError"),
    ],
    ids=["empty", "not-utf8", "null", "array", "html-502"],
)
def test_non_json_and_json_responses_are_told_apart(status: int, body: bytes, content_type: str, expected: str) -> None:
    """Not JSON → a proxy answered (exit 4); JSON the model rejects → incompatible (exit 3); 5xx stays INFRA."""
    from fabricgate.client.errors import FailureKind

    with pytest.raises(RegistryError) as exc_info:
        _make_client(_transport(status, body, content_type)).get_version("ns", "x", "1.0.0")
    assert type(exc_info.value).__name__ == expected
    expected_kind = FailureKind.INVALID if expected == "IncompatibleResponseError" else FailureKind.INFRA
    assert exc_info.value.kind == expected_kind


# ---------------------------------------------------------------------------
# Plain-http tokens, redirects and size limits on artifact transfers (#203)
# ---------------------------------------------------------------------------


def _https_client(handler, token: str | None = "tok") -> RegistryClient:
    """A client for an https registry, with *handler* answering every request (registry and storage)."""
    client = RegistryClient(base_url="https://registry.test/api/v1")
    client._client = httpx2.Client(
        base_url="https://registry.test/api/v1",
        transport=httpx2.MockTransport(handler),
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    return client


def _download(client: RegistryClient) -> bytes:
    return client.download_artifact("ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit")


@pytest.mark.parametrize("base_url", ["http://registry.example/api/v1", "http://10.0.0.5:8000/api/v1"])
def test_a_token_is_not_sent_over_plain_http_to_another_host(base_url: str) -> None:
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    with pytest.raises(InvalidRegistryURLError) as exc_info:
        RegistryClient(base_url=base_url, token="secret-token")
    assert exc_info.value.kind == FailureKind.INVALID
    assert "secret-token" not in str(exc_info.value)
    assert "https" in str(exc_info.value)


@pytest.mark.parametrize(
    ("base_url", "token"),
    [
        ("https://registry.example/api/v1", "t"),
        ("http://registry.example/api/v1", None),
        ("http://localhost:8000/api/v1", "t"),
        ("http://127.0.0.1:9/api/v1", "t"),
        ("http://[::1]:8000/api/v1", "t"),
    ],
)
def test_https_loopback_and_anonymous_plain_http_are_allowed(base_url: str, token: str | None) -> None:
    RegistryClient(base_url=base_url, token=token).close()


@pytest.mark.parametrize(
    "base_url",
    [
        "ws://registry.example/api/v1",
        "ws://localhost:8000/api/v1",
        "wss://registry.example/api/v1",
        "ftp://registry.example/api/v1",
        "registry.example/api/v1",
    ],
)
@pytest.mark.parametrize("token", ["secret-token", None])
def test_a_registry_url_that_is_not_http_or_https_is_refused(base_url: str, token: str | None) -> None:
    """ws is plain http and wss is not checked as https, so neither may carry a token or downloads."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    with pytest.raises(InvalidRegistryURLError) as exc_info:
        RegistryClient(base_url=base_url, token=token)
    assert exc_info.value.kind == FailureKind.INVALID
    assert "secret-token" not in str(exc_info.value)


@pytest.mark.parametrize("status", [413, 415])
def test_payload_too_large_and_unsupported_media_type_are_invalid(status: int) -> None:
    from fabricgate.client.errors import FailureKind
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    error = RegistryError(status, ErrorResponse(error=ErrorDetail(code="X", message="m")))
    assert error.kind == FailureKind.INVALID


def test_download_follows_an_https_redirect_without_the_token() -> None:
    seen: list[tuple[str, str | None]] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen.append((str(request.url), request.headers.get("Authorization")))
        if request.url.host == "registry.test":
            return httpx2.Response(307, headers={"Location": "https://storage.test/obj?sig=1"}, request=request)
        return httpx2.Response(200, content=b"bits", request=request)

    assert _download(_https_client(_handler)) == b"bits"
    assert seen[0][1] == "Bearer tok"
    assert seen[1] == ("https://storage.test/obj?sig=1", None)


def test_download_refuses_a_redirect_from_https_to_http() -> None:
    seen: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(307, headers={"Location": "http://storage.test/obj"}, request=request)

    with pytest.raises(NetworkError, match=r"plain http \(storage.test\)"):
        _download(_https_client(_handler))
    assert len(seen) == 1  # the plain-http URL is never requested


def test_download_a_redirect_without_location_is_an_error_not_an_empty_artifact() -> None:
    client = _make_client(httpx2.MockTransport(lambda r: httpx2.Response(302, request=r)))
    with pytest.raises(NetworkError, match="Unexpected redirect"):
        _download(client)


_SIGNED = "?X-Amz-Credential=AKIAEXAMPLE&X-Amz-Signature=deadbeefSECRET"


def test_download_stops_following_endless_redirects() -> None:
    seen: list[str] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(str(request.url))
        return httpx2.Response(307, headers={"Location": f"https://storage.test/obj{_SIGNED}"}, request=request)

    client = _https_client(_handler)
    with pytest.raises(NetworkError, match="Unexpected redirect") as exc_info:
        _download(client)
    assert len(seen) == client._client.max_redirects + 1
    assert "SECRET" not in str(exc_info.value)  # a presigned URL is never quoted


def test_download_keeps_the_signature_out_of_the_log(caplog: pytest.LogCaptureFixture) -> None:
    """#266: the redirect to storage carries a presigned URL, which httpx2 logs at INFO."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(307, headers={"Location": f"https://storage.test/obj{_SIGNED}"}, request=request)
        return httpx2.Response(200, content=b"bits", request=request)

    with caplog.at_level(logging.INFO):
        assert _download(_https_client(_handler)) == b"bits"

    _assert_logged_without_signature(caplog, 'GET https://storage.test/obj "')


def test_download_leaves_the_requests_of_on_progress_in_the_log(caplog: pytest.LogCaptureFixture) -> None:
    """#266: only the redirect to storage is cut down, not a request the caller sends while the body is read."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(307, headers={"Location": f"https://storage.test/obj{_SIGNED}"}, request=request)
        return httpx2.Response(200, content=b"bits", request=request)

    with caplog.at_level(logging.INFO), httpx2.Client(transport=_transport(200, {})) as other:
        _https_client(_handler).download_artifact(
            "ns",
            "d",
            "1.0.0",
            "xc7z020",
            "pynq",
            "a.bit",
            on_progress=lambda *_: other.get("https://example.test/p?q=kept"),
        )

    assert any("GET https://example.test/p?q=kept " in record.getMessage() for record in caplog.records)


def test_download_keeps_the_signature_out_of_httpcore2_debug_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#271: at DEBUG level, httpcore2.http11 logs response headers including the redirect's presigned Location."""

    def _serve_storage(conn) -> None:
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 4\r\n\r\nbits")

    with _server(_serve_storage, monkeypatch) as storage_url:
        storage_origin = storage_url.removesuffix("/api/v1")
        location = f"{storage_origin}/obj{_SIGNED}"

        def _serve_registry(conn) -> None:
            conn.recv(65536)
            conn.sendall(
                (
                    "HTTP/1.1 307 Temporary Redirect\r\n"
                    f"Location: {location}\r\n"
                    "Connection: close\r\n"
                    "Content-Length: 0\r\n\r\n"
                ).encode()
            )

        with (
            _server(_serve_registry, monkeypatch) as registry_url,
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpcore2"),
            caplog.at_level(logging.DEBUG, logger="httpx2"),
            RegistryClient(base_url=registry_url, timeout=5) as client,
        ):
            assert _download(client) == b"bits"

    _assert_logged_without_signature(caplog, f'GET {storage_origin}/obj "')
    assert "SECRET" not in caplog.text


def test_other_requests_keep_httpcore2_debug_logs(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """#271: httpcore2 DEBUG records are suppressed only during presigned artifact transfers."""

    def _serve(conn) -> None:
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Length: 2\r\n\r\nok")

    with _server(_serve, monkeypatch) as url:
        origin = url.removesuffix("/api/v1")
        with RegistryClient(base_url=url, timeout=5) as client:
            assert _download(client) == b"ok"

        with (
            caplog.at_level(logging.DEBUG),
            caplog.at_level(logging.DEBUG, logger="httpcore2"),
            caplog.at_level(logging.DEBUG, logger="httpx2"),
            httpx2.Client(timeout=5) as other,
        ):
            resp = other.get(f"{origin}/plain?q=kept")
            assert resp.content == b"ok"

    assert any(
        record.name == "httpcore2.http11" and "receive_response_headers.complete" in record.getMessage()
        for record in caplog.records
    )
    assert any(f"GET {origin}/plain?q=kept " in record.getMessage() for record in caplog.records)


def test_download_does_not_quote_an_unusable_location() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(302, headers={"Location": f"https://storage.test:abc/obj{_SIGNED}"}, request=request)

    with pytest.raises(NetworkError, match="Unexpected redirect") as exc_info:
        _download(_https_client(_handler))
    assert "SECRET" not in str(exc_info.value)


def test_download_refuses_a_content_length_over_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client import registry_client
    from fabricgate.client.errors import FailureKind

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 4)
    read: list[bytes] = []

    def _body():
        read.append(b"12345")
        yield b"12345"

    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(200, content=_body(), headers={"Content-Length": "5"}, request=r)
        )
    )
    with pytest.raises(RegistryError, match="larger than") as exc_info:
        _download(client)
    assert exc_info.value.kind == FailureKind.INVALID
    assert read == []  # refused before the body is read


def test_download_stops_reading_past_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client import registry_client
    from fabricgate.client.errors import FailureKind

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 4)
    sent: list[bytes] = []

    def _body():
        for chunk in (b"123", b"45", b"6"):
            sent.append(chunk)
            yield chunk

    client = _make_client(httpx2.MockTransport(lambda r: httpx2.Response(200, content=_body(), request=r)))
    with pytest.raises(RegistryError, match="larger than") as exc_info:
        _download(client)
    assert exc_info.value.kind == FailureKind.INVALID
    assert sent == [b"123", b"45"]


def test_download_reads_only_a_bounded_prefix_of_an_error_body() -> None:
    """An error from the storage cannot make the client read an endless body past the artifact limit."""
    sent: list[int] = []

    def _body():
        for i in range(1000):
            sent.append(i)
            yield b"x" * 1024

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(307, headers={"Location": "https://storage.test/obj"}, request=request)
        return httpx2.Response(500, content=_body(), request=request)

    with pytest.raises(RegistryError) as exc_info:
        _download(_https_client(_handler))
    assert exc_info.value.status_code == 500
    assert len(sent) < 100


def test_download_error_envelope_is_still_parsed_from_a_compressed_body() -> None:
    import gzip

    envelope = b'{"error": {"code": "RATE_LIMITED", "message": "slow down"}}'

    def _handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            429,
            content=gzip.compress(envelope),
            headers={"Content-Encoding": "gzip", "Content-Type": "application/json", "Retry-After": "7"},
            request=request,
        )

    with pytest.raises(RegistryError) as exc_info:
        _download(_https_client(_handler))
    assert exc_info.value.error.error.code == "RATE_LIMITED"
    assert exc_info.value.retry_after == "7"


def test_download_at_the_limit_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 4)
    client = _make_client(httpx2.MockTransport(lambda r: httpx2.Response(200, content=iter([b"12", b"34"]), request=r)))
    assert _download(client) == b"1234"


# ---- download_artifact_to_file: the same checks, without holding the artifact in memory ----


def _download_to(client: RegistryClient, dest: Path, **kwargs: Any) -> tuple[int, str]:
    return client.download_artifact_to_file("ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", dest, **kwargs)


def _answering(**kwargs: Any):
    """A handler that redirects from the registry to storage, which answers with *kwargs*."""

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(307, headers={"Location": f"https://storage.test/obj{_SIGNED}"}, request=request)
        return httpx2.Response(request=request, **kwargs)

    return _handler


def test_download_to_file_returns_the_size_and_digest_of_the_decoded_bytes(tmp_path: Path) -> None:
    raw = bytes(range(256)) * 40
    wire = gzip.compress(raw)
    headers = {"Content-Length": str(len(wire)), "Content-Encoding": "gzip"}
    dest = tmp_path / "a.bit"
    dest.write_bytes(b"old")
    in_memory: list[tuple[int, int | None]] = []
    to_file: list[tuple[int, int | None]] = []

    def _client() -> RegistryClient:
        return _https_client(_answering(status_code=200, content=iter([wire[:-8], wire[-8:]]), headers=headers))

    assert _download_to(_client(), dest, on_progress=lambda *a: to_file.append(a)) == (
        len(raw),
        hashlib.sha256(raw).hexdigest(),
    )
    assert dest.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [dest]
    _client().download_artifact(
        "ns", "d", "1.0.0", "xc7z020", "pynq", "a.bit", on_progress=lambda *a: in_memory.append(a)
    )
    assert to_file == in_memory
    assert to_file[0] == (0, len(wire)) and to_file[-1] == (len(wire), len(wire))


def test_download_to_file_writes_each_chunk_before_it_reads_the_next(tmp_path: Path) -> None:
    """The point of the method: the body is on disk as it arrives, not collected first."""
    on_disk: list[int] = []
    chunk = b"x" * (1024 * 1024)

    def _body():
        for _ in range(4):
            on_disk.append(sum(p.stat().st_size for p in tmp_path.iterdir()))
            yield chunk

    _download_to(_https_client(_answering(status_code=200, content=_body())), tmp_path / "a.bit")
    assert on_disk == [0, len(chunk), 2 * len(chunk), 3 * len(chunk)]


def _cut_off():
    yield b"12"
    raise httpx2.ReadError("connection reset")


@pytest.mark.parametrize(
    ("answer", "error", "message"),
    [
        ({"status_code": 200, "content": b"12345"}, "ResponseTooLargeError", "larger than"),
        ({"status_code": 200, "content": lambda: iter([b"123", b"45"])}, "ResponseTooLargeError", "larger than"),
        ({"status_code": 200, "content": _cut_off}, "NetworkError", "connection reset"),
        ({"status_code": 500, "content": b"x"}, "RegistryError", "HTTP_500"),
        ({"status_code": 307, "headers": {"Location": "http://storage.test/obj"}}, "NetworkError", "plain http"),
        ({"status_code": 307, "headers": {"Location": "https://storage.test/obj?SECRET"}}, "NetworkError", "redirect"),
        ({"status_code": 302}, "NetworkError", "Unexpected redirect"),
    ],
    ids=["length", "decoded-size", "cut-off", "error", "downgrade", "endless-redirects", "no-location"],
)
def test_download_to_file_failure_keeps_dest_and_leaves_no_temporary_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, answer: dict[str, Any], error: str, message: str
) -> None:
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 4)
    if callable(answer.get("content")):
        answer = {**answer, "content": answer["content"]()}
    dest = tmp_path / "a.bit"
    dest.write_bytes(b"old")

    with pytest.raises(RegistryError, match=message) as exc_info:
        _download_to(_https_client(_answering(**answer)), dest)

    assert type(exc_info.value).__name__ == error
    assert "SECRET" not in str(exc_info.value)
    assert dest.read_bytes() == b"old"
    assert list(tmp_path.iterdir()) == [dest]


def test_download_to_file_refuses_a_content_length_over_the_limit_before_reading(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 4)
    read: list[int] = []

    def _body():
        read.append(1)
        yield b"12345"

    client = _https_client(_answering(status_code=200, content=_body(), headers={"Content-Length": "5"}))
    with pytest.raises(RegistryError, match="larger than"):
        _download_to(client, tmp_path / "a.bit")
    assert read == []
    assert list(tmp_path.iterdir()) == []


def test_download_to_file_is_held_to_the_minimum_rate(clock: _Clock, tmp_path: Path) -> None:
    client = _https_client(
        _answering(
            status_code=200, content=_slow(clock, [], 2.0, 64, b"x" * 1024), headers={"Content-Length": str(64 * 1024)}
        )
    )
    with pytest.raises(NetworkError, match="longer than 68 seconds"):
        _download_to(client, tmp_path / "a.bit")
    assert list(tmp_path.iterdir()) == []


def test_download_to_file_keeps_the_signature_out_of_the_log(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        _download_to(_https_client(_answering(status_code=200, content=b"bits")), tmp_path / "a.bit")
    _assert_logged_without_signature(caplog, 'GET https://storage.test/obj "')


def test_download_to_file_reports_a_file_system_error_as_it_is(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A full disk is not a network error."""
    from fabricgate.client import _files

    def _fail(*_a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(_files.os, "replace", _fail)
    with pytest.raises(OSError, match="disk full"):
        _download_to(_https_client(_answering(status_code=200, content=b"bits")), tmp_path / "a.bit")
    assert list(tmp_path.iterdir()) == []


def test_download_in_memory_holds_one_copy() -> None:
    """Collecting chunks and joining them needs twice the artifact's size."""
    import tracemalloc

    size = 32 * 1024 * 1024
    client = _https_client(_answering(status_code=200, content=(b"x" * 65536 for _ in range(size // 65536))))
    tracemalloc.start()
    try:
        assert len(_download(client)) == size
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 1.5 * size


def _upload_ticket(url: str):
    from fabricgate.models.api.responses import ArtifactUploadTicket

    return ArtifactUploadTicket(filename="design.bit", sha256="a" * 64, url=url, headers={})


def test_upload_refuses_a_plain_http_url_from_an_https_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(*_args: object, **_kwargs: object) -> httpx2.Response:
        raise AssertionError("must not PUT over plain http")

    _patch_put(monkeypatch, _fail)
    client = _https_client(lambda r: httpx2.Response(200, request=r))
    with pytest.raises(NetworkError, match="https"):
        client.upload_artifact(_upload_ticket("http://storage.example.com/put"), b"data")


def test_upload_to_a_plain_http_registry_may_use_a_plain_http_url(monkeypatch: pytest.MonkeyPatch) -> None:
    """A local registry (http) hands out http URLs for its local storage."""
    _patch_put(monkeypatch, lambda url, **_kw: httpx2.Response(200, request=httpx2.Request("PUT", url)))
    _make_client(_transport(200, {})).upload_artifact(_upload_ticket("http://127.0.0.1:9000/put"), b"data")


@pytest.mark.parametrize("status", [204, 301, 302, 307])
def test_upload_succeeds_only_on_2xx(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    def _put(url: str, **_kwargs: object) -> httpx2.Response:
        return httpx2.Response(
            status, headers={"Location": "https://login.example"}, request=httpx2.Request("PUT", url)
        )

    _patch_put(monkeypatch, _put)
    client = _make_client(_transport(200, {}))
    ticket = _upload_ticket("https://storage.example.com/put")
    if status == 204:
        client.upload_artifact(ticket, b"data")
        return
    with pytest.raises(NetworkError, match=f"failed with {status}"):
        client.upload_artifact(ticket, b"data")


# ---- Response size limits: every body the client reads is read with a bound ----

_KIB = b" " * 1024


def _counted(sent: list[int], count: int = 1000):
    """A body of *count* KiB chunks that records each chunk the client pulls."""
    for i in range(count):
        sent.append(i)
        yield _KIB


_READS = {
    "version detail (Design Index)": lambda c: c.get_version("ns", "d", "1.0.0"),
    "search": lambda c: c.search_designs(q="x"),
    "platform manifest": lambda c: c.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq"),
    "device authorization": lambda c: c.device_authorization(),
    "token": lambda c: c.token_exchange(grant_type="refresh_token", refresh_token="r"),
    "upload tickets": lambda c: c.create_artifact_uploads(
        "ns", "d", [{"filename": "a.bit", "sha256": "a" * 64, "size": 1}]
    ),
    "publish": lambda c: c.publish_version("ns", "d", "1.0.0", {"index": b"schema: x"}),
}


@pytest.mark.parametrize("call", _READS.values(), ids=_READS.keys())
def test_a_response_over_the_limit_is_refused_while_it_is_read(monkeypatch: pytest.MonkeyPatch, call) -> None:
    from fabricgate.client import registry_client
    from fabricgate.client.errors import FailureKind

    monkeypatch.setattr(registry_client, "MAX_RESPONSE_BYTES", 4 * 1024)
    sent: list[int] = []
    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(
                200, content=_counted(sent), headers={"Content-Type": "application/json"}, request=r
            )
        )
    )
    with pytest.raises(NetworkError, match="larger than 4096 bytes") as exc_info:
        call(client)
    assert exc_info.value.kind == FailureKind.INFRA
    assert len(sent) < 10  # stopped right after the limit, not at the end of the 1000 chunks


def test_a_response_at_the_limit_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_RESPONSE_BYTES", 10)
    client = _make_client(_transport(200, b"schema: x\n", "application/x-yaml"))
    assert client.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq") == b"schema: x\n"


def test_a_compressed_response_is_measured_after_decoding(monkeypatch: pytest.MonkeyPatch) -> None:
    import gzip

    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_RESPONSE_BYTES", 4 * 1024)
    body = gzip.compress(b" " * (1024 * 1024))
    assert len(body) < 4 * 1024
    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(200, content=body, headers={"Content-Encoding": "gzip"}, request=r)
        )
    )
    with pytest.raises(NetworkError, match="larger than"):
        client.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq")


@pytest.mark.parametrize("status", [401, 404, 500])
def test_an_endless_error_body_keeps_its_status(status: int) -> None:
    """Only a bounded prefix of an error is read; the status still decides the failure kind."""
    sent: list[int] = []
    client = _make_client(httpx2.MockTransport(lambda r: httpx2.Response(status, content=_counted(sent), request=r)))
    with pytest.raises(RegistryError) as exc_info:
        client.get_version("ns", "d", "1.0.0")
    assert exc_info.value.status_code == status
    assert exc_info.value.error.error.code == f"HTTP_{status}"
    assert len(sent) < 100  # 64 KiB of the 1000 KiB


@pytest.mark.parametrize("call", [lambda c: c.get_version("ns", "d", "1.0.0"), _download], ids=["api", "download"])
def test_an_error_body_over_the_limit_is_not_read_as_an_envelope(call) -> None:
    """A complete envelope at the start of a longer body does not count: the status alone is reported."""
    from fabricgate.client.errors import FailureKind

    def _body():
        yield b'{"error": {"code": "SHELL_NOT_FOUND", "message": "no shell"}}'
        yield from _counted([], 100)  # the 64 KiB prefix is still valid JSON
        yield b"x"

    client = _https_client(lambda r: httpx2.Response(409, content=_body(), request=r))
    with pytest.raises(RegistryError) as exc_info:
        call(client)
    assert exc_info.value.error.error.code == "HTTP_409"
    assert exc_info.value.kind == FailureKind.INVALID


def test_upload_reads_only_a_bounded_prefix_of_a_storage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []

    def _put(url: str, **_kwargs: object) -> httpx2.Response:
        return httpx2.Response(400, content=_counted(sent), request=httpx2.Request("PUT", url))

    _patch_put(monkeypatch, _put)
    client = _make_client(_transport(200, {}))
    with pytest.raises(NetworkError, match="failed with 400"):
        client.upload_artifact(_upload_ticket("https://storage.example.com/put"), b"data")
    assert len(sent) < 100


def test_upload_does_not_read_a_successful_storage_response(monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []
    _patch_put(
        monkeypatch, lambda url, **_kw: httpx2.Response(200, content=_counted(sent), request=httpx2.Request("PUT", url))
    )
    _make_client(_transport(200, {})).upload_artifact(_upload_ticket("https://storage.example.com/put"), b"data")
    assert sent == []


def test_upload_a_storage_error_cut_off_while_read_is_a_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def _body():
        yield b"<Error>"
        raise httpx2.ReadError("connection reset")

    _patch_put(
        monkeypatch, lambda url, **_kw: httpx2.Response(400, content=_body(), request=httpx2.Request("PUT", url))
    )
    with pytest.raises(NetworkError, match="connection reset"):
        _make_client(_transport(200, {})).upload_artifact(_upload_ticket("https://storage.example.com/put"), b"data")


# ---- Read deadlines: a body sent slowly, each piece within the read timeout, is given up on (#234) ----


class _Clock:
    """Stands in for ``monotonic`` in registry_client; a test body moves it forward as it sends."""

    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    from fabricgate.client import registry_client

    fake = _Clock()
    monkeypatch.setattr(registry_client, "monotonic", fake)
    return fake


def _slow(clock: _Clock, sent: list[int], seconds: float, count: int = 1000, chunk: bytes = _KIB):
    """A body of *count* chunks, each sent *seconds* after the last: well within the read timeout."""
    for i in range(count):
        clock.now += seconds
        sent.append(i)
        yield chunk


@pytest.mark.parametrize("call", _READS.values(), ids=_READS.keys())
def test_a_response_sent_slowly_is_given_up_after_the_deadline(clock: _Clock, call) -> None:
    from fabricgate.client.errors import FailureKind

    sent: list[int] = []
    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(
                200, content=_slow(clock, sent, 1.0), headers={"Content-Type": "application/json"}, request=r
            )
        )
    )
    with pytest.raises(NetworkError, match="longer than 120 seconds") as exc_info:
        call(client)
    assert exc_info.value.kind == FailureKind.INFRA
    assert len(sent) == 121  # given up at 121 s, not read to the end of the 1000 KiB


def test_a_response_that_ends_within_the_deadline_is_read(clock: _Clock) -> None:
    client = _make_client(
        httpx2.MockTransport(lambda r: httpx2.Response(200, content=_slow(clock, [], 1.0, 120, b" "), request=r))
    )
    assert client.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq") == b" " * 120


@pytest.mark.parametrize("call", [lambda c: c.get_version("ns", "d", "1.0.0"), _download], ids=["api", "download"])
def test_an_error_body_sent_slowly_is_given_up_after_the_deadline(clock: _Clock, call) -> None:
    sent: list[int] = []
    client = _https_client(lambda r: httpx2.Response(500, content=_slow(clock, sent, 1.0, chunk=b"x"), request=r))
    with pytest.raises(NetworkError, match="longer than 120 seconds"):
        call(client)
    assert len(sent) == 121


def test_a_download_must_average_the_minimum_rate_over_its_length(clock: _Clock) -> None:
    """64 KiB announced: 60 s + 64 KiB at 8 KiB/s = 68 s, whatever the size limit."""
    from fabricgate.client.errors import FailureKind

    sent: list[int] = []
    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(
                200, content=_slow(clock, sent, 2.0, 64), headers={"Content-Length": str(64 * 1024)}, request=r
            )
        )
    )
    with pytest.raises(NetworkError, match="longer than 68 seconds") as exc_info:
        _download(client)
    assert exc_info.value.kind == FailureKind.INFRA
    assert len(sent) == 35  # given up at 70 s, half way through


def test_a_download_without_a_length_is_budgeted_for_the_size_limit(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 64 * 1024)  # 60 s + 64 KiB at 8 KiB/s = 68 s
    sent: list[int] = []
    client = _make_client(
        httpx2.MockTransport(lambda r: httpx2.Response(200, content=_slow(clock, sent, 2.0), request=r))
    )
    with pytest.raises(NetworkError, match="longer than 68 seconds"):
        _download(client)
    assert len(sent) == 35


def test_a_download_is_not_held_to_the_api_deadline(clock: _Clock) -> None:
    """1 MiB at 1 KiB per 0.15 s takes 154 s: past 120 s, within 60 s + 1 MiB at 8 KiB/s = 188 s."""
    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(
                200, content=_slow(clock, [], 0.15, 1024), headers={"Content-Length": str(1024 * 1024)}, request=r
            )
        )
    )
    assert len(_download(client)) == 1024 * 1024


_GZIP_HEADER = b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x00\xff"
_EMPTY_DEFLATE_BLOCK = b"\x00\x00\x00\xff\xff"  # a stored block of no bytes: decodes to nothing


@pytest.mark.parametrize(
    ("call", "seconds"),
    [(lambda c: c.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq"), 120), (_download, 68)],
    ids=["api", "download"],
)
def test_a_compressed_body_that_decodes_to_nothing_is_given_up_too(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch, call, seconds: int
) -> None:
    """No decoded byte arrives, so neither the size limit nor a check on decoded chunks would ever end the read."""
    import zlib

    from fabricgate.client import registry_client

    assert zlib.decompressobj(zlib.MAX_WBITS | 16).decompress(_GZIP_HEADER + _EMPTY_DEFLATE_BLOCK * 3) == b""
    monkeypatch.setattr(registry_client, "MAX_DOWNLOAD_BYTES", 64 * 1024)
    sent: list[int] = []

    def _body():
        yield _GZIP_HEADER
        yield from _slow(clock, sent, 1.0, chunk=_EMPTY_DEFLATE_BLOCK)

    client = _make_client(
        httpx2.MockTransport(
            lambda r: httpx2.Response(200, content=_body(), headers={"Content-Encoding": "gzip"}, request=r)
        )
    )
    with pytest.raises(NetworkError, match=f"longer than {seconds} seconds"):
        call(client)
    assert len(sent) == seconds + 1


def test_upload_gives_up_on_a_storage_error_sent_slowly(clock: _Clock, monkeypatch: pytest.MonkeyPatch) -> None:
    sent: list[int] = []
    _patch_put(
        monkeypatch,
        lambda url, **_kw: httpx2.Response(
            400, content=_slow(clock, sent, 1.0, chunk=b"x"), request=httpx2.Request("PUT", url)
        ),
    )
    with pytest.raises(NetworkError, match=r"uploading design\.bit: .*longer than 120 seconds"):
        _make_client(_transport(200, {})).upload_artifact(_upload_ticket("https://storage.example.com/put"), b"data")
    assert len(sent) == 121


# ---- The deadline also covers the wait for the response headers (#245) ----
# Over a real loopback socket: MockTransport answers without a connection, so it never waits for headers.


@contextmanager
def _server(handle, monkeypatch: pytest.MonkeyPatch):
    """A registry on a loopback port that calls *handle(conn)* for each connection, one at a time."""
    import socket
    import threading

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)  # 127.0.0.1 must be reached directly
    stop = threading.Event()

    def _serve(server: socket.socket) -> None:
        while not stop.is_set():
            try:
                conn, _ = server.accept()
            except TimeoutError:
                continue
            with conn, contextlib.suppress(OSError):  # the client gives up and closes the connection
                handle(conn)

    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(0.1)
        thread = threading.Thread(target=_serve, args=(server,), daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.getsockname()[1]}/api/v1"
        finally:
            stop.set()
            thread.join(5)


def _headers_a_line_at_a_time(conn) -> None:
    """3 s of response headers, each line 0.1 s after the last: well within the read timeout."""
    conn.recv(65536)
    conn.sendall(b"HTTP/1.1 200 OK\r\n")
    for _ in range(30):
        time.sleep(0.1)
        conn.sendall(b"X-Slow: y\r\n")
    conn.sendall(b"Content-Length: 2\r\n\r\n{}")


@pytest.mark.parametrize(
    ("call", "limit"),
    [
        (lambda c: c.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq"), "RESPONSE_READ_SECONDS"),
        (_download, "DOWNLOAD_GRACE_SECONDS"),
    ],
    ids=["api", "download"],
)
def test_response_headers_sent_slowly_are_given_up_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch, call, limit: str
) -> None:
    from fabricgate.client import registry_client
    from fabricgate.client.errors import FailureKind

    monkeypatch.setattr(registry_client, limit, 1.0)
    with _server(_headers_a_line_at_a_time, monkeypatch) as url, RegistryClient(base_url=url, timeout=5) as client:
        started = time.monotonic()
        with pytest.raises(NetworkError, match="longer than 1 seconds") as exc_info:
            call(client)
        elapsed = time.monotonic() - started
    assert exc_info.value.kind == FailureKind.INFRA
    assert elapsed < 2.5  # given up at 1 s, not after the 3 s of headers


def test_each_request_on_a_kept_alive_connection_gets_its_own_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    """Two answers 0.6 s each on one connection: 1.2 s in all, past the 1 s that each request has."""
    from fabricgate.client import registry_client

    monkeypatch.setattr(registry_client, "RESPONSE_READ_SECONDS", 1.0)
    connections: list[object] = []

    def _answer_slowly(conn) -> None:
        connections.append(conn)
        for _ in range(2):
            conn.recv(65536)
            time.sleep(0.6)
            conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")

    with _server(_answer_slowly, monkeypatch) as url, RegistryClient(base_url=url, timeout=5) as client:
        for _ in range(2):
            assert client.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq") == b"ok"
    assert len(connections) == 1


def test_a_tls_connection_is_held_to_the_deadline_too(clock: _Clock) -> None:
    """https is read through the stream that start_tls returns, so that one must stop at the deadline as well."""
    import ssl

    import httpcore2

    from fabricgate.client import registry_client

    timeouts: list[float | None] = []

    class _Stream(httpcore2.NetworkStream):
        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            timeouts.append(timeout)
            clock.now += 1.0
            return b"x"

        def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore2.NetworkStream:
            return _Stream()

    class _Backend(httpcore2.NetworkBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            return _Stream()

    plain = registry_client._DeadlineBackend(_Backend()).connect_tcp("registry.test", 443)
    tls = plain.start_tls(ssl.create_default_context(), "registry.test")
    with registry_client._within(3.0), pytest.raises(httpcore2.ReadTimeout, match="longer than 3 seconds"):
        for _ in range(4):  # bounded, so a stream left unwrapped fails instead of reading forever
            tls.read(1, timeout=30.0)
    assert timeouts == [3.0, 2.0, 1.0]  # each read cut to the time left, then none past the deadline


def test_connecting_and_sending_are_not_counted(clock: _Clock) -> None:
    """Through a CONNECT proxy the first read is the proxy's answer; the TLS handshake and the request after it
    (a publish can be large) must not use up the deadline."""
    import ssl

    import httpcore2

    from fabricgate.client import registry_client

    class _Stream(httpcore2.NetworkStream):
        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            clock.now += 1.0
            return b"x"

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            clock.now += 200.0

        def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore2.NetworkStream:
            clock.now += 200.0
            return _Stream()

    class _Backend(httpcore2.NetworkBackend):
        def connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
            clock.now += 200.0
            return _Stream()

    with registry_client._within(3.0):
        tunnel = registry_client._DeadlineBackend(_Backend()).connect_tcp("proxy.test", 8080)
        tunnel.write(b"CONNECT registry.test:443 HTTP/1.1\r\n\r\n")
        tunnel.read(1)  # the proxy's answer: the clock starts
        tls = tunnel.start_tls(ssl.create_default_context(), "registry.test")
        tls.write(b"POST /api/v1/... HTTP/1.1\r\n\r\n")
        tls.read(1)
        tls.read(1)  # 3 s of reading in all
        with pytest.raises(httpcore2.ReadTimeout, match="longer than 3 seconds"):
            tls.read(1)


@pytest.mark.parametrize(
    ("base_url", "proxy", "host"),
    [
        ("https://registry.test/api/v1", None, ("registry.test", 443)),
        ("https://registry.test/api/v1", "HTTPS_PROXY", ("proxy.test", 8080)),
        ("http://127.0.0.1:9/api/v1", "HTTP_PROXY", ("proxy.test", 8080)),
    ],
    ids=["https", "https-proxy", "http-proxy"],
)
def test_the_deadline_reaches_every_connection_httpx2_opens(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch, base_url: str, proxy: str | None, host: tuple[str, int]
) -> None:
    """Through httpx2 and httpcore2 themselves, with only the socket faked.

    RegistryClient reaches the network backend through private attributes of both (httpcore2 is pinned to the
    versions this passes on), so this fails when a new version renames them or stops using the backend there.
    """
    import httpcore2

    from fabricgate.client import registry_client

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    if proxy is not None:
        monkeypatch.setenv(proxy, "http://proxy.test:8080")
    monkeypatch.setattr(registry_client, "RESPONSE_READ_SECONDS", 3.0)
    connected: list[tuple[str, int]] = []

    class _Socket(httpcore2.NetworkStream):
        """Answers a CONNECT at once, then sends the response headers a line a second: 12 s in all."""

        def __init__(self) -> None:
            self._connect = False
            self._answer = [b"HTTP/1.1 200 OK\r\n", *[b"X-Slow: y\r\n"] * 10, b"Content-Length: 2\r\n\r\n{}"]

        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            self._connect = self._connect or buffer.startswith(b"CONNECT ")

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            if self._connect:
                self._connect = False
                return b"HTTP/1.1 200 Connection established\r\n\r\n"
            clock.now += 1.0
            return self._answer.pop(0) if self._answer else b""

        def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore2.NetworkStream:
            return self

        def close(self) -> None:
            pass

    def _connect_tcp(self, host, port, timeout=None, local_address=None, socket_options=None):
        connected.append((host, port))
        return _Socket()

    monkeypatch.setattr(httpcore2.SyncBackend, "connect_tcp", _connect_tcp)
    with RegistryClient(base_url=base_url) as client, pytest.raises(NetworkError, match="longer than 3 seconds"):
        client.get_platform_manifest_bytes("ns", "d", "1.0.0", "xc7z020", "pynq")
    assert connected == [host]  # through the proxy, when one is set
    assert clock.now == 3.0  # the headers were cut at the deadline, not read in full and caught at the body


@pytest.mark.parametrize(
    "answer",
    [
        [b"HTTP/1.1 200 OK\r\n", *[b"X-Slow: y\r\n"] * 10, b"Content-Length: 0\r\n\r\n"],
        [b"HTTP/1.1 400 Bad Request\r\nContent-Length: 10\r\n\r\n", *[b"x"] * 10],
    ],
    ids=["headers", "error-body"],
)
def test_the_upload_waits_for_storage_within_the_deadline(
    clock: _Clock, monkeypatch: pytest.MonkeyPatch, answer: list[bytes]
) -> None:
    """Storage's answer to the PUT, headers and error body, has one deadline; sending the artifact is not counted.

    Through httpx2 and httpcore2 with only the socket faked, as above. The PUT carries none of the registry's headers.
    """
    import httpcore2

    from fabricgate.client import registry_client

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setattr(registry_client, "RESPONSE_READ_SECONDS", 3.0)
    written = bytearray()
    write_timeouts: set[float | None] = set()
    reads: list[int] = []

    class _Socket(httpcore2.NetworkStream):
        def write(self, buffer: bytes, timeout: float | None = None) -> None:
            written.extend(buffer)
            write_timeouts.add(timeout)
            clock.now += 100.0  # a large artifact on a slow uplink

        def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
            reads.append(len(reads))
            clock.now += 1.0
            return answer[len(reads) - 1] if len(reads) <= len(answer) else b""

        def start_tls(self, ssl_context, server_hostname=None, timeout=None) -> httpcore2.NetworkStream:
            return self

        def close(self) -> None:
            pass

    monkeypatch.setattr(httpcore2.SyncBackend, "connect_tcp", lambda *_args, **_kwargs: _Socket())
    with RegistryClient(base_url="https://registry.test/api/v1", token="tok") as client:
        with pytest.raises(NetworkError, match=r"uploading design\.bit: .*longer than 3 seconds"):
            client.upload_artifact(_upload_ticket("https://storage.test/put"), b"data")
    assert len(reads) == 3  # cut at 3 s of waiting, from the first byte of the answer, not at the body
    assert written.startswith(b"PUT /put ") and written.endswith(b"data")
    assert write_timeouts == {None}  # no write timeout: the upload is a single PUT that cannot be resumed
    assert b"authorization" not in written.lower()


# ---------------------------------------------------------------------------
# A malformed response leaves no secret in the exception (GHSA-wc7x-pwhc-rjx6)
# ---------------------------------------------------------------------------

# Obviously fake and low in entropy, with a head and a tail that appear nowhere else.
_SECRET = "fgk_HEAD" + "x" * 24 + "TAIL9"


def _assert_secret_absent(exc: BaseException, *also: str) -> None:
    """Neither end of _SECRET, nor any of *also*, is in *exc*'s text or traceback, nor in a cause or context it chains
    or their attributes.

    Both ends are searched: pydantic shortens a long ``input_value`` in the middle. A request's headers are read raw:
    their repr hides Authorization.
    """
    texts = ["".join(traceback.format_exception(exc))]
    pending: list[BaseException | None] = [exc]
    seen: set[int] = set()
    while pending:
        e = pending.pop()
        if e is None or id(e) in seen:
            continue
        seen.add(id(e))
        texts += [str(e), repr(e), repr(e.args)]
        # dir(), not vars(): UnicodeDecodeError.object is not in __dict__.
        for name in (name for name in dir(e) if not name.startswith("__")):
            try:
                value = getattr(e, name, None)
            except RuntimeError:  # httpx2's ``request`` when none is attached
                continue
            texts.append(repr(value))
            if isinstance(value, httpx2.Request):
                texts += [str(value.url), repr(value.headers.raw)]
        if isinstance(e, ValidationError):
            texts.append(repr(e.errors()))
        pending += [e.__cause__, e.__context__]
    assert not [part for part in (_SECRET[:8], _SECRET[-5:], *also) for text in texts if part in text]


def _token(c: RegistryClient) -> object:
    return c.token_exchange(grant_type="g")


def _api_key(c: RegistryClient) -> object:
    return c.create_api_key("ci", ["public:read"])


@pytest.mark.parametrize(
    ("call", "body"),
    [
        # A missing field: pydantic quotes the whole object as the input.
        (_token, {"token": _SECRET, "expires_at": _NOW}),
        (_token, {"access_token": _SECRET, "refresh_token": _SECRET, "token_type": "Bearer"}),
        (_api_key, {"id": 1, "name": "ci", "key": _SECRET, "scopes": []}),
        (
            lambda c: c.create_webhook("ns", "https://example.com/hook", ["design.published"]),
            {"id": 1, "url": "https://example.com/hook", "events": [], "secret": _SECRET, "status": "active"},
        ),
        # The secret itself of the wrong type.
        (_token, {"token": [_SECRET], "expires_at": _NOW, "scopes": []}),
        (_api_key, {"id": 1, "name": "ci", "key": {"value": _SECRET}, "scopes": [], "created_at": _NOW}),
        # JSON to json.loads but not to pydantic: pydantic quotes the whole body as the input.
        (_token, b'\xef\xbb\xbf{"token": "' + _SECRET.encode() + b'"}'),
        (_token, b'{"token": "\\ud800' + _SECRET.encode() + b'"}'),
        # Not JSON: the decode error keeps the whole text (JSONDecodeError.doc, UnicodeDecodeError.object).
        (_token, f"access_token={_SECRET}&token_type=bearer".encode()),
        (_token, _SECRET.encode() + b"\xff"),
        (_api_key, b'{"id": 1, "key": "' + _SECRET.encode() + b'"'),
        (lambda c: c.device_authorization(), f"device_code={_SECRET}&user_code=U".encode()),
    ],
    ids=[
        "token-missing",
        "oauth-token-missing",
        "api-key-missing",
        "webhook-secret-missing",
        "token-wrong-type",
        "api-key-wrong-type",
        "token-utf8-bom",
        "token-lone-surrogate",
        "token-form-encoded",
        "token-not-utf8",
        "api-key-cut-off",
        "device-code-form-encoded",
    ],
)
def test_a_malformed_response_leaves_no_secret_in_the_exception(call, body: dict | bytes) -> None:
    with pytest.raises(RegistryError) as exc_info:
        call(_make_client(_transport(200, body)))
    _assert_secret_absent(exc_info.value)


@pytest.mark.parametrize(
    ("body", "message"),
    [
        (
            b'{"token": "t", "expires_at": "2030-01-01T00:00:00Z"}',
            "The registry's response (HTTP 200, 52 bytes) does not match the expected LoginResponse: "
            "scopes: missing. Is fabricgate up to date?",
        ),
        (
            b"token=t",
            "Unexpected response from the registry (HTTP 200, application/json, 7 bytes), not a token response.",
        ),
    ],
    ids=["incompatible", "not-json"],
)
def test_a_rejected_response_is_described_by_field_error_type_and_size(body: bytes, message: str) -> None:
    """What the dropped pydantic / JSON error told about the body, without quoting it."""
    with pytest.raises(RegistryError) as exc_info:
        _make_client(_transport(200, body)).token_exchange(grant_type="g")
    assert str(exc_info.value).startswith(message)


# Deep enough for json to raise RecursionError on Python 3.11 to 3.13, and within the 64 KiB read of an error body.
_TOO_DEEP = b'{"t": "' + _SECRET.encode() + b'", "a": ' + b"[" * 50_000


def test_an_error_body_that_cannot_be_read_leaves_no_secret_in_the_exception() -> None:
    """The OAuth fallback reads an error body the envelope check rejected; what it raises must not chain that check.

    Nested past the recursion limit, the body makes json raise a RecursionError (not a ValueError): like any other
    error body that is not JSON, it becomes a RegistryError with the HTTP status.
    """
    with pytest.raises(RegistryError) as exc_info:
        _make_client(_transport(400, _TOO_DEEP)).token_exchange(grant_type="g")
    assert exc_info.value.status_code == 400
    assert exc_info.value.error is not None
    assert exc_info.value.error.error.code == "HTTP_400"
    _assert_secret_absent(exc_info.value)


@pytest.mark.parametrize("call", [_token, _api_key, lambda c: c.device_authorization()])
def test_a_response_nested_too_deeply_is_not_json(call) -> None:
    """json raises a RecursionError, not a ValueError, for it; it is reported like any other body that is not JSON."""
    with pytest.raises(NetworkError, match="Unexpected response from the registry") as exc_info:
        call(_make_client(_transport(200, _TOO_DEEP)))
    _assert_secret_absent(exc_info.value)


@pytest.mark.parametrize(
    "expires_in",
    [-1, 10**12, 10**30, "3600", 3600.5, True],
    ids=["negative", "past-year-9999", "past-timedelta", "string", "fraction", "bool"],
)
def test_an_unusable_expires_in_is_an_incompatible_response(expires_in: object) -> None:
    """A lifetime that is negative, too large for a datetime or not an integer is rejected; the token is not quoted."""
    body = {"access_token": _SECRET, "expires_in": expires_in, "token_type": "Bearer"}
    with pytest.raises(IncompatibleResponseError, match="expires_in") as exc_info:
        _make_client(_transport(200, body)).token_exchange(grant_type="g")
    _assert_secret_absent(exc_info.value)


def test_sdk_login_error_leaves_no_token_in_the_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    """The SDK chains the RegistryError (SDKError ... from exc), so the whole chain a program logs is checked."""
    import fabricgate.sdk.auth as sdk_auth
    from fabricgate.sdk import api as sdk_api

    device = {"device_code": "D", "user_code": "U", "verification_uri": "https://x/d", "interval": 1}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/oauth/device_authorization"):
            return httpx2.Response(200, json=device)
        return httpx2.Response(200, json={"access_token": _SECRET, "token_type": "Bearer"})

    class _MockTransportClient(RegistryClient):
        def __init__(self, base_url: str, token: str | None = None, **kwargs: Any) -> None:
            super().__init__(base_url=base_url, token=token, **kwargs)
            self._client = httpx2.Client(base_url=base_url, transport=httpx2.MockTransport(_handler))

    monkeypatch.setattr(sdk_auth, "RegistryClient", _MockTransportClient)
    monkeypatch.setattr(sdk_auth.time, "sleep", lambda _seconds: None)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.login(registry="https://registry.test/api/v1")
    _assert_secret_absent(exc_info.value)


# ---------------------------------------------------------------------------
# A transport failure leaves no token or signed URL in the exception (GHSA-p4cr-hqg5-vfj2)
# ---------------------------------------------------------------------------

# A presigned storage URL whose signature is the fake secret.
_SIGNED_URL = "https://storage.test/bucket/a.bit?X-Amz-Credential=fake&X-Amz-Signature=" + _SECRET


def _fail(error: httpx2.HTTPError) -> httpx2.Response:
    raise error


def _cut_off(request: httpx2.Request) -> httpx2.Response:
    def _body():
        yield b'{"used_bytes": '
        raise httpx2.RemoteProtocolError("peer closed connection without sending complete message body")

    return httpx2.Response(200, content=_body(), request=request)


@pytest.mark.parametrize(
    ("handler", "message"),
    [
        (lambda _r: _fail(httpx2.ConnectError("[Errno 111] Connection refused")), "ConnectError (registry.test): "),
        (lambda _r: _fail(httpx2.ConnectTimeout("timed out")), "ConnectTimeout (registry.test): timed out"),
        (lambda _r: _fail(httpx2.ReadTimeout("timed out")), "ReadTimeout (registry.test): timed out"),
        (_cut_off, "RemoteProtocolError (registry.test): the connection closed early, or the response is not HTTP"),
    ],
    ids=["refused", "connect-timeout", "read-timeout", "cut-off"],
)
@pytest.mark.parametrize("call", [lambda c: c.get_namespace_quota("ns"), _download], ids=["request", "download"])
def test_a_transport_failure_leaves_no_token_in_the_exception(call, handler, message: str) -> None:
    """httpx2 attaches the request, its Authorization header too, to the error it raises."""
    with pytest.raises(NetworkError) as exc_info:
        call(_https_client(handler, token=_SECRET))
    _assert_secret_absent(exc_info.value)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert str(exc_info.value).startswith(f"Network error: {message}")


def test_a_download_redirected_to_storage_that_fails_leaves_no_signed_url_in_the_exception() -> None:
    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(302, headers={"Location": _SIGNED_URL}, request=request)
        raise httpx2.ConnectError("[Errno 111] Connection refused")

    with pytest.raises(NetworkError) as exc_info:
        _download(_https_client(_handler, token=_SECRET))
    _assert_secret_absent(exc_info.value, "X-Amz-Signature")
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert str(exc_info.value).startswith("Network error: ConnectError (storage.test): ")


@pytest.mark.parametrize(
    "error",
    [
        httpx2.InvalidURL(f"Invalid URL: {_SIGNED_URL}"),
        UnicodeError(f"encoding with 'idna' codec failed ({_SIGNED_URL})"),
    ],
    ids=["invalid-url", "unicode-error"],
)
def test_a_download_redirect_url_error_is_network_error_without_quoting_it(error: Exception) -> None:
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.host == "registry.test":
            return httpx2.Response(302, headers={"Location": _SIGNED_URL}, request=request)
        raise error

    with pytest.raises((RegistryError, httpx2.InvalidURL, UnicodeError)) as exc_info:
        _download(_https_client(_handler, token=_SECRET))
    assert isinstance(exc_info.value, NetworkError)
    assert not isinstance(exc_info.value, InvalidRegistryURLError)
    assert exc_info.value.kind == FailureKind.INFRA
    _assert_secret_absent(exc_info.value, "X-Amz-Signature", "storage.test")
    assert str(exc_info.value) == "Refusing to download a.bit: the registry redirected to a URL that is not valid."
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_a_download_redirect_to_host_idna_cannot_encode_is_network_error_without_quoting_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Through a real client: an empty label in the redirect Location fails in getaddrinfo as UnicodeError."""
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    location = f"https://storage..example.com/a.bit?X-Amz-Signature={_SECRET}"

    def _redirect(conn) -> None:
        conn.recv(65536)
        conn.sendall(f"HTTP/1.1 302 Found\r\nLocation: {location}\r\nContent-Length: 0\r\n\r\n".encode())

    with _server(_redirect, monkeypatch) as url, RegistryClient(base_url=url, timeout=5) as client:
        with pytest.raises((RegistryError, UnicodeError)) as exc_info:
            _download(client)
    assert isinstance(exc_info.value, NetworkError)
    assert not isinstance(exc_info.value, InvalidRegistryURLError)
    assert exc_info.value.kind == FailureKind.INFRA
    _assert_secret_absent(exc_info.value, "X-Amz-Signature", "storage..example.com")
    assert str(exc_info.value) == "Refusing to download a.bit: the registry redirected to a URL that is not valid."
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize(
    ("listening", "header", "message"),
    [
        (False, _SECRET, "ConnectError (127.0.0.1): "),
        # h11 refuses the header and quotes its value.
        (True, _SECRET + "\n", "LocalProtocolError (127.0.0.1): a request header has an invalid value"),
    ],
    ids=["storage-unreachable", "header-refused"],
)
def test_a_failed_upload_leaves_no_signed_url_in_the_exception(listening: bool, header: str, message: str) -> None:
    """Through the real storage client, over loopback: no test double builds the error or its request."""
    import socket

    from fabricgate.models.api.responses import ArtifactUploadTicket

    with socket.socket() as storage:
        storage.bind(("127.0.0.1", 0))
        port = storage.getsockname()[1]
        if listening:
            storage.listen(1)
        else:
            # Close before connecting: on macOS (BSD), a bound-but-not-listening socket can
            # time out instead of returning ECONNREFUSED immediately.
            storage.close()
        ticket = ArtifactUploadTicket(
            filename="a.bit",
            sha256="a" * 64,
            url=f"http://127.0.0.1:{port}/bucket/a.bit?X-Amz-Signature={_SECRET}",
            # A key for server-side encryption is as secret as the signature.
            headers={"x-amz-server-side-encryption-customer-key": header},
        )
        with pytest.raises(NetworkError) as exc_info:
            _make_client(_transport(200, {})).upload_artifact(ticket, b"data")
    _assert_secret_absent(exc_info.value, "X-Amz-Signature")
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    assert str(exc_info.value).startswith(f"Network error uploading a.bit: {message}")


def test_sdk_network_error_leaves_no_token_in_the_exception() -> None:
    """The SDKError has the NetworkError as its cause, and that one nothing; over loopback, to a port that refuses."""
    import socket

    from fabricgate.sdk import api as sdk_api

    with socket.socket() as registry:
        registry.bind(("127.0.0.1", 0))
        port = registry.getsockname()[1]
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(namespace="ns", registry=f"http://127.0.0.1:{port}/api/v1", token=_SECRET)
    _assert_secret_absent(exc_info.value)
    assert isinstance(exc_info.value.__cause__, NetworkError)
    assert exc_info.value.__cause__.__cause__ is None
    assert exc_info.value.__cause__.__context__ is None


def test_naming_the_host_does_not_fail() -> None:
    """Building the error must not raise inside the ``except``, where it would chain the request as the context."""
    from fabricgate.client.registry_client import _network_error

    # A host idna cannot decode. Only an explicit Host header lets httpx2 send to it; an upload ticket's can carry one.
    request = httpx2.Request("PUT", "https://my_bucket.xn--p1ai/a.bit", headers={"Host": "my_bucket.xn--p1ai"})
    error = _network_error(httpx2.ConnectError("[Errno -2] Name or service not known", request=request))
    assert str(error) == "Network error: ConnectError (my_bucket.xn--p1ai): [Errno -2] Name or service not known"
    # No request attached: httpx2's ``request`` raises RuntimeError.
    assert str(_network_error(httpx2.ConnectError("refused"))) == "Network error: ConnectError: refused"


# The fake secret with a character httpx2 cannot encode: it encodes header names and values as ASCII, and its
# UnicodeEncodeError holds the whole value (``object``), ``Bearer <token>`` for the token.
_SECRET_NOT_ASCII = _SECRET[:16] + "é" + _SECRET[16:]


def test_a_token_that_is_not_ascii_is_refused_without_quoting_it() -> None:
    from fabricgate.client.errors import FailureKind

    with pytest.raises((RegistryError, UnicodeEncodeError)) as exc_info:
        RegistryClient(base_url="https://registry.test/api/v1", token=_SECRET_NOT_ASCII)
    _assert_secret_absent(exc_info.value)
    assert isinstance(exc_info.value, RegistryError)
    assert exc_info.value.kind is FailureKind.INVALID
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_sdk_with_a_token_that_is_not_ascii_reports_invalid_configuration() -> None:
    from fabricgate.sdk import api as sdk_api

    with pytest.raises((sdk_api.SDKError, UnicodeEncodeError)) as exc_info:
        sdk_api.quota(namespace="ns", registry="https://registry.test/api/v1", token=_SECRET_NOT_ASCII)
    _assert_secret_absent(exc_info.value)
    assert isinstance(exc_info.value, sdk_api.SDKError)
    assert exc_info.value.code is sdk_api.ExitKind.INVALID  # exit 3


@pytest.mark.parametrize(
    "headers",
    [{"x-amz-server-side-encryption-customer-key": _SECRET_NOT_ASCII}, {"x-amz-meta-é": "v"}],
    ids=["value", "name"],
)
def test_an_upload_header_that_is_not_ascii_is_refused_without_quoting_it(headers: dict[str, str]) -> None:
    import socket

    from fabricgate.models.api.responses import ArtifactUploadTicket

    with socket.socket() as storage:  # bound but not listening: refused, should anything get as far as connecting
        storage.bind(("127.0.0.1", 0))
        ticket = ArtifactUploadTicket(
            filename="a.bit",
            sha256="a" * 64,
            url=f"http://127.0.0.1:{storage.getsockname()[1]}/bucket/a.bit?X-Amz-Signature={_SECRET}",
            headers=headers,
        )
        with pytest.raises((RegistryError, UnicodeEncodeError)) as exc_info:
            _make_client(_transport(200, {})).upload_artifact(ticket, b"data")
    _assert_secret_absent(exc_info.value, "X-Amz-Signature")
    assert isinstance(exc_info.value, NetworkError)
    assert str(exc_info.value) == "Refusing to upload a.bit: the registry handed out a header that is not ASCII."


@pytest.mark.parametrize(
    "url",
    [
        # httpx2's InvalidURL quotes the port, here the secret.
        f"https://storage.example.com:{_SECRET}/a.bit?X-Amz-Signature={_SECRET}",
        f"https://storage.example.com/a.bit\x00?X-Amz-Signature={_SECRET}",
        f"https://1.2.3.999/a.bit?X-Amz-Signature={_SECRET}",
        f"https://storage.example.com/a.bit?X-Amz-Signature={_SECRET}" + "x" * 70_000,
        # JSON can carry one (\ud800), and the ticket comes from JSON.
        f"https://storage.example.com/a.bit\ud800?X-Amz-Signature={_SECRET}",
    ],
    ids=["port", "control-character", "ipv4", "too-long", "lone-surrogate"],
)
def test_an_upload_url_that_is_not_valid_is_refused_without_quoting_it(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    def _fail(*_args: object, **_kwargs: object) -> httpx2.Response:
        raise AssertionError("must not PUT")

    _patch_put(monkeypatch, _fail)
    with pytest.raises((RegistryError, httpx2.InvalidURL, UnicodeError)) as exc_info:
        _make_client(_transport(200, {})).upload_artifact(_upload_ticket(url), b"data")
    _assert_refused_as_not_valid(exc_info.value)


def test_an_upload_host_idna_cannot_encode_is_refused_without_quoting_it(monkeypatch: pytest.MonkeyPatch) -> None:
    """Through the real storage client: an empty label fails in getaddrinfo, as a UnicodeError, before any lookup.

    No proxy: through one, the host is never looked up here, and the request would go out.
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    ticket = _upload_ticket(f"https://storage..example.com/a.bit?X-Amz-Signature={_SECRET}")
    with pytest.raises((RegistryError, UnicodeError)) as exc_info:
        _make_client(_transport(200, {})).upload_artifact(ticket, b"data")
    _assert_refused_as_not_valid(exc_info.value)


def _assert_refused_as_not_valid(exc: BaseException) -> None:
    _assert_secret_absent(exc, "X-Amz-Signature")
    assert isinstance(exc, NetworkError)
    assert str(exc) == "Refusing to upload design.bit: the registry handed out a URL that is not valid."
    assert exc.__cause__ is None
    assert exc.__context__ is None


_SECRET_PLAIN = _SECRET.replace("_", "")
"""_SECRET in letters and digits only, which the error code pattern accepts."""


@pytest.mark.parametrize(
    ("body", "code"),
    [
        (
            '<?xml version="1.0" encoding="UTF-8"?>\n<Error><Code>SignatureDoesNotMatch</Code>'
            "<Message>The request signature we calculated does not match the signature you provided.</Message>"
            f"<AWSAccessKeyId>{_SECRET}</AWSAccessKeyId><StringToSign>AWS4-HMAC-SHA256\n{_SECRET}</StringToSign>"
            f"<SignatureProvided>{_SECRET}</SignatureProvided></Error>",
            "SignatureDoesNotMatch",
        ),
        (f"<html><body>Forbidden {_SECRET}</body></html>", ""),
        (f"<Error><Code>Access Denied</Code><Message>{_SECRET}</Message></Error>", ""),
        (
            '\ufeff<?xml version="1.0" encoding="utf-8"?>\n<Error>\n  <Code>AuthenticationFailed</Code>\n'
            f"  <Message>{_SECRET}</Message>\n</Error>",
            "AuthenticationFailed",
        ),
        (f"<Error><Code><![CDATA[{_SECRET}]]></Code></Error>", ""),
        ("<Error><Code>" + "A" * 65 + "</Code></Error>", ""),
        # Only the first child of the root <Error> counts, not a <Code> in a CDATA section or a comment before it.
        (f"<Error><Message><![CDATA[<Code>{_SECRET_PLAIN}</Code>]]></Message><Code>AccessDenied</Code></Error>", ""),
        (f"<!-- <Code>{_SECRET_PLAIN}</Code> --><Error><Code>AccessDenied</Code></Error>", ""),
        # One chunk that runs past the 64 KiB read: nothing after the limit is searched.
        (" " * 64 * 1024 + "<Error><Code>BeyondLimit</Code></Error>", ""),
        ("", ""),
    ],
    ids=[
        "s3",
        "not-xml",
        "code-with-space",
        "bom-and-indented",
        "code-with-markup",
        "code-too-long",
        "code-in-cdata",
        "code-in-comment",
        "code-past-the-limit",
        "empty",
    ],
)
def test_a_storage_error_is_reported_by_its_status_and_plain_code_alone(
    monkeypatch: pytest.MonkeyPatch, body: str, code: str
) -> None:
    """The body is never quoted: an S3 SignatureDoesNotMatch carries the access key ID and the string signed."""
    _patch_put(
        monkeypatch,
        lambda url, **_kw: httpx2.Response(403, content=body.encode(), request=httpx2.Request("PUT", url)),
    )
    with pytest.raises(NetworkError) as exc_info:
        _make_client(_transport(200, {})).upload_artifact(_upload_ticket("https://storage.example.com/put"), b"data")
    _assert_secret_absent(exc_info.value, "AWSAccessKeyId", "StringToSign", "Message>", "Forbidden")
    assert str(exc_info.value) == "Upload of design.bit failed with 403" + (f": {code}" if code else "")
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


def test_pull_with_a_stored_token_that_is_not_ascii_sends_none(
    monkeypatch: pytest.MonkeyPatch, tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """Through the real RegistryClient, to a loopback port that refuses: the pull goes out anonymously (a network
    error, not the refused token), and neither the error nor the warning quotes the token."""
    import logging
    import socket

    from fabricgate.models.cli import Credentials
    from fabricgate.sdk import api as sdk_api

    creds = Credentials(
        registry="http://127.0.0.1", token=_SECRET_NOT_ASCII, expires_at=datetime(2099, 1, 1, tzinfo=UTC), scopes=[]
    )
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: creds)
    with socket.socket() as registry:
        registry.bind(("127.0.0.1", 0))
        port = registry.getsockname()[1]
    with caplog.at_level(logging.WARNING):
        with pytest.raises(sdk_api.SDKError) as exc_info:
            sdk_api.pull(
                "ns/d:1.0.0",
                platform="xc7z020/pynq",
                output=tmp_path,
                registry=f"http://127.0.0.1:{port}/api/v1",
            )
    _assert_secret_absent(exc_info.value)
    assert exc_info.value.code is sdk_api.ExitKind.INFRA, str(exc_info.value)
    assert caplog.text
    assert _SECRET[:8] not in caplog.text
    assert _SECRET[-5:] not in caplog.text


@pytest.mark.parametrize("base_url", ["https://registry.example:80a/api/v1", "https://\ud800/api/v1"])
def test_invalid_registry_url_does_not_keep_httpx_exception(base_url: str) -> None:
    from fabricgate.client.registry_client import InvalidRegistryURLError

    with pytest.raises(InvalidRegistryURLError) as exc_info:
        RegistryClient(base_url=base_url)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


@pytest.mark.parametrize("error", [httpx2.InvalidURL("bad URL"), UnicodeError("invalid IDNA label")])
def test_request_url_errors_are_invalid_without_exception_chain(error) -> None:
    from fabricgate.client.errors import FailureKind
    from fabricgate.client.registry_client import InvalidRegistryURLError

    def fail(request):
        raise error

    with _make_client(httpx2.MockTransport(fail)) as client:
        with pytest.raises(InvalidRegistryURLError) as exc_info:
            client.search_designs(q="test")
    assert exc_info.value.kind == FailureKind.INVALID
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
