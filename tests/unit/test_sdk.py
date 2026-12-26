"""Unit tests for public SDK APIs."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import sys
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar

import pytest

import fabricgate.client.puller as _puller_mod
import fabricgate.sdk.auth as _sdk_auth_mod
import fabricgate.sdk.designs as _sdk_designs_mod
import fabricgate.sdk.webhooks as _sdk_webhooks_mod
from fabricgate.client.auth import load_credentials as _real_load_credentials
from fabricgate.client.puller import AttestationError, AttestationUnavailableError, IntegrityError
from fabricgate.models.api.responses import (
    ArtifactUploadResponse,
    ArtifactUploadTicket,
    DesignStatsResponse,
    LicenseCheckResponse,
    LoginResponse,
    NamespaceStatsResponse,
    PlatformAddResponse,
    PublishResponse,
    QuotaResponse,
    SearchResponse,
    VersionDetailResponse,
    VersionDiffField,
    VersionDiffPlatform,
    VersionDiffResponse,
    VersionDiffSummary,
    VersionStatsResponse,
)
from fabricgate.models.api.responses import (
    LicenseCheckResult as ApiLicenseCheckResult,
)
from fabricgate.models.cli import DesignStatsInfo, LicenseCheckInfo, NamespaceStatsInfo
from fabricgate.models.platform_manifest import ToolRequirement
from fabricgate.sdk import api as sdk_api
from fabricgate.sdk._helpers import ExitKind

# ``designs`` is a package whose submodules are shadowed by same-named re-exported
# functions on the package; resolve the real ``push`` submodule (the monkeypatch
# target for load_design_index / collect_artifacts) via importlib.
_sdk_designs_push_mod = importlib.import_module("fabricgate.sdk.designs.push")


@pytest.fixture(autouse=True)
def _no_stored_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep SDK tests hermetic: never read the developer's real credential store.

    ``pull`` (and other SDK functions) auto-resolve stored credentials via
    ``auth.load_credentials``; without this stub, tests would hit the real
    keyring / ``~/.fabricgate/credentials.json``. Tests that exercise credential
    resolution override this stub with their own ``monkeypatch.setattr`` (test
    bodies run after autouse fixtures, so their patch wins).
    """
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: None)
    monkeypatch.delenv("FABRICGATE_TOKEN", raising=False)


def _patch_all_rc(monkeypatch: pytest.MonkeyPatch, fake_client: type) -> None:
    """Patch RegistryClient in all SDK domain modules.

    ``designs`` is a package whose submodules each import RegistryClient, so we
    patch every submodule that references it (the package ``__init__`` only
    re-exports functions).
    """
    import pkgutil

    monkeypatch.setattr(_sdk_auth_mod, "RegistryClient", fake_client)
    monkeypatch.setattr(_sdk_webhooks_mod, "RegistryClient", fake_client)
    for _modinfo in pkgutil.iter_modules(_sdk_designs_mod.__path__):
        _submod = importlib.import_module(f"{_sdk_designs_mod.__name__}.{_modinfo.name}")
        if hasattr(_submod, "RegistryClient"):
            monkeypatch.setattr(_submod, "RegistryClient", fake_client)


class _FakeRegistryClient:
    def __init__(self, *_args, **_kwargs) -> None:
        bitstream = b"bitstream-data"
        hwh = b"<hwh/>"
        self.manifest_bytes = "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: test-ns/blink:1.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: design.bit",
                f"    sha256: {hashlib.sha256(bitstream).hexdigest()}",
                "  hwh:",
                "    file: design.hwh",
                f"    sha256: {hashlib.sha256(hwh).hexdigest()}",
            ]
        ).encode("utf-8")

    def __enter__(self) -> _FakeRegistryClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def search_designs(self, **_kwargs) -> SearchResponse:
        return SearchResponse.model_validate(
            {
                "designs": [
                    {
                        "name": "test-ns/blink",
                        "latest_version": "1.0.0",
                        "summary": "Blink demo",
                        "platforms": ["xc7z020/pynq"],
                        "tags": ["demo"],
                        "updated_at": datetime(2026, 3, 17, tzinfo=UTC),
                    }
                ],
                "total": 1,
                "page": 1,
                "per_page": 20,
            }
        )

    def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
        assert (namespace, design, version) == ("test-ns", "blink", "1.0.0")
        return VersionDetailResponse.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": "test-ns/blink",
                "version": "1.0.0",
                "summary": "Blink demo",
                "license": "MIT",
                "author": "FabricGate",
                "repository": "https://example.com/blink",
                "tags": ["demo"],
                "platforms": [
                    {
                        "platform": "xc7z020/pynq",
                        # The registry's digest of the manifest it serves; pull checks it (#203).
                        "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}",
                    }
                ],
                "published_at": datetime(2026, 3, 17, tzinfo=UTC),
            }
        )

    def get_platform_manifest_bytes(self, *_args) -> bytes:
        return self.manifest_bytes

    def download_artifact(self, *_args) -> bytes:
        filename = _args[-1]
        if filename == "design.bit":
            return b"bitstream-data"
        return b"<hwh/>"

    def get_dependencies(self, *_args, **_kwargs):
        from fabricgate.models.api.responses import DependenciesResponse

        return DependenciesResponse(root="test-ns/blink:1.0.0", platform="xc7z020/pynq", dependencies=[])

    def get_shell(self, *_args, **_kwargs):
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="No shell")))

    def create_api_key(self, name, scopes, expires_at=None):
        from fabricgate.models.api.responses import ApiKeyCreateResponse

        return ApiKeyCreateResponse(
            id=42,
            name=name,
            key="fgk_abc123secrettoken",
            scopes=scopes,
            expires_at=expires_at,
            created_at=datetime(2026, 3, 29, tzinfo=UTC),
        )

    def list_api_keys(self):
        from fabricgate.models.api.responses import ApiKeyInfo, ApiKeyListResponse

        return ApiKeyListResponse(
            api_keys=[
                ApiKeyInfo(
                    id=1,
                    name="key-alpha",
                    scopes=["public:read"],
                    expires_at=datetime(2027, 6, 1, tzinfo=UTC),
                    last_used_at=datetime(2026, 3, 28, tzinfo=UTC),
                    created_at=datetime(2026, 1, 1, tzinfo=UTC),
                ),
            ]
        )

    def delete_api_key(self, key_id):
        if key_id == 999:
            from fabricgate.client.registry_client import RegistryError
            from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="API key not found")))


def test_search_returns_sdk_models(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _FakeRegistryClient)
    results = sdk_api.search("blink")
    assert len(results) == 1
    assert results[0].name == "test-ns/blink"
    assert results[0].version == "1.0.0"


def test_info_returns_version_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _FakeRegistryClient)
    result = sdk_api.info("test-ns/blink:1.0.0")
    assert result.name == "test-ns/blink"
    assert result.version == "1.0.0"
    assert result.platforms[0].platform == "xc7z020/pynq"


def test_verify_checks_local_artifacts(tmp_path: Path) -> None:
    bitstream = b"bitstream-data"
    hwh = b"<hwh/>"
    (tmp_path / "design.bit").write_bytes(bitstream)
    (tmp_path / "design.hwh").write_bytes(hwh)
    (tmp_path / "manifest.yaml").write_text(
        "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: test-ns/blink:1.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: design.bit",
                f"    sha256: {hashlib.sha256(bitstream).hexdigest()}",
                "  hwh:",
                "    file: design.hwh",
                f"    sha256: {hashlib.sha256(hwh).hexdigest()}",
            ]
        ),
        encoding="utf-8",
    )

    result = sdk_api.verify(tmp_path, offline=True)
    assert all(item.verified for item in result.artifacts)
    assert result.manifest_verified is False


def test_version_detail_to_index_strips_api_enrichment_fields() -> None:
    """Additive API-response enrichments must not break DesignIndex validation on pull.

    The registry enriches platform entries with API-only fields (``artifacts``,
    ``attestation``); the strict DesignIndex schema rejects extras, so the
    puller must strip them (UI-TRUST-001 regression).
    """
    from fabricgate.client.puller import _version_detail_to_index

    idx = _version_detail_to_index(
        {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Blink demo",
            "license": "MIT",
            "platforms": [
                {
                    "platform": "xc7z020/pynq",
                    "digest": "sha256:" + "a" * 64,
                    "artifacts": [{"filename": "design.bit", "sha256": "b" * 64, "size": 1}],
                    "attestation": {"transparency_log_url": "https://rekor.example/log/1"},
                }
            ],
        }
    )
    assert idx.platforms[0].platform == "xc7z020/pynq"


def test_version_detail_to_index_drops_any_field_outside_platform_entry() -> None:
    """A field added to ApiPlatformEntry later must not make pull fail."""
    from fabricgate.client.puller import _version_detail_to_index

    idx = _version_detail_to_index(
        {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "platforms": [
                {
                    "platform": "xc7z020/pynq",
                    "digest": "sha256:" + "a" * 64,
                    "size": 10,
                    "future_api_field": {"x": 1},
                }
            ],
        }
    )
    assert idx.platforms[0].platform == "xc7z020/pynq"
    assert idx.platforms[0].size == 10


def test_pull_downloads_manifest_and_artifacts(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _patch_all_rc(monkeypatch, _FakeRegistryClient)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.platform == "xc7z020/pynq"
    assert result.fallback_from is None
    assert (tmp_path / "manifest.yaml").exists()
    assert (tmp_path / "design.bit").exists()
    assert (tmp_path / "design.hwh").exists()


class _FakeGenericOnlyRegistryClient(_FakeRegistryClient):
    """Fake whose index only publishes the generic-xc7z020/pynq platform."""

    def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
        assert (namespace, design, version) == ("test-ns", "blink", "1.0.0")
        return VersionDetailResponse.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": "test-ns/blink",
                "version": "1.0.0",
                "summary": "Blink demo",
                "platforms": [
                    {
                        "platform": "generic-xc7z020/pynq",
                        "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}",
                    }
                ],
                "published_at": datetime(2026, 3, 17, tzinfo=UTC),
            }
        )


def test_pull_family_fallback_provenance(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Pull with a real board id succeeds via generic family fallback and carries provenance."""
    _patch_all_rc(monkeypatch, _FakeGenericOnlyRegistryClient)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="pynq-z2/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.platform == "generic-xc7z020/pynq"
    assert result.fallback_from == "pynq-z2/pynq"
    assert (tmp_path / "design.bit").exists()


def test_search_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """search: a transport NetworkError maps to SDKError INFRA (exit 4)."""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def search_designs(self, **_kwargs) -> SearchResponse:
            raise NetworkError("Network error: connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.search("blink", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_info_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """info: a transport NetworkError maps to SDKError INFRA (exit 4)."""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def get_version(self, *_args, **_kwargs) -> VersionDetailResponse:
            raise NetworkError("Network error: connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.info("test-ns/blink:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_pull_network_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pull: a transport error mid-download maps to SDKError INFRA (exit 4), not a traceback."""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def download_artifact(self, *_args) -> bytes:
            raise NetworkError("Network error: connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            cache_dir=tmp_path / "cache",
        )
    assert exc_info.value.code == ExitKind.INFRA


# ============================================================================
# login
# ============================================================================


class _FakeLoginRegistryClient:
    """Fake client for Device Authorization Grant tests."""

    def __init__(self, *_args: Any, **_kwargs: Any) -> None:
        self._poll_count = 0

    def __enter__(self) -> _FakeLoginRegistryClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def device_authorization(self) -> dict[str, Any]:
        return {
            "device_code": "DEVCODE",
            "user_code": "ABCD-EFGH",
            "verification_uri": "https://example.com/device",
            "interval": 0,  # no delay in tests
        }

    def token_exchange(self, **_kwargs: str) -> LoginResponse:
        self._poll_count += 1
        if self._poll_count < 2:
            from fabricgate.client.registry_client import RegistryError
            from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="AUTHORIZATION_PENDING", message="")),
            )
        return LoginResponse(
            token="tok-test-123",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
            scopes=["openid", "profile"],
        )


@pytest.fixture()
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """``time.sleep`` advances ``time.monotonic`` instead of waiting; returns the sleeps."""
    now = [0.0]
    sleeps: list[float] = []

    def _sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(_sdk_auth_mod.time, "sleep", _sleep)
    monkeypatch.setattr(_sdk_auth_mod.time, "monotonic", lambda: now[0])
    return sleeps


@pytest.mark.usefixtures("fake_clock")
def test_login_device_flow(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeLoginRegistryClient)
    # Override save_credentials to write to temp path instead of real keyring
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: None)

    codes: list[tuple[str, str]] = []

    def on_code(uri: str, code: str) -> None:
        codes.append((uri, code))

    result = sdk_api.login(
        registry="https://example.com/api/v1",
        poll_interval=0,
        on_user_code=on_code,
    )
    assert result.registry == "https://example.com/api/v1"
    assert len(codes) == 1
    assert codes[0] == ("https://example.com/device", "ABCD-EFGH")


@pytest.mark.usefixtures("fake_clock")
def test_login_saves_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeLoginRegistryClient)

    saved: list[Any] = []
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: saved.append(cred))

    sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)
    assert len(saved) == 1
    assert saved[0].token == "tok-test-123"
    assert saved[0].registry == "https://example.com/api/v1"


class _SlowDownThenSucceedClient(_FakeLoginRegistryClient):
    """SLOW_DOWN on first poll, then succeed."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._exchange_count = 0

    def token_exchange(self, **_kwargs: str) -> LoginResponse:
        self._exchange_count += 1
        if self._exchange_count == 1:
            from fabricgate.client.registry_client import RegistryError
            from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

            raise RegistryError(
                400,
                ErrorResponse(error=ErrorDetail(code="SLOW_DOWN", message="")),
            )
        return LoginResponse(
            token="tok-slow-down",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
            scopes=["openid"],
        )


class _AuthDeclinedClient(_FakeLoginRegistryClient):
    """Always raises non-retryable error from token_exchange."""

    def token_exchange(self, **_kwargs: str) -> LoginResponse:
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(
            400,
            ErrorResponse(error=ErrorDetail(code="ACCESS_DENIED", message="User denied")),
        )


@pytest.mark.usefixtures("fake_clock")
def test_login_slow_down_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """SLOW_DOWN → intervalが増加しリトライが成功する。"""
    _patch_all_rc(monkeypatch, _SlowDownThenSucceedClient)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: None)

    result = sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)
    assert result.registry == "https://example.com/api/v1"


@pytest.mark.usefixtures("fake_clock")
def test_login_auth_declined_raises_sdk_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """非AUTHORIZATION_PENDINGエラーでSDKErrorが発生する。"""
    _patch_all_rc(monkeypatch, _AuthDeclinedClient)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: None)

    with pytest.raises(sdk_api.SDKError):
        sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)


_RATE_LIMITED = {"error": {"code": "RATE_LIMITED", "message": "Too many requests"}}
_TOKEN_OK = {"access_token": "at", "expires_in": 3600, "scope": "openid", "token_type": "Bearer"}


def _login_over_mock_http(
    monkeypatch: pytest.MonkeyPatch,
    token_responses: list[tuple[int, dict[str, Any] | bytes, dict[str, str]]],
    *,
    interval: int = 5,
    expires_in: int | None = 900,
) -> list[float]:
    """Run ``login`` against a mock registry; return the sleeps between polls (no real waiting)."""
    import httpx2

    from fabricgate.client.registry_client import RegistryClient

    device = {"device_code": "D", "user_code": "U", "verification_uri": "https://x/d", "interval": interval}
    if expires_in is not None:
        device["expires_in"] = expires_in

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/oauth/device_authorization"):
            return httpx2.Response(200, json=device)
        status, body, headers = token_responses.pop(0)
        if isinstance(body, bytes):
            return httpx2.Response(status, content=body, headers=headers)
        return httpx2.Response(status, json=body, headers=headers)

    class _MockTransportClient(RegistryClient):
        def __init__(self, base_url: str, token: str | None = None, **kwargs: Any) -> None:
            super().__init__(base_url=base_url, token=token, **kwargs)
            self._client = httpx2.Client(base_url=base_url, transport=httpx2.MockTransport(handler))

    sleeps: list[float] = []
    monkeypatch.setattr(_sdk_auth_mod, "RegistryClient", _MockTransportClient)
    monkeypatch.setattr(_sdk_auth_mod.time, "sleep", sleeps.append)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: None)
    sdk_api.login(registry="https://example.com/api/v1")
    return sleeps


# Deep enough for json to raise RecursionError on Python 3.11 to 3.13, and within the 64 KiB read of an error body.
_TOO_DEEP = b"[" * 50_000


@pytest.mark.parametrize(
    ("status", "body", "kind"),
    [
        (200, _TOO_DEEP, ExitKind.INFRA),
        (400, _TOO_DEEP, ExitKind.INVALID),
        (200, {**_TOKEN_OK, "expires_in": 10**30}, ExitKind.INVALID),
        (200, {**_TOKEN_OK, "expires_in": -1}, ExitKind.INVALID),
    ],
    ids=["too-deep", "too-deep-error", "huge-expires-in", "negative-expires-in"],
)
def test_login_reports_an_unreadable_token_response_as_an_sdk_error(
    monkeypatch: pytest.MonkeyPatch, status: int, body: dict[str, Any] | bytes, kind: ExitKind
) -> None:
    """#246: not a RecursionError / OverflowError; a body too deep is not JSON (an error body keeps its status)."""
    with pytest.raises(sdk_api.SDKError) as exc_info:
        _login_over_mock_http(monkeypatch, [(status, body, {})])
    assert exc_info.value.code == kind


def test_login_429_waits_retry_after_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 + Retry-After (seconds) → wait that long, then keep polling."""
    sleeps = _login_over_mock_http(monkeypatch, [(429, _RATE_LIMITED, {"Retry-After": "120"}), (200, _TOKEN_OK, {})])
    assert sleeps == [5, 120]


def test_login_429_waits_retry_after_http_date(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 + Retry-After (HTTP-date) → wait until that time."""
    from datetime import timedelta
    from email.utils import format_datetime

    when = format_datetime(datetime.now(tz=UTC) + timedelta(seconds=300), usegmt=True)
    sleeps = _login_over_mock_http(monkeypatch, [(429, _RATE_LIMITED, {"Retry-After": when}), (200, _TOKEN_OK, {})])
    assert sleeps[0] == 5
    assert 290 <= sleeps[1] <= 300


@pytest.mark.parametrize("headers", [{}, {"Retry-After": "soon"}, {"Retry-After": "1"}])
def test_login_429_without_usable_retry_after_uses_interval(
    monkeypatch: pytest.MonkeyPatch, headers: dict[str, str]
) -> None:
    """429 with no / invalid / shorter-than-interval Retry-After → wait the current interval."""
    sleeps = _login_over_mock_http(monkeypatch, [(429, _RATE_LIMITED, headers), (200, _TOKEN_OK, {})])
    assert sleeps == [5, 5]


def test_login_429_retry_after_beyond_device_code_lifetime_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    """Retry-After longer than the device code lifetime → clear error, exit kind INVALID, no long sleep."""
    with pytest.raises(sdk_api.SDKError, match="rate-limited") as exc_info:
        _login_over_mock_http(monkeypatch, [(429, _RATE_LIMITED, {"Retry-After": "3600"})], expires_in=900)
    assert exc_info.value.code == ExitKind.INVALID


def test_login_429_without_expires_in_caps_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """No expires_in → a huge Retry-After still ends in the clear error, not an OverflowError from sleep."""
    with pytest.raises(sdk_api.SDKError, match="rate-limited"):
        _login_over_mock_http(monkeypatch, [(429, _RATE_LIMITED, {"Retry-After": "9" * 400})], expires_in=None)


def test_retry_after_non_ascii_digit_is_invalid() -> None:
    """A non-ASCII digit (e.g. latin-1 \\xb2 decoded as '²') is invalid, not a crash."""
    assert _sdk_auth_mod._retry_after_seconds("\u00b2") is None


def test_login_slow_down_still_adds_five_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    """RFC 8628 slow_down is unchanged: interval += 5 and it sticks for later polls."""
    sleeps = _login_over_mock_http(
        monkeypatch,
        [
            (400, {"error": "slow_down"}, {}),
            (400, {"error": "authorization_pending"}, {}),
            (200, _TOKEN_OK, {}),
        ],
    )
    assert sleeps == [5, 10, 10]


class _DeviceFieldsClient(_FakeLoginRegistryClient):
    """Device response with the test's fields; then pending (or *pending_code*) until *approve_after* polls."""

    device: ClassVar[dict[str, Any]] = {}
    pending_code: ClassVar[str] = "AUTHORIZATION_PENDING"
    approve_after: ClassVar[int | None] = 2

    def device_authorization(self) -> dict[str, Any]:
        return {"device_code": "D", "user_code": "U", "verification_uri": "https://x/d", **type(self).device}

    def token_exchange(self, **_kwargs: str) -> LoginResponse:
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        self._poll_count += 1
        if type(self).approve_after is None or self._poll_count < type(self).approve_after:
            raise RegistryError(400, ErrorResponse(error=ErrorDetail(code=type(self).pending_code, message="")))
        return LoginResponse(token="tok", expires_at=datetime(2026, 12, 31, tzinfo=UTC), scopes=[])


def _device_client(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pending_code: str = "AUTHORIZATION_PENDING",
    approve_after: int | None = 2,
    **device: Any,
) -> None:
    client = type(
        "_C", (_DeviceFieldsClient,), {"device": device, "pending_code": pending_code, "approve_after": approve_after}
    )
    _patch_all_rc(monkeypatch, client)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: None)


@pytest.mark.parametrize("pending_code", ["AUTHORIZATION_PENDING", "SLOW_DOWN"])
def test_login_stops_polling_when_the_device_code_expires(
    monkeypatch: pytest.MonkeyPatch, fake_clock: list[float], pending_code: str
) -> None:
    """A registry that never answers expired_token cannot keep the login polling past expires_in (#205)."""
    _device_client(monkeypatch, pending_code=pending_code, approve_after=None, interval=5, expires_in=60)

    with pytest.raises(sdk_api.SDKError, match="device code expired") as exc_info:
        sdk_api.login(registry="https://example.com/api/v1")
    assert exc_info.value.code == ExitKind.INVALID
    assert fake_clock
    assert sum(fake_clock) <= 60


@pytest.mark.parametrize(
    ("fields", "shown"),
    [
        ({"verification_uri_complete": None}, "https://x/d"),
        ({"verification_uri_complete": ""}, "https://x/d"),
        ({"verification_uri_complete": 42}, "https://x/d"),
        ({"verification_uri_complete": "javascript:alert(1)"}, "https://x/d"),
        ({"verification_uri_complete": "https://x/d?user_code=U"}, "https://x/d?user_code=U"),
        ({"verification_uri": "http://x/d"}, "http://x/d"),
        ({"verification_uri_complete": "https://[x"}, "https://x/d"),  # urlparse raises ValueError
    ],
)
@pytest.mark.usefixtures("fake_clock")
def test_login_shows_a_usable_verification_uri(
    monkeypatch: pytest.MonkeyPatch, fields: dict[str, Any], shown: str
) -> None:
    """A null or non-http(s) verification_uri_complete falls back to verification_uri, not "None" (#205)."""
    _device_client(monkeypatch, **fields)
    codes: list[tuple[str, str]] = []
    sdk_api.login(registry="https://example.com/api/v1", on_user_code=lambda uri, code: codes.append((uri, code)))
    assert codes == [(shown, "U")]


@pytest.mark.parametrize(
    "uri", ["file:///etc/passwd", "javascript:alert(1)", "example.com/device", "https://", "https://[x"]
)
def test_login_refuses_a_verification_uri_that_is_not_http(monkeypatch: pytest.MonkeyPatch, uri: str) -> None:
    _device_client(monkeypatch, verification_uri=uri)
    codes: list[tuple[str, str]] = []

    with pytest.raises(sdk_api.SDKError, match="verification URI") as exc_info:
        sdk_api.login(registry="https://example.com/api/v1", on_user_code=lambda u, c: codes.append((u, c)))
    assert exc_info.value.code == ExitKind.INVALID
    assert codes == []


@pytest.mark.parametrize(
    "value",
    [
        None,
        "soon",
        "",
        [],
        0,
        -3,
        float("nan"),
        float("inf"),
        pytest.param(10**400, id="huge-int"),
        pytest.param(1e10, id="longer-than-the-code"),
        True,
    ],
)
def test_login_ignores_an_unusable_interval(
    monkeypatch: pytest.MonkeyPatch, fake_clock: list[float], value: Any
) -> None:
    """A non-numeric, non-positive, non-finite or too long interval means the default, not a crash (#205)."""
    _device_client(monkeypatch, interval=value)
    sdk_api.login(registry="https://example.com/api/v1")
    assert fake_clock == [5.0, 5.0]


@pytest.mark.parametrize(("interval", "poll_interval"), [(0.01, 5.0), (None, 0.0), (None, -1.0)])
def test_login_polls_at_most_once_a_second(
    monkeypatch: pytest.MonkeyPatch, fake_clock: list[float], interval: float | None, poll_interval: float
) -> None:
    fields = {} if interval is None else {"interval": interval}
    _device_client(monkeypatch, **fields)
    sdk_api.login(registry="https://example.com/api/v1", poll_interval=poll_interval)
    assert fake_clock == [1.0, 1.0]


@pytest.mark.parametrize(
    "value",
    [
        None,
        "soon",
        0,
        -3,
        float("nan"),
        float("inf"),
        pytest.param(10**400, id="huge-int"),
        pytest.param(1e12, id="longer-than-a-day"),
    ],
)
def test_login_ignores_an_unusable_expires_in(
    monkeypatch: pytest.MonkeyPatch, fake_clock: list[float], value: Any
) -> None:
    """An unusable expires_in is treated as missing (1800 s), not a TypeError or an endless poll (#205)."""
    _device_client(monkeypatch, approve_after=None, interval=5, expires_in=value)

    with pytest.raises(sdk_api.SDKError, match="device code expired"):
        sdk_api.login(registry="https://example.com/api/v1")
    assert 1790 <= sum(fake_clock) <= 1800


def test_login_keeps_polling_for_an_expires_in_of_a_day(
    monkeypatch: pytest.MonkeyPatch, fake_clock: list[float]
) -> None:
    """The ceiling on expires_in does not cut a long but plausible device-code lifetime short (#205)."""
    _device_client(monkeypatch, approve_after=None, interval=600, expires_in=86400)

    with pytest.raises(sdk_api.SDKError, match="device code expired"):
        sdk_api.login(registry="https://example.com/api/v1")
    assert sum(fake_clock) == 86400


def test_login_parses_oauth_response_and_raw_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """Real client over HTTP: raw OAuth pending, enveloped pending, then an OAuth token body."""
    import httpx2

    from fabricgate.client.registry_client import RegistryClient

    token_bodies = [
        (403, {"error": "authorization_pending"}),
        (400, {"error": {"code": "AUTHORIZATION_PENDING", "message": ""}}),
        (
            200,
            {
                "access_token": "at-oauth",
                "refresh_token": "rt-oauth",
                "expires_in": 86400,
                "scope": "openid offline_access",
                "token_type": "Bearer",
            },
        ),
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/oauth/device_authorization"):
            return httpx2.Response(
                200,
                json={"device_code": "D", "user_code": "U", "verification_uri": "https://x/d", "interval": 0},
            )
        status, body = token_bodies.pop(0)
        return httpx2.Response(status, json=body)

    class _MockTransportClient(RegistryClient):
        def __init__(self, base_url: str, token: str | None = None, **kwargs: Any) -> None:
            super().__init__(base_url=base_url, token=token, **kwargs)
            self._client = httpx2.Client(base_url=base_url, transport=httpx2.MockTransport(handler))

    monkeypatch.setattr(_sdk_auth_mod, "RegistryClient", _MockTransportClient)
    monkeypatch.setattr(_sdk_auth_mod.time, "sleep", lambda _s: None)
    saved: list[Any] = []
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: saved.append(cred))

    before = datetime.now(tz=UTC)
    sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)

    assert token_bodies == []
    (cred,) = saved
    assert cred.token == "at-oauth"
    assert cred.refresh_token == "rt-oauth"
    assert cred.scopes == ["openid", "offline_access"]
    assert (cred.expires_at - before).total_seconds() >= 86400


@pytest.mark.usefixtures("fake_clock")
def test_login_keyring_storage_label(monkeypatch: pytest.MonkeyPatch) -> None:
    """キーリングに保存した場合、storage labelに 'keychain' が含まれる。"""
    _patch_all_rc(monkeypatch, _FakeLoginRegistryClient)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: "keyring")

    result = sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)
    assert "keychain" in result.storage.lower()


@pytest.mark.usefixtures("fake_clock")
def test_login_storage_label_follows_actual_store(monkeypatch: pytest.MonkeyPatch) -> None:
    """keyring が import できても、ファイルに保存したならファイルと表示する。"""
    import sys
    from unittest.mock import MagicMock

    _patch_all_rc(monkeypatch, _FakeLoginRegistryClient)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: "file")
    monkeypatch.setitem(sys.modules, "keyring", MagicMock())

    result = sdk_api.login(registry="https://example.com/api/v1", poll_interval=0)
    assert "credentials.json" in result.storage


class _DeviceAuthorizationNotFoundClient(_FakeLoginRegistryClient):
    """The registry has no device authorization endpoint at this URL (404)."""

    def device_authorization(self) -> dict[str, Any]:
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Not Found")))


@pytest.mark.parametrize("registry", ["https://registry.example", "https://registry.example/"])
def test_login_404_on_a_url_without_path_mentions_the_api_prefix(
    monkeypatch: pytest.MonkeyPatch, registry: str
) -> None:
    """--registry without /api/v1 gets a 404 that says to add the prefix (#148)."""
    _patch_all_rc(monkeypatch, _DeviceAuthorizationNotFoundClient)

    with pytest.raises(sdk_api.SDKError) as excinfo:
        sdk_api.login(registry=registry, poll_interval=0)
    assert excinfo.value.code == sdk_api.ExitKind.NOT_FOUND
    assert "[404] NOT_FOUND: Not Found" in str(excinfo.value)
    assert "https://registry.example/api/v1" in str(excinfo.value)


class _DeviceAuthorizationServerErrorClient(_FakeLoginRegistryClient):
    """The registry fails the device authorization request (500)."""

    def device_authorization(self) -> dict[str, Any]:
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(500, ErrorResponse(error=ErrorDetail(code="INTERNAL", message="boom")))


def test_login_non_404_on_a_url_without_path_is_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    """Only a 404 means the prefix is missing; a 500 on a host-only URL keeps its own message."""
    _patch_all_rc(monkeypatch, _DeviceAuthorizationServerErrorClient)

    with pytest.raises(sdk_api.SDKError) as excinfo:
        sdk_api.login(registry="https://registry.example", poll_interval=0)
    assert str(excinfo.value) == "[500] INTERNAL: boom"


def test_login_404_on_a_url_with_a_path_is_not_rewritten(monkeypatch: pytest.MonkeyPatch) -> None:
    """A URL that already has a path is not the missing-prefix case, so the error stays as is."""
    _patch_all_rc(monkeypatch, _DeviceAuthorizationNotFoundClient)

    with pytest.raises(sdk_api.SDKError) as excinfo:
        sdk_api.login(registry="https://registry.example/api/v1", poll_interval=0)
    assert str(excinfo.value) == "[404] NOT_FOUND: Not Found"


@pytest.mark.parametrize("registry", ["http://registry.example/api/v1", "http://10.0.0.5:8000/api/v1"])
def test_login_refuses_a_plain_http_registry_before_any_request(monkeypatch: pytest.MonkeyPatch, registry: str) -> None:
    """#223: every later command would refuse the saved token, so login refuses up front, like they do."""
    from fabricgate.client.registry_client import RegistryClient

    def _no_request(_self: RegistryClient) -> dict[str, Any]:
        raise AssertionError("login must not send a request to a plain-http registry")

    monkeypatch.setattr(RegistryClient, "device_authorization", _no_request)
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda *_a, **_kw: pytest.fail("must not save"))

    with pytest.raises(sdk_api.SDKError) as excinfo:
        sdk_api.login(registry=registry, on_user_code=lambda *_a: pytest.fail("no user code"))
    assert excinfo.value.code == sdk_api.ExitKind.INVALID
    assert "plain http" in str(excinfo.value)


@pytest.mark.usefixtures("fake_clock")
@pytest.mark.parametrize(
    "registry", ["http://localhost:8000/api/v1", "http://127.0.0.1:9/api/v1", "http://[::1]:8000/api/v1"]
)
def test_login_to_a_plain_http_loopback_registry_is_allowed(monkeypatch: pytest.MonkeyPatch, registry: str) -> None:
    """#223: a local registry may use plain http, as for the commands that send the token."""
    from fabricgate.client.registry_client import RegistryClient

    fake = _FakeLoginRegistryClient()
    monkeypatch.setattr(RegistryClient, "device_authorization", lambda _self: fake.device_authorization())
    monkeypatch.setattr(RegistryClient, "token_exchange", lambda _self, **kw: fake.token_exchange(**kw))
    saved: list[Any] = []
    monkeypatch.setattr(sdk_api.auth, "save_credentials", lambda cred, path=None: saved.append(cred) or "file")

    result = sdk_api.login(registry=registry, poll_interval=0)
    assert result.registry == registry
    assert [c.token for c in saved] == ["tok-test-123"]


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------


class _FakePushRegistryClient:
    """Fake that returns a successful PublishResponse."""

    def __init__(self, *_args: object, **_kwargs: object) -> None:
        self.upload_requests: list[list[dict[str, object]]] = []
        self.uploaded: list[tuple[str, str, int]] = []
        self.added: list[tuple[str, str, dict[str, bytes]]] = []
        self.published = 0

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def create_artifact_uploads(
        self,
        namespace: str,
        design: str,
        artifacts: list[dict[str, object]],
    ) -> ArtifactUploadResponse:
        self.upload_requests.append(artifacts)
        return ArtifactUploadResponse(
            uploads=[
                ArtifactUploadTicket(
                    filename=str(item["filename"]),
                    sha256=str(item["sha256"]),
                    url=f"https://storage.example.com/{item['sha256']}",
                    headers={"x-amz-checksum-sha256": "b64"},
                    expires_in=900,
                )
                for item in artifacts
            ]
        )

    def upload_artifact(self, ticket: ArtifactUploadTicket, data: bytes) -> None:
        self.uploaded.append((ticket.filename, ticket.sha256, len(data)))

    def publish_version(
        self,
        namespace: str,
        design: str,
        version: str,
        files: dict[str, bytes],
    ) -> PublishResponse:
        self.published += 1
        return PublishResponse(
            name=f"{namespace}/{design}",
            version=version,
            platforms=["xc7z020/pynq"],
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def add_platform(
        self,
        namespace: str,
        design: str,
        version: str,
        board_id: str,
        runtime: str,
        files: dict[str, bytes],
    ) -> PlatformAddResponse:
        self.added.append((board_id, runtime, dict(files)))
        return PlatformAddResponse(
            name=f"{namespace}/{design}",
            version=version,
            platform=f"{board_id}/{runtime}",
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )

    def get_namespace_quota(self, namespace: str) -> QuotaResponse:
        return QuotaResponse.model_validate(
            {
                "namespace": namespace,
                "storage": {"used_bytes": 4_724_464_640, "limit_bytes": 5_368_709_120, "used_percent": 88.0},
                "versions_per_design": {"limit": 100},
                "designs": {"used": 12, "limit": 200},
                "file_size_limit_bytes": 524_288_000,
            }
        )


def _write_push_project(
    root: Path,
    *,
    placeholder_digest: bool = False,
    placeholder_artifact_sha: bool = False,
) -> None:
    """Create a minimal publishable project in *root*."""
    platform_dir = root / "xc7z020" / "pynq"
    platform_dir.mkdir(parents=True)

    bitstream = b"\x00\x01\x02\x03"
    hwh = b"<hwh/>"
    (platform_dir / "design.bit").write_bytes(bitstream)
    (platform_dir / "design.hwh").write_bytes(hwh)

    bit_sha = "a" * 64 if placeholder_artifact_sha else hashlib.sha256(bitstream).hexdigest()
    hwh_sha = hashlib.sha256(hwh).hexdigest()

    manifest_yaml = "\n".join(
        [
            "schema: fabricgate-platform/v1",
            "runtime: pynq",
            "board: xc7z020",
            "design_ref: test-ns/blink:1.0.0",
            "artifacts:",
            "  bitstream:",
            "    file: design.bit",
            f"    sha256: {bit_sha}",
            "  hwh:",
            "    file: design.hwh",
            f"    sha256: {hwh_sha}",
        ]
    )
    (platform_dir / "manifest.yaml").write_text(manifest_yaml)

    digest = (
        "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
        if placeholder_digest
        else f"sha256:{hashlib.sha256(manifest_yaml.encode()).hexdigest()}"
    )

    index_yaml = "\n".join(
        [
            "schema: fabricgate-index/v1",
            "name: test-ns/blink",
            "version: 1.0.0",
            "platforms:",
            "  - platform: xc7z020/pynq",
            f"    digest: {digest}",
        ]
    )
    (root / "fabricgate-index.yaml").write_text(index_yaml)


def test_push_publishes_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.push(
        tmp_path,
        registry="https://example.com/api/v1",
        token="tok-test",
    )
    assert result.name == "test-ns/blink"
    assert result.version == "1.0.0"
    assert "xc7z020/pynq" in result.platforms
    assert result.quota_warning == "Approaching quota limit"


def test_push_uploads_artifacts_directly_and_publishes_metadata_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """artifact bytes go to storage, only metadata goes through the API."""
    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            captured["client"] = self
            return super().publish_version(namespace, design, version, files)

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _RecordingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    sdk_api.push(tmp_path, token="tok")

    files = captured["files"]
    assert not [key for key in files if ":artifact:" in key], "artifact bytes must not reach the API"
    assert "index" in files
    assert any(key.endswith(":manifest") for key in files)

    client = captured["client"]
    assert client.uploaded, "artifacts should have been PUT to storage"
    requested = client.upload_requests[0]
    assert all({"filename", "sha256", "size"} <= set(item) for item in requested)


def test_push_sends_the_attestation_bundle_through_the_api(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The bundle signs the manifest, so it cannot be pinned for the direct upload; it goes inline."""
    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            captured["client"] = self
            return super().publish_version(namespace, design, version, files)

    _write_push_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(
        manifest_path.read_text()
        + "\nattestation:\n  bundle: cosign.bundle\n  transparency_log_url: https://rekor.sigstore.dev\n"
    )
    (manifest_path.parent / "cosign.bundle").write_bytes(b"bundle-bytes")
    index_path = tmp_path / "fabricgate-index.yaml"
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    index_path.write_text(index_path.read_text().rsplit("digest: ", 1)[0] + f"digest: sha256:{digest}")
    _patch_all_rc(monkeypatch, _RecordingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    sdk_api.push(tmp_path, token="tok")

    files = captured["files"]
    assert files["platform:xc7z020/pynq:attestation:cosign.bundle"] == b"bundle-bytes"
    client = captured["client"]
    assert all(item["filename"] != "cosign.bundle" for item in client.upload_requests[0])


def test_push_skips_upload_when_registry_already_stores_the_content(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """a ticket without a URL means the CAS object exists — no re-upload."""

    class _AllStoredClient(_FakePushRegistryClient):
        def create_artifact_uploads(self, namespace, design, artifacts):
            return ArtifactUploadResponse(
                uploads=[
                    ArtifactUploadTicket(filename=str(item["filename"]), sha256=str(item["sha256"]))
                    for item in artifacts
                ]
            )

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _AllStoredClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.push(tmp_path, token="tok")

    assert result.version == "1.0.0"


def test_push_fails_when_registry_omits_an_upload_ticket(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """publishing without a ticket would 400 later — fail with a clear error."""

    class _EmptyTicketsClient(_FakePushRegistryClient):
        def create_artifact_uploads(self, namespace, design, artifacts):
            return ArtifactUploadResponse(uploads=[])

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _EmptyTicketsClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="no upload ticket"):
        sdk_api.push(tmp_path, token="tok")


def test_push_network_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """push: a transport error during publish maps to SDKError INFRA (exit 4)."""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakePushRegistryClient):
        def publish_version(self, *_args, **_kwargs) -> PublishResponse:
            raise NetworkError("Network error: connection refused")

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _NetworkErrorClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.push(tmp_path, registry="https://example.com/api/v1", token="tok-test")
    assert exc_info.value.code == ExitKind.INFRA


def test_push_quota_fetch_network_error_does_not_fail_publish(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The post-publish quota fetch is best-effort: a transport error there must
    not turn a successful publish into a failure — the result is returned with
    no quota warning."""
    from fabricgate.client.registry_client import NetworkError

    class _QuotaNetworkErrorClient(_FakePushRegistryClient):
        def get_namespace_quota(self, namespace: str) -> QuotaResponse:
            raise NetworkError("Network error: connection refused")

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _QuotaNetworkErrorClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.push(tmp_path, registry="https://example.com/api/v1", token="tok-test")
    assert result.name == "test-ns/blink"
    assert result.version == "1.0.0"
    assert result.quota_warning is None


def test_push_uses_stored_credentials(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.models.cli import Credentials

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)
    monkeypatch.setattr(
        sdk_api.auth,
        "load_credentials",
        lambda _reg: Credentials(
            registry="https://example.com/api/v1",
            token="stored-tok",
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            scopes=["openid"],
        ),
    )

    result = sdk_api.push(tmp_path, registry="https://example.com/api/v1")
    assert result.name == "test-ns/blink"


def test_push_namespace_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_push_project(tmp_path)

    captured: dict[str, str] = {}

    class _CapturingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["namespace"] = namespace
            captured["design"] = design
            return super().publish_version(namespace, design, version, files)

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    sdk_api.push(tmp_path, namespace="override-ns", token="tok")
    assert captured["namespace"] == "override-ns"
    assert captured["design"] == "blink"


class _NoPublishClient(_FakePushRegistryClient):
    def create_artifact_uploads(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an invalid override must be refused before any request")

    def publish_version(self, *_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("an invalid override must be refused before any request")


@pytest.mark.parametrize("namespace", ["", ".", "..", "Bad-NS", "a/b", "ns?x"])
def test_push_refuses_an_invalid_namespace_override(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, namespace: str
) -> None:
    """An override that is not a namespace is an input error (exit 3), not a ValueError traceback (#205)."""
    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _NoPublishClient)

    with pytest.raises(sdk_api.SDKError, match="Invalid namespace") as exc_info:
        sdk_api.push(tmp_path, namespace=namespace, token="tok", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize("board", ["", "..", "Generic-XCZU7EV", "generic/x", "generic-xczu7ev/pynq"])
def test_push_refuses_an_invalid_board_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, board: str) -> None:
    _write_push_project_custom_board(tmp_path)
    _patch_all_rc(monkeypatch, _NoPublishClient)

    with pytest.raises(sdk_api.SDKError, match="Invalid board override") as exc_info:
        sdk_api.push(tmp_path, board_override=board, token="tok", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_rejects_manifest_design_ref_mismatch_before_upload(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#207: mismatched design_ref fails locally before any artifact upload or API request."""
    _write_push_project(tmp_path)
    index_path = tmp_path / "fabricgate-index.yaml"
    index_path.write_text(index_path.read_text().replace("version: 1.0.0", "version: 2.0.0"))
    _patch_all_rc(monkeypatch, _NoPublishClient)

    with pytest.raises(sdk_api.SDKError, match=r"xc7z020/pynq.*design_ref") as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_rejects_manifest_board_mismatch_before_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#207: mismatched board fails locally before any artifact upload or API request."""
    _write_push_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(manifest_path.read_text().replace("board: xc7z020", "board: pynq-z2"))
    _patch_all_rc(monkeypatch, _NoPublishClient)

    with pytest.raises(sdk_api.SDKError, match=r"xc7z020/pynq.*board") as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_rejects_manifest_yaml_anchor_before_upload(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#207: YAML anchors/aliases in a manifest fail locally before any artifact upload or API request."""
    _write_push_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(manifest_path.read_text() + "\npynq_version: &v '>=3.0.1'\n")
    _patch_all_rc(monkeypatch, _NoPublishClient)

    with pytest.raises(sdk_api.SDKError, match=r"xc7z020/pynq.*YAML anchors and aliases") as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_unauthenticated_raises(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.push(tmp_path, registry="https://example.com/api/v1")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_push_invalid_design_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Design name without namespace slash should raise SDKError."""
    _write_push_project(tmp_path)
    # Overwrite index with invalid name (no namespace slash) — rejected by DesignIndex validation
    index_yaml = "\n".join(
        [
            "schema: fabricgate-index/v1",
            "name: blink-no-ns",
            "version: 1.0.0",
            "platforms:",
            "  - platform: xc7z020/pynq",
            "    digest: sha256:0000000000000000000000000000000000000000000000000000000000000000",
        ]
    )
    (tmp_path / "fabricgate-index.yaml").write_text(index_yaml)

    with pytest.raises(sdk_api.SDKError):
        sdk_api.push(tmp_path, token="tok")


@pytest.mark.parametrize(
    ("declared", "warns"),
    [
        ("sha256:" + "a" * 64, False),  # the placeholder `fabricgate build` writes
        ("sha256:" + "0" * 64, False),  # any uniform stand-in counts as a placeholder
        ("sha256:" + "0" * 63 + "1", True),  # a hand-written digest that went stale
    ],
)
def test_push_fills_index_digest_from_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, declared: str, warns: bool
) -> None:
    """The registry rejects an index digest that is not the manifest's, so push computes it."""
    import yaml as _yaml

    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            return super().publish_version(namespace, design, version, files)

    _write_push_project(tmp_path, placeholder_digest=True)
    index_path = tmp_path / "fabricgate-index.yaml"
    index_path.write_text(index_path.read_text().replace("sha256:" + "a" * 64, declared))
    _patch_all_rc(monkeypatch, _RecordingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.push(tmp_path, token="tok-test")

    files = captured["files"]
    manifest = files["platform:xc7z020/pynq:manifest"]
    (entry,) = _yaml.safe_load(files["index"])["platforms"]
    assert entry["digest"] == f"sha256:{hashlib.sha256(manifest).hexdigest()}"
    assert ("Index digest for xc7z020/pynq" in (result.sha_warning or "")) is warns
    # The local index is left as it was.
    assert declared in index_path.read_text()


@pytest.mark.parametrize("skip_sha_check", [False, True])
def test_push_fills_placeholder_artifact_sha256(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, skip_sha_check: bool
) -> None:
    """#143: the registry checks each upload against the manifest, so push sends the real hash."""
    import yaml as _yaml

    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            return super().publish_version(namespace, design, version, files)

    _write_push_project(tmp_path, placeholder_digest=True, placeholder_artifact_sha=True)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    before = manifest_path.read_bytes()
    _patch_all_rc(monkeypatch, _RecordingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.push(tmp_path, token="tok-test", skip_sha_check=skip_sha_check)

    files = captured["files"]
    manifest = files["platform:xc7z020/pynq:manifest"]
    bitstream = (tmp_path / "xc7z020" / "pynq" / "design.bit").read_bytes()
    assert _yaml.safe_load(manifest)["artifacts"]["bitstream"]["sha256"] == hashlib.sha256(bitstream).hexdigest()
    (entry,) = _yaml.safe_load(files["index"])["platforms"]
    assert entry["digest"] == f"sha256:{hashlib.sha256(manifest).hexdigest()}"
    assert result.sha_warning is None
    # The local manifest is left as it was.
    assert manifest_path.read_bytes() == before


def test_is_placeholder_sha256() -> None:
    """_is_placeholder_sha256 identifies uniform-character 64-char digests."""
    from fabricgate.client.publisher import _is_placeholder_sha256

    assert _is_placeholder_sha256("a" * 64) is True
    assert _is_placeholder_sha256("f" * 64) is True
    assert _is_placeholder_sha256("abc" + "d" * 61) is False
    assert _is_placeholder_sha256("a" * 63) is False


# ===========================================================================
# CLI-PULL-002: dependency resolution, shell, deprecated, attestation
# ===========================================================================


class _FakeRegistryClientWithDeps:
    """Fake that returns dependencies and shell info for pull tests."""

    def __init__(self, *_args, **_kwargs) -> None:
        bitstream = b"bitstream-data"
        hwh = b"<hwh/>"
        self.manifest_bytes = "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: test-ns/blink:1.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: design.bit",
                f"    sha256: {hashlib.sha256(bitstream).hexdigest()}",
                "  hwh:",
                "    file: design.hwh",
                f"    sha256: {hashlib.sha256(hwh).hexdigest()}",
            ]
        ).encode("utf-8")
        self.dep_manifest_bytes = "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: dep-ns/dep-design:0.1.0",
                "artifacts:",
                "  bitstream:",
                "    file: dep.bit",
                f"    sha256: {hashlib.sha256(b'dep-bitstream').hexdigest()}",
                "  hwh:",
                "    file: dep.hwh",
                f"    sha256: {hashlib.sha256(b'dep-hwh').hexdigest()}",
            ]
        ).encode("utf-8")
        self.shell_manifest_bytes = "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: shell-ns/shell-design:2.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: shell.bit",
                f"    sha256: {hashlib.sha256(b'shell-bitstream').hexdigest()}",
                "  hwh:",
                "    file: shell.hwh",
                f"    sha256: {hashlib.sha256(b'shell-hwh').hexdigest()}",
            ]
        ).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_version(self, namespace, design, version):
        return VersionDetailResponse.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": f"{namespace}/{design}",
                "version": version,
                "summary": "Test design",
                "platforms": [
                    {
                        "platform": "xc7z020/pynq",
                        # The registry's digest of the manifest it serves; pull checks it (#203).
                        "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}",
                    }
                ],
                "published_at": datetime(2026, 3, 17, tzinfo=UTC),
                "deprecated": False,
            }
        )

    def get_platform_manifest_bytes(self, namespace, design, *_args):
        if design == "dep-design":
            return self.dep_manifest_bytes
        if design == "shell-design":
            return self.shell_manifest_bytes
        return self.manifest_bytes

    def download_artifact(self, namespace, design, *_args):
        filename = _args[-1]
        if design == "dep-design":
            return b"dep-hwh" if filename.endswith(".hwh") else b"dep-bitstream"
        if design == "shell-design":
            return b"shell-hwh" if filename.endswith(".hwh") else b"shell-bitstream"
        if filename == "design.bit":
            return b"bitstream-data"
        return b"<hwh/>"

    def get_dependencies(self, *_args, **_kwargs):
        from fabricgate.models.api.responses import DependenciesResponse
        from fabricgate.models.platform_manifest import ResolvedDependency

        return DependenciesResponse(
            root="test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            dependencies=[
                ResolvedDependency(
                    name="dep-ns/dep-design",
                    resolved_version="0.1.0",
                    platform="xc7z020/pynq",
                    optional=False,
                    depth=1,
                    required_by="test-ns/blink",
                ),
            ],
        )

    def get_shell(self, *_args, **_kwargs):
        from fabricgate.models.api.responses import ShellInfo, ShellResponse

        return ShellResponse(
            shell=ShellInfo(
                name="shell-ns/shell-design",
                version="2.0.0",
                board="zcu104",
                runtime="pynq",
                bitstream_type="full",
                artifacts=[],
                pull_url="https://example.com/pull/shell",
            )
        )


class _FakeRegistryClientDeprecated(_FakeRegistryClientWithDeps):
    """Returns a deprecated version."""

    def get_version(self, namespace, design, version):
        return VersionDetailResponse.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": f"{namespace}/{design}",
                "version": version,
                "summary": "Old design",
                "platforms": [
                    {
                        "platform": "xc7z020/pynq",
                        "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}",
                    }
                ],
                "published_at": datetime(2026, 3, 17, tzinfo=UTC),
                "deprecated": True,
                "deprecation_message": "Use newer version",
                "successor": "2.0.0",
            }
        )


class _FakeRegistryClientDepUnresolvable:
    """get_dependencies raises 409 DEPENDENCY_UNRESOLVABLE."""

    def __init__(self, *_args, **_kwargs):
        bitstream = b"bitstream-data"
        hwh = b"<hwh/>"
        self.manifest_bytes = "\n".join(
            [
                "schema: fabricgate-platform/v1",
                "runtime: pynq",
                "board: pynq-z2",
                "design_ref: test-ns/blink:1.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: design.bit",
                f"    sha256: {hashlib.sha256(bitstream).hexdigest()}",
                "  hwh:",
                "    file: design.hwh",
                f"    sha256: {hashlib.sha256(hwh).hexdigest()}",
            ]
        ).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_version(self, namespace, design, version):
        return VersionDetailResponse.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": f"{namespace}/{design}",
                "version": version,
                "platforms": [
                    {
                        "platform": "xc7z020/pynq",
                        "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}",
                    }
                ],
                "published_at": datetime(2026, 3, 17, tzinfo=UTC),
            }
        )

    def get_platform_manifest_bytes(self, *_args):
        return self.manifest_bytes

    def download_artifact(self, *_args):
        filename = _args[-1]
        if filename == "design.bit":
            return b"bitstream-data"
        return b"<hwh/>"

    def get_dependencies(self, *_args, **_kwargs):
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(
            409,
            ErrorResponse(error=ErrorDetail(code="DEPENDENCY_UNRESOLVABLE", message="Cannot resolve deps")),
        )

    def get_shell(self, *_args, **_kwargs):
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="No shell")))


class _FakeRegistryClientShellNotFound(_FakeRegistryClientDepUnresolvable):
    """get_shell raises SHELL_NOT_FOUND."""

    def get_dependencies(self, *_args, **_kwargs):
        from fabricgate.models.api.responses import DependenciesResponse

        return DependenciesResponse(root="test-ns/blink:1.0.0", platform="xc7z020/pynq", dependencies=[])

    def get_shell(self, *_args, **_kwargs):
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

        raise RegistryError(
            422,
            ErrorResponse(error=ErrorDetail(code="SHELL_NOT_FOUND", message="Shell not found")),
        )


# --- Tests ---


def test_pull_resolves_dependencies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """依存解決付きpullでdeps/にファイルが配置される。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]
    assert result.dependency_yanked_warnings == []
    dep_dir = tmp_path / "deps" / "dep-ns" / "dep-design" / "0.1.0" / "xc7z020" / "pynq"
    assert dep_dir.exists()
    assert (dep_dir / "manifest.yaml").exists()
    assert (dep_dir / "dep.bit").exists()


@pytest.mark.parametrize(
    ("yanked_reason", "expected"),
    [
        ("Timing bug", "Dependency dep-ns/dep-design:0.1.0 is yanked: Timing bug"),
        (None, "Dependency dep-ns/dep-design:0.1.0 is yanked"),
    ],
    ids=["with-reason", "without-reason"],
)
def test_pull_yanked_dependency_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yanked_reason: str | None,
    expected: str,
) -> None:
    """A yanked dependency is still pulled (an exact constraint resolves to it), with a warning."""

    class _Client(_FakeRegistryClientWithDeps):
        def get_dependencies(self, *args, **kwargs):
            resp = super().get_dependencies(*args, **kwargs)
            dep = resp.dependencies[0].model_copy(update={"yanked": True, "yanked_reason": yanked_reason})
            return resp.model_copy(update={"dependencies": [dep]})

    _patch_all_rc(monkeypatch, _Client)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]
    assert (tmp_path / "deps" / "dep-ns" / "dep-design" / "0.1.0" / "xc7z020" / "pynq" / "dep.bit").exists()
    assert result.dependency_yanked_warnings == [expected]


def test_pull_no_deps_skips_resolution(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """no_deps=Trueで依存解決がスキップされる。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_deps=True,
    )

    assert result.dependencies == []
    assert not (tmp_path / "deps").exists()


def test_pull_uses_stored_token_when_logged_in(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """token未指定でも保存済み認証情報があればRegistryClientへ渡す(API-KPI-001帰属)。"""
    captured: dict[str, Any] = {}

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: _token_creds())

    sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_deps=True,
    )

    assert captured["token"] == "tok"


def test_pull_without_stored_token_stays_anonymous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """保存済み認証情報が無ければ従来どおり匿名pull(エラーにしない)。"""
    captured: dict[str, Any] = {}

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: None)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_deps=True,
    )

    assert captured["token"] is None
    assert result.version == "1.0.0"


def test_pull_does_not_send_the_token_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#203: pull works anonymously, and FABRICGATE_TOKEN is not tied to a registry, so pull does not send it."""
    captured: dict[str, Any] = {}

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", _real_load_credentials)
    monkeypatch.setattr(sdk_api.auth, "_try_keyring_load", lambda _reg: None)
    monkeypatch.setattr(sdk_api.auth, "_DEFAULT_CRED_PATH", tmp_path / "no-credentials.json")
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_ci_key")

    sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path / "out",
        registry="https://mirror.example/api/v1",
        no_deps=True,
    )

    assert captured["token"] is None


def _with_manifest(attr: str, old: str, new: str) -> type:
    """A deps fake whose manifest *attr* (root, dependency or shell) has *old* replaced by *new*."""

    class _Client(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            super().__init__(*args, **kwargs)
            setattr(self, attr, getattr(self, attr).replace(old.encode(), new.encode()))

    return _Client


_MISMATCHED_MANIFESTS = pytest.mark.parametrize(
    ("attr", "old", "new", "message"),
    [
        (
            "manifest_bytes",
            "test-ns/blink:1.0.0",
            "test-ns/blink:0.9.0",
            "manifest test-ns/blink:1.0.0 is for test-ns/blink:0.9.0 (pynq), expected test-ns/blink:1.0.0 (pynq)",
        ),
        (
            "dep_manifest_bytes",
            "dep-ns/dep-design:0.1.0",
            "evil-ns/dep-design:0.1.0",
            "dependency manifest dep-ns/dep-design:0.1.0 is for evil-ns/dep-design:0.1.0",
        ),
        (
            "shell_manifest_bytes",
            "shell-ns/shell-design:2.0.0",
            "shell-ns/shell-design:1.0.0",
            "shell manifest shell-ns/shell-design:2.0.0 is for shell-ns/shell-design:1.0.0",
        ),
    ],
    ids=["root-version", "dependency", "shell"],
)


@_MISMATCHED_MANIFESTS
def test_pull_rejects_a_manifest_for_another_design_or_runtime(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attr: str, old: str, new: str, message: str
) -> None:
    """#203: checked without --verify-attestation too (exit 3, nothing written)."""
    _patch_all_rc(monkeypatch, _with_manifest(attr, old, new))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path)

    assert exc_info.value.code == ExitKind.INVALID
    assert message in str(exc_info.value)
    assert not any(p.suffix in (".bit", ".hwh") for p in tmp_path.rglob("*"))


@_MISMATCHED_MANIFESTS
def test_no_verify_pulls_a_manifest_for_another_design(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attr: str, old: str, new: str, message: str
) -> None:
    """--no-verify skips the design_ref / runtime check like the digest check: older versions may not match."""
    _patch_all_rc(monkeypatch, _with_manifest(attr, old, new))

    result = sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, verify_digests=False)

    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]
    assert result.shell == "shell-ns/shell-design:2.0.0"
    assert (tmp_path / "design.bit").exists()
    assert any(new.encode() in p.read_bytes() for p in tmp_path.rglob("manifest.yaml"))


class _OtherRuntimeClient(_FakeRegistryClientWithDeps):
    """The registry lists xc7z020/linux-fpgamgr but serves the pynq manifest for it."""

    def get_version(self, namespace, design, version):
        detail = super().get_version(namespace, design, version)
        [entry] = detail.platforms
        return detail.model_copy(update={"platforms": [entry.model_copy(update={"platform": "xc7z020/linux-fpgamgr"})]})


def test_pull_rejects_a_manifest_for_another_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _OtherRuntimeClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/linux-fpgamgr", output=tmp_path, no_deps=True)

    assert exc_info.value.code == ExitKind.INVALID
    assert "is for test-ns/blink:1.0.0 (pynq), expected test-ns/blink:1.0.0 (linux-fpgamgr)" in str(exc_info.value)
    assert not (tmp_path / "manifest.yaml").exists()


def test_no_verify_pulls_a_manifest_for_another_runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _OtherRuntimeClient)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0", platform="xc7z020/linux-fpgamgr", output=tmp_path, no_deps=True, verify_digests=False
    )

    assert result.platform == "xc7z020/linux-fpgamgr"
    assert b"runtime: pynq" in (tmp_path / "manifest.yaml").read_bytes()


class _ChangedManifestClient(_FakeRegistryClientWithDeps):
    """Serves a root manifest whose bytes differ from the ones the registry's digest is for."""

    def get_platform_manifest_bytes(self, namespace, design, *args):
        data = super().get_platform_manifest_bytes(namespace, design, *args)
        return data + b"\n# changed after publishing\n" if design == "blink" else data


def test_pull_rejects_a_manifest_that_does_not_match_the_registrys_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _patch_all_rc(monkeypatch, _ChangedManifestClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path / "out",
            cache_dir=tmp_path / "cache",
            no_deps=True,
        )

    assert exc_info.value.code == ExitKind.INVALID
    assert "does not match the registry's digest" in str(exc_info.value)
    assert not (tmp_path / "out" / "manifest.yaml").exists()
    assert not (tmp_path / "cache" / "index.json").exists()


def test_pull_records_the_digest_of_the_manifest_it_received(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """--no-verify skips the digest check, and the cache index records what was received, not the registry's claim."""
    from fabricgate.client import cache

    _patch_all_rc(monkeypatch, _ChangedManifestClient)

    sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path / "out",
        cache_dir=tmp_path / "cache",
        no_deps=True,
        verify_digests=False,
    )

    received = (tmp_path / "out" / "manifest.yaml").read_bytes()
    [entry] = cache.load_index(tmp_path / "cache").entries
    assert entry.digest == f"sha256:{hashlib.sha256(received).hexdigest()}"


def test_pull_explicit_token_overrides_stored(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """明示tokenが渡されたら保存済み認証情報は参照しない。"""
    captured: dict[str, Any] = {}
    auth_called = False

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    def _spy_load(*_a: Any, **_kw: Any):
        nonlocal auth_called
        auth_called = True
        return _token_creds()

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", _spy_load)

    sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_deps=True,
        token="explicit-tok",
    )

    assert captured["token"] == "explicit-tok"
    assert auth_called is False


def test_pull_credential_store_failure_stays_anonymous(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """認証情報ストアの読込失敗はpullを妨げない(匿名継続)。"""
    captured: dict[str, Any] = {}

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    def _broken_load(*_a: Any, **_kw: Any):
        raise OSError("credential store unreadable")

    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", _broken_load)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_deps=True,
    )

    assert captured["token"] is None
    assert result.version == "1.0.0"


def test_pull_with_a_stored_token_that_is_not_ascii_stays_anonymous(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """RegistryClient refuses such a token, and pull needs none: it pulls anonymously and says so, without the token."""
    import logging

    captured: dict[str, Any] = {}

    class _CapturingClient(_FakeRegistryClientWithDeps):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            captured["token"] = kwargs.get("token")
            super().__init__(*args, **kwargs)

    token = "fgk_HEAD" + "x" * 8 + "\u00e9" + "x" * 15 + "TAIL9"  # obviously fake
    _patch_all_rc(monkeypatch, _CapturingClient)
    monkeypatch.setattr(
        sdk_api.auth, "load_credentials", lambda _reg, **_kw: _token_creds().model_copy(update={"token": token})
    )

    with caplog.at_level(logging.WARNING, logger="fabricgate.sdk.designs.pull"):
        result = sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            cache_dir=tmp_path / "cache",
            no_deps=True,
        )

    assert captured["token"] is None
    assert result.version == "1.0.0"
    warnings = [r.getMessage() for r in caplog.records if r.name == "fabricgate.sdk.designs.pull"]
    assert warnings == [
        "The stored token contains characters that are not ASCII, so it is not sent; pulling anonymously. "
        "Run 'fabricgate login' to replace it."
    ]
    assert "fgk_HEAD" not in caplog.text
    assert "TAIL9" not in caplog.text


def test_pull_credential_resolution_programmer_error_propagates(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """認証情報解決中のプログラミングエラー(非OSError/ValueError)は透過する。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    def _buggy_load(*_a: Any, **_kw: Any):
        raise TypeError("programmer error in credential resolution")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", _buggy_load)

    with pytest.raises(TypeError, match="programmer error"):
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            cache_dir=tmp_path / "cache",
            no_deps=True,
        )


def test_pull_deps_only_skips_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """deps_only=Trueでルートデザインがダウンロードされない。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        deps_only=True,
    )

    # Root artifacts not downloaded
    assert result.artifacts == []
    assert not (tmp_path / "design.bit").exists()
    # Dependencies should still be downloaded
    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]


def test_pull_shell_auto_download(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """partial bitstream時にshellが自動ダウンロードされる。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.shell == "shell-ns/shell-design:2.0.0"
    assert result.shell_yanked_warning is None
    shell_dir = tmp_path / "shell" / "shell-ns" / "shell-design" / "2.0.0"
    assert shell_dir.exists()
    assert (shell_dir / "manifest.yaml").exists()
    assert (shell_dir / "shell.bit").exists()


@pytest.mark.parametrize(
    ("yanked_reason", "expected"),
    [
        ("Timing bug", "Shell shell-ns/shell-design:2.0.0 is yanked: Timing bug"),
        (None, "Shell shell-ns/shell-design:2.0.0 is yanked"),
    ],
    ids=["with-reason", "without-reason"],
)
def test_pull_yanked_shell_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    yanked_reason: str | None,
    expected: str,
) -> None:
    """A yanked shell is still pulled (its pin is exact), with a warning."""

    class _Client(_FakeRegistryClientWithDeps):
        def get_shell(self, *args, **kwargs):
            resp = super().get_shell(*args, **kwargs)
            return resp.model_copy(
                update={"shell": resp.shell.model_copy(update={"yanked": True, "yanked_reason": yanked_reason})}
            )

    _patch_all_rc(monkeypatch, _Client)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    assert result.shell == "shell-ns/shell-design:2.0.0"
    assert (tmp_path / "shell" / "shell-ns" / "shell-design" / "2.0.0" / "shell.bit").exists()
    assert result.shell_yanked_warning == expected


def test_pull_no_shell_skips(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """no_shell=Trueでshellスキップ。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
        no_shell=True,
    )

    assert result.shell is None
    assert not (tmp_path / "shell").exists()


def test_pull_deprecated_version_warning(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """deprecated版のpullでdeprecated_warningが設定される。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientDeprecated)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=tmp_path,
        cache_dir=tmp_path / "cache",
    )

    # The registry returns a bare successor version; the warning names it as a design ref.
    assert result.deprecated_warning == (
        "test-ns/blink:1.0.0 is deprecated. Use test-ns/blink:2.0.0 instead. Use newer version"
    )


class _FakeRegistryClientYanked(_FakeRegistryClientWithDeps):
    """Returns a yanked version; ``reason`` is its yanked_reason."""

    reason: str | None = "Timing bug"

    def get_version(self, namespace, design, version):
        detail = super().get_version(namespace, design, version)
        return detail.model_copy(update={"yanked": True, "yanked_reason": self.reason})


@pytest.mark.parametrize(
    ("reason", "expected"),
    [("Timing bug", "test-ns/blink:1.0.0 is yanked: Timing bug"), (None, "test-ns/blink:1.0.0 is yanked")],
)
def test_pull_yanked_version_warning(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, reason: str | None, expected: str
) -> None:
    """#153: pulling a yanked version still succeeds and says so, like a yanked shell or dependency."""
    monkeypatch.setattr(_FakeRegistryClientYanked, "reason", reason)
    _patch_all_rc(monkeypatch, _FakeRegistryClientYanked)

    result = sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=tmp_path / "cache")

    assert result.yanked_warning == expected


def test_pull_not_yanked_version_has_no_warning(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)

    result = sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=tmp_path / "cache")

    assert result.yanked_warning is None


def test_pull_dependency_unresolvable_exit_5(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """409 DEPENDENCY_UNRESOLVABLE応答でexit code 5。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientDepUnresolvable)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            cache_dir=tmp_path / "cache",
        )

    assert exc_info.value.code == ExitKind.UNRESOLVABLE


def test_pull_shell_not_found_exit_6(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """SHELL_NOT_FOUND応答でexit code 6。"""
    _patch_all_rc(monkeypatch, _FakeRegistryClientShellNotFound)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            cache_dir=tmp_path / "cache",
        )

    assert exc_info.value.code == ExitKind.SHELL_NOT_FOUND


def test_pull_no_deps_and_deps_only_mutual_exclusion(
    tmp_path: Path,
) -> None:
    """--no-deps and --deps-only are mutually exclusive."""
    with pytest.raises(sdk_api.SDKError, match="mutually exclusive"):
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            output=tmp_path,
            no_deps=True,
            deps_only=True,
        )


# ===========================================================================
# CLI-TOKEN-001: token SDK functions
# ===========================================================================


def _token_creds():
    from fabricgate.models.cli import Credentials

    return Credentials(
        registry="http://test",
        token="tok",
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        scopes=["admin"],
    )


def test_token_create_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """token_createがTokenCreateResultを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _FakeRegistryClient)

    result = sdk_api.token_create(name="ci-key", scopes="public:read", registry="http://test")
    assert result.id == 42
    assert result.name == "ci-key"
    assert result.key == "fgk_abc123secrettoken"
    assert result.scopes == ["public:read"]


def test_token_create_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.token_create(name="ci-key", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_token_create_scope_not_allowed(monkeypatch: pytest.MonkeyPatch) -> None:
    """SCOPE_NOT_ALLOWED → SDKError exit_code=2。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ScopeErrorClient(_FakeRegistryClient):
        def create_api_key(self, *_a, **_kw):
            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="SCOPE_NOT_ALLOWED", message="Scope not allowed")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _ScopeErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_create(name="ci-key", scopes="admin", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_token_create_key_limit_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """429 rate limit → SDKError exit_code=3。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _LimitClient(_FakeRegistryClient):
        def create_api_key(self, *_a, **_kw):
            raise RegistryError(
                429,
                ErrorResponse(error=ErrorDetail(code="KEY_LIMIT_EXCEEDED", message="Too many keys")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _LimitClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_create(name="ci-key", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_token_list_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """token_listがTokenInfoのリストを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _FakeRegistryClient)

    result = sdk_api.token_list(registry="http://test")
    assert len(result) == 1
    assert result[0].id == 1
    assert result[0].name == "key-alpha"
    assert result[0].scopes == ["public:read"]


def test_token_revoke_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """token_revokeの正常系。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _FakeRegistryClient)

    # Should not raise
    sdk_api.token_revoke(42, registry="http://test")


def test_token_revoke_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """存在しないキーでSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _FakeRegistryClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_revoke(999, registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_parse_expires_relative() -> None:
    """90d → ISO datetimeになる。"""
    from fabricgate.sdk.auth import _parse_expires

    result = _parse_expires("90d")
    assert result is not None
    # Should be a valid ISO 8601 string
    from datetime import datetime as _dt

    dt = _dt.fromisoformat(result)
    assert dt.tzinfo is not None


def test_parse_expires_iso() -> None:
    """ISO文字列はそのまま返る。"""
    from fabricgate.sdk.auth import _parse_expires

    iso_str = "2027-06-01T00:00:00+00:00"
    assert _parse_expires(iso_str) == iso_str


@pytest.mark.parametrize(
    "value,expected",
    [
        ("2027-01-01", "2027-01-01T00:00:00+00:00"),
        ("2027-01-01T12:30:00", "2027-01-01T12:30:00+00:00"),
        ("2027-01-01T12:30:00+09:00", "2027-01-01T12:30:00+09:00"),
    ],
)
def test_parse_expires_bare_values_are_utc(value: str, expected: str) -> None:
    """The registry rejects datetimes without an offset (400), so a bare date/datetime is sent as UTC."""
    from fabricgate.sdk.auth import _parse_expires

    assert _parse_expires(value) == expected


def test_parse_expires_rejects_garbage() -> None:
    from fabricgate.sdk.auth import SDKError, _parse_expires

    with pytest.raises(SDKError, match="Invalid --expires"):
        _parse_expires("next tuesday")


@pytest.mark.parametrize("days", [3651, 36500])
def test_parse_expires_iso_over_limit_is_invalid(days: int) -> None:
    """#164: an absolute date has the same 3650-day limit as ``<N>d``."""
    from datetime import timedelta

    from fabricgate.sdk.auth import SDKError, _parse_expires

    value = (datetime.now(tz=UTC) + timedelta(days=days)).date().isoformat()
    with pytest.raises(SDKError, match="3650 days") as exc_info:
        _parse_expires(value)
    assert exc_info.value.code == ExitKind.INVALID


def test_parse_expires_iso_within_limit() -> None:
    from datetime import timedelta

    from fabricgate.sdk.auth import _parse_expires

    value = (datetime.now(tz=UTC) + timedelta(days=3649)).replace(microsecond=0).isoformat()
    assert _parse_expires(value) == value


@pytest.mark.parametrize(
    "value", ["\u0669\u0660d", "\uff19\uff10d", "9\u00b2d"]
)  # Arabic-Indic, full-width, superscript
def test_parse_expires_rejects_non_ascii_digits(value: str) -> None:
    """Only ASCII digits form a relative ``<N>d`` duration."""
    from fabricgate.sdk.auth import SDKError, _parse_expires

    with pytest.raises(SDKError):
        _parse_expires(value)


def test_parse_expires_none() -> None:
    """NoneはNoneを返す。"""
    from fabricgate.sdk.auth import _parse_expires

    assert _parse_expires(None) is None


def test_parse_expires_exceeds_limit() -> None:
    """3651d → SDKError (3650日上限超過)。"""
    from fabricgate.sdk.auth import _parse_expires

    with pytest.raises(sdk_api.SDKError, match="3650"):
        _parse_expires("3651d")


def test_token_exit_code_fallthrough_401() -> None:
    """401 + 非SCOPE_NOT_ALLOWED → return 1 のフォールスルー。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
    from fabricgate.sdk._helpers import ExitKind

    exc = RegistryError(401, ErrorResponse(error=ErrorDetail(code="UNAUTHORIZED", message="401")))
    assert exc.kind == ExitKind.PERMISSION


def test_token_exit_code_server_error_500() -> None:
    """500 → return 4。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
    from fabricgate.sdk._helpers import ExitKind

    exc = RegistryError(500, ErrorResponse(error=ErrorDetail(code="INTERNAL_ERROR", message="server error")))
    assert exc.kind == ExitKind.INFRA


def test_exitkind_is_failurekind_alias() -> None:
    from fabricgate.client.errors import FailureKind
    from fabricgate.sdk._helpers import ExitKind

    assert ExitKind is FailureKind


def test_token_create_empty_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    """カンマのみのscopesはSDKError (少なくとも1スコープ必要)。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())

    with pytest.raises(sdk_api.SDKError, match="scope"):
        sdk_api.token_create(name="ci-key", scopes=",", registry="http://test")


def test_token_create_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """create_api_key がa transport NetworkErrorを投げるとSDKError exit_code=4になる。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def create_api_key(self, *_a: Any, **_kw: Any) -> None:
            raise NetworkError("Network error: connection refused")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_create(name="ci-key", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_token_list_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.token_list(registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_token_list_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_api_keys RegistryError → SDKError exit_code=1。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrorClient(_FakeRegistryClient):
        def list_api_keys(self) -> None:
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _ErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_list(registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_token_list_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """list_api_keys a transport NetworkError → SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def list_api_keys(self) -> None:
            raise NetworkError("Network error: connection refused")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_list(registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_token_revoke_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.token_revoke(42, registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_token_revoke_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """delete_api_key a transport NetworkError → SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_FakeRegistryClient):
        def delete_api_key(self, key_id: int) -> None:
            raise NetworkError("Network error: connection refused")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _token_creds())
    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.token_revoke(42, registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


# ===========================================================================
# CLI-WEBHOOK-001: webhook SDK functions
# ===========================================================================


def _webhook_creds():
    from fabricgate.models.cli import Credentials

    return Credentials(
        registry="http://test",
        token="tok",
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        scopes=["admin"],
    )


class _WebhookFakeClient(_FakeRegistryClient):
    """Extends _FakeRegistryClient with webhook methods."""

    def create_webhook(self, namespace, url, events, design=None):
        from fabricgate.models.api.responses import WebhookCreateResponse

        return WebhookCreateResponse(
            id=10,
            url=url,
            events=events,
            design=design,
            secret="whsec_abcdef1234567890",
            status="active",
            created_at=datetime(2026, 3, 29, tzinfo=UTC),
        )

    def list_webhooks(self, namespace):
        from fabricgate.models.api.responses import WebhookInfo, WebhookListResponse

        return WebhookListResponse(
            webhooks=[
                WebhookInfo(
                    id=10,
                    url="https://example.com/hook",
                    events=["design.published"],
                    status="active",
                    last_delivered_at=datetime(2026, 3, 28, tzinfo=UTC),
                    created_at=datetime(2026, 3, 1, tzinfo=UTC),
                ),
            ]
        )

    def delete_webhook(self, namespace, webhook_id):
        if webhook_id == 999:
            from fabricgate.client.registry_client import RegistryError
            from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Webhook not found")),
            )

    def test_webhook(self, namespace, webhook_id):
        from fabricgate.models.api.responses import WebhookTestResponse

        return WebhookTestResponse(delivered=True, status_code=200, duration_ms=120)

    def list_webhook_deliveries(self, namespace, webhook_id, limit=None):
        from fabricgate.models.api.responses import (
            WebhookDeliveriesResponse,
            WebhookDelivery,
        )

        items = [
            WebhookDelivery(
                id="d-001",
                event="design.published",
                status_code=200,
                duration_ms=95,
                delivered_at=datetime(2026, 3, 28, 10, 0, tzinfo=UTC),
            ),
            WebhookDelivery(
                id="d-002",
                event="design.yanked",
                status_code=502,
                duration_ms=5000,
                delivered_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
                redelivery=True,
            ),
        ]
        if limit is not None:
            items = items[:limit]
        return WebhookDeliveriesResponse(deliveries=items)


def test_webhook_create_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_createがWebhookCreateResultを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    result = sdk_api.webhook_create(
        namespace="myns",
        url="https://example.com/hook",
        events="design.published,design.yanked",
        registry="http://test",
    )
    assert result.id == 10
    assert result.url == "https://example.com/hook"
    assert result.events == ["design.published", "design.yanked"]
    assert result.secret == "whsec_abcdef1234567890"
    assert result.status == "active"


def test_webhook_create_http_url_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """http:// URLはexit_code=2で拒否される。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())

    with pytest.raises(sdk_api.SDKError, match="HTTPS") as exc_info:
        sdk_api.webhook_create(
            namespace="myns",
            url="http://example.com/hook",
            events="design.published",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INVALID


def test_webhook_create_empty_events(monkeypatch: pytest.MonkeyPatch) -> None:
    """空のeventsでSDKError。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())

    with pytest.raises(sdk_api.SDKError, match="event"):
        sdk_api.webhook_create(
            namespace="myns",
            url="https://example.com/hook",
            events="",
            registry="http://test",
        )


def test_webhook_create_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.webhook_create(
            namespace="myns",
            url="https://example.com/hook",
            events="design.published",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_create_limit_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """WEBHOOK_LIMIT_EXCEEDED → SDKError exit_code=3。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _LimitClient(_WebhookFakeClient):
        def create_webhook(self, *_a, **_kw):
            raise RegistryError(
                429,
                ErrorResponse(error=ErrorDetail(code="WEBHOOK_LIMIT_EXCEEDED", message="Limit exceeded")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _LimitClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_create(
            namespace="myns",
            url="https://example.com/hook",
            events="design.published",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INVALID


def test_webhook_list_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_listがWebhookItemのリストを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    result = sdk_api.webhook_list(namespace="myns", registry="http://test")
    assert len(result) == 1
    assert result[0].id == 10
    assert result[0].url == "https://example.com/hook"
    assert result[0].events == ["design.published"]


def test_webhook_delete_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_deleteの正常系。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    # Should not raise
    sdk_api.webhook_delete(10, namespace="myns", registry="http://test")


def test_webhook_test_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_testがWebhookTestResultを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    result = sdk_api.webhook_test(10, namespace="myns", registry="http://test")
    assert result.delivered is True
    assert result.status_code == 200
    assert result.duration_ms == 120


def test_webhook_deliveries_success(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_deliveriesがWebhookDeliveryItemのリストを返す。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    result = sdk_api.webhook_deliveries(10, namespace="myns", registry="http://test")
    assert len(result) == 2
    assert result[0].id == "d-001"
    assert result[0].event == "design.published"
    assert result[1].id == "d-002"
    assert result[1].redelivery is True


def test_webhook_deliveries_with_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """limitを指定すると結果が制限される。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    result = sdk_api.webhook_deliveries(10, namespace="myns", limit=1, registry="http://test")
    assert len(result) == 1
    assert result[0].id == "d-001"


# --- webhook error path coverage ---


def test_webhook_create_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """a transport NetworkErrorがSDKError exit_code=4になる。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrClient(_WebhookFakeClient):
        def create_webhook(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _NetworkErrClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.webhook_create(
            namespace="myns",
            url="https://example.com/hook",
            events="design.published",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INFRA


def test_webhook_list_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_list: 未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.webhook_list(namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_list_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_list: RegistryError→SDKError。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrClient(_WebhookFakeClient):
        def list_webhooks(self, *_a, **_kw):
            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="Forbidden")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _ErrClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_list(namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_list_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_list: a transport NetworkError→SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrClient(_WebhookFakeClient):
        def list_webhooks(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _NetworkErrClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.webhook_list(namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_webhook_delete_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_delete: 未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.webhook_delete(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_delete_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_delete: RegistryError→SDKError exit_code=1 (404)。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _WebhookFakeClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_delete(999, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_webhook_delete_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_delete: a transport NetworkError→SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrClient(_WebhookFakeClient):
        def delete_webhook(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _NetworkErrClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.webhook_delete(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_webhook_test_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_test: 未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.webhook_test(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_test_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_test: RegistryError→SDKError exit_code=1 (404)。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrClient(_WebhookFakeClient):
        def test_webhook(self, *_a, **_kw):
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Webhook not found")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _ErrClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_test(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_webhook_test_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_test: a transport NetworkError→SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrClient(_WebhookFakeClient):
        def test_webhook(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _NetworkErrClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.webhook_test(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_webhook_deliveries_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_deliveries: 未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.webhook_deliveries(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_webhook_deliveries_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_deliveries: RegistryError→SDKError。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrClient(_WebhookFakeClient):
        def list_webhook_deliveries(self, *_a, **_kw):
            raise RegistryError(
                429,
                ErrorResponse(error=ErrorDetail(code="RATE_LIMITED", message="rate limited")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _ErrClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_deliveries(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_webhook_deliveries_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """webhook_deliveries: a transport NetworkError→SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrClient(_WebhookFakeClient):
        def list_webhook_deliveries(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _webhook_creds())
    _patch_all_rc(monkeypatch, _NetworkErrClient)

    with pytest.raises(sdk_api.SDKError, match="Network error") as exc_info:
        sdk_api.webhook_deliveries(10, namespace="myns", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_webhook_exit_code_401() -> None:
    """_webhook_exit_code: 401→1。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(401, ErrorResponse(error=ErrorDetail(code="UNAUTHORIZED", message="unauth")))

    assert exc.kind == ExitKind.PERMISSION


def test_webhook_exit_code_404() -> None:
    """_webhook_exit_code: 404→1。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    assert exc.kind == ExitKind.NOT_FOUND


def test_webhook_exit_code_429_rate_limited() -> None:
    """_webhook_exit_code: 429 non-limit-exceeded→3。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(
        429,
        ErrorResponse(error=ErrorDetail(code="RATE_LIMITED", message="rate limited")),
    )

    assert exc.kind == ExitKind.INVALID


def test_webhook_exit_code_500() -> None:
    """_webhook_exit_code: 500→4。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(500, ErrorResponse(error=ErrorDetail(code="INTERNAL", message="internal")))

    assert exc.kind == ExitKind.INFRA


def test_webhook_exit_code_url_insecure() -> None:
    """_webhook_exit_code: WEBHOOK_URL_INSECURE→2。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(
        400,
        ErrorResponse(error=ErrorDetail(code="WEBHOOK_URL_INSECURE", message="insecure")),
    )

    assert exc.kind == ExitKind.INVALID


# ===========================================================================
# CLI-YANK-001: yank SDK function
# ===========================================================================


def _yank_creds():
    from fabricgate.models.cli import Credentials

    return Credentials(
        registry="http://test",
        token="tok",
        expires_at=datetime(2099, 1, 1, tzinfo=UTC),
        scopes=["admin"],
    )


class _YankFakeClient(_FakeRegistryClient):
    """Extends _FakeRegistryClient with yank_version method."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.yank_calls: list[tuple[str, str, str, str]] = []

    def yank_version(self, namespace, design, version, reason=""):
        from fabricgate.models.api.responses import YankResponse

        self.yank_calls.append((namespace, design, version, reason))
        return YankResponse(
            name=f"{namespace}/{design}",
            version=version,
            yanked=True,
            yanked_reason=reason,
        )

    def deprecate_version(self, namespace, design, version, message="", successor=None):
        from fabricgate.models.api.responses import DeprecateResponse

        return DeprecateResponse(
            name=f"{namespace}/{design}",
            version=version,
            deprecated=True,
            deprecation_message=message,
            successor=successor,
        )

    def undeprecate_version(self, namespace, design, version):
        from fabricgate.models.api.responses import DeprecateResponse

        return DeprecateResponse(
            name=f"{namespace}/{design}",
            version=version,
            deprecated=False,
            deprecation_message=None,
            successor=None,
        )


def test_yank_single_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """design_refに:があると単一バージョンyankeされる。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    results = sdk_api.yank("alice/counter:1.0.0", reason="bug", registry="http://test")
    assert len(results) == 1
    assert results[0].name == "alice/counter"
    assert results[0].version == "1.0.0"
    assert results[0].yanked is True
    assert results[0].yanked_reason == "bug"


def test_yank_multi_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """design_refに:なし + versionsリストで複数バージョンyank。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client([]))

    results = sdk_api.yank("alice/counter", ["0.9.0", "1.0.0"], reason="cve", registry="http://test")
    assert len(results) == 2
    assert results[0].version == "0.9.0"
    assert results[1].version == "1.0.0"


def test_yank_no_versions_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """バージョン未指定でSDKError。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())

    with pytest.raises(sdk_api.SDKError, match="No versions specified"):
        sdk_api.yank("alice/counter", registry="http://test")


def test_yank_max_versions_exceeded(monkeypatch: pytest.MonkeyPatch) -> None:
    """51バージョンでSDKError。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())

    versions = [f"0.0.{i}" for i in range(51)]
    with pytest.raises(sdk_api.SDKError, match="Maximum 50"):
        sdk_api.yank("alice/counter", versions, registry="http://test")


def test_yank_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    """未認証時にSDKError exit_code=1。"""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.yank("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_yank_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """403 → SDKError exit_code=2。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _PermClient(_YankFakeClient):
        def yank_version(self, *_a, **_kw):
            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="Permission denied")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _PermClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.yank("alice/counter:1.0.0", reason="bug", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_yank_not_found_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """404 → SDKError exit_code=1。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_YankFakeClient):
        def yank_version(self, *_a, **_kw):
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Version not found")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.yank("alice/counter:1.0.0", reason="bug", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


_LIFECYCLE_CALLS = {
    "yanked": lambda versions: sdk_api.yank("alice/counter", versions, reason="bug", registry="http://test"),
    "deprecated": lambda versions: sdk_api.deprecate("alice/counter", versions, message="old", registry="http://test"),
    "undeprecated": lambda versions: sdk_api.undeprecate("alice/counter", versions, registry="http://test"),
}


@pytest.mark.parametrize("past", ["undeprecated"])
@pytest.mark.parametrize(
    ("versions", "suffix"),
    [
        (["1.0.0", "1.1.0", "9.9.9"], " (1.0.0, 1.1.0 were {past} before this error)"),
        (["1.0.0", "9.9.9", "1.1.0"], " (1.0.0 was {past} before this error)"),
        (["9.9.9", "1.0.0"], ""),
    ],
    ids=["two-done", "one-done", "none-done"],
)
def test_lifecycle_failure_names_the_versions_already_changed(
    monkeypatch: pytest.MonkeyPatch, past: str, versions: list[str], suffix: str
) -> None:
    """The first failure stops the loop; the error says which versions were changed before it (#74).

    Only undeprecate still loops: yank and deprecate send several versions in one request.
    """
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    not_found = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Version not found")))
    calls: list[str] = []

    class _FailOn999(_YankFakeClient):
        def _check(self, version: str) -> None:
            calls.append(version)
            if version == "9.9.9":
                raise not_found

        def yank_version(self, namespace, design, version, reason=""):
            self._check(version)
            return super().yank_version(namespace, design, version, reason)

        def deprecate_version(self, namespace, design, version, message="", successor=None):
            self._check(version)
            return super().deprecate_version(namespace, design, version, message, successor)

        def undeprecate_version(self, namespace, design, version):
            self._check(version)
            return super().undeprecate_version(namespace, design, version)

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _FailOn999)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        _LIFECYCLE_CALLS[past](versions)
    assert str(exc_info.value) == str(not_found) + suffix.format(past=past)
    assert exc_info.value.code == ExitKind.NOT_FOUND
    assert calls == versions[: versions.index("9.9.9") + 1]


def _batch_client(
    calls: list[tuple[object, ...]],
    skipped: dict[str, dict[str, object]] | None = None,
    *,
    fail_batch: Exception | None = None,
    fail_get: Exception | None = None,
) -> type:
    """A fake client whose batch calls report the versions in *skipped* as skipped, with that state on GET."""
    from fabricgate.models.api.responses import BatchDeprecateResponse, BatchResultItem, BatchYankResponse

    skipped = skipped or {}

    def _items(versions: list[str], done: str) -> list[BatchResultItem]:
        return [BatchResultItem(version=v, status="skipped" if v in skipped else done) for v in versions]

    class _Batch(_YankFakeClient):
        def yank_version(self, namespace, design, version, reason=""):
            calls.append(("yank", version))
            return super().yank_version(namespace, design, version, reason)

        def deprecate_version(self, namespace, design, version, message="", successor=None):
            calls.append(("deprecate", version))
            return super().deprecate_version(namespace, design, version, message, successor)

        def batch_yank_versions(self, namespace, design, versions, reason=""):
            calls.append(("batch-yank", list(versions), reason))
            if fail_batch is not None:
                raise fail_batch
            return BatchYankResponse(name=f"{namespace}/{design}", results=_items(versions, "yanked"))

        def batch_deprecate_versions(self, namespace, design, versions, message="", successor=None):
            calls.append(("batch-deprecate", list(versions), message, successor))
            if fail_batch is not None:
                raise fail_batch
            return BatchDeprecateResponse(name=f"{namespace}/{design}", results=_items(versions, "deprecated"))

        def get_version(self, namespace, design, version):
            calls.append(("get", version))
            if fail_get is not None:
                raise fail_get
            return VersionDetailResponse.model_validate(
                {
                    "name": f"{namespace}/{design}",
                    "version": version,
                    "platforms": [],
                    "published_at": datetime(2026, 1, 1, tzinfo=UTC),
                    **skipped[version],
                }
            )

    return _Batch


def test_yank_of_several_versions_is_one_batch_request(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls))

    results = sdk_api.yank("alice/counter:0.9.0", ["1.0.0"], reason="cve", registry="http://test")

    assert calls == [("batch-yank", ["0.9.0", "1.0.0"], "cve")]
    assert [(r.version, r.status, r.yanked, r.yanked_reason) for r in results] == [
        ("0.9.0", "yanked", True, "cve"),
        ("1.0.0", "yanked", True, "cve"),
    ]


def test_deprecate_of_several_versions_is_one_batch_request(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls))

    results = sdk_api.deprecate(
        "alice/counter", ["0.9.0", "1.0.0"], message="old", successor="2.0.0", registry="http://test"
    )

    assert calls == [("batch-deprecate", ["0.9.0", "1.0.0"], "old", "2.0.0")]
    assert [(r.version, r.status, r.deprecated, r.deprecation_message, r.successor) for r in results] == [
        ("0.9.0", "deprecated", True, "old", "2.0.0"),
        ("1.0.0", "deprecated", True, "old", "2.0.0"),
    ]


@pytest.mark.parametrize("operation", ["yank", "deprecate"])
def test_one_version_given_twice_uses_the_single_request(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """The batch request refuses duplicates, and one version needs no batch."""
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls))

    if operation == "yank":
        results = sdk_api.yank("alice/counter:1.0.0", ["1.0.0"], reason="bug", registry="http://test")
    else:
        results = sdk_api.deprecate("alice/counter:1.0.0", ["1.0.0"], message="old", registry="http://test")

    assert calls == [(operation, "1.0.0")]
    assert [(r.version, r.status) for r in results] == [("1.0.0", "yanked" if operation == "yank" else "deprecated")]


def test_batch_yank_reads_back_a_skipped_version(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    skipped = {"1.0.0": {"yanked": True, "yanked_reason": "earlier reason"}}
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls, skipped))

    results = sdk_api.yank("alice/counter", ["0.9.0", "1.0.0", "1.1.0"], reason="cve", registry="http://test")

    assert calls == [("batch-yank", ["0.9.0", "1.0.0", "1.1.0"], "cve"), ("get", "1.0.0")]
    assert [(r.version, r.status, r.yanked_reason) for r in results] == [
        ("0.9.0", "yanked", "cve"),
        ("1.0.0", "skipped", "earlier reason"),
        ("1.1.0", "yanked", "cve"),
    ]


def test_batch_deprecate_reads_back_a_skipped_version(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[tuple[object, ...]] = []
    skipped = {"0.9.0": {"yanked": True}, "1.0.0": {"deprecated": True, "deprecation_message": "earlier"}}
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls, skipped))

    results = sdk_api.deprecate("alice/counter", ["0.9.0", "1.0.0", "1.1.0"], message="old", registry="http://test")

    assert calls[1:] == [("get", "0.9.0"), ("get", "1.0.0")]
    assert [(r.version, r.status, r.deprecated, r.deprecation_message, r.yanked) for r in results] == [
        ("0.9.0", "skipped", False, None, True),
        ("1.0.0", "skipped", True, "earlier", False),
        ("1.1.0", "deprecated", True, "old", None),
    ]


@pytest.mark.parametrize("operation", ["deprecate", "undeprecate"])
def test_single_version_deprecate_leaves_yanked_unknown(monkeypatch: pytest.MonkeyPatch, operation: str) -> None:
    """The deprecate and undeprecate responses do not say whether the version is yanked (#328)."""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client([]))

    if operation == "deprecate":
        results = sdk_api.deprecate("alice/counter:1.0.0", message="old", registry="http://test")
    else:
        results = sdk_api.undeprecate("alice/counter:1.0.0", registry="http://test")
    assert [r.yanked for r in results] == [None]


@pytest.mark.parametrize("past", ["yanked", "deprecated"])
def test_failed_batch_request_names_no_version(monkeypatch: pytest.MonkeyPatch, past: str) -> None:
    """The registry changes all versions of a batch or none, so the error has no '... before this error'."""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    not_found = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Version not found")))
    calls: list[tuple[object, ...]] = []
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls, fail_batch=not_found))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        _LIFECYCLE_CALLS[past](["1.0.0", "9.9.9"])
    assert str(exc_info.value) == str(not_found)
    assert exc_info.value.code == ExitKind.NOT_FOUND


@pytest.mark.parametrize("past", ["yanked", "deprecated"])
def test_failed_read_back_names_the_versions_the_batch_changed(monkeypatch: pytest.MonkeyPatch, past: str) -> None:
    from fabricgate.client.registry_client import NetworkError

    calls: list[tuple[object, ...]] = []
    skipped: dict[str, dict[str, object]] = {"1.0.0": {}}
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _batch_client(calls, skipped, fail_get=NetworkError("Network error: timeout")))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        _LIFECYCLE_CALLS[past](["0.9.0", "1.0.0", "1.1.0"])
    assert str(exc_info.value).endswith(f" (0.9.0, 1.1.0 were {past} before this error)")
    assert exc_info.value.code == ExitKind.INFRA


def test_undeprecate_results_say_undeprecated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    results = sdk_api.undeprecate("alice/counter", versions=["1.0.0", "1.1.0"], registry="http://test")
    assert [r.status for r in results] == ["undeprecated", "undeprecated"]


# ===========================================================================
# CLI-DEPRECATE-001: deprecate SDK function
# ===========================================================================


def test_deprecate_single_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    results = sdk_api.deprecate(
        "alice/counter:1.0.0",
        message="Upgrade to 2.0.0",
        successor="2.0.0",
        registry="http://test",
    )
    assert len(results) == 1
    assert results[0].deprecated is True
    assert results[0].deprecation_message == "Upgrade to 2.0.0"
    assert results[0].successor == "2.0.0"


class _NoRequestClient:
    def __init__(self, *_args, **_kwargs) -> None:
        raise AssertionError("no request may be sent")


@pytest.mark.parametrize("successor", ["alice/counter:2.0.0", "v2.0.0", "2.0", "2.0.0-rc1", ""])
def test_deprecate_rejects_a_successor_that_is_not_a_version(monkeypatch: pytest.MonkeyPatch, successor: str) -> None:
    """#201: DeprecateRequest.successor is a version (X.Y.Z); anything else is Invalid before any request."""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NoRequestClient)

    with pytest.raises(sdk_api.SDKError, match="Invalid successor") as exc_info:
        sdk_api.deprecate("alice/counter:1.0.0", message="legacy", successor=successor, registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_undeprecate_single_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    results = sdk_api.undeprecate("alice/counter:1.0.0", registry="http://test")
    assert len(results) == 1
    assert results[0].deprecated is False


def test_deprecate_requires_message(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())

    with pytest.raises(sdk_api.SDKError, match="--message is required"):
        sdk_api.deprecate("alice/counter:1.0.0", message="", registry="http://test")


def test_deprecate_invalid_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())

    with pytest.raises(sdk_api.SDKError, match="Invalid version"):
        sdk_api.deprecate("alice/counter", ["../bad"], message="legacy", registry="http://test")


def test_deprecate_permission_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _PermClient(_YankFakeClient):
        def deprecate_version(self, *_a, **_kw):
            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="Permission denied")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _PermClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.deprecate("alice/counter:1.0.0", message="legacy", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_undeprecate_not_found_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_YankFakeClient):
        def undeprecate_version(self, *_a, **_kw):
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Version not found")),
            )

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.undeprecate("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_undeprecate_invalid_version(monkeypatch: pytest.MonkeyPatch) -> None:
    """Test that undeprecate validates version format before API call."""
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    with pytest.raises(sdk_api.SDKError, match="Invalid version"):
        sdk_api.undeprecate("alice/counter", ["../malicious"], registry="http://test")


# ===========================================================================
# CLI-LICENSE-001: license_check SDK tests
# ===========================================================================


class _LicenseCheckFakeClient:
    """Fake client for license_check tests."""

    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def license_check(self, namespace, design, version, tool=None, edition=None):
        return LicenseCheckResponse(
            design=f"{namespace}/{design}",
            version=version,
            tool_requirements=[
                ToolRequirement(tool="vivado", min_version="2023.1", edition="enterprise", required=True, note="Synth"),
            ],
            check=None,
        )


class _LicenseCheckWithToolFakeClient(_LicenseCheckFakeClient):
    def license_check(self, namespace, design, version, tool=None, edition=None):
        return LicenseCheckResponse(
            design=f"{namespace}/{design}",
            version=version,
            tool_requirements=[
                ToolRequirement(tool="vivado", min_version="2023.1", edition="enterprise", required=True),
            ],
            check=ApiLicenseCheckResult(
                tool="vivado",
                edition="enterprise",
                meets_requirements=True,
                notes=["Vivado 2023.2 >= 2023.1"],
            ),
        )


def test_license_check_list_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    """tool/edition未指定 → tool_requirementsのみ返す。"""
    _patch_all_rc(monkeypatch, _LicenseCheckFakeClient)

    result = sdk_api.license_check("alice/counter:1.0.0", registry="http://test")

    assert isinstance(result, LicenseCheckInfo)
    assert result.design == "alice/counter"
    assert result.version == "1.0.0"
    assert len(result.tool_requirements) == 1
    assert result.tool_requirements[0].tool == "vivado"
    assert result.check is None


def test_license_check_with_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    """tool/edition指定 → checkフィールドが返る。"""
    _patch_all_rc(monkeypatch, _LicenseCheckWithToolFakeClient)

    result = sdk_api.license_check(
        "alice/counter:1.0.0",
        tool=["vivado"],
        edition="enterprise",
        registry="http://test",
    )

    assert result.check is not None
    assert result.check.tool == "vivado"
    assert result.check.meets_requirements is True
    assert "Vivado 2023.2 >= 2023.1" in result.check.notes


def test_license_check_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """404 RegistryError → SDKError exit_code=1。"""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_LicenseCheckFakeClient):
        def license_check(self, *_a, **_kw):
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Design not found")),
            )

    _patch_all_rc(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.license_check("alice/missing:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_license_check_no_auth_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    """license_checkはauth.load_credentialsを呼ばない(公開エンドポイント)。"""
    auth_called = False

    original_load = sdk_api.auth.load_credentials

    def _spy_load(*args, **kwargs):
        nonlocal auth_called
        auth_called = True
        return original_load(*args, **kwargs)

    monkeypatch.setattr(sdk_api.auth, "load_credentials", _spy_load)
    _patch_all_rc(monkeypatch, _LicenseCheckFakeClient)

    sdk_api.license_check("alice/counter:1.0.0", registry="http://test")

    assert auth_called is False


def test_license_check_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    """a transport NetworkError → SDKError exit_code=4。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_LicenseCheckFakeClient):
        def license_check(self, *_a, **_kw):
            raise NetworkError("Network error: Connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.license_check("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA
    assert "Network error" in str(exc_info.value)


# ===========================================================================
# CLI-DIFF-001: diff SDK tests
# ===========================================================================


class _DiffFakeClient:
    """Fake client for diff tests."""

    last_call: dict[str, object] | None = None

    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_version_diff(self, namespace, design, version, base, platform=None):
        type(self).last_call = {
            "namespace": namespace,
            "design": design,
            "version": version,
            "base": base,
            "platform": platform,
        }
        return VersionDiffResponse(
            base=base,
            head=version,
            summary=VersionDiffSummary(platforms_changed=["xczu7ev/pynq"]),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="bitstream_type", base=None, head="partial")],
                )
            ],
        )


def test_diff_success(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _DiffFakeClient)

    result = sdk_api.diff(
        "alice/counter:2.0.0",
        base="alice/counter:1.0.0",
        platform="xczu7ev/pynq",
        registry="http://test",
    )

    assert result.base == "1.0.0"
    assert result.head == "2.0.0"
    assert result.summary.platforms_changed == ["xczu7ev/pynq"]
    assert _DiffFakeClient.last_call == {
        "namespace": "alice",
        "design": "counter",
        "version": "2.0.0",
        "base": "1.0.0",
        "platform": "xczu7ev/pynq",
    }


def test_diff_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_DiffFakeClient):
        def get_version_diff(self, *_a, **_kw):
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Design not found")),
            )

    _patch_all_rc(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.diff("alice/missing:2.0.0", base="1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_diff_no_auth_needed(monkeypatch: pytest.MonkeyPatch) -> None:
    auth_called = False

    original_load = sdk_api.auth.load_credentials

    def _spy_load(*args, **kwargs):
        nonlocal auth_called
        auth_called = True
        return original_load(*args, **kwargs)

    monkeypatch.setattr(sdk_api.auth, "load_credentials", _spy_load)
    _patch_all_rc(monkeypatch, _DiffFakeClient)

    sdk_api.diff("alice/counter:2.0.0", base="1.0.0", registry="http://test")

    assert auth_called is False


def test_diff_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_DiffFakeClient):
        def get_version_diff(self, *_a, **_kw):
            raise NetworkError("Network error: Connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.diff("alice/counter:2.0.0", base="1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA
    assert "Network error" in str(exc_info.value)


# ===========================================================================
# CLI-STATS-001: stats SDK tests
# ===========================================================================


class _StatsFakeClient:
    last_call: dict[str, object] | None = None

    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def get_design_stats(self, namespace, design, *, period=None, from_date=None, to_date=None):
        type(self).last_call = {
            "method": "get_design_stats",
            "namespace": namespace,
            "design": design,
            "period": period,
            "from_date": from_date,
            "to_date": to_date,
        }
        return DesignStatsResponse.model_validate(
            {
                "name": f"{namespace}/{design}",
                "total_downloads": 150,
                "period": period or "daily",
                "series": [
                    {"date": date(2026, 3, 25), "downloads": 10},
                    {"date": date(2026, 3, 26), "downloads": 20},
                    {"date": date(2026, 3, 27), "downloads": 30},
                ],
            }
        )

    def get_version_stats(self, namespace, design, version, *, period=None, from_date=None, to_date=None):
        type(self).last_call = {
            "method": "get_version_stats",
            "namespace": namespace,
            "design": design,
            "version": version,
            "period": period,
            "from_date": from_date,
            "to_date": to_date,
        }
        return VersionStatsResponse.model_validate(
            {
                "name": f"{namespace}/{design}",
                "version": version,
                "total_downloads": 75,
                "period": period or "daily",
                "series": [
                    {"date": date(2026, 3, 25), "downloads": 15},
                    {"date": date(2026, 3, 26), "downloads": 25},
                    {"date": date(2026, 3, 27), "downloads": 35},
                ],
            }
        )

    def get_namespace_stats(self, namespace):
        type(self).last_call = {
            "method": "get_namespace_stats",
            "namespace": namespace,
        }
        return NamespaceStatsResponse.model_validate(
            {
                "namespace": namespace,
                "total_downloads": 1000,
                "top_designs": [
                    {"name": f"{namespace}/blink", "total_downloads": 600},
                    {"name": f"{namespace}/uart", "total_downloads": 400},
                ],
                "period_downloads": {"last_7d": 90, "last_30d": 300},
            }
        )


def test_stats_design(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _StatsFakeClient)

    result = sdk_api.stats(
        design_ref="alice/blink",
        period="daily",
        from_date="2026-03-01",
        to_date="2026-03-31",
        registry="http://test",
    )

    assert isinstance(result, DesignStatsInfo)
    assert result.name == "alice/blink"
    assert result.total_downloads == 150
    assert result.last_7d == 60
    assert result.last_30d == 60
    assert _StatsFakeClient.last_call == {
        "method": "get_design_stats",
        "namespace": "alice",
        "design": "blink",
        "period": "daily",
        "from_date": "2026-03-01",
        "to_date": "2026-03-31",
    }


def test_stats_design_version(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _StatsFakeClient)

    result = sdk_api.stats(design_ref="alice/blink", version="1.2.0", period="weekly", registry="http://test")

    assert isinstance(result, DesignStatsInfo)
    assert result.version == "1.2.0"
    assert result.total_downloads == 75
    assert _StatsFakeClient.last_call == {
        "method": "get_version_stats",
        "namespace": "alice",
        "design": "blink",
        "version": "1.2.0",
        "period": "weekly",
        "from_date": None,
        "to_date": None,
    }


def test_stats_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _StatsFakeClient)

    result = sdk_api.stats(namespace="alice", registry="http://test")

    assert isinstance(result, NamespaceStatsInfo)
    assert result.namespace == "alice"
    assert result.last_7d == 90
    assert result.last_30d == 300


def test_stats_requires_single_target() -> None:
    with pytest.raises(sdk_api.SDKError, match="Either design_ref or namespace"):
        sdk_api.stats()
    with pytest.raises(sdk_api.SDKError, match="either design_ref or namespace"):
        sdk_api.stats(design_ref="alice/blink", namespace="alice")


def test_stats_version_conflict() -> None:
    with pytest.raises(sdk_api.SDKError, match="both design_ref and --version"):
        sdk_api.stats(design_ref="alice/blink:1.0.0", version="1.2.0")


def test_stats_namespace_validation() -> None:
    with pytest.raises(sdk_api.SDKError, match="Invalid namespace"):
        sdk_api.stats(namespace="Alice")


def test_stats_date_validation() -> None:
    with pytest.raises(sdk_api.SDKError, match="Invalid from_date"):
        sdk_api.stats(design_ref="alice/blink", from_date="2026/03/01")

    with pytest.raises(sdk_api.SDKError, match="from_date must be <= to_date"):
        sdk_api.stats(design_ref="alice/blink", from_date="2026-03-31", to_date="2026-03-01")


def test_stats_permission_error_maps_to_exit_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ForbiddenClient(_StatsFakeClient):
        def get_namespace_stats(self, namespace):
            raise RegistryError(
                403,
                ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="forbidden")),
            )

    _patch_all_rc(monkeypatch, _ForbiddenClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.stats(namespace="private-ns", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_stats_not_found_maps_to_exit_code_1(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_StatsFakeClient):
        def get_design_stats(self, *_args, **_kwargs):
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="missing")))

    _patch_all_rc(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.stats(design_ref="alice/missing", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


# ---------------------------------------------------------------------------
# quota (CLI-QUOTA-001)
# ---------------------------------------------------------------------------


class _QuotaFakeClient:
    last_namespace: str | None = None

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get_namespace_quota(self, namespace: str) -> QuotaResponse:
        type(self).last_namespace = namespace
        return QuotaResponse.model_validate(
            {
                "namespace": namespace,
                "storage": {"used_bytes": 1024, "limit_bytes": 10_240, "used_percent": 10.0},
                "versions_per_design": {"limit": 100},
                "designs": {"used": 4, "limit": 200},
                "file_size_limit_bytes": 524_288_000,
            }
        )


def test_quota_explicit_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_all_rc(monkeypatch, _QuotaFakeClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.quota(namespace="alice", registry="http://test")

    assert result.namespace == "alice"
    assert _QuotaFakeClient.last_namespace == "alice"


def test_quota_default_namespace_from_scopes(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.models.cli import Credentials

    _patch_all_rc(monkeypatch, _QuotaFakeClient)
    monkeypatch.setattr(
        sdk_api.auth,
        "load_credentials",
        lambda _reg: Credentials(
            registry="http://test",
            token="tok",
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            scopes=["openid", "ns:alice:read", "ns:alice:write"],
        ),
    )

    result = sdk_api.quota(registry="http://test")

    assert result.namespace == "alice"
    assert _QuotaFakeClient.last_namespace == "alice"


def test_quota_permission_error_maps_to_exit_code_2(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ForbiddenClient(_QuotaFakeClient):
        def get_namespace_quota(self, namespace: str) -> QuotaResponse:
            raise RegistryError(403, ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="forbidden")))

    _patch_all_rc(monkeypatch, _ForbiddenClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(namespace="private", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_quota_network_error_maps_to_exit_code_4(monkeypatch: pytest.MonkeyPatch) -> None:
    """get_namespace_quota が a transport NetworkError を投げると SDKError code=INFRA (exit 4)。"""
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_QuotaFakeClient):
        def get_namespace_quota(self, namespace: str) -> QuotaResponse:
            raise NetworkError("Network error: connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(namespace="alice", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_quota_requires_namespace_or_login(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(registry="http://test")
    assert exc_info.value.code == ExitKind.GENERIC
    assert "fabricgate login" in str(exc_info.value)


def test_quota_without_namespace_under_token_env_asks_for_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    """With FABRICGATE_TOKEN set, logging in would not help (the key wins), so only --namespace is suggested."""
    secret = "fgk_SecretKeyMustNotLeak123"
    monkeypatch.setenv("FABRICGATE_TOKEN", secret)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", _real_load_credentials)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(registry="http://test")
    message = str(exc_info.value)
    assert exc_info.value.code == ExitKind.GENERIC
    assert "--namespace" in message
    assert "FABRICGATE_TOKEN" in message
    assert "login" not in message
    assert secret not in message


# ===========================================================================
# list_remote (fabricgate list --remote)
# ===========================================================================


def _design_summary(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "latest_version": "1.0.0",
        "summary": None,
        "platforms": ["xczu7ev/pynq", "xczu7ev/linux-fpgamgr"],
        "tags": [],
        "updated_at": "2026-03-17T00:00:00Z",
    }


class _ListRemoteFakeClient:
    calls: ClassVar[list[dict[str, Any]]] = []
    pages: ClassVar[list[list[dict[str, Any]]]] = [[_design_summary("alice/blink")]]

    def __init__(self, *_args, **kwargs) -> None:
        type(self).calls.append({"init": kwargs})

    def __enter__(self):
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def search_designs(self, **kwargs: Any) -> SearchResponse:
        type(self).calls.append(kwargs)
        page = kwargs["page"]
        total = sum(len(p) for p in type(self).pages)
        designs = type(self).pages[page - 1] if page - 1 < len(type(self).pages) else []
        body = {"designs": designs, "total": total, "page": page, "per_page": kwargs["per_page"]}
        return SearchResponse.model_validate_json(json.dumps(body))


def test_list_remote_explicit_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    _ListRemoteFakeClient.calls = []
    _ListRemoteFakeClient.pages = [[_design_summary("alice/blink")]]
    _patch_all_rc(monkeypatch, _ListRemoteFakeClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.list_remote(namespace="alice", registry="http://test")

    assert [d.name for d in result] == ["alice/blink"]
    assert result[0].latest_version == "1.0.0"
    assert _ListRemoteFakeClient.calls[1]["namespace"] == "alice"


def test_list_remote_pages_through_all_results(monkeypatch: pytest.MonkeyPatch) -> None:
    _ListRemoteFakeClient.calls = []
    first_page = [_design_summary(f"alice/d{i}") for i in range(100)]
    _ListRemoteFakeClient.pages = [first_page, [_design_summary("alice/last")]]
    _patch_all_rc(monkeypatch, _ListRemoteFakeClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    result = sdk_api.list_remote(namespace="alice", registry="http://test")

    assert len(result) == 101
    assert result.total == 101  # complete
    assert result[-1].name == "alice/last"
    assert [c["page"] for c in _ListRemoteFakeClient.calls[1:]] == [1, 2]


def test_list_remote_lists_a_design_once_when_pages_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A publish between two requests shifts a design onto the next page too; it is listed once (#205)."""
    _ListRemoteFakeClient.calls = []
    _ListRemoteFakeClient.pages = [
        [_design_summary("alice/a"), _design_summary("alice/b")],
        [_design_summary("alice/b"), _design_summary("alice/c")],
    ]
    _patch_all_rc(monkeypatch, _ListRemoteFakeClient)

    result = sdk_api.list_remote(namespace="alice", token="tok", registry="http://test")

    assert [d.name for d in result] == ["alice/a", "alice/b", "alice/c"]


def test_list_remote_stops_when_the_registry_ignores_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry that serves page 1 for every page number: stop at the page with no new design, no repeats (#205)."""

    class _SamePage(_ListRemoteFakeClient):
        def search_designs(self, **kwargs: Any) -> SearchResponse:
            response = super().search_designs(**{**kwargs, "page": 1})
            return response.model_copy(update={"total": 250})

    _SamePage.calls = []
    _SamePage.pages = [[_design_summary(f"alice/d{i}") for i in range(100)]]
    _patch_all_rc(monkeypatch, _SamePage)

    result = sdk_api.list_remote(namespace="alice", token="tok", registry="http://test")

    assert len(result) == 100
    assert result.total == 250  # stopped early: the CLI warns
    assert len(_SamePage.calls) == 1 + 2  # __init__, then pages 1 and 2


def test_list_remote_stops_at_the_page_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry that keeps making up new designs is still asked a bounded number of times (#205)."""

    class _Endless(_ListRemoteFakeClient):
        def search_designs(self, **kwargs: Any) -> SearchResponse:
            type(self).calls.append(kwargs)
            body = {
                "designs": [_design_summary(f"alice/p{kwargs['page']}")],
                "total": 10**9,
                "page": kwargs["page"],
                "per_page": kwargs["per_page"],
            }
            return SearchResponse.model_validate_json(json.dumps(body))

    _Endless.calls = []
    monkeypatch.setattr(importlib.import_module("fabricgate.sdk.designs.search"), "_LIST_MAX_PAGES", 5)
    _patch_all_rc(monkeypatch, _Endless)

    result = sdk_api.list_remote(namespace="alice", token="tok", registry="http://test")

    assert [d.name for d in result] == [f"alice/p{i}" for i in range(1, 6)]
    assert result.total == 10**9  # stopped early: the CLI warns
    assert [c["page"] for c in _Endless.calls[1:]] == [1, 2, 3, 4, 5]


def test_list_remote_default_namespace_from_scopes_and_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.models.cli import Credentials

    _ListRemoteFakeClient.calls = []
    _ListRemoteFakeClient.pages = [[_design_summary("alice/blink")]]
    _patch_all_rc(monkeypatch, _ListRemoteFakeClient)
    monkeypatch.setattr(
        sdk_api.auth,
        "load_credentials",
        lambda _reg: Credentials(
            registry="http://test",
            token="tok",
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            scopes=["openid", "ns:alice:read", "ns:alice:write"],
        ),
    )

    sdk_api.list_remote(registry="http://test")

    assert _ListRemoteFakeClient.calls[0]["init"]["token"] == "tok"
    assert _ListRemoteFakeClient.calls[1]["namespace"] == "alice"


def test_list_remote_unauthenticated_without_namespace_is_permission(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.list_remote(registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION
    assert "fabricgate login" in str(exc_info.value)


def test_list_remote_ambiguous_scopes_requires_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.models.cli import Credentials

    monkeypatch.setattr(
        sdk_api.auth,
        "load_credentials",
        lambda _reg: Credentials(
            registry="http://test",
            token="tok",
            expires_at=datetime(2099, 1, 1, tzinfo=UTC),
            scopes=["ns:alice:read", "ns:bob:read"],
        ),
    )

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.list_remote(registry="http://test")
    assert exc_info.value.code == ExitKind.GENERIC


def test_list_remote_invalid_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.list_remote(namespace="Not Valid!", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_list_remote_registry_error_maps_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _Forbidden(_ListRemoteFakeClient):
        def search_designs(self, **kwargs: Any) -> SearchResponse:
            raise RegistryError(403, ErrorResponse(error=ErrorDetail(code="FORBIDDEN", message="forbidden")))

    _patch_all_rc(monkeypatch, _Forbidden)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.list_remote(namespace="private", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


# ===========================================================================
# _helpers.py internal unit tests
# ===========================================================================


def test_parse_design_ref_invalid_format() -> None:
    from fabricgate.sdk._helpers import _parse_design_ref

    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        _parse_design_ref("no-colon-here")


def test_parse_design_ref_optional_empty_version() -> None:
    from fabricgate.sdk._helpers import _parse_design_ref_optional_version

    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        _parse_design_ref_optional_version("ns/design:")


def test_parse_design_ref_optional_no_slash() -> None:
    from fabricgate.sdk._helpers import _parse_design_ref_optional_version

    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        _parse_design_ref_optional_version("nonamespace")


def test_validate_design_name_invalid() -> None:
    from fabricgate.sdk._helpers import _validate_design_name

    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        _validate_design_name("123-bad!", "design", "123-bad!/design")


@pytest.mark.parametrize("command", [sdk_api.pull, sdk_api.info])
@pytest.mark.parametrize("bad_ref", ["alice/blink", "nonamespace"])
def test_design_ref_without_version_error_shows_the_expected_format(command, bad_ref: str) -> None:
    """pull and info need a version: the error says so, not only that the ref is invalid."""
    with pytest.raises(sdk_api.SDKError) as exc_info:
        command(bad_ref, registry="http://127.0.0.1:9")
    assert str(exc_info.value) == f"Invalid design ref: {bad_ref} (expected <namespace>/<design>:<version>)"
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize("design_ref", ["nonamespace", "ns/design:", "ns/design:not-a-version", "123-bad!/design"])
def test_design_ref_optional_version_error_shows_the_expected_format(design_ref: str) -> None:
    from fabricgate.sdk._helpers import _parse_design_ref_optional_version

    with pytest.raises(sdk_api.SDKError) as exc_info:
        _parse_design_ref_optional_version(design_ref)
    assert str(exc_info.value) == f"Invalid design ref: {design_ref} (expected <namespace>/<design>[:<version>])"


@pytest.mark.parametrize("bad_ref", ["blink", "alice/blink:", "123-bad!/design"])
def test_watch_design_ref_error_shows_the_format_without_version(bad_ref: str) -> None:
    """watch takes no version in the ref, so the hint must not offer [:<version>]."""
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(bad_ref, registry="http://127.0.0.1:9")
    assert str(exc_info.value) == f"Invalid design ref: {bad_ref} (expected <namespace>/<design>)"
    assert exc_info.value.code == ExitKind.INVALID


def test_validate_design_name_error_shows_the_expected_format() -> None:
    from fabricgate.sdk._helpers import _validate_design_name

    with pytest.raises(sdk_api.SDKError) as exc_info:
        _validate_design_name("123-bad!", "design", "123-bad!/design")
    assert str(exc_info.value) == "Invalid design ref: 123-bad!/design (expected <namespace>/<design>[:<version>])"


def test_validate_semver_invalid() -> None:
    from fabricgate.sdk._helpers import _validate_semver

    with pytest.raises(sdk_api.SDKError, match="Invalid version"):
        _validate_semver("1.0")


def test_validate_stats_date_range_invalid_from_date() -> None:
    from fabricgate.sdk._helpers import _validate_stats_date_range

    with pytest.raises(sdk_api.SDKError, match="Invalid from_date"):
        _validate_stats_date_range("not-a-date", None)


def test_validate_stats_date_range_reversed() -> None:
    from fabricgate.sdk._helpers import _validate_stats_date_range

    with pytest.raises(sdk_api.SDKError, match="from_date must be"):
        _validate_stats_date_range("2026-01-31", "2026-01-01")


def test_find_manifest_path_not_found(tmp_path: Path) -> None:
    from fabricgate.sdk._helpers import _find_manifest_path

    with pytest.raises(sdk_api.SDKError, match="Manifest not found"):
        _find_manifest_path(tmp_path)


def test_extract_artifact_refs_no_artifacts() -> None:
    from unittest.mock import MagicMock

    from fabricgate.client.validator import artifact_refs as _extract_artifact_refs

    manifest = MagicMock()
    manifest.artifacts = None
    assert _extract_artifact_refs(manifest) == []


def test_registry_exit_code_dependency_unresolvable() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(
        409,
        ErrorResponse(error=ErrorDetail(code="DEPENDENCY_UNRESOLVABLE", message="unresolvable")),
    )
    assert exc.kind == ExitKind.UNRESOLVABLE


def test_registry_exit_code_shell_not_found() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(
        409,
        ErrorResponse(error=ErrorDetail(code="SHELL_NOT_FOUND", message="shell not found")),
    )
    assert exc.kind == ExitKind.SHELL_NOT_FOUND


def test_default_namespace_from_scopes_multiple_namespaces() -> None:
    from fabricgate.sdk._helpers import _default_namespace_from_scopes

    result = _default_namespace_from_scopes(["ns:alice:read", "ns:bob:write"])
    assert result is None


def test_quota_warning_message_designs_at_limit() -> None:
    from fabricgate.sdk._helpers import _quota_warning_message

    response = QuotaResponse.model_validate(
        {
            "namespace": "alice",
            "storage": {"used_bytes": 0, "limit_bytes": 10_000_000_000, "used_percent": 0.0},
            "versions_per_design": {"limit": 100},
            "designs": {"used": 85, "limit": 100},
            "file_size_limit_bytes": 524_288_000,
        }
    )
    msg = _quota_warning_message(response)
    assert msg is not None


def test_normalize_base_version_wrong_design() -> None:
    from fabricgate.sdk._helpers import _normalize_base_version

    with pytest.raises(sdk_api.SDKError, match="Base ref must target"):
        _normalize_base_version("ns", "design", "other/design:1.0.0")


# ===========================================================================
# designs.py additional coverage tests
# ===========================================================================


def test_yank_exit_code_404() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))
    assert exc.kind == ExitKind.NOT_FOUND


def test_deprecate_exit_code_404() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))
    assert exc.kind == ExitKind.NOT_FOUND


def test_license_check_exit_code_404() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))
    assert exc.kind == ExitKind.NOT_FOUND


def test_info_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrorClient(_FakeRegistryClient):
        def get_version(self, *_a, **_kw):
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    _patch_all_rc(monkeypatch, _ErrorClient)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.info("test-ns/blink:1.0.0")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def _write_push_project_custom_board(root: Path) -> None:
    import hashlib as _hashlib

    platform_dir = root / "custom-xczu7ev" / "pynq"
    platform_dir.mkdir(parents=True)

    bitstream = bytes([0xDE, 0xAD, 0xBE, 0xEF])
    hwh = b"<hwh/>"
    (platform_dir / "design.bit").write_bytes(bitstream)
    (platform_dir / "design.hwh").write_bytes(hwh)

    manifest_lines = [
        "schema: fabricgate-platform/v1",
        "runtime: pynq",
        "board: custom-xczu7ev",
        "design_ref: test-ns/blink:1.0.0",
        "artifacts:",
        "  bitstream:",
        "    file: design.bit",
        f"    sha256: {_hashlib.sha256(bitstream).hexdigest()}",
        "  hwh:",
        "    file: design.hwh",
        f"    sha256: {_hashlib.sha256(hwh).hexdigest()}",
    ]
    manifest_yaml = chr(10).join(manifest_lines)
    (platform_dir / "manifest.yaml").write_text(manifest_yaml)

    digest = f"sha256:{_hashlib.sha256(manifest_yaml.encode()).hexdigest()}"
    index_lines = [
        "schema: fabricgate-index/v1",
        "name: test-ns/blink",
        "version: 1.0.0",
        "platforms:",
        "  - platform: custom-xczu7ev/pynq",
        f"    digest: {digest}",
    ]
    (root / "fabricgate-index.yaml").write_text(chr(10).join(index_lines))


def test_push_board_override_promotes_the_collected_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Files come from the custom-* directory; every part names the generic-* platform (#64)."""
    import yaml as _yaml

    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            return super().publish_version(namespace, design, version, files)

    _write_push_project_custom_board(tmp_path)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)
    _patch_all_rc(monkeypatch, _RecordingClient)
    result = sdk_api.push(tmp_path, token="tok", board_override="generic-xczu7ev", registry="http://test")
    assert result.name == "test-ns/blink"

    files = captured["files"]
    assert not [key for key in files if "custom-xczu7ev" in key]
    manifest = files["platform:generic-xczu7ev/pynq:manifest"]
    assert _yaml.safe_load(manifest)["board"] == "generic-xczu7ev"
    (entry,) = _yaml.safe_load(files["index"])["platforms"]
    assert entry["platform"] == "generic-xczu7ev/pynq"
    assert entry["digest"] == f"sha256:{hashlib.sha256(manifest).hexdigest()}"
    # The local files are left as they were.
    assert "board: custom-xczu7ev" in (tmp_path / "custom-xczu7ev" / "pynq" / "manifest.yaml").read_text()


def test_push_board_override_refuses_a_signed_manifest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_push_project_custom_board(tmp_path)
    manifest_path = tmp_path / "custom-xczu7ev" / "pynq" / "manifest.yaml"
    manifest_path.write_text(
        manifest_path.read_text()
        + "\nattestation:\n  bundle: cosign.bundle\n  transparency_log_url: https://rekor.sigstore.dev\n"
    )
    (manifest_path.parent / "cosign.bundle").write_bytes(b"bundle")
    index_path = tmp_path / "fabricgate-index.yaml"
    digest = hashlib.sha256(manifest_path.read_bytes()).hexdigest()
    index_path.write_text(index_path.read_text().rsplit("digest: ", 1)[0] + f"digest: sha256:{digest}")
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)

    with pytest.raises(sdk_api.SDKError, match="Promote before signing") as exc_info:
        sdk_api.push(tmp_path, token="tok", board_override="generic-xczu7ev", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_registry_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrorClient(_FakePushRegistryClient):
        def publish_version(self, *_a, **_kw):
            raise RegistryError(409, ErrorResponse(error=ErrorDetail(code="CONFLICT", message="exists")))

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _ErrorClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize("add_platforms", [None, ["xc7z020/pynq"]])
def test_push_shell_the_registry_does_not_have(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, add_platforms: list[str] | None
) -> None:
    """Publish Version and Add Platform answer 422 SHELL_NOT_FOUND when a shell_dependency does not resolve."""
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    def _refuse(*_a: object, **_kw: object) -> None:
        raise RegistryError(422, ErrorResponse(error=ErrorDetail(code="SHELL_NOT_FOUND", message="no shell")))

    class _Client(_FakePushRegistryClient):
        publish_version = add_platform = _refuse  # type: ignore[assignment]

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _Client)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test", add_platforms=add_platforms)
    assert exc_info.value.code == ExitKind.SHELL_NOT_FOUND


# A successor that is not a bare version (a registry that sends a design ref) is shown as it is.
@pytest.mark.parametrize(
    ("successor", "shown"),
    [("2.0.0", "test-ns/blink:2.0.0"), ("other-ns/blink-v2:1.0.0", "other-ns/blink-v2:1.0.0")],
)
def test_pull_deprecated_with_successor_and_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, successor: str, shown: str
) -> None:

    class _DeprecatedDetailClient(_FakeRegistryClientWithDeps):
        def get_version(self, namespace, design, version):
            resp = super().get_version(namespace, design, version)
            return resp.model_copy(
                update={
                    "deprecated": True,
                    "deprecation_message": "Use v2.0.0 instead.",
                    "successor": successor,
                }
            )

    _patch_all_rc(monkeypatch, _DeprecatedDetailClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: None)

    result = sdk_api.pull(
        "test-ns/blink:1.0.0",
        output=tmp_path,
        platform="xc7z020/pynq",
        registry="http://test",
    )
    assert result.deprecated_warning == f"test-ns/blink:1.0.0 is deprecated. Use {shown} instead. Use v2.0.0 instead."


def test_verify_invalid_artifact_path(tmp_path: Path) -> None:
    manifest_lines = [
        "schema: fabricgate-platform/v1",
        "runtime: pynq",
        "board: pynq-z2",
        "design_ref: test-ns/blink:1.0.0",
        "artifacts:",
        "  bitstream:",
        "    file: ../../../etc/passwd",
        "    sha256: " + "a" * 64,
        "  hwh:",
        "    file: design.hwh",
        "    sha256: " + "b" * 64,
    ]
    (tmp_path / "manifest.yaml").write_text(chr(10).join(manifest_lines))

    with pytest.raises(sdk_api.SDKError, match="Invalid artifact filename"):
        sdk_api.verify(str(tmp_path), offline=True)


def test_verify_artifact_not_found(tmp_path: Path) -> None:
    manifest_lines = [
        "schema: fabricgate-platform/v1",
        "runtime: pynq",
        "board: pynq-z2",
        "design_ref: test-ns/blink:1.0.0",
        "artifacts:",
        "  bitstream:",
        "    file: missing.bit",
        "    sha256: " + "a" * 64,
        "  hwh:",
        "    file: design.hwh",
        "    sha256: " + "b" * 64,
    ]
    (tmp_path / "manifest.yaml").write_text(chr(10).join(manifest_lines))

    with pytest.raises(sdk_api.SDKError, match="Artifact not found"):
        sdk_api.verify(str(tmp_path), offline=True)


def test_quota_not_found_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_QuotaFakeClient):
        def get_namespace_quota(self, _ns):
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    _patch_all_rc(monkeypatch, _NotFoundClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.quota(namespace="ghost", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_stats_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_StatsFakeClient):
        def get_design_stats(self, *_a, **_kw):
            raise NetworkError("Network error: connection refused")

    _patch_all_rc(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.stats(design_ref="alice/blink", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_yank_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkClient(_YankFakeClient):
        def yank_version(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NetworkClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.yank("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_deprecate_empty_message_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())

    with pytest.raises(sdk_api.SDKError, match="--message is required"):
        sdk_api.deprecate("alice/counter:1.0.0", message="   ", registry="http://test")


def test_undeprecate_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        sdk_api.undeprecate("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.PERMISSION


def test_undeprecate_multi_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _YankFakeClient)

    results = sdk_api.undeprecate("alice/counter", versions=["1.0.0", "1.1.0"], registry="http://test")
    assert len(results) == 2
    assert all(not r.deprecated for r in results)


def test_diff_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrorClient(_FakeRegistryClient):
        def get_version_diff(self, *_a, **_kw):
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    _patch_all_rc(monkeypatch, _ErrorClient)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.diff("test-ns/blink:1.0.0", base="0.9.0", registry="http://test")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_license_check_no_check_result(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.models.api.responses import LicenseCheckResponse

    class _NoCheckClient(_FakeRegistryClient):
        def license_check(self, *_a, **_kw):
            return LicenseCheckResponse.model_validate(
                {
                    "design": "test-ns/blink",
                    "version": "1.0.0",
                    "tool_requirements": [],
                    "check": None,
                    "disclaimer": "check manually",
                }
            )

    _patch_all_rc(monkeypatch, _NoCheckClient)
    result = sdk_api.license_check("test-ns/blink:1.0.0", registry="http://test")
    assert result.check is None


def test_license_check_with_check_result(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.models.api.responses import LicenseCheckResponse

    class _WithCheckClient(_FakeRegistryClient):
        def license_check(self, *_a, **_kw):
            return LicenseCheckResponse.model_validate(
                {
                    "design": "test-ns/blink",
                    "version": "1.0.0",
                    "tool_requirements": [
                        {"tool": "vivado", "min_version": "2022.1", "edition": "standard", "required": True}
                    ],
                    "check": {
                        "tool": "vivado",
                        "edition": "standard",
                        "meets_requirements": True,
                        "notes": ["version OK"],
                    },
                    "disclaimer": "none",
                }
            )

    _patch_all_rc(monkeypatch, _WithCheckClient)
    result = sdk_api.license_check("test-ns/blink:1.0.0", registry="http://test")
    assert result.check is not None
    assert result.check.meets_requirements is True


def test_parse_semver_tuple_invalid() -> None:
    from fabricgate.sdk.designs.watch import _parse_semver_tuple

    with pytest.raises(sdk_api.SDKError, match="Invalid semver string"):
        _parse_semver_tuple("1.0")


def test_parse_design_ref_optional_invalid_semver() -> None:
    from fabricgate.sdk._helpers import _parse_design_ref_optional_version

    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        _parse_design_ref_optional_version("alice/blink:1.0")


def test_validate_stats_date_range_invalid_to_date() -> None:
    from fabricgate.sdk._helpers import _validate_stats_date_range

    with pytest.raises(sdk_api.SDKError, match="Invalid to_date"):
        _validate_stats_date_range("2026-01-01", "invalid")


def test_sum_days_counts_calendar_days_not_points() -> None:
    """#71: a gap in the series and an earlier point outside the window are both handled by date."""
    from fabricgate.models.cli import StatsSeriesItem
    from fabricgate.sdk._helpers import _sum_days

    series = [
        StatsSeriesItem(date="2026-03-01", downloads=100),
        StatsSeriesItem(date="2026-03-20", downloads=5),
        StatsSeriesItem(date="2026-03-31", downloads=7),
    ]
    assert _sum_days(series, 7, date(2026, 3, 31)) == 7  # 03-25..03-31
    assert _sum_days(series, 30, date(2026, 3, 31)) == 12  # 03-02..03-31
    assert _sum_days([], 7, date(2026, 3, 31)) == 0


@pytest.mark.parametrize("period", ["weekly", "monthly"])
def test_stats_weekly_and_monthly_report_no_last_7d(monkeypatch: pytest.MonkeyPatch, period: str) -> None:
    """#71: a weekly / monthly point cannot be cut at 7 or 30 days, so no value is reported."""
    _patch_all_rc(monkeypatch, _StatsFakeClient)
    result = sdk_api.stats(design_ref="alice/blink", period=period, registry="http://test")  # type: ignore[arg-type]
    assert isinstance(result, DesignStatsInfo)
    assert result.last_7d is None
    assert result.last_30d is None


def test_stats_last_7d_ends_today_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    from datetime import datetime as _datetime
    from datetime import timedelta

    # The package re-exports the stats() function under the module's name, so import the module itself.
    _stats_mod = importlib.import_module("fabricgate.sdk.designs.stats")
    today = date(2026, 3, 31)

    class _FixedNow(_datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[override]
            return _datetime(2026, 3, 31, 12, tzinfo=tz)

    # Pin "today" so the test cannot straddle midnight UTC.
    monkeypatch.setattr(_stats_mod, "datetime", _FixedNow)

    class _TodayClient(_StatsFakeClient):
        def get_design_stats(self, namespace, design, *, period=None, from_date=None, to_date=None):
            return DesignStatsResponse.model_validate(
                {
                    "name": f"{namespace}/{design}",
                    "total_downloads": 11,
                    "period": "daily",
                    "series": [
                        {"date": today - timedelta(days=10), "downloads": 10},
                        {"date": today, "downloads": 1},
                    ],
                }
            )

    _patch_all_rc(monkeypatch, _TodayClient)
    result = sdk_api.stats(design_ref="alice/blink", registry="http://test")
    assert isinstance(result, DesignStatsInfo)
    assert (result.last_7d, result.last_30d) == (1, 11)


def test_extract_artifact_refs_list_branch() -> None:
    from fabricgate.client.validator import artifact_refs as _extract_artifact_refs

    class _ListItem:
        file = "a.bit"
        sha256 = "a" * 64

    class _Artifacts:
        model_fields: ClassVar[dict[str, None]] = {"extra": None}

        def __init__(self) -> None:
            self.extra = [_ListItem()]

    class _Manifest:
        def __init__(self) -> None:
            self.artifacts = _Artifacts()

    manifest = _Manifest()
    refs = _extract_artifact_refs(manifest)
    assert len(refs) == 1


def test_quota_warning_message_none() -> None:
    from fabricgate.sdk._helpers import _quota_warning_message

    response = QuotaResponse.model_validate(
        {
            "namespace": "alice",
            "storage": {"used_bytes": 0, "limit_bytes": 10_000_000_000, "used_percent": 1.0},
            "versions_per_design": {"limit": 100},
            "designs": {"used": 10, "limit": 100},
            "file_size_limit_bytes": 524_288_000,
        }
    )
    assert _quota_warning_message(response) is None


def _resolve_and_download_deps(client, namespace, design, version, device, runtime, target_dir, verify):
    """Fetch the dependency manifests, then their artifacts, as pull does; return (refs, yanked warnings)."""
    deps = _puller_mod._fetch_dependencies(client, namespace, design, version, device, runtime, target_dir)
    for _, fetched in deps:
        _puller_mod._download_artifacts(fetched, verify_digests=verify)
    return [fetched.ref for _, fetched in deps], _puller_mod._dependency_yanked_warnings(deps)


def _maybe_download_shell(client, namespace, design, version, device, runtime, target_dir, verify):
    """Fetch the shell manifest, then its artifacts, as pull does; return the registry's shell info."""
    shell = _puller_mod._fetch_shell(client, namespace, design, version, device, runtime, target_dir)
    if shell is None:
        return None
    _puller_mod._download_artifacts(shell[1], verify_digests=verify)
    return shell[0]


def _download_platform(client, namespace, design, version, board, runtime, dest, *, verify_digests, signer, kind=""):
    """Fetch one platform's manifest, then its artifacts."""
    fetched = _puller_mod._fetch_manifest(
        client, namespace, design, version, board, runtime, dest, signer=signer, kind=kind
    )
    return _puller_mod._download_artifacts(fetched, verify_digests=verify_digests)


def test_resolve_and_download_deps_404_returns_empty(tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="not found")))

    result = _resolve_and_download_deps(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)
    assert result == ([], [])


def test_resolve_and_download_deps_reraises_unhandled_registry_error(tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            raise RegistryError(500, ErrorResponse(error=ErrorDetail(code="SERVER", message="down")))

    with pytest.raises(RegistryError):
        _resolve_and_download_deps(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)


def test_resolve_and_download_deps_invalid_artifact_path(tmp_path: Path) -> None:
    from fabricgate.models.api.responses import DependenciesResponse

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return DependenciesResponse.model_validate(
                {
                    "root": "a/b:1.0.0",
                    "platform": "xc7z020/pynq",
                    "dependencies": [
                        {
                            "name": "dep-ns/dep-design",
                            "resolved_version": "0.1.0",
                            "platform": "xc7z020/pynq",
                            "optional": False,
                            "depth": 1,
                            "required_by": "test-ns/blink",
                        }
                    ],
                }
            )

        def get_platform_manifest_bytes(self, *_a, **_kw):
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: pynq-z2",
                    "design_ref: dep-ns/dep-design:0.1.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: ../bad.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: design.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

        def download_artifact(self, *_a, **_kw):
            return b"x"

    with pytest.raises(IntegrityError, match="Invalid artifact filename in dependency manifest"):
        _resolve_and_download_deps(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)


def test_resolve_and_download_deps_digest_mismatch(tmp_path: Path) -> None:
    from fabricgate.models.api.responses import DependenciesResponse

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return DependenciesResponse.model_validate(
                {
                    "root": "a/b:1.0.0",
                    "platform": "xc7z020/pynq",
                    "dependencies": [
                        {
                            "name": "dep-ns/dep-design",
                            "resolved_version": "0.1.0",
                            "platform": "xc7z020/pynq",
                            "optional": False,
                            "depth": 1,
                            "required_by": "test-ns/blink",
                        }
                    ],
                }
            )

        def get_platform_manifest_bytes(self, *_a, **_kw):
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: pynq-z2",
                    "design_ref: dep-ns/dep-design:0.1.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: design.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: design.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

        def download_artifact(self, *_a, **_kw):
            return b"wrong"

    with pytest.raises(IntegrityError, match="Digest mismatch for dependency artifact"):
        _resolve_and_download_deps(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)


def test_resolve_and_download_deps_names_joined_by_hyphen_do_not_collide(tmp_path: Path) -> None:
    """`a-b/c` と `a/b-c` の依存は別々のディレクトリに展開される(#73)。"""
    from fabricgate.models.api.responses import DependenciesResponse

    def _dep(name: str) -> dict[str, Any]:
        return {
            "name": name,
            "resolved_version": "1.0.0",
            "platform": "xc7z020/pynq",
            "optional": False,
            "depth": 1,
            "required_by": "root/top",
        }

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return DependenciesResponse.model_validate(
                {"root": "root/top:1.0.0", "platform": "xc7z020/pynq", "dependencies": [_dep("a-b/c"), _dep("a/b-c")]}
            )

        def get_platform_manifest_bytes(self, ns, design, version, *_a):
            digest = hashlib.sha256(f"{ns}/{design}".encode()).hexdigest()
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: pynq-z2",
                    f"design_ref: {ns}/{design}:{version}",
                    "artifacts:",
                    "  bitstream:",
                    "    file: dep.bit",
                    f"    sha256: {digest}",
                    "  hwh:",
                    "    file: dep.hwh",
                    f"    sha256: {digest}",
                ]
            ).encode("utf-8")

        def download_artifact(self, ns, design, *_a):
            return f"{ns}/{design}".encode()

    refs, _ = _resolve_and_download_deps(_Client(), "root", "top", "1.0.0", "xc7z020", "pynq", tmp_path, True)

    assert refs == ["a-b/c:1.0.0", "a/b-c:1.0.0"]
    for ns, design in (("a-b", "c"), ("a", "b-c")):
        dep_dir = tmp_path / "deps" / ns / design / "1.0.0" / "xc7z020" / "pynq"
        assert f"design_ref: {ns}/{design}:1.0.0" in (dep_dir / "manifest.yaml").read_text()
        assert (dep_dir / "dep.bit").read_bytes() == f"{ns}/{design}".encode()


def test_resolve_and_download_deps_same_version_for_multiple_platforms_do_not_collide(tmp_path: Path) -> None:
    """Same design@version resolved for two distinct platforms lands under distinct <board_id>/<runtime>/ dirs."""
    from fabricgate.models.api.responses import DependenciesResponse
    from fabricgate.models.platform_manifest import ResolvedDependency

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return DependenciesResponse(
                root="root/top:1.0.0",
                platform="board-a/pynq",
                dependencies=[
                    ResolvedDependency(
                        name="dep-ns/dep-design",
                        resolved_version="1.0.0",
                        platform="board-a/pynq",
                        optional=False,
                        depth=1,
                        required_by="root/top",
                    ),
                    ResolvedDependency(
                        name="dep-ns/dep-design",
                        resolved_version="1.0.0",
                        platform="board-b/pynq",
                        optional=False,
                        depth=1,
                        required_by="root/top",
                    ),
                ],
            )

        def get_platform_manifest_bytes(self, ns, design, version, board, runtime):
            payload = f"{board}/{runtime}".encode()
            digest = hashlib.sha256(payload).hexdigest()
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    f"runtime: {runtime}",
                    f"board: {board}",
                    f"design_ref: {ns}/{design}:{version}",
                    "artifacts:",
                    "  bitstream:",
                    "    file: dep.bit",
                    f"    sha256: {digest}",
                    "  hwh:",
                    "    file: dep.hwh",
                    f"    sha256: {digest}",
                ]
            ).encode("utf-8")

        def download_artifact(self, _ns, _design, _version, board, runtime, _filename):
            return f"{board}/{runtime}".encode()

    refs, _ = _resolve_and_download_deps(_Client(), "root", "top", "1.0.0", "board-a", "pynq", tmp_path, True)

    assert refs == ["dep-ns/dep-design:1.0.0", "dep-ns/dep-design:1.0.0"]
    for board in ("board-a", "board-b"):
        dep_dir = tmp_path / "deps" / "dep-ns" / "dep-design" / "1.0.0" / board / "pynq"
        assert f"board: {board}" in (dep_dir / "manifest.yaml").read_text()
        assert (dep_dir / "dep.bit").read_bytes() == f"{board}/pynq".encode()


@pytest.mark.parametrize(
    "bad_platform",
    [
        "../evil/pynq",
        "board-a/../evil",
        "board-a/pynq/extra",
        "BOARD-A/pynq",
        "board-a/pynq..",
        "board-a",
        "/pynq",
        "board-a/",
    ],
)
def test_fetch_dependencies_rejects_invalid_platform_segments(tmp_path: Path, bad_platform: str) -> None:
    """Invalid board_id/runtime segments from a registry response are rejected before creating any directory."""
    from types import SimpleNamespace

    from fabricgate.models.platform_manifest import ResolvedDependency

    bad_dep = ResolvedDependency.model_construct(
        name="dep-ns/dep-design",
        resolved_version="1.0.0",
        platform=bad_platform,
        optional=False,
        depth=1,
        required_by="root/top",
        yanked=False,
        yanked_reason=None,
    )

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return SimpleNamespace(dependencies=[bad_dep])

    with pytest.raises(IntegrityError, match="Invalid dependency coordinates"):
        _puller_mod._fetch_dependencies(_Client(), "root", "top", "1.0.0", "xc7z020", "pynq", tmp_path)
    assert not (tmp_path / "deps").exists()


def test_maybe_download_shell_invalid_artifact_path(tmp_path: Path) -> None:
    from fabricgate.models.api.responses import ShellInfo, ShellResponse

    class _Client:
        def get_shell(self, *_a, **_kw):
            return ShellResponse(
                shell=ShellInfo(
                    name="shell-ns/shell-design",
                    version="1.0.0",
                    board="zcu104",
                    runtime="pynq",
                    bitstream_type="full",
                    artifacts=[],
                    pull_url="https://example.com",
                )
            )

        def get_platform_manifest_bytes(self, *_a, **_kw):
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: zcu104",
                    "design_ref: shell-ns/shell-design:1.0.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: ../bad.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: design.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

        def download_artifact(self, *_a, **_kw):
            return b"x"

    with pytest.raises(IntegrityError, match="Invalid artifact filename in shell manifest"):
        _maybe_download_shell(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)


def test_maybe_download_shell_ignores_not_a_partial(tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _Client:
        def get_shell(self, *_a, **_kw):
            error = ErrorResponse(
                error=ErrorDetail(
                    code="NOT_A_PARTIAL",
                    message="Platform zcu104/pynq has bitstream_type 'None', not 'partial'",
                )
            )
            raise RegistryError(422, error)

    assert _maybe_download_shell(_Client(), "a", "b", "1.0.0", "zcu104", "pynq", tmp_path, True) is None


def test_maybe_download_shell_digest_mismatch(tmp_path: Path) -> None:
    from fabricgate.models.api.responses import ShellInfo, ShellResponse

    class _Client:
        def get_shell(self, *_a, **_kw):
            return ShellResponse(
                shell=ShellInfo(
                    name="shell-ns/shell-design",
                    version="1.0.0",
                    board="zcu104",
                    runtime="pynq",
                    bitstream_type="full",
                    artifacts=[],
                    pull_url="https://example.com",
                )
            )

        def get_platform_manifest_bytes(self, *_a, **_kw):
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: zcu104",
                    "design_ref: shell-ns/shell-design:1.0.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: shell.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: shell.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

        def download_artifact(self, *_a, **_kw):
            return b"wrong"

    with pytest.raises(IntegrityError, match="Digest mismatch for shell artifact"):
        _maybe_download_shell(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)
    assert not any(p.read_bytes() == b"wrong" for p in tmp_path.rglob("*") if p.is_file())


def test_yank_deprecate_license_exit_code_server_error() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    exc = RegistryError(500, ErrorResponse(error=ErrorDetail(code="E", message="m")))
    assert exc.kind == ExitKind.INFRA


def test_search_registry_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _ErrorClient(_FakeRegistryClient):
        def search_designs(self, *_a, **_kw):
            raise RegistryError(500, ErrorResponse(error=ErrorDetail(code="E", message="m")))

    _patch_all_rc(monkeypatch, _ErrorClient)
    with pytest.raises(sdk_api.SDKError):
        sdk_api.search("blink", registry="http://test")


def test_push_publish_error_from_index_load(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.publisher import PublishError

    monkeypatch.setattr(
        _sdk_designs_push_mod,
        "load_design_index",
        lambda *_a, **_kw: (_ for _ in ()).throw(PublishError("bad")),
    )
    with pytest.raises(sdk_api.SDKError, match="bad"):
        sdk_api.push(tmp_path, token="tok", registry="http://test")


def test_push_validation_error_from_index_load(tmp_path: Path) -> None:
    (tmp_path / "fabricgate-index.yaml").write_text("schema: fabricgate-index/v1\nname: not-a-ref\n")
    with pytest.raises(sdk_api.SDKError, match="Invalid design index") as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


# Far deeper than json (1000 on 3.11, 10000 on 3.12 and 3.13) and PyYAML (about 500 levels) recurse (#248).
# Keep YAML nesting separate: PyYAML's pure-Python scanner spends ~46s on 100k levels (#310).
_TOO_DEEP = 100_000
_TOO_DEEP_YAML_DEPTH = 2_000
_TOO_DEEP_YAML = "x: " + "[" * _TOO_DEEP_YAML_DEPTH + "]" * _TOO_DEEP_YAML_DEPTH


@pytest.mark.parametrize(
    "index_text", ["platforms: [", "- just\n- a list\n", pytest.param(_TOO_DEEP_YAML, id="nested-too-deeply")]
)
def test_push_reports_a_broken_index_yaml(tmp_path: Path, index_text: str) -> None:
    """#69: a YAML syntax error or a non-mapping index is INVALID, not a traceback."""
    (tmp_path / "fabricgate-index.yaml").write_text(index_text)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize("manifest_text", ["runtime: [", pytest.param(_TOO_DEEP_YAML, id="nested-too-deeply")])
def test_push_reports_a_broken_platform_manifest(tmp_path: Path, manifest_text: str) -> None:
    _write_push_project(tmp_path)
    (tmp_path / "xc7z020" / "pynq" / "manifest.yaml").write_text(f"schema: fabricgate-platform/v1\n{manifest_text}")
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_reports_an_index_too_deep_to_write_back(tmp_path: Path) -> None:
    """#248: dumping takes more stack per level than loading, so an index push can read may still be too deep."""
    import yaml

    _write_push_project(tmp_path)
    index_path = tmp_path / "fabricgate-index.yaml"
    deep = "[" * 380 + "]" * 380
    index_path.write_text(f"{index_path.read_text()}\nx: {deep}\n")
    assert yaml.safe_load(index_path.read_text())  # the error below comes from writing the digests back
    with pytest.raises(sdk_api.SDKError, match="Design Index is nested too deeply") as exc_info:
        sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize(
    ("promote", "message"),
    [
        pytest.param(False, "xc7z020/pynq/manifest.yaml is nested too deeply to rewrite", id="filling-sha256"),
        pytest.param(True, "manifest of custom-xczu7ev/pynq is nested too deeply to rewrite", id="promoting"),
    ],
)
def test_push_reports_a_manifest_too_deep_to_write_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, promote: bool, message: str
) -> None:
    """#248: like the index, a manifest push can read may be too deep to rewrite with its sha256 or promoted board."""
    import yaml

    push_module = importlib.import_module("fabricgate.sdk.designs.push")
    monkeypatch.setattr(push_module, "RegistryClient", lambda *_a, **_kw: pytest.fail("contacted the registry"))
    if promote:
        # No placeholder sha256, so only the promotion rewrites the manifest.
        _write_push_project_custom_board(tmp_path)
        manifest_path = tmp_path / "custom-xczu7ev" / "pynq" / "manifest.yaml"
    else:
        _write_push_project(tmp_path, placeholder_digest=True, placeholder_artifact_sha=True)
        manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    deep = "[" * 380 + "]" * 380
    manifest_path.write_text(f"{manifest_path.read_text()}\nx: {deep}\n")
    assert yaml.safe_load(manifest_path.read_text())  # the error below comes from writing the manifest back
    with pytest.raises(sdk_api.SDKError, match=message) as exc_info:
        sdk_api.push(
            tmp_path,
            token="unused",
            board_override="generic-xczu7ev" if promote else None,
            registry="http://127.0.0.1:9/api/v1",
        )
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize(
    "manifest_text", ["schema: nope\n", "runtime: [", pytest.param(_TOO_DEEP_YAML, id="nested-too-deeply")]
)
def test_verify_reports_a_broken_manifest(tmp_path: Path, manifest_text: str) -> None:
    (tmp_path / "manifest.yaml").write_text(manifest_text)
    with pytest.raises(sdk_api.SDKError, match="Invalid manifest") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_corrupt_credentials_file_is_invalid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#69: a damaged credentials.json tells the user what to do instead of a JSONDecodeError."""
    from fabricgate.client import auth as _auth

    monkeypatch.undo()  # use the real load_credentials instead of the autouse stub; the store is tmp_path
    p = tmp_path / "credentials.json"
    p.write_text("{")
    monkeypatch.setattr(_auth, "_DEFAULT_CRED_PATH", p)
    monkeypatch.setattr(_auth, "_try_keyring_load", lambda _registry: None)
    monkeypatch.delenv("FABRICGATE_TOKEN", raising=False)
    with pytest.raises(sdk_api.SDKError, match="Fix or delete") as exc_info:
        sdk_api.quota(namespace="alice", registry="http://test")
    assert exc_info.value.code == ExitKind.INVALID


def test_explicit_token_skips_a_corrupt_credentials_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """search / quota with token= do not read the store, so a damaged one does not block them."""
    from fabricgate.client import auth as _auth

    monkeypatch.undo()  # real load_credentials; the store is tmp_path
    p = tmp_path / "credentials.json"
    p.write_text("{")
    monkeypatch.setattr(_auth, "_DEFAULT_CRED_PATH", p)
    monkeypatch.setattr(_auth, "_try_keyring_load", lambda _registry: None)
    monkeypatch.delenv("FABRICGATE_TOKEN", raising=False)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)
    assert sdk_api.quota(namespace="alice", token="tok", registry="http://test").namespace == "alice"


# A made-up token: no part of it may reach an error message (GHSA-2h78-j6cq-3mh7).
_LEAK_TOKEN = "fgk_HEADxxxxxxxxxxxxxxxxxxxxxxxxTAIL9"
_LEAK_REGISTRY = "http://127.0.0.1:9/api/v1"
_LEAK_ENTRY = {"registry": _LEAK_REGISTRY, "expires_at": "2030-01-01T00:00:00Z", "scopes": []}
# pydantic quotes the token as the input it rejects; the decode errors keep the whole file (doc, object).
_DAMAGED_CREDENTIALS = {
    "missing-field": json.dumps({_LEAK_REGISTRY: {"registry": _LEAK_REGISTRY, "token": _LEAK_TOKEN}}).encode(),
    "wrong-type": json.dumps({_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": [_LEAK_TOKEN]}}).encode(),
    "extra-field": json.dumps({_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": "tok", "access_token": _LEAK_TOKEN}}).encode(),
    "entry-not-an-object": json.dumps({_LEAK_REGISTRY: _LEAK_TOKEN}).encode(),
    "one-entry-without-its-key": json.dumps({"token": _LEAK_TOKEN, **_LEAK_ENTRY}).encode(),
    "not-json": json.dumps({_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": _LEAK_TOKEN}})[:-1].encode(),
    # Saved as Latin-1: "é" is not UTF-8.
    "not-utf8": json.dumps(
        {_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": _LEAK_TOKEN, "note": "caf\xe9"}}, ensure_ascii=False
    ).encode("latin-1"),
    # json's RecursionError has the file in its frames.
    "nested-too-deeply": (
        json.dumps({_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": _LEAK_TOKEN}})[:-2]
        + ', "x": '
        + "[" * _TOO_DEEP
        + "]" * _TOO_DEEP
        + "}}"
    ).encode(),
}
_STORE_CALLS = {
    "token_list": lambda: sdk_api.token_list(registry=_LEAK_REGISTRY),
    "webhook_list": lambda: sdk_api.webhook_list(namespace="alice", registry=_LEAK_REGISTRY),
    "yank": lambda: sdk_api.yank("alice/blink:1.0.0", registry=_LEAK_REGISTRY),
    "quota": lambda: sdk_api.quota(registry=_LEAK_REGISTRY),
    "list_remote": lambda: sdk_api.list_remote(registry=_LEAK_REGISTRY),
    "login": lambda: sdk_api.login(registry=_LEAK_REGISTRY, poll_interval=0),
    "load_credentials": lambda: sdk_api.auth.load_credentials(_LEAK_REGISTRY),
    "delete_credentials": lambda: sdk_api.auth.delete_credentials(_LEAK_REGISTRY),
}


@pytest.mark.usefixtures("fake_clock")
@pytest.mark.parametrize("call", list(_STORE_CALLS))
@pytest.mark.parametrize("shape", list(_DAMAGED_CREDENTIALS))
def test_a_damaged_credentials_file_does_not_put_the_token_in_the_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, shape: str, call: str
) -> None:
    """The message, the traceback and every exception in the chain, attributes included, leave the token out."""
    import traceback

    from fabricgate.client import auth as _auth

    p = tmp_path / "credentials.json"
    p.write_bytes(_DAMAGED_CREDENTIALS[shape])
    monkeypatch.setattr(_auth, "load_credentials", _real_load_credentials)  # undo the autouse stub
    monkeypatch.setattr(_auth, "_DEFAULT_CRED_PATH", p)
    monkeypatch.setattr(_auth, "_try_keyring_load", lambda _registry: None)
    monkeypatch.setattr(_auth, "_try_keyring_save", lambda _cred: False)
    monkeypatch.setattr(_auth, "_try_keyring_delete", lambda _registry: False)
    monkeypatch.setattr(_auth, "_keyring_has", lambda _registry: False)
    _patch_all_rc(monkeypatch, _FakeLoginRegistryClient)

    with pytest.raises((sdk_api.SDKError, ValueError)) as exc_info:
        _STORE_CALLS[call]()

    if isinstance(exc_info.value, sdk_api.SDKError):
        assert exc_info.value.code == ExitKind.INVALID
        assert "credentials.json" in str(exc_info.value)
    text = "".join(traceback.format_exception(exc_info.value))
    assert _LEAK_TOKEN[:8] not in text
    assert _LEAK_TOKEN[-5:] not in text
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc_info.value]
    while pending:
        exc = pending.pop()
        if exc is not None and exc not in chain:
            chain.append(exc)
            pending += [exc.__cause__, exc.__context__]
    for exc in chain:
        assert not isinstance(exc, RecursionError)  # its traceback holds the file
        # vars() holds JSONDecodeError.doc; a UnicodeDecodeError keeps the file in args and object.
        kept = repr((str(exc), exc.args, vars(exc), getattr(exc, "object", None)))
        assert _LEAK_TOKEN[:8] not in kept, type(exc).__name__
        assert _LEAK_TOKEN[-5:] not in kept, type(exc).__name__
    assert p.read_bytes() == _DAMAGED_CREDENTIALS[shape]


def test_a_damaged_keychain_entry_does_not_put_the_token_in_the_log(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A keychain entry that is not valid credentials is skipped, and the debug log does not quote it."""
    import logging

    import keyring

    from fabricgate.client import auth as _auth

    entry = json.dumps({"registry": _LEAK_REGISTRY, "token": _LEAK_TOKEN})
    monkeypatch.setattr(keyring, "get_password", lambda _svc, _user: entry)
    monkeypatch.setattr(_auth, "_DEFAULT_CRED_PATH", tmp_path / "credentials.json")
    with caplog.at_level(logging.DEBUG):
        assert _real_load_credentials(_LEAK_REGISTRY) is None
    assert _LEAK_TOKEN[:8] not in caplog.text
    assert _LEAK_TOKEN[-5:] not in caplog.text


def test_push_reraises_unexpected_index_load_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(
        _sdk_designs_push_mod,
        "load_design_index",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("unexpected")),
    )
    with pytest.raises(RuntimeError, match="unexpected"):
        sdk_api.push(tmp_path, token="tok", registry="http://test")


def test_push_invalid_design_name_in_index(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _Index:
        name = "invalidname"
        version = "1.0.0"
        platforms: ClassVar[list] = []

    monkeypatch.setattr(
        _sdk_designs_push_mod,
        "load_design_index",
        lambda *_a, **_kw: (_Index(), tmp_path / "fabricgate-index.yaml"),
    )
    with pytest.raises(sdk_api.SDKError, match="Invalid design name in index"):
        sdk_api.push(tmp_path, token="tok", registry="http://test")


def test_push_quota_error_is_ignored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _QuotaErrorClient(_FakePushRegistryClient):
        def get_namespace_quota(self, _ns):
            raise RegistryError(500, ErrorResponse(error=ErrorDetail(code="E", message="m")))

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _QuotaErrorClient)
    result = sdk_api.push(tmp_path, token="tok", registry="http://test")
    assert result.quota_warning is None


def test_pull_resolution_error_exit_code_2(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.resolver import ResolutionError

    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)
    monkeypatch.setattr(
        _puller_mod,
        "resolve_platform_detailed",
        lambda *_a, **_kw: (_ for _ in ()).throw(ResolutionError("no platform")),
    )
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            output=tmp_path,
            platform="xc7z020/pynq",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.UNRESOLVABLE


def test_pull_oserror_exit_code_4(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeRegistryClientWithDeps)
    monkeypatch.setattr(
        _puller_mod.cache,
        "store",
        lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk full")),
    )
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            output=tmp_path,
            platform="xc7z020/pynq",
            cache_dir=tmp_path / "cache",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INFRA


def test_pull_invalid_artifact_path(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _BadManifestClient(_FakeRegistryClientWithDeps):
        def __init__(self, *_args, **_kwargs) -> None:
            self.manifest_bytes = "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: pynq-z2",
                    "design_ref: test-ns/blink:1.0.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: ../bad.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: design.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

    _patch_all_rc(monkeypatch, _BadManifestClient)
    with pytest.raises(sdk_api.SDKError, match="Invalid artifact filename in manifest"):
        sdk_api.pull("test-ns/blink:1.0.0", output=tmp_path, platform="xc7z020/pynq", registry="http://test")


def test_pull_digest_mismatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _MismatchClient(_FakeRegistryClientWithDeps):
        def download_artifact(self, *_a, **_kw):
            return b"mismatch"

    _patch_all_rc(monkeypatch, _MismatchClient)
    with pytest.raises(sdk_api.SDKError, match="Digest mismatch"):
        sdk_api.pull("test-ns/blink:1.0.0", output=tmp_path, platform="xc7z020/pynq", registry="http://test")


def test_stats_invalid_period() -> None:
    with pytest.raises(sdk_api.SDKError, match="Invalid period"):
        sdk_api.stats(design_ref="alice/blink", period="yearly", registry="http://test")  # type: ignore[arg-type]


def test_yank_invalid_design_ref(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        sdk_api.yank("noslash", registry="http://test")


def test_deprecate_not_authenticated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)
    with pytest.raises(sdk_api.SDKError, match="Not authenticated"):
        sdk_api.deprecate("alice/counter:1.0.0", message="msg", registry="http://test")


def test_deprecate_invalid_ref_no_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        sdk_api.deprecate("noslash", versions=["1.0.0"], message="msg", registry="http://test")


def test_deprecate_no_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    with pytest.raises(sdk_api.SDKError, match="No versions specified"):
        sdk_api.deprecate("alice/counter", message="msg", registry="http://test")


def test_deprecate_too_many_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    versions = [f"1.{i}.0" for i in range(51)]
    with pytest.raises(sdk_api.SDKError, match="Maximum 50"):
        sdk_api.deprecate("alice/counter", versions=versions, message="msg", registry="http://test")


def test_deprecate_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkClient(_YankFakeClient):
        def deprecate_version(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NetworkClient)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.deprecate("alice/counter:1.0.0", message="msg", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_undeprecate_invalid_ref_no_slash(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    with pytest.raises(sdk_api.SDKError, match="Invalid design ref"):
        sdk_api.undeprecate("noslash", registry="http://test")


def test_undeprecate_no_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    with pytest.raises(sdk_api.SDKError, match="No versions specified"):
        sdk_api.undeprecate("alice/counter", registry="http://test")


def test_undeprecate_too_many_versions(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    versions = [f"1.{i}.0" for i in range(51)]
    with pytest.raises(sdk_api.SDKError, match="Maximum 50"):
        sdk_api.undeprecate("alice/counter", versions=versions, registry="http://test")


def test_undeprecate_network_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkClient(_YankFakeClient):
        def undeprecate_version(self, *_a, **_kw):
            raise NetworkError("Network error: timeout")

    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    _patch_all_rc(monkeypatch, _NetworkClient)
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.undeprecate("alice/counter:1.0.0", registry="http://test")
    assert exc_info.value.code == ExitKind.INFRA


def test_push_artifact_url_sends_url_part_and_requests_no_ticket(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """--artifact-url: the URL travels as a text part; no ticket, no upload for that file."""
    url = "https://github.com/acme/blink/releases/download/v1/design.bit"
    captured: dict[str, object] = {}

    class _RecordingClient(_FakePushRegistryClient):
        def publish_version(self, namespace, design, version, files):
            captured["files"] = dict(files)
            captured["client"] = self
            return super().publish_version(namespace, design, version, files)

    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _RecordingClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    sdk_api.push(tmp_path, token="tok", artifact_urls={"design.bit": url})

    files = captured["files"]
    assert files["platform:xc7z020/pynq:artifact-url:design.bit"] == url.encode()
    assert not [key for key in files if ":artifact:" in key]
    client = captured["client"]
    assert [item["filename"] for item in client.upload_requests[0]] == ["design.hwh"]
    assert [name for name, _sha, _size in client.uploaded] == ["design.hwh"]


def test_push_artifact_url_invalid_maps_to_invalid(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_push_project(tmp_path)
    _patch_all_rc(monkeypatch, _FakePushRegistryClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: None)

    with pytest.raises(sdk_api.SDKError) as excinfo:
        sdk_api.push(tmp_path, token="tok", artifact_urls={"design.bit": "http://example.com/design.bit"})
    assert excinfo.value.code == ExitKind.INVALID


def test_top_level_sdk_exports_list_remote() -> None:
    from fabricgate import sdk

    assert sdk.list_remote is _sdk_designs_mod.list_remote
    assert "list_remote" in sdk.__all__


@pytest.mark.parametrize(
    "design_ref",
    ["a/b:1.0.0/../../../../../users/me/api-keys#", "a/b:", "a/b/c:1.0.0", "A/b:1.0.0"],
)
def test_info_rejects_invalid_design_ref(design_ref: str) -> None:
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.info(design_ref, registry="http://127.0.0.1:9")
    assert exc_info.value.code == ExitKind.INVALID


def test_webhook_delete_rejects_invalid_namespace() -> None:
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.webhook_delete(1, namespace="x/../../users/me/api-keys/7?", registry="http://127.0.0.1:9")
    assert exc_info.value.code == ExitKind.INVALID


def test_pull_digest_mismatch_does_not_overwrite_existing_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _MismatchClient(_FakeRegistryClientWithDeps):
        def download_artifact(self, *_a, **_kw):
            return b"mismatch"

    (tmp_path / "design.bit").write_bytes(b"verified earlier")
    _patch_all_rc(monkeypatch, _MismatchClient)
    with pytest.raises(sdk_api.SDKError, match="Digest mismatch"):
        sdk_api.pull("test-ns/blink:1.0.0", output=tmp_path, platform="xc7z020/pynq", registry="http://test")
    assert (tmp_path / "design.bit").read_bytes() == b"verified earlier"
    assert not any(p.read_bytes() == b"mismatch" for p in tmp_path.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# pull writes nothing until every manifest and artifact has been checked (#202)
# ---------------------------------------------------------------------------


class _BadDepArtifactClient(_FakeRegistryClientWithDeps):
    """The root and its manifest are fine; a dependency artifact, fetched later, does not match."""

    def download_artifact(self, namespace, design, *args):
        if design == "dep-design":
            return b"tampered"
        return super().download_artifact(namespace, design, *args)


def _pull(client, out: Path, **kwargs):
    return _puller_mod.pull_design(client, "test-ns", "blink", "1.0.0", output=out, **kwargs)


def test_pull_failure_leaves_no_file_behind(tmp_path: Path) -> None:
    out = tmp_path / "out"
    with pytest.raises(IntegrityError, match="Digest mismatch for dependency artifact"):
        _pull(_BadDepArtifactClient(), out)
    # Neither the root manifest and artifacts (already checked) nor the staging directory remain.
    assert list(out.iterdir()) == []


def test_pull_failure_keeps_the_previous_pull(tmp_path: Path) -> None:
    out = tmp_path / "out"
    _pull(_FakeRegistryClientWithDeps(), out)
    before = {p: p.read_bytes() for p in out.rglob("*") if p.is_file()}
    assert out / "manifest.yaml" in before and out / "deps/dep-ns/dep-design/0.1.0/xc7z020/pynq/dep.bit" in before

    class _Changed(_BadDepArtifactClient):
        def __init__(self) -> None:
            super().__init__()
            # Through manifest_bytes, so the registry's digest matches and the pull fails at the dependency.
            self.manifest_bytes += b"\ndescription: changed\n"

    with pytest.raises(IntegrityError, match="Digest mismatch for dependency artifact"):
        _pull(_Changed(), out)
    assert {p: p.read_bytes() for p in out.rglob("*") if p.is_file()} == before


def test_pull_replaces_a_symlink_instead_of_writing_through_it(tmp_path: Path) -> None:
    out = tmp_path / "out"
    out.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("keep")
    (out / "design.bit").symlink_to(victim)
    (out / "manifest.yaml").symlink_to(victim)
    _pull(_FakeRegistryClientWithDeps(), out, no_deps=True, no_shell=True)
    assert victim.read_text() == "keep"
    assert not (out / "design.bit").is_symlink() and (out / "design.bit").read_bytes() == b"bitstream-data"
    assert not (out / "manifest.yaml").is_symlink()


@pytest.mark.parametrize("link", ["deps", "shell/shell-ns/shell-design/2.0.0"])
def test_pull_does_not_write_through_a_symlinked_directory(tmp_path: Path, link: str) -> None:
    out = tmp_path / "out"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (out / link).parent.mkdir(parents=True)
    (out / link).symlink_to(elsewhere)
    with pytest.raises(IntegrityError, match="outside"):
        _pull(_FakeRegistryClientWithDeps(), out)
    assert list(elsewhere.iterdir()) == []
    assert not (out / "manifest.yaml").exists()


def test_pull_reports_a_symlink_loop_in_the_output_as_an_os_error(tmp_path: Path) -> None:
    """Resolving a loop raises RuntimeError on Python 3.11 and 3.12; on 3.13 mkdir fails with OSError instead."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "deps").symlink_to("deps")
    with pytest.raises(OSError):
        _pull(_FakeRegistryClientWithDeps(), out)
    assert not (out / "manifest.yaml").exists()


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        ("  hwh:\n    file: manifest.yaml\n", "reserved"),
        ("  hwh:\n    file: deps\n", "reserved"),
        ("  hwh:\n    file: design.bit\n", "more than once"),
    ],
)
def test_pull_refuses_names_that_would_overwrite_each_other(tmp_path: Path, extra: str, message: str) -> None:
    class _Client(_FakeRegistryClientWithDeps):
        def __init__(self) -> None:
            super().__init__()
            text = self.manifest_bytes.decode()
            hwh_at = text.index("  hwh:")
            sha_line = text[hwh_at:].splitlines()[2]
            self.manifest_bytes = (text[:hwh_at] + extra + sha_line + "\n").encode()

    out = tmp_path / "out"
    with pytest.raises(IntegrityError, match=message):
        _pull(_Client(), out, no_deps=True, no_shell=True)
    assert list(out.iterdir()) == []


def test_pull_refuses_a_bundle_named_like_an_artifact(tmp_path: Path) -> None:
    """Fetched before cosign runs, such a bundle would land on a file the manifest also names."""

    class _Client(_FakeRegistryClientWithDeps):
        def __init__(self) -> None:
            super().__init__()
            self.manifest_bytes += _ATTESTATION_YAML.replace("cosign.bundle", "design.hwh").encode()

    out = tmp_path / "out"
    with pytest.raises(IntegrityError, match="more than once"):
        _pull(_Client(), out, no_deps=True, no_shell=True)
    assert list(out.iterdir()) == []


@pytest.mark.parametrize(
    ("namespace", "design", "version"),
    [
        ("..", "blink", "1.0.0"),
        ("test-ns", "../blink", "1.0.0"),
        ("test-ns", "blink", "../../x"),
        ("a/b", "c", "1.0.0"),
    ],
)
def test_pull_design_refuses_unsafe_ref_segments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, namespace: str, design: str, version: str
) -> None:
    """The default output directory is built from design and version (#202)."""
    monkeypatch.chdir(tmp_path)
    with pytest.raises(ValueError, match="Invalid design ref"):
        _puller_mod.pull_design(_FakeRegistryClientWithDeps(), namespace, design, version)
    assert list(tmp_path.iterdir()) == []


def test_resolve_deps_digest_mismatch_writes_nothing(tmp_path: Path) -> None:
    from fabricgate.models.api.responses import DependenciesResponse

    class _Client:
        def get_dependencies(self, *_a, **_kw):
            return DependenciesResponse.model_validate(
                {
                    "root": "a/b:1.0.0",
                    "platform": "xc7z020/pynq",
                    "dependencies": [
                        {
                            "name": "dep-ns/dep-design",
                            "resolved_version": "0.1.0",
                            "platform": "xc7z020/pynq",
                            "optional": False,
                            "depth": 1,
                            "required_by": "test-ns/blink",
                        }
                    ],
                }
            )

        def get_platform_manifest_bytes(self, *_a, **_kw):
            return "\n".join(
                [
                    "schema: fabricgate-platform/v1",
                    "runtime: pynq",
                    "board: pynq-z2",
                    "design_ref: dep-ns/dep-design:0.1.0",
                    "artifacts:",
                    "  bitstream:",
                    "    file: design.bit",
                    "    sha256: " + "a" * 64,
                    "  hwh:",
                    "    file: design.hwh",
                    "    sha256: " + "b" * 64,
                ]
            ).encode("utf-8")

        def download_artifact(self, *_a, **_kw):
            return b"wrong"

    with pytest.raises(IntegrityError, match="Digest mismatch for dependency artifact"):
        _resolve_and_download_deps(_Client(), "a", "b", "1.0.0", "xc7z020", "pynq", tmp_path, True)
    assert not any(p.read_bytes() == b"wrong" for p in tmp_path.rglob("*") if p.is_file())


# ---------------------------------------------------------------------------
# attestation: the cosign bundle signs each manifest
# ---------------------------------------------------------------------------

_ATTESTATION_YAML = "\nattestation:\n  bundle: cosign.bundle\n  transparency_log_url: https://rekor.sigstore.dev\n"
_ROOT_DECLARATIONS_YAML = (
    "\nbitstream_type: partial"
    "\ndependencies:\n  - name: dep-ns/dep-design\n    version: ^0.1.0"
    "\nshell_dependency:\n  name: shell-ns/shell-design\n  version: '=2.0.0'"
    f"\n  sha256: {hashlib.sha256(b'shell-bitstream').hexdigest()}"
)


class _FakeAttestedClient(_FakeRegistryClientWithDeps):
    """Every manifest (root, dependency, shell) declares a cosign bundle."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # The signed root declares what the registry returns: the dependency and the shell (by its bitstream).
        self.manifest_bytes += _ROOT_DECLARATIONS_YAML.encode() + _ATTESTATION_YAML.encode()
        self.dep_manifest_bytes += _ATTESTATION_YAML.encode()
        self.shell_manifest_bytes += _ATTESTATION_YAML.encode()

    def download_artifact(self, namespace, design, *args):
        if args[-1] == "cosign.bundle":
            return f"bundle-for-{design}".encode()
        return super().download_artifact(namespace, design, *args)


def _attested_manifest(tmp_path: Path):
    from fabricgate.models.platform_manifest import parse_platform_manifest

    text = _FakeAttestedClient().manifest_bytes.decode()
    (tmp_path / "manifest.yaml").write_text(text, encoding="utf-8")
    return parse_platform_manifest(text)


def _cosign_result(returncode: int, stderr: str = ""):
    from unittest.mock import MagicMock

    result = MagicMock()
    result.returncode = returncode
    result.stderr = stderr
    return result


def test_verify_manifest_attestation_runs_cosign_on_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", lambda cmd, **_kw: calls.append(cmd) or _cosign_result(0))

    _puller_mod._verify_manifest_attestation(
        tmp_path,
        _attested_manifest(tmp_path),
        lambda name: b"bundle-bytes",
        _puller_mod.AttestationSigner(key="cosign.pub"),
        label="manifest a/b:1.0.0",
        expected_ref="test-ns/blink:1.0.0",
        expected_runtime="pynq",
    )
    # Flags first, then "--" and the blob: a path starting with "-" cannot be read as a flag (#202).
    assert calls == [
        [
            "cosign",
            "verify-blob",
            "--bundle",
            str((tmp_path / "cosign.bundle").resolve()),
            "--key",
            "cosign.pub",
            "--",
            str((tmp_path / "manifest.yaml").resolve()),
        ]
    ]
    assert (tmp_path / "cosign.bundle").read_bytes() == b"bundle-bytes"


def test_verify_manifest_attestation_keyless_args(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", lambda cmd, **_kw: calls.append(cmd) or _cosign_result(0))

    signer = _puller_mod.AttestationSigner(
        certificate_identity="https://github.com/acme/blink/.github/workflows/release.yml@refs/heads/main",
        certificate_oidc_issuer="https://token.actions.githubusercontent.com",
    )
    _puller_mod._verify_manifest_attestation(
        tmp_path,
        _attested_manifest(tmp_path),
        lambda name: b"b",
        signer,
        label="manifest",
        expected_ref="test-ns/blink:1.0.0",
        expected_runtime="pynq",
    )
    assert calls[0][-2:] == ["--", str((tmp_path / "manifest.yaml").resolve())]
    assert calls[0][-6:-2] == [
        "--certificate-identity",
        "https://github.com/acme/blink/.github/workflows/release.yml@refs/heads/main",
        "--certificate-oidc-issuer",
        "https://token.actions.githubusercontent.com",
    ]


def test_verify_manifest_attestation_cosign_not_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: None)
    with pytest.raises(AttestationUnavailableError, match="cosign is not installed"):
        _puller_mod._verify_manifest_attestation(
            tmp_path,
            _attested_manifest(tmp_path),
            lambda name: b"b",
            _puller_mod.AttestationSigner(key="cosign.pub"),
            label="manifest",
            expected_ref="test-ns/blink:1.0.0",
            expected_runtime="pynq",
        )


def test_verify_manifest_attestation_cosign_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", lambda *_a, **_kw: _cosign_result(1, "bad signature"))
    with pytest.raises(AttestationError, match="Attestation verification failed for manifest: bad signature"):
        _puller_mod._verify_manifest_attestation(
            tmp_path,
            _attested_manifest(tmp_path),
            lambda name: b"b",
            _puller_mod.AttestationSigner(key="cosign.pub"),
            label="manifest",
            expected_ref="test-ns/blink:1.0.0",
            expected_runtime="pynq",
        )


def test_verify_manifest_attestation_timeout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import subprocess

    def _timeout(*_a, **_kw):
        raise subprocess.TimeoutExpired("cosign", 60)

    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", _timeout)
    with pytest.raises(AttestationError, match="timed out"):
        _puller_mod._verify_manifest_attestation(
            tmp_path,
            _attested_manifest(tmp_path),
            lambda name: b"b",
            _puller_mod.AttestationSigner(key="cosign.pub"),
            label="manifest",
            expected_ref="test-ns/blink:1.0.0",
            expected_runtime="pynq",
        )


def test_verify_manifest_attestation_requires_a_bundle(tmp_path: Path) -> None:
    from fabricgate.models.platform_manifest import parse_platform_manifest

    manifest = parse_platform_manifest(_FakeRegistryClientWithDeps().manifest_bytes.decode())
    with pytest.raises(AttestationError, match="declares no attestation bundle"):
        _puller_mod._verify_manifest_attestation(
            tmp_path,
            manifest,
            lambda name: b"b",
            _puller_mod.AttestationSigner(key="cosign.pub"),
            label="manifest",
            expected_ref="test-ns/blink:1.0.0",
            expected_runtime="pynq",
        )


@pytest.mark.parametrize(
    ("deps_only", "expected"),
    [
        (
            False,
            [
                "manifest test-ns/blink:1.0.0",
                "dependency manifest dep-ns/dep-design:0.1.0",
                "shell manifest shell-ns/shell-design:2.0.0",
            ],
        ),
        # --deps-only still checks the root's signature: its declarations say which dependencies to expect.
        (True, ["manifest test-ns/blink:1.0.0", "dependency manifest dep-ns/dep-design:0.1.0"]),
    ],
)
def test_pull_verify_attestation_checks_every_manifest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deps_only: bool, expected: list[str]
) -> None:
    checked: list[str] = []
    _patch_all_rc(monkeypatch, _FakeAttestedClient)
    monkeypatch.setattr(_puller_mod, "_verify_manifest_attestation", lambda *_a, label, **_kw: checked.append(label))

    sdk_api.pull(
        "test-ns/blink:1.0.0",
        output=tmp_path,
        platform="xc7z020/pynq",
        verify_attestation=True,
        attestation_key="cosign.pub",
        deps_only=deps_only,
        registry="http://test",
    )
    assert checked == expected


def test_pull_attestation_failure_writes_no_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeAttestedClient)
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", lambda *_a, **_kw: _cosign_result(1, "bad signature"))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            output=tmp_path,
            platform="xc7z020/pynq",
            verify_attestation=True,
            attestation_key="cosign.pub",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INVALID
    assert not (tmp_path / "design.bit").exists()
    assert not (tmp_path / "design.hwh").exists()


class _DeclaredClient(_FakeAttestedClient):
    """A registry whose answers (dependencies, shell) can differ from what the signed root declares.

    Every manifest other than the root is generated: one bitstream ``<design>.bit`` whose content
    is its ref, plus the dependencies ``declares`` gives for that ref.
    """

    root_yaml = (
        "\nbitstream_type: partial"
        "\ndependencies:\n  - name: dep-ns/dep-design\n    version: ^0.1.0"
        "\nshell_dependency:\n  name: shell-ns/shell-design\n  version: '=2.0.0'"
        f"\n  sha256: {hashlib.sha256(b'shell-ns/shell-design:2.0.0').hexdigest()}"
    )
    # (name, version[, platform]); the platform defaults to the root's.
    deps: tuple[tuple[str, ...], ...] = (("dep-ns/dep-design", "0.1.0"),)
    shell: tuple[str, str] | None = ("shell-ns/shell-design", "2.0.0")
    declares: ClassVar[dict[str, str]] = {}

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.manifest_bytes = (
            _FakeRegistryClientWithDeps().manifest_bytes + (self.root_yaml + _ATTESTATION_YAML).encode()
        )

    def get_platform_manifest_bytes(self, namespace, design, version, *_a):
        if (namespace, design) == ("test-ns", "blink"):
            return self.manifest_bytes
        ref = f"{namespace}/{design}:{version}"
        return (
            "schema: fabricgate-platform/v1\nruntime: pynq\nboard: pynq-z2\n"
            f"design_ref: {ref}\nartifacts:\n  bitstream:\n    file: {design}.bit\n"
            f"    sha256: {hashlib.sha256(ref.encode()).hexdigest()}\n  hwh:\n    file: {design}.hwh\n"
            f"    sha256: {hashlib.sha256(ref.encode()).hexdigest()}" + self.declares.get(ref, "") + _ATTESTATION_YAML
        ).encode()

    def download_artifact(self, namespace, design, version, *args, **_kw):
        if (namespace, design) == ("test-ns", "blink"):
            return super().download_artifact(namespace, design, version, *args)
        return f"{namespace}/{design}:{version}".encode()

    def get_dependencies(self, *_a, **_kw):
        from fabricgate.models.api.responses import DependenciesResponse
        from fabricgate.models.platform_manifest import ResolvedDependency

        return DependenciesResponse(
            root="test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            dependencies=[
                ResolvedDependency(
                    name=name,
                    resolved_version=version,
                    platform=platform[0] if platform else "xc7z020/pynq",
                    optional=False,
                    depth=1,
                    required_by="test-ns/blink:1.0.0",
                )
                for name, version, *platform in self.deps
            ],
        )

    def get_shell(self, *_a, **_kw):
        from fabricgate.client.registry_client import RegistryError
        from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
        from fabricgate.models.api.responses import ShellInfo, ShellResponse

        if self.shell is None:
            raise RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="No shell")))
        name, version = self.shell
        return ShellResponse(
            shell=ShellInfo(
                name=name,
                version=version,
                board="zcu104",
                runtime="pynq",
                bitstream_type="full",
                artifacts=[],
                pull_url="https://example.com/pull/shell",
            )
        )


def _pull_declared(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, signed: bool = True, **attrs: Any):
    """Pull from a _DeclaredClient with *attrs* overridden; cosign itself is stubbed out (signatures pass)."""
    client_cls = type("_Client", (_DeclaredClient,), {k: v for k, v in attrs.items() if k in _DeclaredClient.__dict__})
    _patch_all_rc(monkeypatch, client_cls)
    monkeypatch.setattr(_puller_mod, "_verify_manifest_attestation", lambda *_a, **_kw: None)
    options = {k: v for k, v in attrs.items() if k not in _DeclaredClient.__dict__}
    if signed:
        options |= {"verify_attestation": True, "attestation_key": "cosign.pub"}
    return sdk_api.pull(
        "test-ns/blink:1.0.0", output=tmp_path, platform="xc7z020/pynq", registry="http://test", **options
    )


def test_pull_attested_accepts_what_the_signed_manifests_declare(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The declared dependency, a dependency it declares in turn, and the pinned shell all pass."""
    result = _pull_declared(
        monkeypatch,
        tmp_path,
        deps=(("sub-ns/sub", "1.4.0"), ("dep-ns/dep-design", "0.1.0")),
        declares={"dep-ns/dep-design:0.1.0": "\ndependencies:\n  - name: sub-ns/sub\n    version: ~1.4.0"},
    )
    assert result.dependencies == ["sub-ns/sub:1.4.0", "dep-ns/dep-design:0.1.0"]
    assert result.shell == "shell-ns/shell-design:2.0.0"


def test_pull_attested_dependency_platform_follows_the_registry_rule(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A declared platform is used as is; one without a platform gets the root's, not the declaring manifest's."""
    root_yaml = _DeclaredClient.root_yaml.replace("version: ^0.1.0", "version: ^0.1.0\n    platform: zcu104/pynq")
    result = _pull_declared(
        monkeypatch,
        tmp_path,
        root_yaml=root_yaml,
        deps=(("sub-ns/sub", "1.4.0"), ("dep-ns/dep-design", "0.1.0", "zcu104/pynq")),
        declares={"dep-ns/dep-design:0.1.0": "\ndependencies:\n  - name: sub-ns/sub\n    version: ~1.4.0"},
    )
    assert result.dependencies == ["sub-ns/sub:1.4.0", "dep-ns/dep-design:0.1.0"]
    assert (tmp_path / "shell" / "shell-ns" / "shell-design" / "2.0.0" / "shell-design.bit").exists()


def test_pull_attested_accepts_same_design_for_distinct_platforms(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Attestation verification keys resolved dependencies by (name, platform), allowing distinct platforms."""
    root_yaml = _DeclaredClient.root_yaml.replace(
        "version: ^0.1.0",
        "version: ^0.1.0\n  - name: dep-ns/dep-design\n    version: ^0.1.0\n    platform: zcu104/pynq",
    )
    result = _pull_declared(
        monkeypatch,
        tmp_path,
        root_yaml=root_yaml,
        deps=(
            ("dep-ns/dep-design", "0.1.0", "xc7z020/pynq"),
            ("dep-ns/dep-design", "0.1.0", "zcu104/pynq"),
        ),
    )
    assert result.dependencies == ["dep-ns/dep-design:0.1.0", "dep-ns/dep-design:0.1.0"]
    assert (tmp_path / "deps" / "dep-ns" / "dep-design" / "0.1.0" / "xc7z020" / "pynq" / "dep-design.bit").exists()
    assert (tmp_path / "deps" / "dep-ns" / "dep-design" / "0.1.0" / "zcu104" / "pynq" / "dep-design.bit").exists()


def test_pull_attested_rejects_undeclared_extra_platform_for_same_design(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Returning a second platform for a declared design when only one platform is declared is rejected."""
    with pytest.raises(sdk_api.SDKError) as exc_info:
        _pull_declared(
            monkeypatch,
            tmp_path,
            deps=(
                ("dep-ns/dep-design", "0.1.0", "xc7z020/pynq"),
                ("dep-ns/dep-design", "0.1.0", "zcu104/pynq"),
            ),
        )
    assert exc_info.value.code == ExitKind.INVALID
    assert "no signed manifest declares: dep-ns/dep-design:0.1.0 (zcu104/pynq)" in str(exc_info.value)
    assert not any(p.suffix in (".bit", ".hwh") for p in tmp_path.rglob("*"))


@pytest.mark.parametrize(
    ("attrs", "message"),
    [
        (
            {"shell": ("evil-ns/shell", "9.9.9")},
            "pins shell shell-ns/shell-design:2.0.0, but the registry returned evil-ns/shell:9.9.9",
        ),
        ({"shell": ("shell-ns/shell-design", "1.0.0")}, "but the registry returned shell-ns/shell-design:1.0.0"),
        ({"shell": None}, "pins shell shell-ns/shell-design:2.0.0, but the registry returned no shell"),
        ({"root_yaml": "\ndependencies:\n  - name: dep-ns/dep-design\n    version: ^0.1.0"}, "pins no shell"),
        (
            {"deps": (("evil-ns/dep", "1.0.0"), ("dep-ns/dep-design", "0.1.0"))},
            "no signed manifest declares: evil-ns/dep:1.0.0",
        ),
        ({"deps": (("dep-ns/dep-design", "1.0.0"),)}, "no signed manifest declares: dep-ns/dep-design:1.0.0"),
        ({"deps": ()}, "needs dep-ns/dep-design ^0.1.0, but the registry did not return it"),
        (
            {"deps": (("dep-ns/dep-design", "0.1.0", "zcu104/pynq"),)},
            "no signed manifest declares: dep-ns/dep-design:0.1.0 (zcu104/pynq)",
        ),
        (
            # The served manifest is for pynq, so its own runtime check stops it first (#203).
            {"deps": (("dep-ns/dep-design", "0.1.0", "xc7z020/linux-fpgamgr"),)},
            "dependency manifest dep-ns/dep-design:0.1.0 is for dep-ns/dep-design:0.1.0 (pynq), "
            "expected dep-ns/dep-design:0.1.0 (linux-fpgamgr)",
        ),
        (
            {
                "root_yaml": _DeclaredClient.root_yaml.replace(
                    "version: ^0.1.0", "version: ^0.1.0\n    platform: kv260/pynq"
                )
            },
            "no signed manifest declares: dep-ns/dep-design:0.1.0 (xc7z020/pynq)",
        ),
        (
            {"deps": (("dep-ns/dep-design", "0.1.0"), ("dep-ns/dep-design", "0.9.0"))},
            "more than one version of dep-ns/dep-design",
        ),
        (
            # The root accepts sub 1.9.0 with ^1.0.0, but the dependency the root declares needs ~1.4.0.
            {
                "root_yaml": _DeclaredClient.root_yaml.replace(
                    "version: ^0.1.0", "version: ^0.1.0\n  - name: sub-ns/sub\n    version: ^1.0.0"
                ),
                "deps": (("sub-ns/sub", "1.9.0"), ("dep-ns/dep-design", "0.1.0")),
                "declares": {"dep-ns/dep-design:0.1.0": "\ndependencies:\n  - name: sub-ns/sub\n    version: ~1.4.0"},
            },
            "needs sub-ns/sub ~1.4.0, but the registry returned 1.9.0",
        ),
        (
            # X and Y declare each other, but nothing the root declares leads to them.
            {
                "deps": (("x-ns/x", "1.0.0"), ("y-ns/y", "1.0.0"), ("dep-ns/dep-design", "0.1.0")),
                "declares": {
                    "x-ns/x:1.0.0": "\ndependencies:\n  - name: y-ns/y\n    version: '*'",
                    "y-ns/y:1.0.0": "\ndependencies:\n  - name: x-ns/x\n    version: '*'",
                },
            },
            "no signed manifest declares: x-ns/x:1.0.0 (xc7z020/pynq), y-ns/y:1.0.0 (xc7z020/pynq)",
        ),
        (
            # Diamond: the root's declaration accepts sub for the root's platform, but the dependency
            # the root declares needs sub for another platform (#203).
            {
                "root_yaml": _DeclaredClient.root_yaml.replace(
                    "version: ^0.1.0", "version: ^0.1.0\n  - name: sub-ns/sub\n    version: ^1.0.0"
                ),
                "deps": (("sub-ns/sub", "1.4.0"), ("dep-ns/dep-design", "0.1.0")),
                "declares": {
                    "dep-ns/dep-design:0.1.0": "\ndependencies:\n  - name: sub-ns/sub\n    version: ~1.4.0"
                    "\n    platform: zcu104/pynq"
                },
            },
            "needs sub-ns/sub ~1.4.0 for zcu104/pynq, but the registry returned it for xc7z020/pynq",
        ),
    ],
    ids=[
        "other-shell",
        "older-shell",
        "no-shell",
        "unpinned-shell",
        "undeclared-dep",
        "unsatisfied-dep",
        "missing-dep",
        "other-board",
        "other-runtime",
        "not-the-declared-platform",
        "duplicate-name",
        "transitive-constraint",
        "cycle",
        "diamond-platform",
    ],
)
def test_pull_attested_rejects_what_the_signed_manifests_do_not_declare(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, attrs: dict[str, Any], message: str
) -> None:
    """GHSA-5wfx-cj9v-h473: the registry cannot swap in another signed shell or dependency."""
    with pytest.raises(sdk_api.SDKError) as exc_info:
        _pull_declared(monkeypatch, tmp_path, **attrs)
    assert exc_info.value.code == ExitKind.INVALID
    assert message in str(exc_info.value)
    # Checked before any artifact is downloaded.
    assert not any(p.suffix in (".bit", ".hwh") for p in tmp_path.rglob("*"))


def test_pull_attested_shell_must_carry_the_pinned_bitstream(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root_yaml = _DeclaredClient.root_yaml.replace(hashlib.sha256(b"shell-ns/shell-design:2.0.0").hexdigest(), "c" * 64)
    with pytest.raises(sdk_api.SDKError, match=re.escape("has no artifact with the sha256 that test-ns")):
        _pull_declared(monkeypatch, tmp_path, root_yaml=root_yaml)


def test_pull_attested_deps_only_checks_against_the_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """--deps-only reads the signed root's declarations without writing the root."""
    with pytest.raises(sdk_api.SDKError, match=re.escape("no signed manifest declares: evil-ns/dep:1.0.0")):
        _pull_declared(monkeypatch, tmp_path, deps=(("evil-ns/dep", "1.0.0"),), deps_only=True)
    assert not (tmp_path / "manifest.yaml").exists()

    result = _pull_declared(monkeypatch, tmp_path / "ok", deps_only=True)
    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]
    assert not (tmp_path / "ok" / "manifest.yaml").exists()


def test_pull_attested_optional_dependency_may_be_absent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    root_yaml = _DeclaredClient.root_yaml.replace("version: ^0.1.0", "version: ^0.1.0\n    optional: true")
    result = _pull_declared(monkeypatch, tmp_path, root_yaml=root_yaml, deps=())
    assert result.dependencies == []


def test_pull_attested_no_shell_skips_the_shell_check(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result = _pull_declared(monkeypatch, tmp_path, shell=("evil-ns/shell", "9.9.9"), no_shell=True)
    assert result.shell is None


def test_pull_without_attestation_still_trusts_the_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Without --verify-attestation the registry's answers are used as before."""
    result = _pull_declared(
        monkeypatch, tmp_path, signed=False, shell=("evil-ns/shell", "9.9.9"), deps=(("evil-ns/dep", "1.0.0"),)
    )
    assert result.shell == "evil-ns/shell:9.9.9"
    assert result.dependencies == ["evil-ns/dep:1.0.0"]


def test_pull_verify_attestation_cosign_not_installed(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _FakeAttestedClient)
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg, **_kw: None)
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: None)

    with pytest.raises(sdk_api.SDKError, match="cosign is not installed") as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            output=tmp_path,
            platform="xc7z020/pynq",
            verify_attestation=True,
            attestation_key="cosign.pub",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INFRA


@pytest.mark.parametrize(
    "kwargs",
    [
        {"verify_attestation": True},
        {"verify_attestation": True, "certificate_identity": "id"},
        {
            "verify_attestation": True,
            "attestation_key": "k",
            "certificate_identity": "id",
            "certificate_oidc_issuer": "i",
        },
        {"attestation_key": "k"},
        {"certificate_identity": "id", "certificate_oidc_issuer": "i"},
    ],
)
def test_pull_rejects_inconsistent_attestation_options(kwargs: dict[str, object]) -> None:
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.pull("test-ns/blink:1.0.0", registry="http://127.0.0.1:9", **kwargs)  # type: ignore[arg-type]
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize(
    ("expected_ref", "expected_runtime"),
    [("other-ns/old:0.0.1", "pynq"), ("test-ns/blink:0.9.0", "pynq"), ("test-ns/blink:1.0.0", "linux-fpgamgr")],
)
def test_verify_manifest_attestation_rejects_a_manifest_for_something_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, expected_ref: str, expected_runtime: str
) -> None:
    """同じ署名者の別マニフェスト(旧版・別 design)に差し替えられても通さない。"""
    calls: list[list[str]] = []
    monkeypatch.setattr(_puller_mod.shutil, "which", lambda _: "/usr/bin/cosign")
    monkeypatch.setattr(_puller_mod.subprocess, "run", lambda cmd, **_kw: calls.append(cmd) or _cosign_result(0))
    with pytest.raises(AttestationError, match="expected"):
        _puller_mod._verify_manifest_attestation(
            tmp_path,
            _attested_manifest(tmp_path),
            lambda name: b"b",
            _puller_mod.AttestationSigner(key="cosign.pub"),
            label="manifest",
            expected_ref=expected_ref,
            expected_runtime=expected_runtime,
        )
    assert calls == []


def test_pull_attestation_rejects_no_verify(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """署名はマニフェストだけを保証するので、digest 照合を切った pull では使えない。"""
    _patch_all_rc(monkeypatch, _FakeAttestedClient)
    with pytest.raises(sdk_api.SDKError, match="requires digest verification") as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0",
            output=tmp_path,
            platform="xc7z020/pynq",
            verify_digests=False,
            verify_attestation=True,
            attestation_key="cosign.pub",
            registry="http://test",
        )
    assert exc_info.value.code == ExitKind.INVALID
    assert not (tmp_path / "design.bit").exists()


_PULL_MANIFEST = "\n".join(
    [
        "schema: fabricgate-platform/v1",
        "runtime: pynq",
        "board: pynq-z2",
        "design_ref: a/b:1.0.0",
        "artifacts:",
        "  bitstream:",
        "    file: design.bit",
        "    sha256: " + hashlib.sha256(b"bit").hexdigest(),
        "  hwh:",
        "    file: design.hwh",
        "    sha256: " + hashlib.sha256(b"hwh").hexdigest(),
    ]
).encode()


def test_download_platform_writes_manifest_and_artifacts(tmp_path: Path) -> None:

    calls: list[tuple[object, ...]] = []

    class _Client:
        def get_platform_manifest_bytes(self, *args):
            calls.append(args)
            return _PULL_MANIFEST

        def download_artifact(self, *args):
            calls.append(args)
            return {"design.bit": b"bit", "design.hwh": b"hwh"}[args[-1]]

    names, cached = _download_platform(
        _Client(), "a", "b", "1.0.0", "pynq-z2", "pynq", tmp_path, verify_digests=True, signer=None
    )
    assert names == ["design.bit", "design.hwh"]
    assert cached is False
    assert (tmp_path / "manifest.yaml").read_bytes() == _PULL_MANIFEST
    assert (tmp_path / "design.bit").read_bytes() == b"bit"
    assert calls[1] == ("a", "b", "1.0.0", "pynq-z2", "pynq", "design.bit")


def test_download_platform_writes_nothing_for_a_broken_manifest(tmp_path: Path) -> None:
    from pydantic import ValidationError

    class _Client:
        def get_platform_manifest_bytes(self, *_a):
            return b"schema: nope\n"

    with pytest.raises(ValidationError):
        _download_platform(
            _Client(), "a", "b", "1.0.0", "pynq-z2", "pynq", tmp_path, verify_digests=True, signer=None, kind="shell"
        )
    assert list(tmp_path.iterdir()) == []


def test_require_token(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.sdk._helpers import _require_token

    assert _require_token("http://test", "explicit") == "explicit"
    with pytest.raises(sdk_api.SDKError, match="Not authenticated") as exc_info:
        _require_token("http://test")
    assert exc_info.value.code == ExitKind.PERMISSION
    monkeypatch.setattr(sdk_api.auth, "load_credentials", lambda _reg: _yank_creds())
    assert _require_token("http://test") == "tok"


def test_registry_errors_converts_to_sdk_error() -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
    from fabricgate.sdk._helpers import _registry_errors

    error = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="gone")))
    with pytest.raises(sdk_api.SDKError) as exc_info, _registry_errors():
        raise error
    assert exc_info.value.code == ExitKind.NOT_FOUND
    assert exc_info.value.__cause__ is error


def test_parse_versions() -> None:
    from fabricgate.sdk.designs.lifecycle import _parse_versions

    assert _parse_versions("alice/counter:1.0.0", ["1.1.0"], "yank") == ("alice", "counter", ["1.0.0", "1.1.0"])
    with pytest.raises(sdk_api.SDKError, match="No versions specified"):
        _parse_versions("alice/counter", None, "yank")
    with pytest.raises(sdk_api.SDKError, match="Invalid version"):
        _parse_versions("alice/counter", ["latest"], "yank")
    with pytest.raises(sdk_api.SDKError, match="Maximum 50 versions per deprecate operation"):
        _parse_versions("alice/counter", [f"0.0.{i}" for i in range(51)], "deprecate")


# ===========================================================================
# #115: pull reuses cached artifacts by the sha256 the manifest pins
# ===========================================================================


def _recording_downloads(client_cls: type) -> tuple[type, list[str]]:
    """Subclass *client_cls* so that artifact downloads (not attestation bundles) are recorded."""
    downloads: list[str] = []

    class _Recording(client_cls):  # type: ignore[misc,valid-type]
        def download_artifact(self, *args):
            if args[-1] != "cosign.bundle":
                downloads.append(f"{args[1]}/{args[-1]}")
            return super().download_artifact(*args)

    return _Recording, downloads


def _pull_into(out: Path, cache_dir: Path | None, **kwargs):
    return sdk_api.pull(
        "test-ns/blink:1.0.0",
        platform="xc7z020/pynq",
        output=out,
        cache_dir=cache_dir,
        registry="http://test",
        **kwargs,
    )


def _files(root: Path) -> dict[str, bytes]:
    return {str(p.relative_to(root)): p.read_bytes() for p in sorted(root.rglob("*")) if p.is_file()}


def test_pull_second_time_takes_every_artifact_from_the_cache(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client_cls, downloads = _recording_downloads(_FakeRegistryClientWithDeps)
    _patch_all_rc(monkeypatch, client_cls)
    cache_dir = tmp_path / "cache"

    first = _pull_into(tmp_path / "a", cache_dir)
    first_downloads = list(downloads)
    downloads.clear()
    second = _pull_into(tmp_path / "b", cache_dir)

    assert first.cached is False
    assert {d.split("/")[0] for d in first_downloads} == {"blink", "dep-design", "shell-design"}
    assert second.cached is True
    assert downloads == []  # root, dependency and shell artifacts all came from the cache
    assert _files(tmp_path / "b") == _files(tmp_path / "a")


def test_pull_reports_progress_for_downloaded_and_cached_artifacts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _Progressing(_FakeRegistryClientWithDeps):
        def download_artifact(self, *args, on_progress=None):
            data = super().download_artifact(*args)
            on_progress(0, len(data))
            on_progress(len(data), len(data))
            return data

    _patch_all_rc(monkeypatch, _Progressing)
    events: list[tuple[str, int, int | None]] = []

    def on_progress(label: str, received: int, total: int | None) -> None:
        events.append((label, received, total))

    _pull_into(tmp_path / "a", tmp_path / "cache", on_progress=on_progress)
    downloaded = list(events)
    events.clear()
    _pull_into(tmp_path / "b", tmp_path / "cache", on_progress=on_progress)

    labels = {label for label, _, _ in downloaded}
    assert {label.split(" ")[0] for label in labels} == {
        "test-ns/blink:1.0.0",
        "dep-ns/dep-design:0.1.0",
        "shell-ns/shell-design:2.0.0",
    }
    assert all(received in (0, total) for _, received, total in downloaded)
    # Cache hits: each artifact is reported once, already complete.
    assert sorted(label for label, _, _ in events) == sorted(labels)
    assert all(received == total for _, received, total in events)


def test_pull_cache_hit_still_verifies_every_attestation(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    client_cls, downloads = _recording_downloads(_FakeAttestedClient)
    _patch_all_rc(monkeypatch, client_cls)
    checked: list[str] = []
    monkeypatch.setattr(_puller_mod, "_verify_manifest_attestation", lambda *_a, label, **_kw: checked.append(label))
    attested = {"verify_attestation": True, "attestation_key": "cosign.pub"}

    _pull_into(tmp_path / "a", tmp_path / "cache", **attested)
    downloads.clear()
    checked.clear()
    result = _pull_into(tmp_path / "b", tmp_path / "cache", **attested)

    assert result.cached is True
    assert downloads == []
    assert checked == [
        "manifest test-ns/blink:1.0.0",
        "dependency manifest dep-ns/dep-design:0.1.0",
        "shell manifest shell-ns/shell-design:2.0.0",
    ]


def test_pull_replaces_a_damaged_cache_blob(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import hashlib

    client_cls, downloads = _recording_downloads(_FakeRegistryClient)
    _patch_all_rc(monkeypatch, client_cls)
    cache_dir = tmp_path / "cache"
    _pull_into(tmp_path / "a", cache_dir)
    blob = cache_dir / "blobs" / "sha256" / hashlib.sha256(b"bitstream-data").hexdigest()
    blob.write_bytes(b"tampered")
    downloads.clear()

    result = _pull_into(tmp_path / "b", cache_dir)

    assert result.cached is False
    assert downloads == ["blink/design.bit"]
    assert (tmp_path / "b" / "design.bit").read_bytes() == b"bitstream-data"
    assert blob.read_bytes() == b"bitstream-data"


def test_pull_without_cache_dir_neither_reads_nor_writes_a_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    client_cls, downloads = _recording_downloads(_FakeRegistryClient)
    _patch_all_rc(monkeypatch, client_cls)
    monkeypatch.chdir(tmp_path)

    first = _pull_into(tmp_path / "a", None)
    second = _pull_into(tmp_path / "b", None)

    assert first.cached is second.cached is False
    assert sorted(downloads) == sorted(["blink/design.bit", "blink/design.hwh"] * 2)
    assert not any(p.name == "blobs" for p in tmp_path.rglob("*"))


def _blobs_is_a_file(cache_dir: Path) -> None:
    cache_dir.mkdir()
    (cache_dir / "blobs").write_bytes(b"")


def _blob_dir_not_searchable(cache_dir: Path) -> None:
    if os.geteuid() == 0:
        pytest.skip("root ignores directory permissions")
    (cache_dir / "blobs" / "sha256").mkdir(parents=True)
    (cache_dir / "blobs" / "sha256").chmod(0)


class _StreamingMixin:
    """Adds RegistryClient's ``download_artifact_to_file`` to a fake client; *streamed* records its calls."""

    streamed: ClassVar[list[str]] = []

    def download_artifact_to_file(self, *args, on_progress=None) -> tuple[int, str]:
        *ref, dest = args
        data = super().download_artifact(*ref)  # type: ignore[misc]
        self.streamed.append(f"{ref[1]}/{ref[-1]}")
        if on_progress is not None:
            on_progress(0, len(data))
            on_progress(len(data), len(data))
        dest.write_bytes(data)
        return len(data), hashlib.sha256(data).hexdigest()

    def download_artifact(self, *_args, **_kwargs) -> bytes:
        raise AssertionError("an artifact was read into memory although the client can stream it")


class _StreamingClient(_StreamingMixin, _FakeRegistryClientWithDeps):
    pass


@pytest.fixture()
def streamed() -> list[str]:
    _StreamingMixin.streamed.clear()
    return _StreamingMixin.streamed


def test_pull_streams_artifacts_to_disk_and_from_the_cache(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, streamed: list[str]
) -> None:
    """The same files, cache and progress as with a client that only has download_artifact."""

    def _in_memory(*_a: object) -> None:
        raise AssertionError("an artifact was held in memory")

    _pull(_FakeRegistryClientWithDeps(), tmp_path / "legacy", cache_dir=tmp_path / "legacy-cache")
    monkeypatch.setattr(_puller_mod.cache, "get_blob", _in_memory)
    monkeypatch.setattr(_puller_mod.cache, "put_blob", _in_memory)
    events: list[tuple[str, int, int | None]] = []
    options: dict[str, Any] = {"cache_dir": tmp_path / "cache", "on_progress": lambda *a: events.append(a)}

    first = _pull(_StreamingClient(), tmp_path / "a", **options)
    assert first.cached is False
    assert {name.split("/")[0] for name in streamed} == {"blink", "dep-design", "shell-design"}
    assert _files(tmp_path / "a") == _files(tmp_path / "legacy")
    assert _files(tmp_path / "cache" / "blobs") == _files(tmp_path / "legacy-cache" / "blobs")
    labels = sorted({label for label, _, _ in events})
    assert len(events) == 2 * len(labels)

    streamed.clear()
    events.clear()
    second = _pull(_StreamingClient(), tmp_path / "b", **options)
    assert second.cached is True
    assert streamed == []
    assert _files(tmp_path / "b") == _files(tmp_path / "a")
    # Cache hits: each artifact is reported once, already complete.
    assert sorted(label for label, _, _ in events) == labels
    assert all(received == total for _, received, total in events)


@pytest.mark.parametrize("verify", [True, False])
def test_pull_checks_the_digest_of_a_streamed_artifact(tmp_path: Path, streamed: list[str], verify: bool) -> None:
    class _Tampered(_StreamingMixin, _BadDepArtifactClient):
        pass

    out, cache_dir = tmp_path / "out", tmp_path / "cache"
    tampered = cache_dir / "blobs" / "sha256" / hashlib.sha256(b"tampered").hexdigest()
    if verify:
        with pytest.raises(IntegrityError, match="Digest mismatch for dependency artifact"):
            _pull(_Tampered(), out, cache_dir=cache_dir)
        assert list(out.iterdir()) == []
        assert not tampered.exists()
    else:
        _pull(_Tampered(), out, cache_dir=cache_dir, verify_digests=False)
        assert (out / "deps/dep-ns/dep-design/0.1.0/xc7z020/pynq/dep.bit").read_bytes() == b"tampered"
        assert tampered.exists()  # under its own digest, never the one the manifest pins
    assert streamed


def test_download_artifacts_removes_a_streamed_file_that_does_not_match(tmp_path: Path) -> None:
    class _Client:
        def get_platform_manifest_bytes(self, *_a):
            return _PULL_MANIFEST

        def download_artifact(self, *_a):
            raise AssertionError("not used")

        def download_artifact_to_file(self, *args):
            args[-1].write_bytes(b"wrong")
            return 5, hashlib.sha256(b"wrong").hexdigest()

    (tmp_path / "design.bit").write_bytes(b"verified earlier")
    with pytest.raises(IntegrityError, match=r"Digest mismatch for design\.bit"):
        _download_platform(_Client(), "a", "b", "1.0.0", "pynq-z2", "pynq", tmp_path, verify_digests=True, signer=None)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["design.bit", "manifest.yaml"]
    assert (tmp_path / "design.bit").read_bytes() == b"verified earlier"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_streamed_artifacts_follow_the_umask(tmp_path: Path, streamed: list[str]) -> None:
    old = os.umask(0o022)
    try:
        _pull(_StreamingClient(), tmp_path / "a", cache_dir=tmp_path / "cache")
        _pull(_StreamingClient(), tmp_path / "b", cache_dir=tmp_path / "cache")
    finally:
        os.umask(old)
    files = [p for p in tmp_path.rglob("*") if p.is_file()]
    assert files and {p.stat().st_mode & 0o777 for p in files} == {0o644}


@pytest.mark.parametrize(
    "break_cache",
    [
        _blobs_is_a_file,
        pytest.param(
            _blob_dir_not_searchable,
            marks=pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes"),
        ),
    ],
)
@pytest.mark.parametrize("client_cls", [_FakeRegistryClient, _StreamingClient])
def test_pull_succeeds_when_the_cache_cannot_be_written(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, client_cls: type, break_cache
) -> None:
    """A broken cache only logs a warning; the pull itself still succeeds (#115)."""
    _patch_all_rc(monkeypatch, client_cls)
    cache_dir = tmp_path / "cache"
    break_cache(cache_dir)
    try:
        result = _pull_into(tmp_path / "o", cache_dir)
    finally:
        if (cache_dir / "blobs" / "sha256").is_dir():
            (cache_dir / "blobs" / "sha256").chmod(0o755)
    assert result.cached is False
    assert (tmp_path / "o" / "design.bit").read_bytes() == b"bitstream-data"


class _FakeLegacyLinksClient(_FakeRegistryClient):
    """A version published before #47 with links that the model now rejects."""

    def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
        detail = super().get_version(namespace, design, version)
        return detail.model_copy(update={"repository": "javascript:alert(1)", "docs": "file:///etc/passwd"})


def test_pull_ignores_legacy_non_http_links(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """pull does not use repository / docs, so old values must not make it fail (#47)."""
    _patch_all_rc(monkeypatch, _FakeLegacyLinksClient)

    result = _pull_into(tmp_path / "o", None)

    assert result.name == "test-ns/blink"
    assert (tmp_path / "o" / "design.bit").read_bytes() == b"bitstream-data"


# ---------------------------------------------------------------------------
# verify: the manifest against the registry's platform digest
# ---------------------------------------------------------------------------


def _write_pulled_dir(
    directory: Path,
    design_ref: str = "test-ns/blink:1.0.0",
    *,
    bitstream: bytes = b"bitstream-data",
    extra: tuple[str, ...] = (),
) -> str:
    """Write a pulled design directory and return the manifest's ``sha256:`` digest.

    *extra* lines are appended to the manifest (top-level keys).
    """
    hwh = b"<hwh/>"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "design.bit").write_bytes(bitstream)
    (directory / "design.hwh").write_bytes(hwh)
    manifest = "\n".join(
        [
            "schema: fabricgate-platform/v1",
            "runtime: pynq",
            "board: pynq-z2",
            f"design_ref: {design_ref}",
            "artifacts:",
            "  bitstream:",
            "    file: design.bit",
            f"    sha256: {hashlib.sha256(bitstream).hexdigest()}",
            "  hwh:",
            "    file: design.hwh",
            f"    sha256: {hashlib.sha256(hwh).hexdigest()}",
            *extra,
        ]
    ).encode()
    (directory / "manifest.yaml").write_bytes(manifest)
    return f"sha256:{hashlib.sha256(manifest).hexdigest()}"


def _verify_client(
    platforms: dict[str, dict[str, str]], *, yanked_reason: str | None = None, error: Exception | None = None
) -> tuple[type, list[str]]:
    """A fake whose ``get_version`` serves *platforms* ({ref or version: {platform: digest}}); records asked refs."""
    asked: list[str] = []

    class _Client:
        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_args: object) -> None:
            pass

        def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
            ref = f"{namespace}/{design}:{version}"
            asked.append(ref)
            if error is not None:
                raise error
            return VersionDetailResponse.model_validate(
                {
                    "name": f"{namespace}/{design}",
                    "version": version,
                    "platforms": [
                        {"platform": p, "digest": d} for p, d in platforms.get(ref, platforms.get(version, {})).items()
                    ],
                    "published_at": datetime(2026, 3, 17, tzinfo=UTC),
                    "yanked": yanked_reason is not None,
                    "yanked_reason": yanked_reason,
                }
            )

    return _Client, asked


_OTHER_DIGEST = "sha256:" + "1" * 64


def test_verify_checks_the_manifest_against_the_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digest = _write_pulled_dir(tmp_path)
    # The registry platform's board differs from the manifest's (generic fallback): matched by digest, not board.
    client, asked = _verify_client({"1.0.0": {"xc7z020/pynq": _OTHER_DIGEST, "generic-zynq7/pynq": digest}})
    _patch_all_rc(monkeypatch, client)

    result = sdk_api.verify(tmp_path)

    assert asked == ["test-ns/blink:1.0.0"]
    assert result.manifest_verified is True
    assert (result.checked_ref, result.checked_platform) == ("test-ns/blink:1.0.0", "generic-zynq7/pynq")
    assert all(item.verified for item in result.artifacts)
    assert result.yanked is False


def test_verify_fails_for_a_rewritten_manifest_and_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_pulled_dir(tmp_path)
    _patch_all_rc(monkeypatch, _verify_client({"1.0.0": {"xc7z020/pynq": _OTHER_DIGEST}})[0])

    with pytest.raises(sdk_api.SDKError, match="does not match the registry's digest") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID
    # A stale registry digest looks the same from here, so the message names both causes.
    assert "stale" in str(exc_info.value) and "--offline" in str(exc_info.value)


def test_verify_version_without_platforms_is_a_mismatch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_pulled_dir(tmp_path)
    _patch_all_rc(monkeypatch, _verify_client({"1.0.0": {}})[0])

    with pytest.raises(sdk_api.SDKError, match="does not match") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_platform_pins_the_expected_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A genuine manifest of another platform of the same version passes only without --platform."""
    digest = _write_pulled_dir(tmp_path)
    _patch_all_rc(monkeypatch, _verify_client({"1.0.0": {"xc7z020/pynq": _OTHER_DIGEST, "zcu104/pynq": digest}})[0])

    assert sdk_api.verify(tmp_path).checked_platform == "zcu104/pynq"
    with pytest.raises(sdk_api.SDKError, match=r"platform xc7z020/pynq of test-ns/blink:1\.0\.0") as exc_info:
        sdk_api.verify(tmp_path, platform="xc7z020/pynq")
    assert exc_info.value.code == ExitKind.INVALID
    with pytest.raises(sdk_api.SDKError, match="Platform kv260/pynq not found") as exc_info:
        sdk_api.verify(tmp_path, platform="kv260/pynq")
    assert exc_info.value.code == ExitKind.NOT_FOUND


def test_verify_ref_pins_the_expected_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A manifest that names another (genuine) version passes only without --ref, and says which one it used."""
    digest = _write_pulled_dir(tmp_path, design_ref="test-ns/blink:9.9.9")
    client, asked = _verify_client({"1.0.0": {"xc7z020/pynq": _OTHER_DIGEST}, "9.9.9": {"xc7z020/pynq": digest}})
    _patch_all_rc(monkeypatch, client)

    assert sdk_api.verify(tmp_path).checked_ref == "test-ns/blink:9.9.9"
    with pytest.raises(sdk_api.SDKError, match="does not match") as exc_info:
        sdk_api.verify(tmp_path, ref="test-ns/blink:1.0.0")
    assert exc_info.value.code == ExitKind.INVALID
    assert asked == ["test-ns/blink:9.9.9", "test-ns/blink:1.0.0"]


def test_verify_version_not_on_the_registry(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    _write_pulled_dir(tmp_path)
    error = RegistryError(404, ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Version not found")))
    _patch_all_rc(monkeypatch, _verify_client({}, error=error)[0])

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.NOT_FOUND
    assert "--offline" not in str(exc_info.value)


def test_verify_reports_a_yanked_version(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digest = _write_pulled_dir(tmp_path)
    _patch_all_rc(monkeypatch, _verify_client({"1.0.0": {"xc7z020/pynq": digest}}, yanked_reason="Timing bug")[0])

    result = sdk_api.verify(tmp_path)

    assert (result.manifest_verified, result.yanked, result.yanked_reason) == (True, True, "Timing bug")


def test_verify_unreachable_registry_does_not_fall_back(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from fabricgate.client.registry_client import NetworkError

    _write_pulled_dir(tmp_path)
    _patch_all_rc(monkeypatch, _verify_client({}, error=NetworkError("Network error: connection refused"))[0])

    with pytest.raises(sdk_api.SDKError, match="Use --offline") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INFRA


def test_verify_offline_checks_only_the_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_pulled_dir(tmp_path)
    client, asked = _verify_client({})
    _patch_all_rc(monkeypatch, client)

    result = sdk_api.verify(tmp_path, offline=True)

    assert asked == []
    assert result.manifest_verified is False
    assert (result.checked_ref, result.checked_platform) == (None, None)
    assert all(item.verified for item in result.artifacts)


@pytest.mark.parametrize("kwargs", [{"ref": "test-ns/blink:1.0.0"}, {"platform": "xc7z020/pynq"}])
def test_verify_offline_rejects_ref_and_platform(tmp_path: Path, kwargs: dict[str, str]) -> None:
    _write_pulled_dir(tmp_path)
    with pytest.raises(sdk_api.SDKError, match="cannot be combined with --offline") as exc_info:
        sdk_api.verify(tmp_path, offline=True, **kwargs)
    assert exc_info.value.code == ExitKind.INVALID


# ---------------------------------------------------------------------------
# verify: dependencies and the shell under deps/ and shell/
# ---------------------------------------------------------------------------

_SHELL_BITSTREAM = b"shell-bitstream"


def _write_tree(root: Path, *, shell_bitstream: bytes = _SHELL_BITSTREAM, pulled: bool = True) -> dict[str, str]:
    """Write a root that needs a dependency and a shell (and, when *pulled*, both directories); return the digests."""
    digests = {
        "test-ns/blink:1.0.0": _write_pulled_dir(
            root,
            extra=(
                "bitstream_type: partial",
                "shell_dependency:",
                "  name: test-ns/shell",
                "  version: =2.0.0",
                f"  sha256: {hashlib.sha256(_SHELL_BITSTREAM).hexdigest()}",
                "dependencies:",
                "  - name: test-ns/lib",
                "    version: ^1.0.0",
                "  - name: test-ns/extra",
                "    version: ^1.0.0",
                "    optional: true",
            ),
        )
    }
    if pulled:
        digests["test-ns/lib:1.2.0"] = _write_pulled_dir(
            root / "deps/test-ns/lib/1.2.0/xc7z020/pynq", "test-ns/lib:1.2.0"
        )
        digests["test-ns/shell:2.0.0"] = _write_pulled_dir(
            root / "shell/test-ns/shell/2.0.0", "test-ns/shell:2.0.0", bitstream=shell_bitstream
        )
    return digests


def test_verify_checks_dependencies_and_shell(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digests = _write_tree(tmp_path)
    client, asked = _verify_client({ref: {"xc7z020/pynq": d} for ref, d in digests.items()})
    _patch_all_rc(monkeypatch, client)

    result = sdk_api.verify(tmp_path)

    assert asked == ["test-ns/blink:1.0.0", "test-ns/lib:1.2.0", "test-ns/shell:2.0.0"]
    assert [(d.checked_ref, d.manifest_verified) for d in result.dependencies] == [("test-ns/lib:1.2.0", True)]
    assert [(s.checked_ref, s.checked_platform) for s in result.shells] == [("test-ns/shell:2.0.0", "xc7z020/pynq")]
    assert all(item.verified for d in [*result.dependencies, *result.shells] for item in d.artifacts)
    assert result.missing == []  # the optional dependency was not pulled, and is not required


def test_verify_checks_same_dependency_for_multiple_platforms(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digests = _write_tree(tmp_path)
    other_digest = _write_pulled_dir(
        tmp_path / "deps/test-ns/lib/1.2.0/zcu104/pynq",
        "test-ns/lib:1.2.0",
        bitstream=b"zcu104-bitstream",
    )
    registry_digests = {ref: {"xc7z020/pynq": d} for ref, d in digests.items()}
    registry_digests["test-ns/lib:1.2.0"]["zcu104/pynq"] = other_digest
    client, _ = _verify_client(registry_digests)
    _patch_all_rc(monkeypatch, client)

    result = sdk_api.verify(tmp_path)

    assert [(d.checked_ref, d.checked_platform) for d in result.dependencies] == [
        ("test-ns/lib:1.2.0", "xc7z020/pynq"),
        ("test-ns/lib:1.2.0", "zcu104/pynq"),
    ]
    assert all(item.verified for d in result.dependencies for item in d.artifacts)
    assert result.missing == []


def test_verify_fails_for_a_rewritten_dependency(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    digests = _write_tree(tmp_path)
    digests["test-ns/lib:1.2.0"] = _OTHER_DIGEST
    _patch_all_rc(monkeypatch, _verify_client({ref: {"xc7z020/pynq": d} for ref, d in digests.items()})[0])

    with pytest.raises(sdk_api.SDKError, match=re.escape(str(Path("deps/test-ns/lib/1.2.0/xc7z020/pynq")))) as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_dependency_must_name_the_version_of_its_path(tmp_path: Path) -> None:
    """A manifest moved under another version's directory fails, also offline."""
    _write_tree(tmp_path)
    (tmp_path / "deps/test-ns/lib/1.2.0").rename(tmp_path / "deps/test-ns/lib/1.3.0")

    with pytest.raises(sdk_api.SDKError, match=r"names test-ns/lib:1\.2\.0, but its directory is for") as exc_info:
        sdk_api.verify(tmp_path, offline=True)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_dependency_must_match_runtime_of_its_path(tmp_path: Path) -> None:
    """A manifest moved under another runtime directory fails, also offline."""
    _write_tree(tmp_path)
    (tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/pynq").rename(tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/linux-fpgamgr")

    with pytest.raises(
        sdk_api.SDKError, match=r"is for runtime pynq, but its directory is for xc7z020/linux-fpgamgr"
    ) as exc_info:
        sdk_api.verify(tmp_path, offline=True)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_shell_must_carry_the_pinned_artifact(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A genuine manifest of another platform of the shell version passes the digest lookup but not the pin."""
    digests = _write_tree(tmp_path, shell_bitstream=b"another-platform-shell")
    _patch_all_rc(monkeypatch, _verify_client({ref: {"xc7z020/pynq": d} for ref, d in digests.items()})[0])

    with pytest.raises(sdk_api.SDKError, match="shell_dependency pins") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_lists_required_dependencies_and_shell_not_pulled(tmp_path: Path) -> None:
    _write_tree(tmp_path, pulled=False)

    result = sdk_api.verify(tmp_path, offline=True)

    assert (result.dependencies, result.shells) == ([], [])
    assert result.missing == ["test-ns/lib", "test-ns/shell:2.0.0"]


def test_verify_offline_checks_dependency_artifacts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _write_tree(tmp_path)
    (tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/pynq/design.bit").write_bytes(b"rewritten")
    client, asked = _verify_client({})
    _patch_all_rc(monkeypatch, client)

    result = sdk_api.verify(tmp_path, offline=True)

    assert asked == []
    assert [(i.file, i.verified) for i in result.dependencies[0].artifacts] == [
        ("design.bit", False),
        ("design.hwh", True),
    ]
    assert all(item.verified for item in result.shells[0].artifacts)


def test_verify_shell_of_another_version_fails(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Pull only places the pinned shell version, so a genuine other version in its place is a failure."""
    import shutil

    digests = _write_tree(tmp_path)
    shutil.rmtree(tmp_path / "shell/test-ns/shell/2.0.0")
    digests["test-ns/shell:1.9.0"] = _write_pulled_dir(tmp_path / "shell/test-ns/shell/1.9.0", "test-ns/shell:1.9.0")
    _patch_all_rc(monkeypatch, _verify_client({ref: {"xc7z020/pynq": d} for ref, d in digests.items()})[0])

    with pytest.raises(
        sdk_api.SDKError, match=r"pins test-ns/shell:2\.0\.0, but the shell directory holds"
    ) as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_lists_a_dependency_whose_version_directory_is_gone(tmp_path: Path) -> None:
    """Only the version directories pull creates count: an empty deps/<ns>/<design>/ does not."""
    import shutil

    _write_tree(tmp_path)
    shutil.rmtree(tmp_path / "deps/test-ns/lib/1.2.0")

    result = sdk_api.verify(tmp_path, offline=True)

    assert result.dependencies == []
    assert result.missing == ["test-ns/lib"]


# ---------------------------------------------------------------------------
# verify: dependency constraints and transitive dependencies
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("version", "constraint", "expected"),
    [
        ("1.2.0", "1.2.0", True),
        ("1.2.1", "1.2.0", False),
        ("1.9.0", "^1.2.0", True),
        ("2.0.0", "^1.2.0", False),
        ("1.1.9", "^1.2.0", False),
        ("0.9.0", "^0.2.0", True),  # the schema's ^0.x is wider than npm / Cargo
        ("0.1.9", "^0.2.0", False),
        ("1.2.9", "~1.2.0", True),
        ("1.3.0", "~1.2.0", False),
        ("7.0.0", "*", True),
    ],
)
def test_satisfies_the_four_constraint_forms(version: str, constraint: str, expected: bool) -> None:
    from fabricgate.sdk.designs.pull import _satisfies

    assert _satisfies(version, constraint) is expected


def test_verify_fails_for_a_dependency_version_outside_the_constraint(tmp_path: Path) -> None:
    """A genuine older version in place of the resolved one fails, also offline."""
    import shutil

    _write_tree(tmp_path)
    shutil.rmtree(tmp_path / "deps/test-ns/lib/1.2.0")
    _write_pulled_dir(tmp_path / "deps/test-ns/lib/0.9.0/xc7z020/pynq", "test-ns/lib:0.9.0")

    with pytest.raises(sdk_api.SDKError, match=r"test-ns/blink:1\.0\.0 needs test-ns/lib \^1\.0\.0") as exc_info:
        sdk_api.verify(tmp_path, offline=True)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_lists_a_missing_dependency_of_a_dependency(tmp_path: Path) -> None:
    _write_tree(tmp_path)
    _write_pulled_dir(
        tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/pynq",
        "test-ns/lib:1.2.0",
        extra=(
            "dependencies:",
            "  - name: test-ns/sub",
            "    version: ~2.1.0",
            "  - name: test-ns/sub-optional",
            "    version: '*'",
            "    optional: true",
        ),
    )

    result = sdk_api.verify(tmp_path, offline=True)

    assert result.missing == ["test-ns/sub"]


def _write_lib_platforms(root: Path, held: dict[str, str]) -> dict[str, dict[str, str]]:
    """Replace the tree's lib with *held* ({platform: version}); return the registry digests, root at xc7z020/pynq."""
    import shutil

    digests = _write_tree(root)
    shutil.rmtree(root / "deps/test-ns/lib")
    registry = {ref: {"xc7z020/pynq": d} for ref, d in digests.items() if not ref.startswith("test-ns/lib:")}
    for platform, version in held.items():
        ref = f"test-ns/lib:{version}"
        registry.setdefault(ref, {})[platform] = _write_pulled_dir(root / f"deps/test-ns/lib/{version}/{platform}", ref)
    return registry


def test_verify_another_platform_does_not_satisfy_the_root_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A declaration without a platform means the root's: lib on zcu104 does not stand in for xc7z020."""
    registry = _write_lib_platforms(tmp_path, {"xc7z020/pynq": "0.9.0", "zcu104/pynq": "1.2.0"})
    _patch_all_rc(monkeypatch, _verify_client(registry)[0])

    with pytest.raises(sdk_api.SDKError, match=r"needs test-ns/lib \^1\.0\.0, but deps/ holds 0\.9\.0\.$") as exc_info:
        sdk_api.verify(tmp_path)
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_lists_a_dependency_pulled_only_for_another_platform(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    registry = _write_lib_platforms(tmp_path, {"zcu104/pynq": "1.2.0"})
    _patch_all_rc(monkeypatch, _verify_client(registry)[0])

    result = sdk_api.verify(tmp_path)

    assert [d.checked_platform for d in result.dependencies] == ["zcu104/pynq"]
    assert result.missing == ["test-ns/lib"]


def test_verify_offline_matches_a_declared_platform(tmp_path: Path) -> None:
    _write_pulled_dir(
        tmp_path,
        extra=("dependencies:", "  - name: test-ns/lib", "    version: ^1.0.0", "    platform: zcu104/pynq"),
    )
    _write_pulled_dir(tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/pynq", "test-ns/lib:1.2.0")

    assert sdk_api.verify(tmp_path, offline=True).missing == ["test-ns/lib (zcu104/pynq)"]

    _write_pulled_dir(tmp_path / "deps/test-ns/lib/0.9.0/zcu104/pynq", "test-ns/lib:0.9.0")
    with pytest.raises(sdk_api.SDKError, match=r"\^1\.0\.0 for zcu104/pynq, but deps/ holds 0\.9\.0\.$"):
        sdk_api.verify(tmp_path, offline=True)


def test_verify_offline_takes_any_platform_of_the_root_runtime(tmp_path: Path) -> None:
    """Offline the root's platform is unknown: the manifest's board (pynq-z2) need not be it (promoted generic-*)."""
    _write_lib_platforms(tmp_path, {"generic-zynq7/pynq": "1.2.0"})

    result = sdk_api.verify(tmp_path, offline=True)

    assert [d.design_ref for d in result.dependencies] == ["test-ns/lib:1.2.0"]
    assert result.missing == []


@pytest.mark.parametrize("constraint", ["1.0.0 <2.0.0", "^1.0.0 .0"])  # the second one has only digits and dots
def test_verify_rejects_an_unsupported_constraint(tmp_path: Path, constraint: str) -> None:
    _write_pulled_dir(tmp_path, extra=("dependencies:", "  - name: test-ns/lib", f"    version: '{constraint}'"))
    _write_pulled_dir(tmp_path / "deps/test-ns/lib/1.2.0/xc7z020/pynq", "test-ns/lib:1.2.0")

    with pytest.raises(sdk_api.SDKError, match="Unsupported dependency constraint") as exc_info:
        sdk_api.verify(tmp_path, offline=True)
    assert exc_info.value.code == ExitKind.INVALID


# ---------------------------------------------------------------------------
# Inputs that ended in a traceback (#161)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", ["null", "[]"])
def test_credentials_file_that_is_not_an_object_is_a_value_error(tmp_path: Path, content: str) -> None:
    """Callers report a ValueError as a damaged credential store (exit 3); an AttributeError was a traceback."""
    from fabricgate.client import auth

    path = tmp_path / "credentials.json"
    path.write_text(content)
    with pytest.raises(ValueError, match="not a JSON object"):
        auth._load_creds_file(path)


class _UnreadableManifestClient(_FakeRegistryClientWithDeps):
    def get_platform_manifest_bytes(self, *_a):
        return b"runtime: [\n"


def test_pull_reports_a_manifest_it_cannot_read_with_exit_3(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    _patch_all_rc(monkeypatch, _UnreadableManifestClient)
    with pytest.raises(sdk_api.SDKError, match="Invalid platform manifest from the registry") as exc_info:
        sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=None)
    assert exc_info.value.code == ExitKind.INVALID


class _BadFamilyManifestClient(_FakeRegistryClientWithDeps):
    """Root and dependency manifests published before push checked the form of device_family."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.manifest_bytes += b"\ndevice_family: Zynq-7000\n"  # get_version's digest follows
        self.dep_manifest_bytes += b"\ndevice_family: XC7Z020\n"


def test_pull_reads_a_device_family_not_in_board_id_form(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#243: push checks the form; versions published before that still pull, with the manifest as served."""
    _patch_all_rc(monkeypatch, _BadFamilyManifestClient)
    result = sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=None)
    assert result.dependencies == ["dep-ns/dep-design:0.1.0"]
    served = _BadFamilyManifestClient()
    assert (tmp_path / "manifest.yaml").read_bytes() == served.manifest_bytes
    dep_manifest = tmp_path / "deps" / "dep-ns" / "dep-design" / "0.1.0" / "xc7z020" / "pynq" / "manifest.yaml"
    assert dep_manifest.read_bytes() == served.dep_manifest_bytes


def test_verify_offline_reads_a_device_family_that_is_not_in_board_id_form(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#243: a directory pulled from such a version still verifies."""
    _write_pulled_dir(tmp_path, extra=("device_family: Zynq-7000",))
    _patch_all_rc(monkeypatch, _verify_client({})[0])
    result = sdk_api.verify(tmp_path, offline=True)
    assert all(item.verified for item in result.artifacts)


class _TooDeepManifestClient(_FakeRegistryClientWithDeps):
    def get_platform_manifest_bytes(self, *_a):
        # The marker would show if the error quoted the manifest.
        return f"note: {_LEAK_TOKEN}\n{_TOO_DEEP_YAML}\n".encode()


def test_pull_reports_a_manifest_nested_too_deeply_with_exit_3(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """#248: like any manifest pull cannot read, without the manifest or the RecursionError in the error."""
    import traceback

    _patch_all_rc(monkeypatch, _TooDeepManifestClient)
    with pytest.raises(sdk_api.SDKError, match="Invalid platform manifest from the registry") as exc_info:
        sdk_api.pull(
            "test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=None, registry=_LEAK_REGISTRY
        )
    assert exc_info.value.code == ExitKind.INVALID
    assert _LEAK_TOKEN[:8] not in "".join(traceback.format_exception(exc_info.value))
    chain: list[BaseException] = []
    pending: list[BaseException | None] = [exc_info.value]
    while pending:
        exc = pending.pop()
        if exc is not None and exc not in chain:
            chain.append(exc)
            pending += [exc.__cause__, exc.__context__]
    assert not any(isinstance(exc, RecursionError) for exc in chain)  # its traceback holds the manifest
    assert not any(_LEAK_TOKEN[:8] in repr((exc.args, vars(exc))) for exc in chain)


class _LongSummaryClient(_FakeRegistryClientWithDeps):
    def get_version(self, namespace, design, version):
        detail = super().get_version(namespace, design, version)
        return detail.model_copy(update={"summary": "x" * 201, "tags": [f"t{i}" for i in range(11)]})


def test_pull_ignores_index_fields_it_does_not_use(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A summary or tags the current schema would reject must not make pull fail (#161)."""
    _patch_all_rc(monkeypatch, _LongSummaryClient)
    result = sdk_api.pull("test-ns/blink:1.0.0", platform="xc7z020/pynq", output=tmp_path, cache_dir=None, no_deps=True)
    assert result.artifacts


def test_sdk_push_manifest_that_is_not_utf8_is_invalid(tmp_path: Path) -> None:
    index = (
        "schema: fabricgate-index/v1\nname: ns/x\nversion: 1.0.0\n"
        "platforms:\n  - platform: zcu104/pynq\n    digest: sha256:" + "a" * 64 + "\n"
    )
    (tmp_path / "fabricgate-index.yaml").write_text(index)
    (tmp_path / "zcu104" / "pynq").mkdir(parents=True)
    (tmp_path / "zcu104" / "pynq" / "manifest.yaml").write_bytes("# \u65e5\u672c\n".encode("shift_jis"))
    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_verify_artifact_path_that_is_a_directory_is_not_found(tmp_path: Path) -> None:
    (tmp_path / "manifest.yaml").write_bytes(_FakeRegistryClientWithDeps().manifest_bytes)
    (tmp_path / "design.bit").mkdir()
    with pytest.raises(sdk_api.SDKError, match="Artifact not found") as exc_info:
        sdk_api.verify(tmp_path, offline=True)
    assert exc_info.value.code == ExitKind.INVALID


# ---------------------------------------------------------------------------
# search(limit=...) (#160)
# ---------------------------------------------------------------------------


class _PagedSearchClient:
    """A registry with *total* matching designs, served page by page."""

    total = 260
    calls: ClassVar[list[tuple[int, int]]] = []

    def __init__(self, *_a, **_kw) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_a) -> None:
        return None

    def search_designs(self, *, page: int = 1, per_page: int = 20, **_kw):
        from fabricgate.models.api.responses import SearchResponse

        type(self).calls.append((page, per_page))
        start = (page - 1) * per_page
        names = [f"ns/d{i}" for i in range(start, min(start + per_page, self.total))]
        body = {
            "designs": [
                {
                    "name": n,
                    "latest_version": "1.0.0",
                    "platforms": ["a/pynq"],
                    "tags": [],
                    "updated_at": "2026-01-01T00:00:00Z",
                }
                for n in names
            ],
            "total": self.total,
            "page": page,
            "per_page": per_page,
        }
        return SearchResponse.model_validate_json(json.dumps(body))  # strict models take ISO dates only from JSON


@pytest.mark.parametrize(
    ("limit", "total", "expected", "calls"),
    [
        (20, 260, 20, [(1, 20)]),  # the default: one request, as before
        (150, 260, 150, [(1, 100), (2, 100)]),
        (1000, 260, 260, [(1, 100), (2, 100), (3, 100)]),  # stops at total
        (100, 100, 100, [(1, 100)]),  # a full last page does not ask for an empty one
    ],
)
def test_search_fetches_up_to_the_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int, total: int, expected: int, calls: list
) -> None:
    client = type("_C", (_PagedSearchClient,), {"total": total, "calls": []})
    _patch_all_rc(monkeypatch, client)
    results = sdk_api.search("x", limit=limit)
    assert len(results) == expected
    assert results.total == total
    assert client.calls == calls
    assert [r.name for r in results][:2] == ["ns/d0", "ns/d1"]


@pytest.mark.parametrize("limit", [0, 1001])
def test_search_limit_out_of_range_is_invalid(limit: int) -> None:
    with pytest.raises(sdk_api.SDKError, match="--limit must be between 1 and 1000") as exc_info:
        sdk_api.search("x", limit=limit, registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


def test_search_stops_at_a_short_page_before_total(monkeypatch: pytest.MonkeyPatch) -> None:
    """A page with fewer than per_page designs ends the search even if total says more: no endless loop."""

    class _ShortPages(_PagedSearchClient):
        total = 300
        calls: ClassVar[list[tuple[int, int]]] = []

        def search_designs(self, *, page: int = 1, per_page: int = 20, **kw):
            response = super().search_designs(page=page, per_page=per_page, **kw)
            return response.model_copy(update={"designs": response.designs[:90]})

    _patch_all_rc(monkeypatch, _ShortPages)
    results = sdk_api.search("x", limit=250)
    assert len(results) == 90
    assert _ShortPages.calls == [(1, 100)]


def test_search_lists_a_design_once_when_pages_overlap(monkeypatch: pytest.MonkeyPatch) -> None:
    """A design pushed onto the next page by a new publish is listed once, and the limit is still filled (#205)."""

    class _Shifted(_PagedSearchClient):
        total = 300
        calls: ClassVar[list[tuple[int, int]]] = []

        def search_designs(self, *, page: int = 1, per_page: int = 20, **kw):
            # Every page after the first starts with the last design of the page before.
            response = super().search_designs(page=page, per_page=per_page, **kw)
            if page > 1:
                previous = super().search_designs(page=page - 1, per_page=per_page, **kw)
                type(self).calls.pop()
                return response.model_copy(update={"designs": [previous.designs[-1], *response.designs[:-1]]})
            return response

    _patch_all_rc(monkeypatch, _Shifted)
    results = sdk_api.search("x", limit=150)
    names = [r.name for r in results]
    assert len(names) == len(set(names)) == 150
    assert _Shifted.calls == [(1, 100), (2, 100)]


def test_search_stops_when_the_registry_ignores_page(monkeypatch: pytest.MonkeyPatch) -> None:
    """A registry that serves page 1 for every page number ends the search instead of looping (#205)."""

    class _SamePage(_PagedSearchClient):
        total = 300
        calls: ClassVar[list[tuple[int, int]]] = []

        def search_designs(self, *, page: int = 1, per_page: int = 20, **kw):
            return super().search_designs(page=1, per_page=per_page, **kw)

    _patch_all_rc(monkeypatch, _SamePage)
    results = sdk_api.search("x", limit=250)
    assert len(results) == 100
    assert _SamePage.calls == [(1, 100), (1, 100)]


_NPQ_FS = b"gowin-fs-bitstream"
_NPQ_JSON = b'{"format": "nanopynq-design/1", "board": "tangnano9k"}'


class _FakeNanopynqRegistryClient(_FakeRegistryClient):
    """Fake that publishes one tangnano9k/nanopynq platform: a .fs bitstream and its .npq."""

    def __init__(self, *_args, **_kwargs) -> None:
        self.manifest_bytes = "\n".join(
            [
                "runtime: nanopynq",
                "board: tangnano9k",
                "design_ref: test-ns/blink:1.0.0",
                "artifacts:",
                "  bitstream:",
                "    file: base.fs",
                f"    sha256: {hashlib.sha256(_NPQ_FS).hexdigest()}",
                "  metadata:",
                "    file: base.npq",
                f"    sha256: {hashlib.sha256(_NPQ_JSON).hexdigest()}",
            ]
        ).encode("utf-8")

    def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
        detail = super().get_version(namespace, design, version).model_dump(by_alias=True)
        detail["platforms"] = [
            {"platform": "tangnano9k/nanopynq", "digest": f"sha256:{hashlib.sha256(self.manifest_bytes).hexdigest()}"}
        ]
        return VersionDetailResponse.model_validate(detail)

    def download_artifact(self, *_args) -> bytes:
        return {"base.fs": _NPQ_FS, "base.npq": _NPQ_JSON}[_args[-1]]


def test_pull_nanopynq_fetches_bitstream_and_npq(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The .npq is an ordinary artifact: pulled next to the .fs and checked by verify."""
    _patch_all_rc(monkeypatch, _FakeNanopynqRegistryClient)

    sdk_api.pull("test-ns/blink:1.0.0", platform="tangnano9k/nanopynq", output=tmp_path, cache_dir=tmp_path / "c")

    assert sorted(p.name for p in tmp_path.iterdir() if p.is_file()) == ["base.fs", "base.npq", "manifest.yaml"]
    assert (tmp_path / "base.npq").read_bytes() == _NPQ_JSON
    result = sdk_api.verify(tmp_path, offline=True)
    assert sorted(item.file for item in result.artifacts) == ["base.fs", "base.npq"]
    assert all(item.verified for item in result.artifacts)

    (tmp_path / "base.npq").write_bytes(b"{}")
    result = sdk_api.verify(tmp_path, offline=True)
    assert [item.file for item in result.artifacts if not item.verified] == ["base.npq"]


def test_push_legacy_nanopynq_manifest_names_the_migration(tmp_path: Path) -> None:
    """A manifest still carrying ips / transport / mtu fails before any upload, with the migration in the message."""
    platform_dir = tmp_path / "pico-ice" / "nanopynq"
    platform_dir.mkdir(parents=True)
    (platform_dir / "blink.bin").write_bytes(b"bits")
    (platform_dir / "manifest.yaml").write_text(
        "runtime: nanopynq\nboard: pico-ice\ndesign_ref: test-ns/blink:1.0.0\n"
        f"artifacts:\n  bitstream:\n    file: blink.bin\n    sha256: {hashlib.sha256(b'bits').hexdigest()}\n"
        "transport: spi\nmtu: 1024\nips: {}\n"
    )
    (tmp_path / "fabricgate-index.yaml").write_text(
        "schema: fabricgate-index/v1\nname: test-ns/blink\nversion: 1.0.0\n"
        f"platforms:\n  - platform: pico-ice/nanopynq\n    digest: sha256:{'a' * 64}\n"
    )

    with pytest.raises(sdk_api.SDKError, match=r"artifacts\.metadata") as exc_info:
        sdk_api.push(tmp_path, registry="http://127.0.0.1:9/api/v1", token="unused")
    assert exc_info.value.code == ExitKind.INVALID


def test_push_board_override_refuses_a_nanopynq_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Promotion rewrites the manifest board but not the .npq, so it is refused before anything is sent."""
    import importlib

    platform_dir = tmp_path / "custom-gw1nr-9" / "nanopynq"
    platform_dir.mkdir(parents=True)
    (platform_dir / "base.fs").write_bytes(_NPQ_FS)
    npq = (
        '{"format": "nanopynq-design/1", "board": "custom-gw1nr-9", '
        f'"bitstream": {{"file": "base.fs", "sha256": "{hashlib.sha256(_NPQ_FS).hexdigest()}"}}}}'
    )
    (platform_dir / "base.npq").write_text(npq)
    (platform_dir / "manifest.yaml").write_text(
        "runtime: nanopynq\nboard: custom-gw1nr-9\ndesign_ref: test-ns/blink:1.0.0\n"
        f"artifacts:\n  bitstream: {{file: base.fs, sha256: {'a' * 64}}}\n"
        f"  metadata: {{file: base.npq, sha256: {'a' * 64}}}\n"
        "design_portability: axi-only\n"
    )
    (tmp_path / "fabricgate-index.yaml").write_text(
        "schema: fabricgate-index/v1\nname: test-ns/blink\nversion: 1.0.0\n"
        f"platforms:\n  - platform: custom-gw1nr-9/nanopynq\n    digest: sha256:{'a' * 64}\n"
    )
    push_module = importlib.import_module("fabricgate.sdk.designs.push")
    monkeypatch.setattr(push_module, "RegistryClient", lambda *_a, **_kw: pytest.fail("contacted the registry"))

    with pytest.raises(sdk_api.SDKError, match=r"Cannot promote custom-gw1nr-9/nanopynq: its \.npq names") as exc_info:
        sdk_api.push(tmp_path, token="unused", board_override="generic-gw1nr-9", registry="http://127.0.0.1:9/api/v1")
    assert exc_info.value.code == ExitKind.INVALID


_SIM_WASM = b"\x00asm\x01\x00\x00\x00"
_DEMO_IPYNB = b'{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}'


def _write_nanopynq_push_project(root: Path, *, simulation: bool = False, notebook: bool = False) -> None:
    """A tangnano9k/nanopynq project: base.fs and base.npq, plus optional simulation/notebook."""
    platform_dir = root / "tangnano9k" / "nanopynq"
    platform_dir.mkdir(parents=True)
    fs_sha = hashlib.sha256(_NPQ_FS).hexdigest()
    (platform_dir / "base.fs").write_bytes(_NPQ_FS)
    npq = json.dumps(
        {"format": "nanopynq-design/1", "board": "tangnano9k", "bitstream": {"file": "base.fs", "sha256": fs_sha}}
    ).encode()
    (platform_dir / "base.npq").write_bytes(npq)
    manifest = (
        "runtime: nanopynq\nboard: tangnano9k\ndesign_ref: test-ns/blink:1.0.0\n"
        f"artifacts:\n  bitstream: {{file: base.fs, sha256: {fs_sha}}}\n"
        f"  metadata: {{file: base.npq, sha256: {hashlib.sha256(npq).hexdigest()}}}\n"
    )
    if simulation:
        (platform_dir / "base.wasm").write_bytes(_SIM_WASM)
        manifest += f"simulation: {{file: base.wasm, sha256: {hashlib.sha256(_SIM_WASM).hexdigest()}}}\n"
    if notebook:
        (platform_dir / "demo.ipynb").write_bytes(_DEMO_IPYNB)
        manifest += f"notebook: {{file: demo.ipynb, sha256: {hashlib.sha256(_DEMO_IPYNB).hexdigest()}}}\n"
    (platform_dir / "manifest.yaml").write_text(manifest)
    (root / "fabricgate-index.yaml").write_text(
        "schema: fabricgate-index/v1\nname: test-ns/blink\nversion: 1.0.0\n"
        f"platforms:\n  - platform: tangnano9k/nanopynq\n    digest: sha256:{'a' * 64}\n"
    )


def _nanopynq_push_client(calls: list[tuple[str, list[str]]], stored: list[str] | None = None) -> type:
    """A push fake whose version detail lists *stored* (by default, every uploaded file); reads go to *calls*."""

    class _Client(_FakePushRegistryClient):
        def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
            names = stored if stored is not None else sorted({name for name, _sha, _size in self.uploaded})
            calls.append((f"{namespace}/{design}:{version}", names))
            return VersionDetailResponse.model_validate(
                {
                    "name": f"{namespace}/{design}",
                    "version": version,
                    "platforms": [
                        {
                            "platform": "tangnano9k/nanopynq",
                            "digest": f"sha256:{'a' * 64}",
                            "artifacts": [{"filename": name, "sha256": "b" * 64, "size": 1} for name in names],
                        }
                    ],
                    "published_at": datetime(2026, 1, 1, tzinfo=UTC),
                }
            )

    return _Client


def test_push_uploads_the_simulation_and_checks_that_the_registry_stored_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_nanopynq_push_project(tmp_path, simulation=True)
    calls: list[tuple[str, list[str]]] = []
    _patch_all_rc(monkeypatch, _nanopynq_push_client(calls))

    sdk_api.push(tmp_path, token="tok-test")

    assert calls == [("test-ns/blink:1.0.0", ["base.fs", "base.npq", "base.wasm"])]


def test_push_fails_when_the_registry_did_not_store_the_simulation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A registry that predates the field drops the file silently, and the version is published without it."""
    _write_nanopynq_push_project(tmp_path, simulation=True)
    _patch_all_rc(monkeypatch, _nanopynq_push_client([], stored=["base.fs", "base.npq"]))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok-test")
    message = str(exc_info.value)
    assert message.startswith("Published test-ns/blink:1.0.0, but the registry did not store base.wasm for")
    assert "fabricgate yank test-ns/blink:1.0.0" in message
    assert exc_info.value.code == ExitKind.INFRA


def test_push_says_the_version_is_published_when_the_check_cannot_read_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _Client(_nanopynq_push_client([])):
        def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
            raise NetworkError("Network error: ConnectError (registry.example.com): connection refused")

    _write_nanopynq_push_project(tmp_path, simulation=True)
    _patch_all_rc(monkeypatch, _Client)

    with pytest.raises(sdk_api.SDKError, match=r"^Published test-ns/blink:1\.0\.0, but could not check") as exc_info:
        sdk_api.push(tmp_path, token="tok-test")
    assert "connection refused" in str(exc_info.value)
    assert exc_info.value.code == ExitKind.INFRA


@pytest.mark.parametrize("null_simulation", [False, True])
def test_push_without_a_simulation_does_not_read_the_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, null_simulation: bool
) -> None:
    _write_nanopynq_push_project(tmp_path, simulation=False)
    if null_simulation:
        manifest_path = tmp_path / "tangnano9k" / "nanopynq" / "manifest.yaml"
        manifest_path.write_text(manifest_path.read_text() + "simulation: null\n")
    calls: list[tuple[str, list[str]]] = []
    _patch_all_rc(monkeypatch, _nanopynq_push_client(calls))

    sdk_api.push(tmp_path, token="tok-test")

    assert calls == []


def test_top_level_files_reads_only_the_manifest_parts() -> None:
    """A file named ``manifest`` gets parts whose names also end in ``:manifest``."""
    from fabricgate.sdk.designs.push import _top_level_files

    manifest = b"runtime: nanopynq\nsimulation: {file: base.wasm, sha256: " + b"c" * 64 + b"}\n"
    parts = {
        "index": b"simulation: {file: x.wasm}\n",
        "platform:tangnano9k/nanopynq:manifest": manifest,
        "platform:tangnano9k/nanopynq:artifact-url:manifest": b"https://example.com/simulation/manifest",
        "platform:tangnano9k/nanopynq:attestation:manifest": b"simulation",
    }
    assert _top_level_files(parts) == {"tangnano9k/nanopynq": ["base.wasm"]}


def test_pull_fetches_the_simulation_and_verify_checks_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _Client(_FakeNanopynqRegistryClient):
        def __init__(self, *_args, **_kwargs) -> None:
            super().__init__()
            sim = f"simulation:\n  file: base.wasm\n  sha256: {hashlib.sha256(_SIM_WASM).hexdigest()}\n"
            self.manifest_bytes += b"\n" + sim.encode()

        def download_artifact(self, *_args) -> bytes:
            return _SIM_WASM if _args[-1] == "base.wasm" else super().download_artifact(*_args)

    _patch_all_rc(monkeypatch, _Client)

    sdk_api.pull("test-ns/blink:1.0.0", platform="tangnano9k/nanopynq", output=tmp_path, cache_dir=tmp_path / "c")

    assert (tmp_path / "base.wasm").read_bytes() == _SIM_WASM
    result = sdk_api.verify(tmp_path, offline=True)
    assert sorted(item.file for item in result.artifacts) == ["base.fs", "base.npq", "base.wasm"]
    assert all(item.verified for item in result.artifacts)


def test_push_uploads_the_notebook_and_checks_that_the_registry_stored_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_nanopynq_push_project(tmp_path, notebook=True)
    calls: list[tuple[str, list[str]]] = []
    _patch_all_rc(monkeypatch, _nanopynq_push_client(calls))

    sdk_api.push(tmp_path, token="tok-test")

    assert calls == [("test-ns/blink:1.0.0", ["base.fs", "base.npq", "demo.ipynb"])]


def test_push_fails_when_the_registry_did_not_store_the_notebook(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A registry that predates the field drops the file silently, and the version is published without it."""
    _write_nanopynq_push_project(tmp_path, notebook=True)
    _patch_all_rc(monkeypatch, _nanopynq_push_client([], stored=["base.fs", "base.npq"]))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok-test")
    message = str(exc_info.value)
    assert message.startswith("Published test-ns/blink:1.0.0, but the registry did not store demo.ipynb for")
    assert "fabricgate yank test-ns/blink:1.0.0" in message
    assert exc_info.value.code == ExitKind.INFRA


def test_pull_fetches_the_notebook_and_verify_checks_it(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    class _Client(_FakeNanopynqRegistryClient):
        def __init__(self, *_args, **_kwargs) -> None:
            super().__init__()
            nb = f"notebook:\n  file: demo.ipynb\n  sha256: {hashlib.sha256(_DEMO_IPYNB).hexdigest()}\n"
            self.manifest_bytes += b"\n" + nb.encode()

        def download_artifact(self, *_args) -> bytes:
            return _DEMO_IPYNB if _args[-1] == "demo.ipynb" else super().download_artifact(*_args)

    _patch_all_rc(monkeypatch, _Client)

    sdk_api.pull("test-ns/blink:1.0.0", platform="tangnano9k/nanopynq", output=tmp_path, cache_dir=tmp_path / "c")

    assert (tmp_path / "demo.ipynb").read_bytes() == _DEMO_IPYNB
    result = sdk_api.verify(tmp_path, offline=True)
    assert sorted(item.file for item in result.artifacts) == ["base.fs", "base.npq", "demo.ipynb"]
    assert all(item.verified for item in result.artifacts)


# ---------------------------------------------------------------------------
# push — add platforms to a published version (add_platforms)
# ---------------------------------------------------------------------------

_LINUX_BIT = b"\x10\x11\x12"


def _write_two_platform_project(root: Path, *, placeholder_sha: bool = False) -> None:
    """``_write_push_project`` plus ``xc7z020/linux-fpgamgr``, whose only artifact is design.bit."""
    _write_push_project(root)
    platform_dir = root / "xc7z020" / "linux-fpgamgr"
    platform_dir.mkdir(parents=True)
    (platform_dir / "design.bit").write_bytes(_LINUX_BIT)
    bit_sha = "a" * 64 if placeholder_sha else hashlib.sha256(_LINUX_BIT).hexdigest()
    (platform_dir / "manifest.yaml").write_text(
        "schema: fabricgate-platform/v1\nruntime: linux-fpgamgr\nboard: xc7z020\ndesign_ref: test-ns/blink:1.0.0\n"
        f"artifacts:\n  bitstream:\n    file: design.bit\n    sha256: {bit_sha}\n"
    )
    index_path = root / "fabricgate-index.yaml"
    # The placeholder digest `fabricgate build` writes: push does not compare it with the manifest.
    index_path.write_text(
        index_path.read_text() + f"\n  - platform: xc7z020/linux-fpgamgr\n    digest: sha256:{'a' * 64}"
    )


def _no_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        _sdk_designs_push_mod, "RegistryClient", lambda *_a, **_kw: pytest.fail("contacted the registry")
    )


def test_push_add_platforms_sends_only_the_selected_platform(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import yaml

    _write_two_platform_project(tmp_path, placeholder_sha=True)
    client = _FakePushRegistryClient()
    _patch_all_rc(monkeypatch, lambda *_a, **_kw: client)

    result = sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/linux-fpgamgr"])

    assert [(board, runtime) for board, runtime, _files in client.added] == [("xc7z020", "linux-fpgamgr")]
    files = client.added[0][2]
    # The artifact went to storage directly, and there is no URL or attestation part.
    assert set(files) == {"manifest"}
    manifest = yaml.safe_load(files["manifest"])
    assert manifest["artifacts"]["bitstream"]["sha256"] == hashlib.sha256(_LINUX_BIT).hexdigest()
    assert client.published == 0
    assert [item["filename"] for item in client.upload_requests[0]] == ["design.bit"]
    assert result.platforms == ["xc7z020/linux-fpgamgr"]
    assert result.version == "1.0.0"


def test_push_add_platforms_ignores_unselected_platform_dirs(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    import shutil

    _write_two_platform_project(tmp_path)
    shutil.rmtree(tmp_path / "xc7z020" / "pynq")
    client = _FakePushRegistryClient()
    _patch_all_rc(monkeypatch, lambda *_a, **_kw: client)

    result = sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/linux-fpgamgr"])

    assert result.platforms == ["xc7z020/linux-fpgamgr"]
    assert len(client.added) == 1


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("\ufeff\ufeff# Blink\n".encode(), id="double-bom"),
        pytest.param("# Blink\n\nsafe\u202eexe\n".encode(), id="bidi-override"),
        pytest.param(b"\xff\xfe# Blink\n", id="invalid-utf8"),
        pytest.param(b"a" * (1024 * 1024 + 1), id="too-large"),
    ],
)
def test_push_add_platforms_ignores_invalid_readme_while_full_push_refuses_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, content: bytes
) -> None:
    _write_two_platform_project(tmp_path)
    (tmp_path / "README.md").write_bytes(content)

    # Full push still refuses the bad README before contacting the registry.
    _no_registry(monkeypatch)
    with pytest.raises(sdk_api.SDKError, match=r"README\.md") as exc_info:
        sdk_api.push(tmp_path, token="tok")
    assert exc_info.value.code == ExitKind.INVALID

    # Adding a platform skips reading and validating README.md.
    client = _FakePushRegistryClient()
    _patch_all_rc(monkeypatch, lambda *_a, **_kw: client)
    result = sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/linux-fpgamgr"])
    assert result.platforms == ["xc7z020/linux-fpgamgr"]
    assert len(client.added) == 1
    assert "readme" not in client.added[0][2]


def test_push_add_platforms_strips_the_prefix_from_url_and_attestation_parts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_two_platform_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "linux-fpgamgr" / "manifest.yaml"
    manifest_path.write_text(
        manifest_path.read_text()
        + "attestation:\n  bundle: cosign.bundle\n  transparency_log_url: https://rekor.sigstore.dev\n"
    )
    (manifest_path.parent / "cosign.bundle").write_bytes(b"bundle-bytes")
    client = _FakePushRegistryClient()
    _patch_all_rc(monkeypatch, lambda *_a, **_kw: client)

    sdk_api.push(
        tmp_path,
        token="tok",
        add_platforms=["xc7z020/linux-fpgamgr"],
        artifact_urls={"design.bit": "https://github.com/a/b/design.bit"},
    )

    files = client.added[0][2]
    assert set(files) == {"manifest", "artifact-url:design.bit", "attestation:cosign.bundle"}
    assert files["artifact-url:design.bit"] == b"https://github.com/a/b/design.bit"
    assert files["attestation:cosign.bundle"] == b"bundle-bytes"


def test_push_add_platforms_refuses_a_platform_not_in_the_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_two_platform_project(tmp_path)
    _no_registry(monkeypatch)

    with pytest.raises(sdk_api.SDKError, match="zcu104/pynq") as exc_info:
        sdk_api.push(tmp_path, token="tok", add_platforms=["zcu104/pynq"])
    assert exc_info.value.code == ExitKind.INVALID


def test_push_add_platforms_refuses_speed_grade(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """The Add Platform request carries no index, so the registry would drop the entry's speed_grade."""
    _write_two_platform_project(tmp_path)
    index_path = tmp_path / "fabricgate-index.yaml"
    index_path.write_text(index_path.read_text() + '\n    speed_grade: {min: "-1"}')
    _no_registry(monkeypatch)

    with pytest.raises(sdk_api.SDKError, match="speed_grade") as exc_info:
        sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/linux-fpgamgr"])
    assert exc_info.value.code == ExitKind.INVALID


@pytest.mark.parametrize(
    ("add_platforms", "board_override", "message"),
    [
        pytest.param([], None, "at least one", id="empty"),
        pytest.param(["xc7z020/pynq", "xc7z020/pynq"], None, "more than once", id="duplicate"),
        # A str is a Sequence[str] too: unchecked, it would be read one character at a time.
        pytest.param("xc7z020/pynq", None, "not a string", id="a-string"),
        pytest.param(["xc7z020/pynq"], "generic-xc7z020", "board_override", id="board-override"),
    ],
)
def test_push_add_platforms_rejects_empty_duplicate_and_board_override(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    add_platforms: list[str] | str,
    board_override: str | None,
    message: str,
) -> None:
    _write_two_platform_project(tmp_path)
    _no_registry(monkeypatch)

    with pytest.raises(sdk_api.SDKError, match=message) as exc_info:
        sdk_api.push(tmp_path, token="tok", add_platforms=add_platforms, board_override=board_override)
    assert exc_info.value.code == ExitKind.INVALID


def test_push_add_platforms_refuses_a_platform_listed_twice_in_the_index(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The index takes a platform once per shell, but the request carries one manifest per platform."""
    _write_push_project(tmp_path)
    index_path = tmp_path / "fabricgate-index.yaml"
    entry = index_path.read_text().split("platforms:\n", 1)[1]
    index_path.write_text(
        index_path.read_text()
        + f"\n{entry}\n    shell_dependency: {{name: test-ns/shell, version: '=1.0.0', sha256: {'b' * 64}}}"
    )
    _no_registry(monkeypatch)

    with pytest.raises(sdk_api.SDKError, match="listed more than once") as exc_info:
        sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/pynq"])
    assert exc_info.value.code == ExitKind.INVALID


def test_push_add_platforms_reports_what_was_added_before_a_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _Client(_FakePushRegistryClient):
        def add_platform(self, namespace, design, version, board_id, runtime, files):
            if self.added:
                error = ErrorResponse(error=ErrorDetail(code="PLATFORM_EXISTS", message="Platform already exists"))
                raise RegistryError(409, error)
            return super().add_platform(namespace, design, version, board_id, runtime, files)

    _write_two_platform_project(tmp_path)
    _patch_all_rc(monkeypatch, _Client)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok", add_platforms=["xc7z020/pynq", "xc7z020/linux-fpgamgr"])
    message = str(exc_info.value)
    assert "Added xc7z020/pynq" in message
    assert "xc7z020/linux-fpgamgr" in message
    assert exc_info.value.code == ExitKind.INVALID


def test_push_add_platforms_artifact_url_for_unselected_platform_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """design.hwh is only in xc7z020/pynq, which this push does not send."""
    _write_two_platform_project(tmp_path)
    _no_registry(monkeypatch)

    with pytest.raises(sdk_api.SDKError, match="not declared in any platform manifest") as exc_info:
        sdk_api.push(
            tmp_path,
            token="tok",
            add_platforms=["xc7z020/linux-fpgamgr"],
            artifact_urls={"design.hwh": "https://github.com/a/b/design.hwh"},
        )
    assert exc_info.value.code == ExitKind.INVALID


def test_push_add_platforms_top_level_file_not_stored(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A platform cannot be removed, so the message does not suggest yanking the whole version."""
    _write_nanopynq_push_project(tmp_path, simulation=True)
    _patch_all_rc(monkeypatch, _nanopynq_push_client([], stored=["base.fs", "base.npq"]))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.push(tmp_path, token="tok-test", add_platforms=["tangnano9k/nanopynq"])
    message = str(exc_info.value)
    assert message.startswith("Added platforms to test-ns/blink:1.0.0, but the registry did not store base.wasm for")
    assert "yank" not in message
    assert exc_info.value.code == ExitKind.INFRA
