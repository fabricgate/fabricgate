"""Tests for sdk_api.watch() — CLI-WATCH-001."""

from __future__ import annotations

import importlib
from datetime import UTC, datetime
from pathlib import Path

import pytest

from fabricgate.models.api.responses import DesignDetailResponse, VersionSummary
from fabricgate.sdk import api as sdk_api

# ``watch`` is shadowed by the same-named function re-exported on the ``designs``
# package, so resolve the real submodule object (the monkeypatch target) via importlib.
_sdk_watch_mod = importlib.import_module("fabricgate.sdk.designs.watch")


def _make_version_summary(
    version: str,
    platforms: list[str] | None = None,
    yanked: bool = False,
) -> VersionSummary:
    return VersionSummary(
        version=version,  # type: ignore[arg-type]
        platforms=platforms or ["xc7z020/pynq"],  # type: ignore[arg-type]
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
        yanked=yanked,
    )


def _make_design_detail(versions: list[VersionSummary]) -> DesignDetailResponse:
    return DesignDetailResponse(
        name="test-ns/blink",  # type: ignore[arg-type]
        versions=versions,
        created_at=datetime(2025, 1, 1, tzinfo=UTC),
    )


class _WatchFakeClient:
    """Fake RegistryClient that returns a configurable DesignDetailResponse."""

    _response: DesignDetailResponse | None = None

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def __enter__(self) -> _WatchFakeClient:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def get_design(self, namespace: str, design: str) -> DesignDetailResponse:
        assert namespace == "test-ns"
        assert design == "blink"
        assert _WatchFakeClient._response is not None
        return _WatchFakeClient._response


def _patch(monkeypatch: pytest.MonkeyPatch, client: type) -> None:
    monkeypatch.setattr(_sdk_watch_mod, "RegistryClient", client)


# ─────────────────────────────────────────────
# Existence check (no --since-version)
# ─────────────────────────────────────────────


def test_watch_no_since_version_returns_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail([_make_version_summary("1.2.0"), _make_version_summary("1.0.0")])
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(design_ref="test-ns/blink", registry="http://test")

    assert result.design_name == "test-ns/blink"
    assert result.new_version_found is False
    assert result.latest_version == "1.2.0"
    assert result.new_versions == []


# ─────────────────────────────────────────────
# --since-version: new version found
# ─────────────────────────────────────────────


def test_watch_new_version_found(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("2.0.0", platforms=["xc7z020/pynq"]),
            _make_version_summary("1.5.0", platforms=["xc7z020/pynq"]),
            _make_version_summary("1.0.0"),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(design_ref="test-ns/blink", since_version="1.0.0", registry="http://test")

    assert result.new_version_found is True
    assert result.latest_version == "2.0.0"
    assert "2.0.0" in result.new_versions
    assert "1.5.0" in result.new_versions


def test_watch_no_new_version(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail([_make_version_summary("1.0.0")])
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(design_ref="test-ns/blink", since_version="1.0.0", registry="http://test")

    assert result.new_version_found is False
    assert result.latest_version == "1.0.0"


# ─────────────────────────────────────────────
# Design not found → SDKError NOT_FOUND (CLI exit 1, ADR-008)
# ─────────────────────────────────────────────


def test_watch_design_not_found_raises_sdk_error(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse

    class _NotFoundClient(_WatchFakeClient):
        def get_design(self, namespace: str, design: str) -> DesignDetailResponse:  # type: ignore[override]
            raise RegistryError(
                404,
                ErrorResponse(error=ErrorDetail(code="NOT_FOUND", message="Design not found")),
            )

    _patch(monkeypatch, _NotFoundClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(design_ref="test-ns/blink", registry="http://test")

    assert exc_info.value.code == sdk_api.ExitKind.NOT_FOUND


# ─────────────────────────────────────────────
# --platform filter
# ─────────────────────────────────────────────


def test_watch_platform_filter_matches(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("2.0.0", platforms=["xc7z020/pynq", "xczu7ev/kv260"]),
            _make_version_summary("1.0.0", platforms=["xc7z020/pynq"]),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(
        design_ref="test-ns/blink",
        since_version="1.0.0",
        platform="xczu7ev/kv260",
        registry="http://test",
    )

    assert result.new_version_found is True
    assert result.latest_version == "2.0.0"


def test_watch_platform_filter_excludes_all(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("2.0.0", platforms=["xc7z020/pynq"]),
            _make_version_summary("1.0.0", platforms=["xc7z020/pynq"]),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(
        design_ref="test-ns/blink",
        since_version="1.0.0",
        platform="xczu7ev/kv260",
        registry="http://test",
    )

    assert result.new_version_found is False


# ─────────────────────────────────────────────
# --shell option
# ─────────────────────────────────────────────


def test_watch_shell_option_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail([_make_version_summary("3.0.0"), _make_version_summary("2.0.0")])
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(shell="test-ns/blink", since_version="2.0.0", registry="http://test")

    assert result.new_version_found is True
    assert result.latest_version == "3.0.0"


# ─────────────────────────────────────────────
# Mutual exclusion: design_ref AND shell
# ─────────────────────────────────────────────


def test_watch_both_ref_and_shell_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _WatchFakeClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(
            design_ref="test-ns/blink",
            shell="test-ns/blink",
            registry="http://test",
        )

    assert "mutually exclusive" in str(exc_info.value).lower()


def test_watch_neither_ref_nor_shell_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _WatchFakeClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(registry="http://test")

    assert "either" in str(exc_info.value).lower()


# ─────────────────────────────────────────────
# Yanked versions excluded
# ─────────────────────────────────────────────


def test_watch_yanked_versions_excluded(monkeypatch: pytest.MonkeyPatch) -> None:
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("2.0.0", yanked=True),
            _make_version_summary("1.0.0"),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(design_ref="test-ns/blink", since_version="1.0.0", registry="http://test")

    # 2.0.0 is yanked, should not count as new
    assert result.new_version_found is False


# ─────────────────────────────────────────────
# _parse_semver_tuple
# ─────────────────────────────────────────────


def test_parse_semver_tuple() -> None:
    from fabricgate.sdk.designs.watch import _parse_semver_tuple

    assert _parse_semver_tuple("1.0.0") == (1, 0, 0)
    assert _parse_semver_tuple("10.2.30") == (10, 2, 30)


# ─────────────────────────────────────────────
# Network error → exit_code 4
# ─────────────────────────────────────────────


def test_watch_network_error_exit_code_4(monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client.registry_client import NetworkError

    class _NetworkErrorClient(_WatchFakeClient):
        def get_design(self, namespace: str, design: str) -> DesignDetailResponse:  # type: ignore[override]
            raise NetworkError("Network error: Connection refused")

    _patch(monkeypatch, _NetworkErrorClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(design_ref="test-ns/blink", registry="http://test")

    assert exc_info.value.code == sdk_api.ExitKind.INFRA


def test_watch_client_setup_oserror_exit_code_4(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Building the HTTP client with an SSL_CERT_FILE that does not exist maps to INFRA."""
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(design_ref="test-ns/blink", registry="https://test")

    assert exc_info.value.code == sdk_api.ExitKind.INFRA


# ─────────────────────────────────────────────
# #70: latest is chosen by semver, not by response order
# ─────────────────────────────────────────────


@pytest.mark.parametrize("since_version", [None, "1.1.0"])
def test_watch_latest_ignores_the_response_order(monkeypatch: pytest.MonkeyPatch, since_version: str | None) -> None:
    """The API does not promise an order; ascending versions must still report 1.1.0 (#70)."""
    _WatchFakeClient._response = _make_design_detail(
        [_make_version_summary("1.0.0"), _make_version_summary("1.10.0", yanked=True), _make_version_summary("1.1.0")]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(design_ref="test-ns/blink", since_version=since_version, registry="http://test")

    assert result.new_version_found is False
    assert result.latest_version == "1.1.0"


@pytest.mark.parametrize("since_version", ["1.0.0-rc.1", "1.0", "v1.0.0"])
def test_watch_rejects_a_non_semver_since_version(monkeypatch: pytest.MonkeyPatch, since_version: str) -> None:
    """--since-version must be X.Y.Z like registry versions (spec §3.8b: invalid → exit 3)."""
    _WatchFakeClient._response = _make_design_detail([_make_version_summary("1.0.0")])
    _patch(monkeypatch, _WatchFakeClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(design_ref="test-ns/blink", since_version=since_version, registry="http://test")
    assert exc_info.value.code == sdk_api.ExitKind.INVALID


# ─────────────────────────────────────────────
# #205: ref and platform handling
# ─────────────────────────────────────────────


class _NoRequestClient(_WatchFakeClient):
    def get_design(self, namespace: str, design: str) -> DesignDetailResponse:
        raise AssertionError("an invalid argument must be refused before any request")


@pytest.mark.parametrize("option", ["design_ref", "shell"])
def test_watch_refuses_a_version_in_the_ref(monkeypatch: pytest.MonkeyPatch, option: str) -> None:
    """spec §3.8b: the ref is namespace/design; ':1.0.0' was silently dropped, so watch reported the wrong thing."""
    _patch(monkeypatch, _NoRequestClient)

    with pytest.raises(sdk_api.SDKError, match="--since-version") as exc_info:
        sdk_api.watch(**{option: "test-ns/blink:1.0.0"}, registry="http://test")
    assert exc_info.value.code == sdk_api.ExitKind.INVALID


def test_watch_refuses_an_empty_since_version(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch(monkeypatch, _NoRequestClient)

    with pytest.raises(sdk_api.SDKError) as exc_info:
        sdk_api.watch(design_ref="test-ns/blink", since_version="", registry="http://test")
    assert exc_info.value.code == sdk_api.ExitKind.INVALID


@pytest.mark.parametrize("since_version", [None, "1.0.0"])
def test_watch_latest_is_the_latest_for_the_platform(
    monkeypatch: pytest.MonkeyPatch, since_version: str | None
) -> None:
    """With --platform, 'latest' is the newest version that has the platform, not the newest overall."""
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("3.0.0", platforms=["xc7z020/pynq"]),
            _make_version_summary("1.0.0", platforms=["xczu7ev/kv260"]),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(
        design_ref="test-ns/blink", since_version=since_version, platform="xczu7ev/kv260", registry="http://test"
    )

    assert result.new_version_found is False
    assert result.latest_version == "1.0.0"


def test_watch_platform_falls_back_to_the_device_family(monkeypatch: pytest.MonkeyPatch) -> None:
    """Like pull: zcu104/pynq is served by generic-xczu7ev/pynq when there is no zcu104 build."""
    _WatchFakeClient._response = _make_design_detail(
        [
            _make_version_summary("2.0.0", platforms=["generic-xczu7ev/pynq"]),
            _make_version_summary("1.5.0", platforms=["generic-xczu7ev/linux-fpgamgr"]),
            _make_version_summary("1.0.0", platforms=["zcu104/pynq"]),
        ]
    )
    _patch(monkeypatch, _WatchFakeClient)

    result = sdk_api.watch(
        design_ref="test-ns/blink", since_version="1.0.0", platform="zcu104/pynq", registry="http://test"
    )

    assert result.new_version_found is True
    assert result.new_versions == ["2.0.0"]
    assert result.latest_version == "2.0.0"
