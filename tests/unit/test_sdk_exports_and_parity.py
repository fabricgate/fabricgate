"""Focused unit tests for SDK export parity, token forwarding, CLI --verbose, and PlatformManifestBase."""

from __future__ import annotations

import hashlib
import importlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from pydantic import ValidationError
from scripts.extract_schemas import build_schemas

import fabricgate.sdk as sdk
import fabricgate.sdk.api as sdk_api
from fabricgate.cli.main import main as cli_main
from fabricgate.models.api.responses import (
    ApiPlatformEntry,
    LicenseCheckResponse,
    VersionDetailResponse,
    VersionDiffResponse,
    VersionDiffSummary,
)
from fabricgate.models.platform_manifest import (
    LinuxFpgamgrManifest,
    NanopynqManifest,
    PlatformManifestBase,
    ProgrammerManifest,
    PynqManifest,
    parse_platform_manifest,
)

# ---------------------------------------------------------------------------
# 1. sdk/__init__.py exports & quota helper public API
# ---------------------------------------------------------------------------


def test_sdk_init_exports_match_sdk_api_public_surface() -> None:
    expected = set(sdk_api.__all__) - {"auth"}
    assert set(sdk.__all__) == expected
    for name in expected:
        assert getattr(sdk, name) is getattr(sdk_api, name)


def test_quota_command_does_not_import_private_sdk_helpers() -> None:
    quota_src = Path(__file__).resolve().parents[2] / "src" / "fabricgate" / "cli" / "commands" / "quota.py"
    text = quota_src.read_text(encoding="utf-8")
    assert "sdk._helpers" not in text
    assert "_quota_warning_message" not in text


# ---------------------------------------------------------------------------
# 2. token parameter on diff(), license_check(), verify()
# ---------------------------------------------------------------------------


def test_diff_forwards_token_to_registry_client(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, *, base_url: str, token: str | None = None) -> None:
            captured["base_url"] = base_url
            captured["token"] = token

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get_version_diff(
            self, namespace: str, design: str, version: str, base_version: str, platform: str | None
        ) -> VersionDiffResponse:
            return VersionDiffResponse(
                base=f"{namespace}/{design}:{base_version}",
                head=f"{namespace}/{design}:{version}",
                summary=VersionDiffSummary(),
                diff=[],
            )

    monkeypatch.setattr(importlib.import_module("fabricgate.sdk.designs.diff"), "RegistryClient", _FakeClient)

    result = sdk.diff(
        "acme/fft:2.0.0",
        base="1.0.0",
        registry="https://example.invalid/api/v1",
        token="fg_diff_token",
    )
    assert result.head == "acme/fft:2.0.0"
    assert captured == {"base_url": "https://example.invalid/api/v1", "token": "fg_diff_token"}


def test_license_check_forwards_token_to_registry_client(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeClient:
        def __init__(self, *, base_url: str, token: str | None = None) -> None:
            captured["base_url"] = base_url
            captured["token"] = token

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def license_check(
            self,
            namespace: str,
            design: str,
            version: str,
            tool: list[str] | None,
            edition: str | None,
        ) -> LicenseCheckResponse:
            return LicenseCheckResponse(
                design=f"{namespace}/{design}",
                version=version,
                tool_requirements=[],
                check=None,
                disclaimer="Informational only.",
            )

    monkeypatch.setattr("fabricgate.sdk.designs.license.RegistryClient", _FakeClient)

    result = sdk.license_check(
        "acme/fft:1.0.0",
        registry="https://example.invalid/api/v1",
        token="fg_lic_token",
    )
    assert result.design == "acme/fft"
    assert captured == {"base_url": "https://example.invalid/api/v1", "token": "fg_lic_token"}


def test_verify_forwards_token_to_registry_client(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    bitstream = b"fake-bitstream-bytes"
    bit_sha = hashlib.sha256(bitstream).hexdigest()
    (tmp_path / "design.bin").write_bytes(bitstream)
    manifest_text = (
        "schema: fabricgate-platform/v1\n"
        "runtime: programmer\n"
        "board: tangnano9k\n"
        "design_ref: acme/blink:1.0.0\n"
        "artifacts:\n"
        "  bitstream:\n"
        "    file: design.bin\n"
        f"    sha256: {bit_sha}\n"
    )
    manifest_bytes = manifest_text.encode("utf-8")
    (tmp_path / "manifest.yaml").write_bytes(manifest_bytes)
    manifest_digest = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"

    class _FakeClient:
        def __init__(self, *, base_url: str, token: str | None = None) -> None:
            captured["base_url"] = base_url
            captured["token"] = token

        def __enter__(self) -> _FakeClient:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def get_version(self, namespace: str, design: str, version: str) -> VersionDetailResponse:
            return VersionDetailResponse(
                name=f"{namespace}/{design}",
                version=version,
                summary="Blink",
                license="MIT",
                author="acme",
                repository=None,
                tags=[],
                platforms=[
                    ApiPlatformEntry(
                        platform="tangnano9k/programmer",
                        digest=manifest_digest,
                    )
                ],
                published_at=datetime(2026, 1, 1, tzinfo=UTC),
            )

    monkeypatch.setattr(importlib.import_module("fabricgate.sdk.designs.pull"), "RegistryClient", _FakeClient)

    result = sdk.verify(
        tmp_path,
        registry="https://example.invalid/api/v1",
        token="fg_verify_token",
    )
    assert result.manifest_verified is True
    assert captured == {"base_url": "https://example.invalid/api/v1", "token": "fg_verify_token"}


# ---------------------------------------------------------------------------
# 3. CLI --verbose logging wiring
# ---------------------------------------------------------------------------


def test_cli_verbose_enables_debug_logging_on_stderr_without_breaking_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fabricgate.models.cli import SearchResults

    def _stub_search(*_args: object, **_kwargs: object) -> SearchResults:
        logging.getLogger("fabricgate.test_probe").debug("probe-debug-line")
        return SearchResults([], total=0)

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _stub_search)

    runner = CliRunner()
    try:
        res_verbose = runner.invoke(cli_main, ["--verbose", "--json", "search"])
        assert res_verbose.exit_code == 0
        # stdout stays clean, valid JSON
        assert json.loads(res_verbose.stdout) == []
        # DEBUG log lands on stderr
        assert "probe-debug-line" in res_verbose.stderr
        assert logging.getLogger("fabricgate").level == logging.DEBUG
        # Third-party HTTP logger is not forced to DEBUG (prevents token leakage)
        assert logging.getLogger("httpcore2").level != logging.DEBUG

        # A subsequent non-verbose run resets the CLI verbose handler/level
        res_quiet = runner.invoke(cli_main, ["--json", "search"])
        assert res_quiet.exit_code == 0
        assert json.loads(res_quiet.stdout) == []
        assert "probe-debug-line" not in res_quiet.stderr
        assert logging.getLogger("fabricgate").level == logging.NOTSET
    finally:
        fg_logger = logging.getLogger("fabricgate")
        fg_logger.setLevel(logging.NOTSET)


# ---------------------------------------------------------------------------
# 4. PlatformManifestBase parity & wire schema stability
# ---------------------------------------------------------------------------


def test_all_runtime_manifests_inherit_from_platform_manifest_base() -> None:
    for cls in (PynqManifest, LinuxFpgamgrManifest, NanopynqManifest, ProgrammerManifest):
        assert issubclass(cls, PlatformManifestBase)


@pytest.mark.parametrize(
    ("yaml_text", "expected_cls"),
    [
        (
            "runtime: pynq\nboard: pynq-z2\ndesign_ref: acme/d:1.0.0\n"
            f"artifacts:\n  bitstream: {{file: a.bit, sha256: {'a' * 64}}}\n"
            f"  hwh: {{file: a.hwh, sha256: {'b' * 64}}}\n",
            PynqManifest,
        ),
        (
            "runtime: linux-fpgamgr\nboard: zcu104\ndesign_ref: acme/d:1.0.0\n"
            f"artifacts:\n  bitstream: {{file: a.bin, sha256: {'a' * 64}}}\n",
            LinuxFpgamgrManifest,
        ),
        (
            "runtime: nanopynq\nboard: tangnano9k\ndesign_ref: acme/d:1.0.0\n"
            f"artifacts:\n  bitstream: {{file: a.fs, sha256: {'a' * 64}}}\n"
            f"  metadata: {{file: a.npq, sha256: {'b' * 64}}}\n",
            NanopynqManifest,
        ),
        (
            "runtime: programmer\nboard: tangnano9k\ndesign_ref: acme/d:1.0.0\n"
            f"artifacts:\n  bitstream: {{file: a.fs, sha256: {'a' * 64}}}\n",
            ProgrammerManifest,
        ),
    ],
)
def test_parse_platform_manifest_discriminates_and_shares_base(
    yaml_text: str,
    expected_cls: type[PlatformManifestBase],
) -> None:
    manifest = parse_platform_manifest(yaml_text)
    assert isinstance(manifest, expected_cls)
    assert isinstance(manifest, PlatformManifestBase)


def test_platform_manifest_base_shared_validator_enforces_shell_dependency() -> None:
    bad_partial = (
        "runtime: programmer\n"
        "board: tangnano9k\n"
        "design_ref: acme/d:1.0.0\n"
        "bitstream_type: partial\n"
        f"artifacts:\n  bitstream: {{file: a.fs, sha256: {'a' * 64}}}\n"
    )
    with pytest.raises(ValidationError, match="shell_dependency is required"):
        parse_platform_manifest(bad_partial)


def test_platform_manifest_json_schema_is_byte_for_byte_identical_to_contract() -> None:
    schema_path = (
        Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schemas" / "platform-manifest.schema.json"
    )
    expected = schema_path.read_text(encoding="utf-8")
    generated = json.dumps(build_schemas()["platform-manifest.schema.json"], ensure_ascii=False, indent=2) + "\n"
    assert generated == expected
