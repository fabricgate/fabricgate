"""Unit tests for CLI commands."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from pathlib import Path

import httpx2
import pytest
import yaml
from click.testing import CliRunner

from fabricgate.cli.main import main
from fabricgate.client.registry_client import RegistryClient
from fabricgate.models.api.responses import (
    DesignSummary,
    LoginResponse,
    QuotaDesignsInfo,
    QuotaResponse,
    QuotaStorageInfo,
    QuotaVersionsInfo,
    VersionDiffField,
    VersionDiffPlatform,
    VersionDiffResponse,
    VersionDiffSummary,
)
from fabricgate.models.cli import (
    CacheEntry,
    Credentials,
    DeprecateResult,
    DesignInfo,
    DesignStatsInfo,
    LicenseCheckInfo,
    LicenseCheckToolReq,
    LicenseCheckVerdict,
    LoginResult,
    NamespaceStatsInfo,
    PullResult,
    PushResult,
    RemoteDesigns,
    SearchResult,
    SearchResults,
    StatsSeriesItem,
    StatsTopDesign,
    TokenCreateResult,
    TokenInfo,
    VerificationItem,
    VerificationResult,
    WatchResult,
    WebhookCreateResult,
    WebhookDeliveryItem,
    WebhookItem,
    WebhookTestResult,
    YankResult,
)
from fabricgate.models.design_index import PlatformEntry
from fabricgate.sdk import api as sdk_api


def test_search_json_output(monkeypatch) -> None:
    def _fake_search(*_args, **_kwargs):
        return SearchResults(
            [
                SearchResult(
                    name="test-ns/blink",
                    version="1.0.0",
                    summary="Blink demo",
                    platforms=["xc7z020/pynq"],
                )
            ],
            total=1,
        )

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _fake_search)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "search", "blink"])
    assert result.exit_code == 0
    assert '"name": "test-ns/blink"' in result.output


def test_search_text_output(monkeypatch) -> None:
    def _fake_search(*_args, **_kwargs):
        return SearchResults(
            [
                SearchResult(
                    name="test-ns/blink",
                    version="1.0.0",
                    summary="Blink demo",
                    platforms=["xc7z020/pynq", "xczu3eg/ultra96"],
                )
            ],
            total=1,
        )

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _fake_search)
    runner = CliRunner()
    result = runner.invoke(main, ["search", "blink"])
    assert result.exit_code == 0
    assert "test-ns/blink" in result.output
    assert "1.0.0" in result.output
    assert "xc7z020/pynq,xczu3eg/ultra96" in result.output
    assert "Blink demo" in result.output


@pytest.mark.parametrize("option", ["--device", "--device-family"])
def test_search_device_filter(monkeypatch, option: str) -> None:
    """--device is the documented name; --device-family still works for old scripts (#74)."""
    seen: dict[str, object] = {}

    def _fake_search(*_args, **kwargs):
        seen.update(kwargs)
        return SearchResults([], total=0)

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _fake_search)
    result = CliRunner().invoke(main, ["search", option, "xczu7ev"])
    assert result.exit_code == 0, result.output
    assert seen["device_family"] == "xczu7ev"


def test_search_help_shows_only_device() -> None:
    result = CliRunner().invoke(main, ["search", "--help"])
    assert "--device " in result.output
    assert "--device-family" not in result.output


def test_search_no_results(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", lambda *a, **k: SearchResults([], total=0))
    runner = CliRunner()
    result = runner.invoke(main, ["search", "nothing"])
    assert result.exit_code == 0
    assert "No designs found." in result.output


def test_search_sdk_error(monkeypatch) -> None:
    def _raise(*_args, **_kwargs) -> None:
        raise sdk_api.SDKError("connection refused", code=sdk_api.ExitKind.INFRA)

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["search", "blink"])
    assert result.exit_code == 4
    assert "connection refused" in result.output


def test_search_missing_ssl_cert_file_exit_code_4(monkeypatch, tmp_path) -> None:
    """An SSL_CERT_FILE that does not exist is a network error, not a traceback (#105)."""
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    runner = CliRunner()
    result = runner.invoke(main, ["--registry", "https://test", "search", "blink"])
    assert result.exit_code == 4
    assert "Network error" in result.output


def test_info_text_output(monkeypatch) -> None:
    def _fake_info(*_args, **_kwargs):
        return DesignInfo(
            name="test-ns/blink",
            version="1.0.0",
            summary="Blink demo",
            platforms=[
                PlatformEntry(
                    platform="xc7z020/pynq",
                    digest="sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", _fake_info)
    runner = CliRunner()
    result = runner.invoke(main, ["info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "Name:       test-ns/blink" in result.output


def _info_with_details() -> DesignInfo:
    from fabricgate.models.api.responses import ApiPlatformEntry, ArtifactInfo

    def _artifact(name: str) -> ArtifactInfo:
        return ArtifactInfo.model_validate({"filename": name, "sha256": "b" * 64, "size": 4})

    return DesignInfo(
        name="test-ns/blink",
        version="1.0.0",
        platforms=[
            ApiPlatformEntry(
                platform="zcu104/pynq",
                digest="sha256:" + "a" * 64,
                size=256 * 1024,
                speed_grade={"min": "-2", "tested": ["-2"]},
                artifacts=[_artifact("blink.bit"), _artifact("blink.hwh")],
            ),
            PlatformEntry(platform="myboard/linux-fpgamgr", digest="sha256:" + "c" * 64),
        ],
    )


def test_info_text_shows_platform_details(monkeypatch, tmp_path) -> None:
    """#165: spec §3.5 lists Board, Speed grade, Size and Artifacts per platform; absent values are left out."""
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "none.yaml")
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", tmp_path / "none.yaml")
    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", lambda *_a, **_k: _info_with_details())
    result = CliRunner().invoke(main, ["info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0, result.output
    assert result.output.endswith(
        "Platforms:\n"
        "  zcu104/pynq\n"
        "    Board:       zcu104  (Xilinx ZCU104 Evaluation Board)\n"
        "    Speed grade: min -2, tested [-2]\n"
        "    Size:        256 KB\n"
        "    Artifacts:   blink.bit, blink.hwh\n"
        "\n"
        "  myboard/linux-fpgamgr\n"
        "    Board:       myboard\n"
    )


# Far deeper than json (1000 on 3.11, 10000 on 3.12 and 3.13) and PyYAML (about 500 levels) recurse (#248).
# Keep YAML nesting separate from JSON's 100k depth (#310).
_TOO_DEEP = 100_000
_TOO_DEEP_YAML_DEPTH = 2_000
_TOO_DEEP_YAML = "x: " + "[" * _TOO_DEEP_YAML_DEPTH + "]" * _TOO_DEEP_YAML_DEPTH


@pytest.mark.parametrize(
    "custom_text",
    [
        "boards: [\n",
        pytest.param(_TOO_DEEP_YAML, id="nested-too-deeply"),
        # #257 refuses a family not in board ID form (#263).
        pytest.param(
            "version: fabricgate-boarddb/v1\nboards:\n"
            "  - {board_id: my-board, display_name: Mine, device_family: XC7Z020}\n",
            id="family",
        ),
    ],
)
def test_info_text_survives_an_unreadable_board_db(monkeypatch, tmp_path, caplog, custom_text: str) -> None:
    """The board name is only a label: a broken custom.yaml leaves it out instead of failing info, with one warning."""
    broken = tmp_path / "custom.yaml"
    broken.write_text(custom_text)
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "none.yaml")
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", broken)
    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", lambda *_a, **_k: _info_with_details())
    with caplog.at_level(logging.WARNING):
        result = CliRunner().invoke(main, ["info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0, result.output
    assert "    Board:       zcu104\n" in result.output
    [message] = caplog.messages
    assert message.startswith(f"The Board DB cannot be loaded, so none of its boards are used: {broken}: ")


def test_info_json_does_not_read_the_board_db(monkeypatch, tmp_path, caplog) -> None:
    """--json has no board names, so a broken custom.yaml changes nothing there: no warning, the same JSON (#263)."""
    broken = tmp_path / "custom.yaml"
    broken.write_text("boards: [\n")
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "none.yaml")
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", broken)
    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", lambda *_a, **_k: _info_with_details())
    with caplog.at_level(logging.WARNING):
        result = CliRunner().invoke(main, ["--json", "info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == _info_with_details().model_dump(mode="json")
    assert caplog.records == []


def test_verify_failure_uses_exit_code_3(monkeypatch, tmp_path: Path) -> None:
    def _fake_verify(*_args, **_kwargs):
        return VerificationResult(
            design_ref="test-ns/blink:1.0.0",
            platform="xc7z020/pynq",
            directory=str(tmp_path),
            artifacts=[VerificationItem(file="design.bit", sha256="deadbeef", verified=False)],
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    runner = CliRunner()
    result = runner.invoke(main, ["verify", str(tmp_path)])
    assert result.exit_code == 3


def test_help_shows_global_options_and_commands() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])

    assert result.exit_code == 0
    assert "--registry" in result.output
    assert "--platform" in result.output
    assert "--cache-dir" in result.output
    assert "--json" in result.output
    assert "pull" in result.output
    assert "push" in result.output
    assert "search" in result.output
    assert "verify" in result.output
    assert "info" in result.output
    assert "login" in result.output
    assert "logout" in result.output
    assert "stats" in result.output
    assert "quota" in result.output
    assert "deprecate" in result.output


def test_login_text_output(monkeypatch) -> None:
    def _fake_login(**_kwargs):
        return LoginResult(
            registry="https://registry.fabricgate.dev/api/v1",
            storage="OS keychain (registry.fabricgate.dev)",
        )

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    runner = CliRunner()
    result = runner.invoke(main, ["login"])
    assert result.exit_code == 0
    assert "Logged in" in result.output
    assert "OS keychain" in result.output


def test_login_json_output(monkeypatch) -> None:
    def _fake_login(**_kwargs):
        return LoginResult(
            registry="https://registry.fabricgate.dev/api/v1",
            storage="OS keychain (registry.fabricgate.dev)",
        )

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "login"])
    assert result.exit_code == 0
    assert '"registry":' in result.output
    assert '"storage":' in result.output


def test_login_with_registry_option(monkeypatch) -> None:
    captured_kwargs: dict = {}

    def _fake_login(**kwargs):
        captured_kwargs.update(kwargs)
        return LoginResult(
            registry=kwargs.get("registry", "https://example.com/api/v1"),
            storage="file",
        )

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    runner = CliRunner()
    result = runner.invoke(main, ["login", "--registry", "https://custom.example.com/api/v1"])
    assert result.exit_code == 0
    assert captured_kwargs["registry"] == "https://custom.example.com/api/v1"


def test_login_sdk_error(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_login(**_kwargs):
        raise SDKError("connection refused")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    runner = CliRunner()
    result = runner.invoke(main, ["login"])
    assert result.exit_code == 1


def test_registry_help_says_the_api_prefix_is_required() -> None:
    """--registry needs /api/v1, and the help of both options says so (#148)."""
    runner = CliRunner()
    for args in (["--help"], ["login", "--help"], ["logout", "--help"]):
        result = runner.invoke(main, args)
        assert result.exit_code == 0
        assert "including /api/v1" in " ".join(result.output.split())


@pytest.mark.parametrize(("kind", "code"), [("INVALID", 3), ("INFRA", 4), ("PERMISSION", 2)])
def test_login_sdk_error_maps_the_kind(monkeypatch, kind: str, code: int) -> None:
    """login exits with the code of the SDK failure kind, like every other command (#66)."""
    from fabricgate.sdk.api import ExitKind, SDKError

    def _fake_login(**_kwargs):
        raise SDKError("device code expired", code=ExitKind[kind])

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, ["login"])
    assert result.exit_code == code


# ---------------------------------------------------------------------------
# logout
# ---------------------------------------------------------------------------


@pytest.fixture
def credential_store(monkeypatch, tmp_path: Path) -> tuple[dict[str, str], Path]:
    """A fake keychain and a credentials file under tmp_path, so logout never touches the real ones."""
    import keyring

    import fabricgate.client.auth as auth_module

    keychain: dict[str, str] = {}
    monkeypatch.setattr(keyring, "get_password", lambda _svc, user: keychain.get(user))
    monkeypatch.setattr(keyring, "delete_password", lambda _svc, user: keychain.pop(user))
    cred_file = tmp_path / "credentials.json"
    monkeypatch.setattr(auth_module, "_DEFAULT_CRED_PATH", cred_file)

    def _no_request(*_args, **_kwargs):
        raise AssertionError("no request may reach a registry: answer it with _answer_revoke")

    monkeypatch.setattr(RegistryClient, "__init__", _no_request)
    return keychain, cred_file


def _stored(registry: str) -> dict[str, object]:
    return Credentials(
        registry=registry, token="tok-saved", expires_at=datetime(2030, 1, 1, tzinfo=UTC), scopes=[]
    ).model_dump(mode="json")


def test_logout_removes_a_plain_http_login_from_the_file(credential_store) -> None:
    """#235: the login that #223 now refuses to send can be removed, and other registries keep theirs."""
    _keychain, cred_file = credential_store
    reg = "http://registry.invalid/api/v1"
    cred_file.write_text(json.dumps({reg: _stored(reg), "https://other.example.com/api/v1": _stored("x")}))

    result = CliRunner().invoke(main, ["--registry", reg, "logout"])

    assert result.exit_code == 0, result.output
    assert reg in result.output
    assert "~/.fabricgate/credentials.json" in result.output
    assert list(json.loads(cred_file.read_text())) == ["https://other.example.com/api/v1"]


def test_logout_option_removes_the_keychain_login_saved_without_the_trailing_slash(credential_store) -> None:
    keychain, cred_file = credential_store
    keychain["https://r.example.com/api/v1"] = "saved"

    result = CliRunner().invoke(main, ["logout", "--registry", "https://r.example.com/api/v1/"])

    assert result.exit_code == 0, result.output
    assert "OS keychain" in result.output
    assert "credentials.json" not in result.output
    assert keychain == {}
    assert not cred_file.exists()


def test_logout_without_saved_credentials_succeeds(credential_store) -> None:
    result = CliRunner().invoke(main, ["--registry", "https://r.example.com/api/v1", "logout"])
    assert result.exit_code == 0, result.output
    assert "No saved credentials" in result.output
    assert "https://r.example.com/api/v1" in result.output


def test_logout_json_output(credential_store) -> None:
    keychain, cred_file = credential_store
    reg = "https://r.example.com/api/v1"
    keychain[reg] = "saved"
    cred_file.write_text(json.dumps({reg: _stored(reg)}))

    result = CliRunner().invoke(main, ["--json", "--registry", reg, "logout"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == {"registry": reg, "removed_from": ["keyring", "file"]}


@pytest.mark.parametrize(
    ("contents", "code", "message"),
    [
        ("{bad", 3, "Fix or delete ~/.fabricgate/credentials.json"),
        # pydantic's message would quote the entry, token included.
        ('{"https://other.example.com/api/v1": {"token": "tok-SECRET"}}', 3, "Fix or delete"),
        (None, 4, "Cannot remove the saved credentials"),
    ],
)
def test_logout_reports_a_credentials_file_it_cannot_update(
    credential_store, contents: str | None, code: int, message: str
) -> None:
    _keychain, cred_file = credential_store
    if contents is None:
        cred_file.mkdir()  # reading a directory is an OSError
    else:
        cred_file.write_text(contents)

    result = CliRunner().invoke(main, ["--registry", "https://r.example.com/api/v1", "logout"])

    assert result.exit_code == code
    assert message in result.output
    assert "tok-SECRET" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize(
    ("failing", "error"),
    [("delete_password", "PasswordDeleteError"), ("get_password", "KeyringLocked"), ("get_password", "KeyringError")],
)
def test_logout_reports_a_keychain_entry_it_could_not_remove(
    monkeypatch, credential_store, failing: str, error: str
) -> None:
    """#235: a delete that fails, or a keychain it cannot read, must not turn into "No saved credentials"."""
    import keyring
    import keyring.errors

    keychain, cred_file = credential_store
    reg = "https://r.example.com/api/v1"
    keychain[reg] = "saved"
    cred_file.write_text(json.dumps({reg: _stored(reg)}))

    def _fail(_svc, _user):
        raise getattr(keyring.errors, error)("locked")

    monkeypatch.setattr(keyring, failing, _fail)
    result = CliRunner().invoke(main, ["--registry", reg, "logout"])

    assert result.exit_code == 4
    assert "keychain" in result.output
    assert "No saved credentials" not in result.output
    # What it did remove is still reported.
    assert "credentials.json was removed" in " ".join(result.output.split())
    assert json.loads(cred_file.read_text()) == {}


# logout revokes the saved refresh token (#294), best effort.
_REFRESH = "rt_HEAD" + "x" * 24 + "TAIL9"  # made up; neither end may reach the terminal or a log
_REVOKE_REGISTRY = "http://127.0.0.1:9/api/v1"  # loopback, so plain http is allowed; nothing leaves the machine
_REAL_CLIENT_INIT = RegistryClient.__init__  # credential_store replaces it


def _saved(registry: str, refresh_token: str | None = _REFRESH) -> str:
    return Credentials(
        registry=registry,
        token="tok-saved",
        expires_at=datetime(2030, 1, 1, tzinfo=UTC),
        scopes=[],
        refresh_token=refresh_token,
    ).model_dump_json()


def _answer_revoke(monkeypatch, handler) -> list[httpx2.Request]:
    """Send logout's requests to *handler* through the real RegistryClient; return the requests sent."""
    import fabricgate.cli.commands.logout as logout_module

    sent: list[httpx2.Request] = []

    def _record(request: httpx2.Request) -> httpx2.Response:
        sent.append(request)
        return handler(request)

    class _Client(RegistryClient):
        def __init__(self, base_url: str, **kwargs) -> None:
            assert kwargs == {"credentials": True}  # no token, and plain http to another host is refused
            _REAL_CLIENT_INIT(self, base_url=base_url, **kwargs)
            self._client.close()
            self._client = httpx2.Client(base_url=base_url, transport=httpx2.MockTransport(_record))

    monkeypatch.setattr(logout_module, "RegistryClient", _Client)
    return sent


def _assert_no_refresh_token(*texts: str) -> None:
    for text in texts:  # in any letter case: the client upper-cases a broker's "error"
        assert _REFRESH[:7].lower() not in text.lower()
        assert _REFRESH[-5:].lower() not in text.lower()


def test_logout_revokes_the_saved_refresh_token(monkeypatch, credential_store) -> None:
    """The saved refresh token is revoked, not FABRICGATE_TOKEN, and without authentication."""
    keychain, _cred_file = credential_store
    keychain[_REVOKE_REGISTRY] = _saved(_REVOKE_REGISTRY)
    sent = _answer_revoke(monkeypatch, lambda _request: httpx2.Response(200, json={}))

    result = CliRunner().invoke(
        main, ["--registry", _REVOKE_REGISTRY, "logout"], env={"FABRICGATE_TOKEN": "tok-from-env"}
    )

    assert result.exit_code == 0, result.output
    assert keychain == {}
    assert "Revoked the refresh token at the registry." in result.stdout
    assert result.stderr == ""
    (request,) = sent
    assert (request.method, request.url.path) == ("POST", "/api/v1/oauth/revoke")
    assert json.loads(request.content) == {"token": _REFRESH, "token_type_hint": "refresh_token"}
    assert "authorization" not in request.headers
    _assert_no_refresh_token(result.output)


def test_logout_without_a_refresh_token_sends_nothing(monkeypatch, credential_store) -> None:
    keychain, _cred_file = credential_store
    keychain[_REVOKE_REGISTRY] = _saved(_REVOKE_REGISTRY, refresh_token=None)
    sent = _answer_revoke(monkeypatch, lambda _request: httpx2.Response(200, json={}))

    result = CliRunner().invoke(main, ["--registry", _REVOKE_REGISTRY, "logout"])

    assert result.exit_code == 0, result.output
    assert keychain == {}
    assert sent == []
    assert "Revoked" not in result.output
    assert result.stderr == ""


def _connect_error(request: httpx2.Request) -> httpx2.Response:
    raise httpx2.ConnectError("connection refused", request=request)


_SAID = "server-said"  # in every text the server writes; none of it may be shown


@pytest.mark.parametrize(
    ("handler", "shown"),
    [
        (_connect_error, "(Network error: ConnectError (127.0.0.1)"),
        (
            lambda _r: httpx2.Response(
                503, json={"error": {"code": "AUTH_PROVIDER_UNAVAILABLE", "message": f"{_SAID} {_REFRESH}"}}
            ),
            "(HTTP 503 AUTH_PROVIDER_UNAVAILABLE)",
        ),
        # The broker's own bodies, passed through. The client upper-cases "error" into the code.
        (
            lambda _r: httpx2.Response(500, json={"error": "server_error", "error_description": f"{_SAID} {_REFRESH}"}),
            "(HTTP 500 SERVER_ERROR)",
        ),
        # Only codes the client knows are shown: these look like codes, but are the token or a part of it.
        (lambda _r: httpx2.Response(400, json={"error": _REFRESH}), "(HTTP 400)"),
        (lambda _r: httpx2.Response(400, json={"error": {"code": _REFRESH[:20].upper(), "message": ""}}), "(HTTP 400)"),
        (lambda _r: httpx2.Response(400, json={"error": f"{_SAID}: bad request"}), "(HTTP 400)"),
        (lambda _r: httpx2.Response(502, content=f"<html>{_SAID}</html>".encode()), "(HTTP 502)"),
        (
            lambda _r: httpx2.Response(302, headers={"Location": f"https://{_SAID}.example.com/?t={_REFRESH}"}),
            "(an unexpected response from the registry, such as a redirect)",
        ),
        # RFC 7009 §2.2: 200 confirms the revocation, another 2xx does not.
        (
            lambda _r: httpx2.Response(204, headers={"Content-Type": _SAID}),
            "(an unexpected response from the registry, such as a redirect)",
        ),
    ],
    ids=[
        "network-error",
        "registry-503",
        "broker-500",
        "token-as-code",
        "part-of-token-as-code",
        "not-a-code",
        "proxy-502",
        "redirect",
        "204",
    ],
)
def test_logout_removes_the_login_when_revoking_fails(
    monkeypatch, caplog, credential_store, handler, shown: str
) -> None:
    """Revoking is best effort: a warning, and the saved credentials are removed anyway (exit 0)."""
    keychain, cred_file = credential_store
    keychain[_REVOKE_REGISTRY] = _saved(_REVOKE_REGISTRY)
    cred_file.write_text(json.dumps({_REVOKE_REGISTRY: json.loads(_saved(_REVOKE_REGISTRY))}))
    sent = _answer_revoke(monkeypatch, handler)
    caplog.set_level(logging.DEBUG)

    result = CliRunner().invoke(main, ["--verbose", "--registry", _REVOKE_REGISTRY, "logout"])

    assert result.exit_code == 0, result.output
    assert keychain == {}
    assert json.loads(cred_file.read_text()) == {}
    assert len(sent) == 1
    assert "Logged out of" in result.stdout
    assert "⚠ Warning: the registry did not confirm that the refresh token was revoked" in result.stderr
    assert shown in result.stderr
    logged = (caplog.text, repr([record.args for record in caplog.records]))
    _assert_no_refresh_token(result.output, *logged)
    assert all(_SAID not in text.lower() for text in (result.output, *logged))


def test_logout_does_not_send_the_refresh_token_over_plain_http(monkeypatch, credential_store) -> None:
    """#235's plain-http login is still removed, but its refresh token is not sent (#223)."""
    _keychain, cred_file = credential_store
    reg = "http://registry.invalid/api/v1"
    cred_file.write_text(json.dumps({reg: json.loads(_saved(reg))}))
    sent = _answer_revoke(monkeypatch, lambda _request: httpx2.Response(200, json={}))

    result = CliRunner().invoke(main, ["--registry", reg, "logout"])

    assert result.exit_code == 0, result.output
    assert sent == []
    assert json.loads(cred_file.read_text()) == {}
    assert "Refusing to send credentials over plain http" in result.stderr
    _assert_no_refresh_token(result.output)


def test_logout_revokes_the_refresh_token_also_when_the_removal_fails(monkeypatch, credential_store) -> None:
    """The keychain cannot be read (exit 4), but the file entry it removed held the only copy of the token."""
    import keyring
    import keyring.errors

    _keychain, cred_file = credential_store
    cred_file.write_text(json.dumps({_REVOKE_REGISTRY: json.loads(_saved(_REVOKE_REGISTRY))}))

    def _locked(_svc, _user):
        raise keyring.errors.KeyringLocked("locked")

    monkeypatch.setattr(keyring, "get_password", _locked)
    sent = _answer_revoke(monkeypatch, lambda _request: httpx2.Response(200, json={}))

    result = CliRunner().invoke(main, ["--registry", _REVOKE_REGISTRY, "logout"])

    assert result.exit_code == 4
    assert "keychain" in result.stderr
    assert json.loads(cred_file.read_text()) == {}
    assert len(sent) == 1


def test_logout_reports_the_removal_when_the_client_cannot_be_built(monkeypatch, credential_store) -> None:
    """Not only RegistryError: httpx2 refuses a proxy scheme it does not know with a ValueError."""
    keychain, _cred_file = credential_store
    keychain[_REVOKE_REGISTRY] = _saved(_REVOKE_REGISTRY)
    sent = _answer_revoke(monkeypatch, lambda _request: httpx2.Response(200, json={}))

    # Clear all proxy variables (upper and lower case) via monkeypatch rather than passing both
    # cases to CliRunner(env=...): on Windows os.environ is case-insensitive, so Click's env
    # restoration would save the newly written value as the "old" value and leak ALL_PROXY to
    # subsequent tests.
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setenv("ALL_PROXY", "socks://127.0.0.1:1/")

    result = CliRunner().invoke(main, ["--json", "--registry", _REVOKE_REGISTRY, "logout"])

    assert result.exit_code == 0, result.output
    assert sent == []
    assert keychain == {}
    assert json.loads(result.stdout) == {"registry": _REVOKE_REGISTRY, "removed_from": ["keyring"]}
    assert "⚠ Warning" in result.stderr
    assert "proxy" in result.stderr


def test_logout_json_stays_on_stdout_when_revoking_fails(monkeypatch, credential_store) -> None:
    keychain, _cred_file = credential_store
    keychain[_REVOKE_REGISTRY] = _saved(_REVOKE_REGISTRY)
    _answer_revoke(monkeypatch, _connect_error)

    result = CliRunner().invoke(main, ["--json", "--registry", _REVOKE_REGISTRY, "logout"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"registry": _REVOKE_REGISTRY, "removed_from": ["keyring"]}
    assert "⚠ Warning" in result.stderr


# A made-up token: no part of it may reach the terminal (GHSA-2h78-j6cq-3mh7).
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
    "nested-too-deeply": (
        json.dumps({_LEAK_REGISTRY: {**_LEAK_ENTRY, "token": _LEAK_TOKEN}})[:-2]
        + ', "x": '
        + "[" * _TOO_DEEP
        + "]" * _TOO_DEEP
        + "}}"
    ).encode(),
}
_STORE_COMMANDS = {
    "token list": ["token", "list"],
    "webhook list": ["webhook", "list", "--namespace", "alice"],
    "yank": ["yank", "alice/blink:1.0.0"],
    "quota": ["quota"],
    "list --remote": ["list", "--remote"],
    "login": ["login"],
    "logout": ["logout"],
}


class _ApprovingLoginClient:
    """A registry that approves the device login at once, so login goes on to save the token."""

    def __init__(self, *_args, **_kwargs) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_args) -> None:
        return None

    def device_authorization(self) -> dict[str, str]:
        return {"device_code": "dev", "user_code": "ABCD-EFGH", "verification_uri": "https://example.com/device"}

    def token_exchange(self, **_kwargs) -> LoginResponse:
        return LoginResponse(token="tok-new", expires_at=datetime(2030, 1, 1, tzinfo=UTC), scopes=[])


@pytest.mark.parametrize("command", list(_STORE_COMMANDS))
@pytest.mark.parametrize("shape", list(_DAMAGED_CREDENTIALS))
def test_commands_do_not_print_the_token_from_a_damaged_credentials_file(
    monkeypatch, credential_store, shape: str, command: str
) -> None:
    import fabricgate.client.auth as auth_module
    import fabricgate.sdk.auth as sdk_auth_module

    _keychain, cred_file = credential_store
    cred_file.write_bytes(_DAMAGED_CREDENTIALS[shape])
    monkeypatch.delenv("FABRICGATE_TOKEN", raising=False)
    monkeypatch.setattr(auth_module, "_try_keyring_save", lambda _cred: False)  # login must not reach a real keychain
    monkeypatch.setattr(sdk_auth_module, "RegistryClient", _ApprovingLoginClient)
    monkeypatch.setattr(sdk_auth_module.time, "sleep", lambda _seconds: None)

    result = CliRunner().invoke(main, ["--registry", _LEAK_REGISTRY, *_STORE_COMMANDS[command]])

    assert result.exit_code == 3, result.output
    assert "credentials.json" in result.output
    assert _LEAK_TOKEN[:8] not in result.output
    assert _LEAK_TOKEN[-5:] not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert cred_file.read_bytes() == _DAMAGED_CREDENTIALS[shape]


# ---------------------------------------------------------------------------
# push
# ---------------------------------------------------------------------------

_PUSH_RESULT = PushResult(
    name="test-ns/blink",
    version="1.0.0",
    platforms=["xc7z020/pynq", "xc7z020/linux-fpgamgr"],
    published_at=datetime(2026, 1, 1, tzinfo=UTC),
)


def test_push_text_output(monkeypatch, tmp_path) -> None:
    def _fake_push(*_args, **_kwargs):
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 0
    assert "Published: test-ns/blink:1.0.0 (2 platforms)" in result.output


def test_push_warning_output(monkeypatch, tmp_path) -> None:
    def _fake_push(*_args, **_kwargs):
        payload = _PUSH_RESULT.model_dump()
        payload["quota_warning"] = "Approaching quota limit"
        return PushResult(**payload)

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 0
    assert "⚠" in result.stderr
    assert "Approaching quota limit" in result.stderr


def test_push_json_output(monkeypatch, tmp_path) -> None:
    def _fake_push(*_args, **_kwargs):
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "push", str(tmp_path)])
    assert result.exit_code == 0
    assert '"name": "test-ns/blink"' in result.output
    assert '"platforms"' in result.output


def test_push_with_namespace_option(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--namespace", "custom-ns"])
    assert result.exit_code == 0
    assert captured_kwargs["namespace"] == "custom-ns"


def test_push_sdk_error(monkeypatch, tmp_path) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_push(*_args, **_kwargs):
        raise SDKError("Digest mismatch for design.bit", code=sdk_api.ExitKind.INVALID)

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 3


def test_push_cmd_shows_sha_warning(monkeypatch, tmp_path) -> None:
    """sha_warning in PushResult causes '⚠ Warning:' to appear in stderr."""

    def _fake_push(*_args, **_kwargs):
        payload = _PUSH_RESULT.model_dump()
        payload["sha_warning"] = (
            "Index digest for xc7z020/pynq does not match xc7z020/pynq/manifest.yaml; push sends the manifest's digest"
        )
        return PushResult(**payload)

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 0
    assert "⚠ Warning:" in result.stderr


def test_push_cmd_skip_sha_check_flag(monkeypatch, tmp_path) -> None:
    """--skip-sha-check flag is forwarded to sdk_api.push as skip_sha_check=True."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--skip-sha-check"])
    assert result.exit_code == 0
    assert captured_kwargs.get("skip_sha_check") is True


# ---------------------------------------------------------------------------
# push — board promotion (CLI-PUSH-002)
# ---------------------------------------------------------------------------

from fabricgate.cli.commands.push import _PlatformInfo  # noqa: E402

_CUSTOM_AXI_INFO = _PlatformInfo(
    board_id="custom-xczu7ev",
    runtime="pynq",
    device_family="xczu7ev",
    design_portability="axi-only",
)
_CUSTOM_BOARD_SPECIFIC_INFO = _PlatformInfo(
    board_id="custom-xczu7ev",
    runtime="pynq",
    device_family="xczu7ev",
    design_portability="board-specific",
)
_REGULAR_INFO = _PlatformInfo(
    board_id="zcu104",
    runtime="pynq",
    device_family="xczu7ev",
    design_portability="axi-only",
)


def test_push_custom_axi_yes_flag(monkeypatch, tmp_path) -> None:
    """--yes promotes axi-only custom design to generic-*."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_AXI_INFO])

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 0
    assert "Pushed as generic-xczu7ev/pynq" in result.output
    assert captured_kwargs.get("board_override") == "generic-xczu7ev"


def test_push_custom_axi_tty_prompt_yes(monkeypatch, tmp_path) -> None:
    """TTY + y input → promotion accepted."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_AXI_INFO])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: True)

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)], input="y\n")

    assert result.exit_code == 0
    assert "Pushed as generic-xczu7ev/pynq" in result.output
    assert captured_kwargs.get("board_override") == "generic-xczu7ev"


def test_push_custom_axi_tty_prompt_no(monkeypatch, tmp_path) -> None:
    """TTY + N input → normal push (no promotion)."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_AXI_INFO])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: True)

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)], input="N\n")

    assert result.exit_code == 0
    assert "Published:" in result.output
    assert captured_kwargs.get("board_override") is None


def test_push_custom_axi_non_tty_auto_n(monkeypatch, tmp_path) -> None:
    """Non-TTY → info message shown, push proceeds without promotion."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_AXI_INFO])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: False)

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])

    assert result.exit_code == 0
    assert "Info:" in result.output
    assert "generic-xczu7ev/pynq" in result.output
    assert captured_kwargs.get("board_override") is None


def test_push_json_stdout_stays_json_when_promotion_is_suggested(monkeypatch, tmp_path) -> None:
    """Non-TTY: the promotion hint goes to stderr so --json stdout parses (#68)."""
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_kw: _PUSH_RESULT)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_AXI_INFO])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: False)

    result = CliRunner().invoke(main, ["--json", "push", str(tmp_path)])

    assert result.exit_code == 0
    assert json.loads(result.stdout)["name"] == _PUSH_RESULT.name
    assert "Info:" in result.stderr


def test_push_yes_flag_board_specific_error(monkeypatch, tmp_path) -> None:
    """--yes + board-specific design → error, no SDK call."""
    push_called = False

    def _fake_push(*_args, **_kwargs):
        nonlocal push_called
        push_called = True
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr(
        "fabricgate.cli.commands.push._detect_platforms",
        lambda _: [_CUSTOM_BOARD_SPECIFIC_INFO],
    )

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert "--yes requires axi-only design" in result.output + result.stderr_bytes.decode()
    assert not push_called


def test_push_non_custom_board_no_prompt(monkeypatch, tmp_path) -> None:
    """Regular board (not custom-*) → no promotion logic, normal push."""
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_REGULAR_INFO])

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])

    assert result.exit_code == 0
    assert "Published:" in result.output
    assert captured_kwargs.get("board_override") is None


def test_push_custom_axi_no_device_family_fallback(monkeypatch, tmp_path) -> None:
    """When device_family is None, fall back to board_id suffix."""
    captured_kwargs: dict = {}
    no_family_info = _PlatformInfo(
        board_id="custom-xczu7ev", runtime="pynq", device_family=None, design_portability="axi-only"
    )

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [no_family_info])

    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 0
    assert "Pushed as generic-xczu7ev/pynq" in result.output
    assert captured_kwargs.get("board_override") == "generic-xczu7ev"


def test_push_family_fallback_drops_the_package(monkeypatch, tmp_path) -> None:
    """custom-{device_family}-{package} → generic-{device_family}, without the package (#64)."""
    captured_kwargs: dict = {}
    info = _PlatformInfo(
        board_id="custom-xczu7ev-ffvc1156", runtime="pynq", device_family=None, design_portability="axi-only"
    )
    monkeypatch.setattr(
        "fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **kw: captured_kwargs.update(kw) or _PUSH_RESULT
    )
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [info])

    result = CliRunner().invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 0, result.output
    assert captured_kwargs.get("board_override") == "generic-xczu7ev"


def test_push_promotes_when_a_later_platform_is_custom_axi(monkeypatch, tmp_path) -> None:
    """Every platform is looked at, not only the first one (#64)."""
    captured_kwargs: dict = {}
    zcu104_board_specific = _PlatformInfo(
        board_id="zcu104", runtime="pynq", device_family="xczu7ev", design_portability="board-specific"
    )
    monkeypatch.setattr(
        "fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **kw: captured_kwargs.update(kw) or _PUSH_RESULT
    )
    monkeypatch.setattr(
        "fabricgate.cli.commands.push._detect_platforms", lambda _: [zcu104_board_specific, _CUSTOM_AXI_INFO]
    )

    result = CliRunner().invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 0, result.output
    assert captured_kwargs.get("board_override") == "generic-xczu7ev"


@pytest.mark.parametrize(
    ("infos", "message"),
    [
        ([_CUSTOM_AXI_INFO, _CUSTOM_BOARD_SPECIFIC_INFO], "--yes requires axi-only design"),
        (
            [
                _CUSTOM_AXI_INFO,
                _PlatformInfo(
                    board_id="custom-xc7z020-clg400",
                    runtime="pynq",
                    device_family="xc7z020",
                    design_portability="axi-only",
                ),
            ],
            "different device families",
        ),
        (
            [
                _CUSTOM_AXI_INFO,
                _PlatformInfo(
                    board_id="generic-xczu7ev", runtime="pynq", device_family="xczu7ev", design_portability="axi-only"
                ),
            ],
            "would share one generic-* platform",
        ),
    ],
)
def test_push_yes_refuses_what_one_board_override_cannot_promote(monkeypatch, tmp_path, infos, message) -> None:
    """The SDK promotes every custom-* platform with one target, so mixed cases are refused."""
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_kw: pytest.fail("pushed"))
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: infos)

    result = CliRunner().invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert message in result.output + result.stderr_bytes.decode()


@pytest.mark.parametrize(
    ("args", "tty", "stdin"),
    [([], False, None), ([], True, "y\n"), (["--yes"], False, None)],
    ids=["non-tty", "tty", "yes"],
)
def test_push_promotion_messages_sanitize_device_family(monkeypatch, tmp_path, args, tty, stdin) -> None:
    """A hand-written manifest's device_family reaches the terminal only through sanitize() (#220).

    Such a value is no board ID, so it is not offered; only the --yes refusal names it (#233).
    """
    from fabricgate.cli.formatting import sanitize

    captured_kwargs: dict = {}
    info = _PlatformInfo(board_id="custom-xczu7ev", runtime="pynq", device_family=_EVIL, design_portability="axi-only")
    monkeypatch.setattr(
        "fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **kw: captured_kwargs.update(kw) or _PUSH_RESULT
    )
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [info])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: tty)

    result = CliRunner().invoke(main, ["push", str(tmp_path), *args], input=stdin)

    shown = result.output + result.stderr
    assert not any(control in shown for control in _CONTROLS)
    if args:
        assert result.exit_code == 1
        assert f"generic-{sanitize(_EVIL)}" in shown
        assert not captured_kwargs  # not pushed
    else:
        assert result.exit_code == 0, result.output
        assert "generic-" not in shown
        assert captured_kwargs["board_override"] is None


_NOT_A_BOARD_ID = [
    pytest.param(
        _PlatformInfo(
            board_id="custom-xczu7ev", runtime="pynq", device_family="Zynq-7000", design_portability="axi-only"
        ),
        "generic-Zynq-7000",
        id="manifest-family",
    ),
    pytest.param(
        _PlatformInfo(board_id="custom-a--b", runtime="pynq", device_family=None, design_portability="axi-only"),
        "generic-a-",
        id="board-id-family",
    ),
]


@pytest.mark.parametrize(("info", "target"), _NOT_A_BOARD_ID)
def test_push_yes_refuses_a_promotion_target_that_is_not_a_board_id(monkeypatch, tmp_path, info, target) -> None:
    """The SDK refuses such a board override (exit 3), so --yes stops first and says why (#233)."""
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_kw: pytest.fail("pushed"))
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [info])

    result = CliRunner().invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert f"--yes cannot promote: {target} is not a valid board ID" in result.stderr


@pytest.mark.parametrize("tty", [False, True], ids=["non-tty", "tty"])
@pytest.mark.parametrize(("info", "target"), _NOT_A_BOARD_ID)
def test_push_does_not_offer_a_target_that_is_not_a_board_id(monkeypatch, tmp_path, info, target, tty) -> None:
    """Neither the prompt nor the non-TTY hint offers a promotion that can only fail; the platform is pushed as is."""
    captured_kwargs: dict = {}
    monkeypatch.setattr(
        "fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **kw: captured_kwargs.update(kw) or _PUSH_RESULT
    )
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [info])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: tty)

    result = CliRunner().invoke(main, ["push", str(tmp_path)], input="y\n")

    assert result.exit_code == 0, result.output
    assert target not in result.output + result.stderr
    assert captured_kwargs["board_override"] is None


# ---------------------------------------------------------------------------
# push — direct helper tests (_is_tty, _detect_platforms)
# ---------------------------------------------------------------------------


def test_is_tty_returns_bool() -> None:
    """_is_tty() は bool を返す (line 25)。"""
    from fabricgate.cli.commands.push import _is_tty

    result = _is_tty()
    assert isinstance(result, bool)


def test_detect_platform_info_no_platforms(monkeypatch, tmp_path) -> None:
    """platforms が空のとき空リストを返す。"""
    from fabricgate.cli.commands.push import _detect_platforms

    mock_index = type("Index", (), {"platforms": []})()
    monkeypatch.setattr("fabricgate.client.publisher.load_design_index", lambda _: (mock_index, None))
    assert _detect_platforms(tmp_path) == []


def test_detect_platform_info_no_slash(monkeypatch, tmp_path) -> None:
    """platform に '/' がない entry は飛ばす。"""
    from fabricgate.cli.commands.push import _detect_platforms

    entry = type("Entry", (), {"platform": "noslash"})()
    mock_index = type("Index", (), {"platforms": [entry]})()
    monkeypatch.setattr("fabricgate.client.publisher.load_design_index", lambda _: (mock_index, None))
    assert _detect_platforms(tmp_path) == []


def test_detect_platform_info_no_manifest(monkeypatch, tmp_path) -> None:
    """manifest.yaml が存在しないとき device_family=None の _PlatformInfo を返す (line 55)。"""
    from fabricgate.cli.commands.push import _detect_platforms

    entry = type("Entry", (), {"platform": "xczu7ev/pynq"})()
    mock_index = type("Index", (), {"platforms": [entry]})()
    monkeypatch.setattr("fabricgate.client.publisher.load_design_index", lambda _: (mock_index, None))
    (result,) = _detect_platforms(tmp_path)
    assert result.board_id == "xczu7ev"
    assert result.runtime == "pynq"
    assert result.device_family is None
    assert result.design_portability is None


def test_detect_platform_info_invalid_manifest(monkeypatch, tmp_path) -> None:
    """manifest.yaml の pydantic parse 失敗時は何も返さず、エラーは SDK の push に報告させる (#243)。"""
    from fabricgate.cli.commands.push import _detect_platforms

    entry = type("Entry", (), {"platform": "xczu7ev/pynq"})()
    mock_index = type("Index", (), {"platforms": [entry]})()
    monkeypatch.setattr("fabricgate.client.publisher.load_design_index", lambda _: (mock_index, None))
    manifest_dir = tmp_path / "xczu7ev" / "pynq"
    manifest_dir.mkdir(parents=True)
    # Valid YAML but unknown runtime → pydantic ValidationError
    (manifest_dir / "manifest.yaml").write_text(
        "schema: fabricgate-platform/v1\nruntime: unknown-runtime\nboard: zcu104\n"
    )
    assert _detect_platforms(tmp_path) == []


def test_detect_platform_info_valid_manifest(monkeypatch, tmp_path) -> None:
    """有効な manifest.yaml から device_family を読み取る (lines 62-66)。"""
    from pathlib import Path as _Path

    from fabricgate.cli.commands.push import _detect_platforms

    entry = type("Entry", (), {"platform": "zcu104/pynq"})()
    mock_index = type("Index", (), {"platforms": [entry]})()
    monkeypatch.setattr("fabricgate.client.publisher.load_design_index", lambda _: (mock_index, None))
    manifest_dir = tmp_path / "zcu104" / "pynq"
    manifest_dir.mkdir(parents=True)
    fixtures = _Path(__file__).resolve().parent.parent / "fixtures"
    (manifest_dir / "manifest.yaml").write_text((fixtures / "sample_manifest.yaml").read_text())
    (result,) = _detect_platforms(tmp_path)
    assert result.board_id == "zcu104"
    assert result.runtime == "pynq"
    assert result.device_family == "xczu7ev"


# ---------------------------------------------------------------------------
# list
# ---------------------------------------------------------------------------

_LIST_ENTRIES = [
    CacheEntry(
        name="fabricgate/blink",
        version="1.0.0",
        platform="xczu7ev/pynq",
        path="/tmp/cache/fabricgate/blink/1.0.0/xczu7ev/pynq",
        pulled_at=datetime(2026, 3, 17, tzinfo=UTC),
        digest="sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
    ),
    CacheEntry(
        name="xilinx/axi-dma-demo",
        version="2.0.1",
        platform="xczu7ev/linux-fpgamgr",
        path="/tmp/cache/xilinx/axi-dma-demo/2.0.1/xczu7ev/linux-fpgamgr",
        pulled_at=datetime(2026, 3, 16, tzinfo=UTC),
        digest="sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    ),
]


def test_list_text_output(monkeypatch, tmp_path: Path) -> None:
    from fabricgate.models.cli import CacheIndex

    def _fake_load(cache_dir=None):
        return CacheIndex(entries=_LIST_ENTRIES)

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.load_index", _fake_load)
    runner = CliRunner()
    result = runner.invoke(main, ["--cache-dir", str(tmp_path), "list"])
    assert result.exit_code == 0
    assert "DESIGN" in result.output
    assert "fabricgate/blink" in result.output
    assert "xczu7ev/pynq" in result.output
    assert "2026-03-17" in result.output
    assert "xilinx/axi-dma-demo" in result.output


def test_list_reports_an_unreadable_cache_index_with_exit_4(tmp_path: Path) -> None:
    """#203: an index that cannot be read (here a directory) is a local I/O failure, not a traceback."""
    (tmp_path / "index.json").mkdir()
    result = CliRunner().invoke(main, ["--cache-dir", str(tmp_path), "list"])
    assert result.exit_code == 4
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "index.json" in result.output


def test_a_token_is_not_sent_to_a_plain_http_registry(monkeypatch) -> None:
    """#203: refused before connecting (exit 3), and the token is not echoed. ``.invalid`` never resolves."""
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
    result = CliRunner().invoke(main, ["--registry", "http://registry.invalid/api/v1", "quota", "--namespace", "ns"])
    assert result.exit_code == 3
    assert "plain http" in result.output
    assert "fgk_not_a_real_key" not in result.output


def test_login_refuses_a_plain_http_registry(monkeypatch) -> None:
    """#223: same message and exit code as the commands that send the token, and no request is sent."""
    from fabricgate.client.registry_client import RegistryClient

    def _no_request(_self):
        raise AssertionError("login must not send a request to a plain-http registry")

    monkeypatch.setattr(RegistryClient, "device_authorization", _no_request)
    result = CliRunner().invoke(main, ["--registry", "http://registry.invalid/api/v1", "login"])
    assert result.exit_code == 3
    assert "plain http" in result.output
    assert "enter code" not in result.output


def test_list_json_output(monkeypatch, tmp_path: Path) -> None:
    from fabricgate.models.cli import CacheIndex

    def _fake_load(cache_dir=None):
        return CacheIndex(entries=_LIST_ENTRIES)

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.load_index", _fake_load)
    runner = CliRunner()
    result = runner.invoke(main, ["--cache-dir", str(tmp_path), "--json", "list"])
    assert result.exit_code == 0
    assert '"name": "fabricgate/blink"' in result.output
    assert '"platform": "xczu7ev/pynq"' in result.output


def test_list_empty_cache(monkeypatch, tmp_path: Path) -> None:
    from fabricgate.models.cli import CacheIndex

    def _fake_load(cache_dir=None):
        return CacheIndex()

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.load_index", _fake_load)
    runner = CliRunner()
    result = runner.invoke(main, ["--cache-dir", str(tmp_path), "list"])
    assert result.exit_code == 0
    assert "No cached designs." in result.output


def test_list_json_empty_cache(monkeypatch, tmp_path: Path) -> None:
    from fabricgate.models.cli import CacheIndex

    def _fake_load(cache_dir=None):
        return CacheIndex()

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.load_index", _fake_load)
    runner = CliRunner()
    result = runner.invoke(main, ["--cache-dir", str(tmp_path), "--json", "list"])
    assert result.exit_code == 0
    assert json.loads(result.output) == []


def test_list_appears_in_help() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "list" in result.output


def _remote_entries() -> RemoteDesigns:
    return RemoteDesigns(
        [
            DesignSummary(
                name="fabricgate/blink",
                latest_version="1.0.0",
                platforms=["xczu7ev/pynq", "xczu7ev/linux-fpgamgr"],
                tags=[],
                updated_at=datetime(2026, 3, 17, 12, 0, tzinfo=UTC),
            ),
            DesignSummary(
                name="fabricgate/uart",
                latest_version="0.2.0",
                platforms=["xc7z020/pynq"],
                tags=[],
                updated_at=datetime(2026, 3, 10, tzinfo=UTC),
            ),
        ],
        total=2,
    )


def test_list_remote_text_output(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def _fake_list_remote(**kwargs):
        seen.update(kwargs)
        return _remote_entries()

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.sdk_api.list_remote", _fake_list_remote)
    runner = CliRunner()
    result = runner.invoke(main, ["list", "--remote", "--namespace", "fabricgate"])
    assert result.exit_code == 0, result.output
    assert seen["namespace"] == "fabricgate"
    lines = result.output.splitlines()
    assert lines[0].split() == ["DESIGN", "VERSION", "PLATFORMS", "PUBLISHED"]
    assert lines[1].split() == ["fabricgate/blink", "1.0.0", "xczu7ev/pynq", "+1", "2026-03-17"]
    assert lines[2].split() == ["fabricgate/uart", "0.2.0", "xc7z020/pynq", "2026-03-10"]
    assert "Showing" not in result.stderr


@pytest.mark.parametrize("json_output", [False, True])
def test_list_remote_says_when_paging_stopped_early(monkeypatch, json_output: bool) -> None:
    """#205: the note goes to stderr, so the table and the --json list stay as they are."""
    monkeypatch.setattr(
        "fabricgate.cli.commands.list_cmd.sdk_api.list_remote",
        lambda **_kw: RemoteDesigns(_remote_entries(), total=250),
    )
    args = ["list", "--remote", "--namespace", "fabricgate"]
    result = CliRunner().invoke(main, ["--json", *args] if json_output else args)
    assert result.exit_code == 0, result.output
    assert "Showing 2 of 250 designs: paging stopped early" in result.stderr
    assert len(result.stderr.splitlines()) == 1
    assert "Showing" not in result.stdout
    if json_output:
        assert [d["name"] for d in json.loads(result.stdout)] == ["fabricgate/blink", "fabricgate/uart"]


def test_list_remote_json_output(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.sdk_api.list_remote", lambda **_kw: _remote_entries())
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "list", "--remote", "--namespace", "fabricgate"])
    assert result.exit_code == 0, result.output
    data = json.loads(result.output)
    assert [d["name"] for d in data] == ["fabricgate/blink", "fabricgate/uart"]
    assert data[0]["latest_version"] == "1.0.0"


def test_list_remote_empty(monkeypatch) -> None:
    monkeypatch.setattr(
        "fabricgate.cli.commands.list_cmd.sdk_api.list_remote", lambda **_kw: RemoteDesigns([], total=0)
    )
    runner = CliRunner()
    result = runner.invoke(main, ["list", "--remote", "--namespace", "fabricgate"])
    assert result.exit_code == 0
    assert "No designs found." in result.output
    result = runner.invoke(main, ["--json", "list", "--remote", "--namespace", "fabricgate"])
    assert result.exit_code == 0
    assert json.loads(result.output) == []


def test_list_remote_unauthenticated_exit_code_2(monkeypatch) -> None:
    def _fake_list_remote(**_kw):
        raise sdk_api.SDKError("Authentication required", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.sdk_api.list_remote", _fake_list_remote)
    runner = CliRunner()
    result = runner.invoke(main, ["list", "--remote"])
    assert result.exit_code == 2
    assert "Authentication required" in result.output


def test_list_namespace_requires_remote(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.list_cmd.load_index", lambda _d: (_ for _ in ()).throw(AssertionError))
    runner = CliRunner()
    result = runner.invoke(main, ["list", "--namespace", "fabricgate"])
    assert result.exit_code == 2
    assert "--namespace requires --remote" in result.output


# ===========================================================================
# CLI-STATS-001: stats command
# ===========================================================================


def test_stats_design_text_output(monkeypatch) -> None:
    def _fake_stats(**_kwargs):
        return DesignStatsInfo(
            name="alice/fpga-uart",
            version=None,
            total_downloads=4821,
            period="daily",
            series=[
                StatsSeriesItem(date="2026-03-25", downloads=42),
                StatsSeriesItem(date="2026-03-26", downloads=67),
                StatsSeriesItem(date="2026-03-27", downloads=55),
            ],
            last_7d=384,
            last_30d=1621,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["stats", "alice/fpga-uart"])

    assert result.exit_code == 0
    assert "alice/fpga-uart  (total: 4,821 downloads)" in result.output
    assert "Daily downloads" in result.output
    assert "2026-03-26" in result.output
    assert "#" in result.output
    assert "Last 7d: 384" in result.output
    assert "Last 30d: 1,621" in result.output


def test_stats_design_options_are_forwarded(monkeypatch) -> None:
    captured: dict = {}

    def _fake_stats(**kwargs):
        captured.update(kwargs)
        return DesignStatsInfo(
            name="alice/fpga-uart",
            version="1.2.0",
            total_downloads=1203,
            period="weekly",
            series=[StatsSeriesItem(date="2026-03-01", downloads=200)],
            last_7d=200,
            last_30d=200,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "stats",
            "alice/fpga-uart",
            "--period",
            "weekly",
            "--from",
            "2026-03-01",
            "--to",
            "2026-03-31",
            "--version",
            "1.2.0",
        ],
    )

    assert result.exit_code == 0
    assert captured["design_ref"] == "alice/fpga-uart"
    assert captured["period"] == "weekly"
    assert captured["from_date"] == "2026-03-01"
    assert captured["to_date"] == "2026-03-31"
    assert captured["version"] == "1.2.0"


def test_stats_namespace_text_output(monkeypatch) -> None:
    def _fake_stats(**_kwargs):
        return NamespaceStatsInfo(
            namespace="alice",
            total_downloads=12480,
            top_designs=[
                StatsTopDesign(name="alice/fpga-uart", total_downloads=4821),
                StatsTopDesign(name="alice/axi-bridge", total_downloads=3902),
            ],
            last_7d=384,
            last_30d=1621,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["stats", "--namespace", "alice"])

    assert result.exit_code == 0
    assert "Namespace: alice  (total: 12,480 downloads)" in result.output
    assert "Top designs:" in result.output
    assert "alice/fpga-uart" in result.output
    assert "Last 7d: 384" in result.output


def test_stats_requires_exactly_one_target() -> None:
    runner = CliRunner()

    result_none = runner.invoke(main, ["stats"])
    assert result_none.exit_code == 2
    assert "Specify exactly one target" in result_none.output

    result_both = runner.invoke(main, ["stats", "alice/fpga-uart", "--namespace", "alice"])
    assert result_both.exit_code == 2
    assert "Specify exactly one target" in result_both.output


def test_quota_text_output(monkeypatch) -> None:
    def _fake_quota(**_kwargs):
        return QuotaResponse(
            namespace="alice",
            storage=QuotaStorageInfo(used_bytes=1_073_741_824, limit_bytes=5_368_709_120, used_percent=20.0),
            versions_per_design=QuotaVersionsInfo(limit=100),
            designs=QuotaDesignsInfo(used=12, limit=200),
            file_size_limit_bytes=524_288_000,
        )

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota)
    runner = CliRunner()
    result = runner.invoke(main, ["quota", "--namespace", "alice"])
    assert result.exit_code == 0
    assert "Namespace: alice" in result.output
    assert "Storage" in result.output
    assert "Designs" in result.output
    assert "Versions / design limit: 100" in result.output


def test_quota_warning_output(monkeypatch) -> None:
    def _fake_quota(**_kwargs):
        return QuotaResponse(
            namespace="alice",
            storage=QuotaStorageInfo(used_bytes=4_724_464_640, limit_bytes=5_368_709_120, used_percent=88.0),
            versions_per_design=QuotaVersionsInfo(limit=100),
            designs=QuotaDesignsInfo(used=12, limit=200),
            file_size_limit_bytes=524_288_000,
        )

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota)
    runner = CliRunner()
    result = runner.invoke(main, ["quota", "--namespace", "alice"])
    assert result.exit_code == 0
    assert "⚠" in result.output
    assert "Approaching quota limit" in result.output


def test_quota_json_output(monkeypatch) -> None:
    def _fake_quota(**_kwargs):
        return QuotaResponse(
            namespace="alice",
            storage=QuotaStorageInfo(used_bytes=1, limit_bytes=10, used_percent=10.0),
            versions_per_design=QuotaVersionsInfo(limit=100),
            designs=QuotaDesignsInfo(used=1, limit=200),
            file_size_limit_bytes=524_288_000,
        )

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "quota", "--namespace", "alice"])
    assert result.exit_code == 0
    assert '"namespace": "alice"' in result.output
    assert '"used_percent": 10.0' in result.output


def test_quota_exit_code_propagation(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_quota_forbidden(**_kwargs):
        raise SDKError("forbidden", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota_forbidden)
    runner = CliRunner()
    result = runner.invoke(main, ["quota", "--namespace", "private"])
    assert result.exit_code == 2

    def _fake_quota_not_found(**_kwargs):
        raise SDKError("missing", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota_not_found)
    result = runner.invoke(main, ["quota", "--namespace", "missing"])
    assert result.exit_code == 1


def test_stats_exit_code_propagation(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_stats_permission(**_kwargs):
        raise SDKError("forbidden", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats_permission)
    runner = CliRunner()
    result_permission = runner.invoke(main, ["stats", "--namespace", "private"])
    assert result_permission.exit_code == 2

    def _fake_stats_not_found(**_kwargs):
        raise SDKError("missing", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats_not_found)
    result_not_found = runner.invoke(main, ["stats", "alice/missing"])
    assert result_not_found.exit_code == 1


# ===========================================================================
# CLI-PULL-002: pull command — deps, shell, deprecated, exit codes
# ===========================================================================


_PULL_RESULT = PullResult(
    name="test-ns/blink",
    version="1.0.0",
    platform="xc7z020/pynq",
    path="/tmp/output/blink-1.0.0",
    artifacts=["design.bit", "design.hwh"],
    cached=False,
    dependencies=["dep-ns/dep-design:0.1.0"],
    shell="shell-ns/shell-design:2.0.0",
)


def test_pull_text_output(monkeypatch, tmp_path) -> None:
    """基本的なpull成功のテキスト出力。"""

    def _fake_pull(*_args, **_kwargs):
        return _PULL_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "Saved to" in result.output
    assert "design.bit" in result.output
    assert "Dependencies:" in result.output
    assert "dep-ns/dep-design:0.1.0" in result.output
    assert "Shell: shell-ns/shell-design:2.0.0" in result.output


def test_pull_family_fallback_shows_provenance(monkeypatch, tmp_path) -> None:
    """family fallback発動時にSelected行で由来が表示される。"""

    def _fake_pull(*_args, **_kwargs):
        return PullResult(
            name="fabricgate/hello",
            version="1.0.0",
            platform="generic-xc7z020/pynq",
            path="/tmp/output/hello-1.0.0",
            artifacts=["design.bit", "design.hwh"],
            cached=False,
            fallback_from="pynq-z2/pynq",
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "--platform", "pynq-z2/pynq", "fabricgate/hello:1.0.0"])
    assert result.exit_code == 0
    assert "Selected: generic-xc7z020/pynq (family fallback from pynq-z2/pynq)" in result.output
    assert "Saved to" in result.output


def test_pull_exact_match_no_fallback_line(monkeypatch, tmp_path) -> None:
    """完全一致時はfamily fallback行を出さない。"""

    def _fake_pull(*_args, **_kwargs):
        return _PULL_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "family fallback" not in result.output


def test_pull_no_deps_option(monkeypatch, tmp_path) -> None:
    """--no-depsがSDKに渡される。"""
    captured_kwargs: dict = {}

    def _fake_pull(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return PullResult(
            name="test-ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/out",
            artifacts=["design.bit"],
            cached=False,
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "--no-deps", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert captured_kwargs["no_deps"] is True


def test_pull_attestation_options(monkeypatch, tmp_path) -> None:
    """署名者の指定が SDK に渡される。"""
    captured_kwargs: dict = {}

    def _fake_pull(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return PullResult(
            name="test-ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/out",
            artifacts=["design.bit"],
            cached=False,
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "pull",
            "--verify-attestation",
            "--certificate-identity",
            "release@example.com",
            "--certificate-oidc-issuer",
            "https://token.actions.githubusercontent.com",
            "test-ns/blink:1.0.0",
        ],
    )
    assert result.exit_code == 0
    assert captured_kwargs["verify_attestation"] is True
    assert captured_kwargs["attestation_key"] is None
    assert captured_kwargs["certificate_identity"] == "release@example.com"
    assert captured_kwargs["certificate_oidc_issuer"] == "https://token.actions.githubusercontent.com"


def test_pull_deps_only_option(monkeypatch, tmp_path) -> None:
    """--deps-onlyがSDKに渡される。"""
    captured_kwargs: dict = {}

    def _fake_pull(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return PullResult(
            name="test-ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/out",
            artifacts=[],
            cached=False,
            dependencies=["dep-ns/dep-design:0.1.0"],
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "--deps-only", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert captured_kwargs["deps_only"] is True


@pytest.mark.parametrize("terminal", [False, True])
def test_pull_progress_bars_only_on_a_terminal(monkeypatch, terminal: bool) -> None:
    """pull passes on_progress to the SDK; the bars go to stderr only when it is a terminal (#127)."""

    def _fake_pull(*_args, on_progress, **_kwargs):
        on_progress("ns/d:1.0.0 progress-check.bit", 0, 2048)
        on_progress("ns/d:1.0.0 progress-check.bit", 2048, 2048)
        return PullResult(
            name="ns/d", version="1.0.0", platform="xc7z020/pynq", path="/tmp/out", artifacts=[], cached=False
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    if terminal:
        monkeypatch.setenv("FORCE_COLOR", "1")  # rich treats the output as a terminal
    else:
        monkeypatch.delenv("FORCE_COLOR", raising=False)
    result = CliRunner().invoke(main, ["--json", "pull", "ns/d:1.0.0"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["path"] == "/tmp/out"
    assert ("progress-check.bit" in result.stderr) is terminal


@pytest.mark.parametrize("use_env", [False, True])
def test_cache_dir_tilde_is_expanded(monkeypatch, tmp_path, use_env: bool) -> None:
    """#162: ~ in --cache-dir / FG_CACHE_DIR means the home directory, as it does in config.yaml."""
    captured_kwargs: dict = {}

    def _fake_pull(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return PullResult(
            name="test-ns/blink", version="1.0.0", platform="xc7z020/pynq", path="/tmp/out", artifacts=[], cached=False
        )

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    if use_env:
        monkeypatch.setenv("FG_CACHE_DIR", "~/fgc")
        args = ["pull", "test-ns/blink:1.0.0"]
    else:
        args = ["--cache-dir", "~/fgc", "pull", "test-ns/blink:1.0.0"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert captured_kwargs["cache_dir"] == tmp_path / "fgc"


@pytest.mark.parametrize("no_cache", [False, True])
def test_pull_no_cache_option(monkeypatch, tmp_path, no_cache: bool) -> None:
    """--no-cache passes no cache directory, so the SDK neither reads nor writes the cache (#115)."""
    captured_kwargs: dict = {}

    def _fake_pull(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return PullResult(
            name="test-ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/out",
            artifacts=["design.bit"],
            cached=not no_cache,
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    args = ["--cache-dir", str(tmp_path / "c"), "pull", "test-ns/blink:1.0.0"] + (["--no-cache"] if no_cache else [])
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    if no_cache:
        assert captured_kwargs["cache_dir"] is None
        assert "Saved to /tmp/out\n" in result.output
    else:
        assert captured_kwargs["cache_dir"] == tmp_path / "c"
        assert "Saved to /tmp/out (from cache)" in result.output


def test_pull_no_shell_option_shows_warning(monkeypatch, tmp_path) -> None:
    """--no-shellで警告がstderrに出る。"""

    def _fake_pull(*_args, **kwargs):
        return PullResult(
            name="test-ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/out",
            artifacts=["design.bit"],
            cached=False,
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "--no-shell", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "\u26a0" in result.stderr
    assert "Shell dependency skipped" in result.stderr


def test_pull_deprecated_shows_warning(monkeypatch, tmp_path) -> None:
    """deprecated版pull時に⚠警告がstderrに表示される。"""
    deprecated_result = PullResult(
        name="test-ns/blink",
        version="1.0.0",
        platform="xc7z020/pynq",
        path="/tmp/out",
        artifacts=["design.bit"],
        cached=False,
        deprecated_warning="test-ns/blink:1.0.0 is deprecated. Use test-ns/blink:2.0.0 instead.",
    )

    def _fake_pull(*_args, **_kwargs):
        return deprecated_result

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "\u26a0" in result.stderr
    assert "deprecated" in result.stderr


def test_pull_yanked_shell_shows_warning(monkeypatch, tmp_path) -> None:
    """A yanked shell is reported on stderr, keeping stdout for the result."""
    yanked_shell_result = PullResult(
        name="test-ns/blink",
        version="1.0.0",
        platform="xc7z020/pynq",
        path="/tmp/out",
        artifacts=["design.bit"],
        cached=False,
        shell="shell-ns/shell-design:2.0.0",
        shell_yanked_warning="Shell shell-ns/shell-design:2.0.0 is yanked: Timing bug",
    )
    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", lambda *_a, **_kw: yanked_shell_result)
    result = CliRunner().invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "\u26a0  Shell shell-ns/shell-design:2.0.0 is yanked: Timing bug" in result.stderr
    assert "is yanked" not in result.stdout


def test_pull_yanked_version_shows_warning(monkeypatch, tmp_path) -> None:
    """#153: a yanked root version is reported on stderr, keeping stdout for the result."""
    yanked_result = PullResult(
        name="test-ns/blink",
        version="1.0.0",
        platform="xc7z020/pynq",
        path="/tmp/out",
        artifacts=["design.bit"],
        cached=False,
        yanked_warning="test-ns/blink:1.0.0 is yanked: Timing bug",
    )
    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", lambda *_a, **_kw: yanked_result)
    result = CliRunner().invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "\u26a0  test-ns/blink:1.0.0 is yanked: Timing bug" in result.stderr
    assert "is yanked" not in result.stdout

    result = CliRunner().invoke(main, ["--json", "pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["yanked_warning"] == "test-ns/blink:1.0.0 is yanked: Timing bug"


def test_pull_yanked_dependencies_show_warnings(monkeypatch, tmp_path) -> None:
    """Each yanked dependency is reported on stderr, keeping stdout for the result."""
    yanked_deps_result = PullResult(
        name="test-ns/blink",
        version="1.0.0",
        platform="xc7z020/pynq",
        path="/tmp/out",
        artifacts=["design.bit"],
        cached=False,
        dependencies=["a/b:1.0.0", "c/d:2.0.0"],
        dependency_yanked_warnings=["Dependency a/b:1.0.0 is yanked: Timing bug", "Dependency c/d:2.0.0 is yanked"],
    )
    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", lambda *_a, **_kw: yanked_deps_result)
    result = CliRunner().invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "\u26a0  Dependency a/b:1.0.0 is yanked: Timing bug" in result.stderr
    assert "\u26a0  Dependency c/d:2.0.0 is yanked" in result.stderr
    assert "is yanked" not in result.stdout


def test_pull_exit_code_5(monkeypatch, tmp_path) -> None:
    """DEPENDENCY_UNRESOLVABLEのexit code 5。"""
    from fabricgate.sdk.api import SDKError

    def _fake_pull(*_args, **_kwargs):
        raise SDKError("Cannot resolve deps", code=sdk_api.ExitKind.UNRESOLVABLE)

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 5


def test_pull_exit_code_6(monkeypatch, tmp_path) -> None:
    """SHELL_NOT_FOUNDのexit code 6。"""
    from fabricgate.sdk.api import SDKError

    def _fake_pull(*_args, **_kwargs):
        raise SDKError("Shell not found", code=sdk_api.ExitKind.SHELL_NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["pull", "test-ns/blink:1.0.0"])
    assert result.exit_code == 6


# ===========================================================================
# CLI-TOKEN-001: token command — create, list, revoke
# ===========================================================================


_TOKEN_CREATE_RESULT = TokenCreateResult(
    id=42,
    name="ci-key",
    key="fgk_abc123secrettoken",
    scopes=["public:read"],
    expires_at=datetime(2027, 1, 1, tzinfo=UTC),
)

_TOKEN_LIST_ITEMS = [
    TokenInfo(
        id=1,
        name="key-alpha",
        scopes=["public:read"],
        expires_at=datetime(2027, 6, 1, tzinfo=UTC),
        last_used_at=datetime(2026, 3, 28, tzinfo=UTC),
        created_at=datetime(2026, 1, 1, tzinfo=UTC),
    ),
    TokenInfo(
        id=2,
        name="key-beta",
        scopes=["public:read", "ns:alice:write"],
        expires_at=None,
        last_used_at=None,
        created_at=datetime(2026, 2, 15, tzinfo=UTC),
    ),
]


def test_token_create_text_output(monkeypatch) -> None:
    """token create成功のテキスト出力 — トークン文字列が表示される。"""

    def _fake_token_create(**_kwargs):
        return _TOKEN_CREATE_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_create", _fake_token_create)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "create", "--name", "ci-key"])
    assert result.exit_code == 0
    assert "ci-key" in result.output
    assert "fgk_abc123secrettoken" in result.output
    assert "public:read" in result.output


def test_token_create_json_output(monkeypatch) -> None:
    """token create成功のJSON出力。"""

    def _fake_token_create(**_kwargs):
        return _TOKEN_CREATE_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_create", _fake_token_create)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "token", "create", "--name", "ci-key"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["name"] == "ci-key"
    assert data["key"] == "fgk_abc123secrettoken"
    assert data["scopes"] == ["public:read"]


def test_token_create_auth_error(monkeypatch) -> None:
    """未認証時にexit code 2。"""
    from fabricgate.sdk.api import SDKError

    def _fake_token_create(**_kwargs):
        raise SDKError("Not authenticated. Run 'fabricgate login' first.", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_create", _fake_token_create)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "create", "--name", "ci-key"])
    assert result.exit_code == 2


def test_token_list_text_output(monkeypatch) -> None:
    """token list — 2件のキーがテーブル形式で表示される。"""

    def _fake_token_list(**_kwargs):
        return _TOKEN_LIST_ITEMS

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", _fake_token_list)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "list"])
    assert result.exit_code == 0
    assert "key-alpha" in result.output
    assert "key-beta" in result.output
    assert "ID" in result.output
    assert "NAME" in result.output


def test_token_list_shows_revoked_and_expired_status(monkeypatch) -> None:
    """token list — revoked / expired keys are told apart from active ones."""
    items = [
        TokenInfo(id=1, name="live", scopes=["public:read"], created_at=datetime(2026, 1, 1, tzinfo=UTC)),
        TokenInfo(
            id=2,
            name="gone",
            scopes=["public:read"],
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            revoked_at=datetime(2026, 2, 1, tzinfo=UTC),
        ),
        TokenInfo(
            id=3,
            name="old",
            scopes=["public:read"],
            created_at=datetime(2026, 1, 1, tzinfo=UTC),
            expires_at=datetime(2026, 1, 2, tzinfo=UTC),
        ),
    ]
    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", lambda **_kwargs: items)
    result = CliRunner().invoke(main, ["token", "list"])
    assert result.exit_code == 0
    lines = {line.split()[1]: line for line in result.output.splitlines()[1:]}
    assert " active " in lines["live"]
    assert " revoked " in lines["gone"]
    assert " expired " in lines["old"]


def test_token_list_reads_an_expiry_without_offset_as_utc(monkeypatch) -> None:
    """#205: a registry timestamp without an offset must not crash the comparison with now (TypeError)."""
    created = datetime(2026, 1, 1, tzinfo=UTC)
    items = [
        TokenInfo(id=1, name="old", scopes=["public:read"], created_at=created, expires_at=datetime(2026, 1, 2)),
        TokenInfo(id=2, name="live", scopes=["public:read"], created_at=created, expires_at=datetime(2999, 1, 1)),
    ]
    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", lambda **_kwargs: items)
    result = CliRunner().invoke(main, ["token", "list"])
    assert result.exit_code == 0, result.output
    lines = {line.split()[1]: line for line in result.output.splitlines()[1:]}
    assert " expired " in lines["old"]
    assert " active " in lines["live"]


def test_token_list_json_output(monkeypatch) -> None:
    """token list — JSON出力。"""

    def _fake_token_list(**_kwargs):
        return _TOKEN_LIST_ITEMS

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", _fake_token_list)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "token", "list"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert len(data) == 2
    assert data[0]["name"] == "key-alpha"
    assert data[1]["name"] == "key-beta"


def test_token_list_empty(monkeypatch) -> None:
    """キーが0件のとき「No API keys found.」メッセージ。"""

    def _fake_token_list(**_kwargs):
        return []

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", _fake_token_list)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "list"])
    assert result.exit_code == 0
    assert "No API keys found." in result.output


def test_token_revoke_success(monkeypatch) -> None:
    """--forceでtoken revoke成功、exit 0。"""

    def _fake_token_revoke(*_args, **_kwargs):
        return None

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", _fake_token_revoke)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "revoke", "42", "--force"])
    assert result.exit_code == 0
    assert "Revoked" in result.output


def test_token_revoke_not_found(monkeypatch) -> None:
    """存在しないキーでexit code 1。"""
    from fabricgate.sdk.api import SDKError

    def _fake_token_revoke(*_args, **_kwargs):
        raise SDKError("[404] NOT_FOUND: API key not found", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", _fake_token_revoke)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "revoke", "999", "--force"])
    assert result.exit_code == 1


def test_token_revoke_confirmation_abort(monkeypatch) -> None:
    """確認プロンプトでNを入力するとexit 0でキャンセル。"""

    def _fake_token_revoke(*_args, **_kwargs):
        raise AssertionError("revoke should not be called")

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", _fake_token_revoke)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "revoke", "42"], input="N\n")
    assert result.exit_code == 0


# ===========================================================================
# CLI-WEBHOOK-001: webhook command — create, list, delete, test, deliveries
# ===========================================================================


_WEBHOOK_CREATE_RESULT = WebhookCreateResult(
    id=10,
    url="https://example.com/hook",
    events=["design.published", "design.yanked"],
    design=None,
    secret="whsec_abcdef1234567890",
    status="active",
    created_at=datetime(2026, 3, 29, tzinfo=UTC),
)

_WEBHOOK_LIST_ITEMS = [
    WebhookItem(
        id=10,
        url="https://example.com/hook",
        events=["design.published"],
        design=None,
        status="active",
        last_delivered_at=datetime(2026, 3, 28, tzinfo=UTC),
        created_at=datetime(2026, 3, 1, tzinfo=UTC),
    ),
    WebhookItem(
        id=11,
        url="https://example.com/hook2",
        events=["design.published", "design.yanked"],
        design="blink",
        status="active",
        last_delivered_at=None,
        created_at=datetime(2026, 3, 15, tzinfo=UTC),
    ),
]

_WEBHOOK_TEST_SUCCESS = WebhookTestResult(
    delivered=True,
    status_code=200,
    duration_ms=120,
)

_WEBHOOK_TEST_FAILURE = WebhookTestResult(
    delivered=False,
    status_code=500,
    duration_ms=3000,
)

_WEBHOOK_DELIVERIES = [
    WebhookDeliveryItem(
        id="d-001",
        event="design.published",
        status_code=200,
        duration_ms=95,
        delivered_at=datetime(2026, 3, 28, 10, 0, tzinfo=UTC),
        redelivery=False,
    ),
    WebhookDeliveryItem(
        id="d-002",
        event="design.yanked",
        status_code=502,
        duration_ms=5000,
        delivered_at=datetime(2026, 3, 28, 12, 0, tzinfo=UTC),
        redelivery=True,
    ),
]


def test_webhook_create_text_output(monkeypatch) -> None:
    """webhook create成功のテキスト出力 — URL, events, secret, 警告が表示される。"""

    def _fake_webhook_create(**_kwargs):
        return _WEBHOOK_CREATE_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "webhook",
            "create",
            "--namespace",
            "myns",
            "--url",
            "https://example.com/hook",
            "--events",
            "design.published,design.yanked",
        ],
    )
    assert result.exit_code == 0
    assert "https://example.com/hook" in result.output
    assert "design.published" in result.output
    assert "whsec_abcdef1234567890" in result.output
    assert "shown only once" in result.output


def test_webhook_create_json_output(monkeypatch) -> None:
    """webhook create成功のJSON出力。"""

    def _fake_webhook_create(**_kwargs):
        return _WEBHOOK_CREATE_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--json",
            "webhook",
            "create",
            "--namespace",
            "myns",
            "--url",
            "https://example.com/hook",
            "--events",
            "design.published,design.yanked",
        ],
    )
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["url"] == "https://example.com/hook"
    assert data["secret"] == "whsec_abcdef1234567890"
    assert data["events"] == ["design.published", "design.yanked"]


def test_webhook_create_https_validation(monkeypatch) -> None:
    """http:// URL → exit code 3。"""
    from fabricgate.sdk.api import SDKError

    def _fake_webhook_create(**_kwargs):
        raise SDKError("Webhook URL must use HTTPS.", code=sdk_api.ExitKind.INVALID)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "webhook",
            "create",
            "--namespace",
            "myns",
            "--url",
            "http://example.com/hook",
            "--events",
            "design.published",
        ],
    )
    assert result.exit_code == 3


def test_webhook_create_auth_error(monkeypatch) -> None:
    """未認証時にexit code 2。"""
    from fabricgate.sdk.api import SDKError

    def _fake_webhook_create(**_kwargs):
        raise SDKError("Not authenticated. Run 'fabricgate login' first.", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "webhook",
            "create",
            "--namespace",
            "myns",
            "--url",
            "https://example.com/hook",
            "--events",
            "design.published",
        ],
    )
    assert result.exit_code == 2


def test_webhook_create_limit_exceeded(monkeypatch) -> None:
    """WEBHOOK_LIMIT_EXCEEDED → exit code 3。"""
    from fabricgate.sdk.api import SDKError

    def _fake_webhook_create(**_kwargs):
        raise SDKError("Webhook limit exceeded.", code=sdk_api.ExitKind.INVALID)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "webhook",
            "create",
            "--namespace",
            "myns",
            "--url",
            "https://example.com/hook",
            "--events",
            "design.published",
        ],
    )
    assert result.exit_code == 3


def test_webhook_list_text_output(monkeypatch) -> None:
    """webhook list — 2件がテーブル形式で表示される。"""

    def _fake_webhook_list(**_kwargs):
        return _WEBHOOK_LIST_ITEMS

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_list", _fake_webhook_list)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "list", "--namespace", "myns"])
    assert result.exit_code == 0
    assert "https://example.com/hook" in result.output
    assert "https://example.com/hook2" in result.output
    assert "ID" in result.output
    assert "URL" in result.output
    assert "EVENTS" in result.output
    assert "STATUS" in result.output


def test_webhook_list_json_output(monkeypatch) -> None:
    """webhook list — JSON出力。"""

    def _fake_webhook_list(**_kwargs):
        return _WEBHOOK_LIST_ITEMS

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_list", _fake_webhook_list)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "webhook", "list", "--namespace", "myns"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert len(data) == 2
    assert data[0]["url"] == "https://example.com/hook"
    assert data[1]["url"] == "https://example.com/hook2"


def test_webhook_list_empty(monkeypatch) -> None:
    """webhookが0件のとき「No webhooks found.」メッセージ。"""

    def _fake_webhook_list(**_kwargs):
        return []

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_list", _fake_webhook_list)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "list", "--namespace", "myns"])
    assert result.exit_code == 0
    assert "No webhooks found." in result.output


def test_webhook_delete_success(monkeypatch) -> None:
    """--forceでwebhook delete成功、exit 0。"""

    def _fake_webhook_delete(*_args, **_kwargs):
        return None

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_delete", _fake_webhook_delete)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "delete", "10", "--namespace", "myns", "--force"])
    assert result.exit_code == 0
    assert "Deleted" in result.output


def test_webhook_delete_confirmation_abort(monkeypatch) -> None:
    """確認プロンプトでNを入力するとexit 0でキャンセル。"""

    def _fake_webhook_delete(*_args, **_kwargs):
        raise AssertionError("delete should not be called")

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_delete", _fake_webhook_delete)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "delete", "10", "--namespace", "myns"], input="N\n")
    assert result.exit_code == 0


def test_webhook_test_success(monkeypatch) -> None:
    """テスト配信成功 — ✓とstatus, durationが表示される。"""

    def _fake_webhook_test(*_args, **_kwargs):
        return _WEBHOOK_TEST_SUCCESS

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_test", _fake_webhook_test)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "test", "10", "--namespace", "myns"])
    assert result.exit_code == 0
    assert "\u2713" in result.output
    assert "200" in result.output
    assert "120" in result.output


def test_webhook_test_failure(monkeypatch) -> None:
    """テスト配信失敗 — ✗が表示される。"""

    def _fake_webhook_test(*_args, **_kwargs):
        return _WEBHOOK_TEST_FAILURE

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_test", _fake_webhook_test)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "test", "10", "--namespace", "myns"])
    assert result.exit_code == 0
    assert "\u2717" in result.output
    assert "500" in result.output
    assert "3000" in result.output


def test_webhook_deliveries_output(monkeypatch) -> None:
    """配信ログがテーブル形式で表示される。"""

    def _fake_webhook_deliveries(*_args, **_kwargs):
        return _WEBHOOK_DELIVERIES

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_deliveries", _fake_webhook_deliveries)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "deliveries", "10", "--namespace", "myns"])
    assert result.exit_code == 0
    assert "d-001" in result.output
    assert "d-002" in result.output
    assert "design.published" in result.output
    assert "ID" in result.output
    assert "EVENT" in result.output


def test_webhook_deliveries_with_limit(monkeypatch) -> None:
    """--limitオプションが正しく渡される。"""
    captured_kwargs: dict = {}

    def _fake_webhook_deliveries(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _WEBHOOK_DELIVERIES[:1]

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_deliveries", _fake_webhook_deliveries)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "deliveries", "10", "--namespace", "myns", "--limit", "5"])
    assert result.exit_code == 0
    assert "d-001" in result.output
    assert captured_kwargs["limit"] == 5


# ===========================================================================
# CLI-YANK-001: yank command — single/multi version soft-delete
# ===========================================================================


_YANK_SINGLE = [
    YankResult(name="alice/counter", version="1.0.0", yanked=True, yanked_reason="critical bug"),
]

_YANK_MULTI = [
    YankResult(name="alice/counter", version="0.9.0", yanked=True, yanked_reason="cve-2026-1234"),
    YankResult(name="alice/counter", version="1.0.0", yanked=True, yanked_reason="cve-2026-1234"),
]


def test_yank_single_version_text(monkeypatch) -> None:
    """fabricgate yank ns/design:1.0.0 --reason "bug" → ✓ yanked + reason表示。"""

    def _fake_yank(*_args, **_kwargs):
        return _YANK_SINGLE

    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", _fake_yank)
    runner = CliRunner()
    result = runner.invoke(main, ["yank", "alice/counter:1.0.0", "--reason", "critical bug"])
    assert result.exit_code == 0
    assert "\u2713" in result.output
    assert "alice/counter:1.0.0" in result.output
    assert "Reason: critical bug" in result.output


def test_yank_single_version_json(monkeypatch) -> None:
    """--json出力でYankResultの配列が返る。"""

    def _fake_yank(*_args, **_kwargs):
        return _YANK_SINGLE

    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", _fake_yank)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "yank", "alice/counter:1.0.0", "--reason", "critical bug"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert len(data) == 1
    assert data[0]["name"] == "alice/counter"
    assert data[0]["version"] == "1.0.0"
    assert data[0]["yanked"] is True
    assert data[0]["yanked_reason"] == "critical bug"


def test_yank_multi_version_text(monkeypatch) -> None:
    """fabricgate yank ns/design 0.9.0 1.0.0 --reason "cve" → 2件のyanked表示。"""

    def _fake_yank(*_args, **_kwargs):
        return _YANK_MULTI

    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", _fake_yank)
    runner = CliRunner()
    result = runner.invoke(main, ["yank", "alice/counter", "0.9.0", "1.0.0", "--reason", "cve-2026-1234"])
    assert result.exit_code == 0
    assert "alice/counter:0.9.0" in result.output
    assert "alice/counter:1.0.0" in result.output
    assert "2 versions" in result.output
    assert "Reason: cve-2026-1234" in result.output


def test_yank_auth_error(monkeypatch) -> None:
    """未認証/権限不足でexit code 2。"""
    from fabricgate.sdk.api import SDKError

    def _fake_yank(*_args, **_kwargs):
        raise SDKError("Permission denied", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", _fake_yank)
    runner = CliRunner()
    result = runner.invoke(main, ["yank", "alice/counter:1.0.0", "--reason", "bug"])
    assert result.exit_code == 2


def test_yank_not_found(monkeypatch) -> None:
    """存在しないデザインでexit code 1。"""
    from fabricgate.sdk.api import SDKError

    def _fake_yank(*_args, **_kwargs):
        raise SDKError("[404] NOT_FOUND: Design not found", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", _fake_yank)
    runner = CliRunner()
    result = runner.invoke(main, ["yank", "alice/missing:1.0.0", "--reason", "bug"])
    assert result.exit_code == 1


def test_yank_shows_a_skipped_version(monkeypatch) -> None:
    """A version the registry skipped is shown as such, with why when its state says."""
    results = [
        YankResult(name="alice/counter", version="0.9.0", yanked_reason="cve"),
        YankResult(name="alice/counter", version="1.0.0", yanked_reason="earlier", status="skipped"),
    ]
    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", lambda *_a, **_kw: results)

    result = CliRunner().invoke(main, ["yank", "alice/counter", "0.9.0", "1.0.0", "--reason", "cve"])
    assert result.exit_code == 0, result.output
    assert "  \u2713 yanked  alice/counter:0.9.0\n" in result.output
    assert "  - skipped  alice/counter:1.0.0 (already yanked)\n" in result.output

    result = CliRunner().invoke(main, ["--json", "yank", "alice/counter", "0.9.0", "1.0.0", "--reason", "cve"])
    assert [item["status"] for item in json.loads(result.output)] == ["yanked", "skipped"]


def test_deprecate_shows_a_skipped_version(monkeypatch) -> None:
    results = [
        DeprecateResult(name="alice/counter", version="0.9.0", deprecated=False, status="skipped", yanked=True),
        DeprecateResult(
            name="alice/counter",
            version="1.0.0",
            deprecated=True,
            deprecation_message="earlier",
            status="skipped",
            yanked=False,
        ),
        DeprecateResult(name="alice/counter", version="1.0.1", deprecated=True, status="skipped", yanked=True),
        DeprecateResult(name="alice/counter", version="1.1.0", deprecated=True, deprecation_message="old"),
    ]
    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", lambda *_a, **_kw: results)

    args = ["deprecate", "alice/counter", "0.9.0", "1.0.0", "1.0.1", "1.1.0", "--message", "old"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "  - skipped  alice/counter:0.9.0 (yanked)\n" in result.output
    assert "  - skipped  alice/counter:1.0.0 (already deprecated)\n" in result.output
    assert "  - skipped  alice/counter:1.0.1 (yanked, already deprecated)\n" in result.output
    assert "  \u2713 deprecated  alice/counter:1.1.0\n" in result.output

    result = CliRunner().invoke(main, ["--json", *args])
    assert [item["yanked"] for item in json.loads(result.output)] == [True, False, True, None]


@pytest.mark.parametrize(
    ("args", "status"),
    [
        (["yank", "alice/counter", "0.9.0", "1.0.0", "--reason", "cve"], "yanked"),
        (["deprecate", "alice/counter", "0.9.0", "1.0.0", "--message", "old"], "deprecated"),
    ],
    ids=["yank", "deprecate"],
)
def test_lifecycle_reports_a_short_batch_response(monkeypatch, args: list[str], status: str) -> None:
    """#328: a batch response that leaves out a version sent is an error, not an IndexError or a shorter list."""
    import fabricgate.sdk.designs.lifecycle as lifecycle

    body = {"name": "alice/counter", "results": [{"version": "0.9.0", "status": status}]}

    class _Client(RegistryClient):
        def __init__(self, base_url: str, **kwargs) -> None:
            super().__init__(base_url=base_url, **kwargs)
            self._client.close()
            self._client = httpx2.Client(
                base_url=base_url, transport=httpx2.MockTransport(lambda r: httpx2.Response(200, json=body))
            )

    monkeypatch.setattr(lifecycle, "RegistryClient", _Client)
    monkeypatch.setattr(lifecycle, "_require_token", lambda _registry: "tok")

    result = CliRunner().invoke(main, args, env=_CLOSED)
    assert result.exit_code == 3, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)
    assert "does not list each version sent exactly once (missing: 1.0.0)" in result.stderr
    assert "The request may have been applied" in result.stderr


def test_lifecycle_prints_what_was_set_only_when_a_version_changed(monkeypatch) -> None:
    """When the registry skipped every version, nothing was set, so no Reason / Message / Successor line."""
    yanked = [
        YankResult(name="alice/counter", version=v, yanked_reason="old", status="skipped") for v in ("1.0.0", "1.1.0")
    ]
    deprecated = [
        DeprecateResult(name="alice/counter", version=v, deprecated=True, deprecation_message="old", status="skipped")
        for v in ("1.0.0", "1.1.0")
    ]
    monkeypatch.setattr("fabricgate.cli.commands.yank.sdk_api.yank", lambda *_a, **_kw: yanked)
    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", lambda *_a, **_kw: deprecated)

    result = CliRunner().invoke(main, ["yank", "alice/counter", "1.0.0", "1.1.0", "--reason", "new"])
    assert result.exit_code == 0, result.output
    assert "Reason:" not in result.output

    args = ["deprecate", "alice/counter", "1.0.0", "1.1.0", "--message", "new", "--successor", "2.0.0"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert "Message:" not in result.output
    assert "Successor:" not in result.output


# ===========================================================================
# CLI-DEPRECATE-001: deprecate command
# ===========================================================================


_DEPRECATE_SINGLE = [
    DeprecateResult(
        name="alice/counter",
        version="1.0.0",
        deprecated=True,
        deprecation_message="Upgrade to 2.0.0",
        successor="2.0.0",
    ),
]

_UNDEPRECATE_SINGLE = [
    DeprecateResult(
        name="alice/counter",
        version="1.0.0",
        deprecated=False,
        deprecation_message=None,
        successor=None,
    ),
]


def test_deprecate_single_version_text(monkeypatch) -> None:
    def _fake_deprecate(*_args, **_kwargs):
        return _DEPRECATE_SINGLE

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", _fake_deprecate)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "deprecate",
            "alice/counter:1.0.0",
            "--message",
            "Upgrade to 2.0.0",
            "--successor",
            "2.0.0",
        ],
    )
    assert result.exit_code == 0
    assert "deprecated" in result.output
    assert "Message: Upgrade to 2.0.0" in result.output
    assert "Successor: 2.0.0" in result.output


def test_deprecate_json_output(monkeypatch) -> None:
    def _fake_deprecate(*_args, **_kwargs):
        return _DEPRECATE_SINGLE

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", _fake_deprecate)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "--json",
            "deprecate",
            "alice/counter:1.0.0",
            "--message",
            "Upgrade to 2.0.0",
        ],
    )
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data[0]["deprecated"] is True


def test_undeprecate_text(monkeypatch) -> None:
    def _fake_undeprecate(*_args, **_kwargs):
        return _UNDEPRECATE_SINGLE

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.undeprecate", _fake_undeprecate)
    runner = CliRunner()
    result = runner.invoke(main, ["deprecate", "--undo", "alice/counter:1.0.0"])
    assert result.exit_code == 0
    assert "Undeprecating" in result.output
    assert "undeprecated" in result.output


def test_deprecate_requires_message_unless_undo() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["deprecate", "alice/counter:1.0.0"])
    assert result.exit_code == 2
    assert "--message is required" in result.output


def test_deprecate_exit_codes(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_permission(*_args, **_kwargs):
        raise SDKError("forbidden", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", _fake_permission)
    runner = CliRunner()
    result_permission = runner.invoke(
        main,
        ["deprecate", "alice/counter:1.0.0", "--message", "legacy"],
    )
    assert result_permission.exit_code == 2

    def _fake_not_found(*_args, **_kwargs):
        raise SDKError("missing", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", _fake_not_found)
    result_not_found = runner.invoke(
        main,
        ["deprecate", "alice/missing:1.0.0", "--message", "legacy"],
    )
    assert result_not_found.exit_code == 1


# ===========================================================================
# CLI-LICENSE-001: license-check command
# ===========================================================================


_LICENSE_TOOL_REQS = [
    LicenseCheckToolReq(tool="vivado", min_version="2023.1", edition="enterprise", required=True, note="Synthesis"),
    LicenseCheckToolReq(tool="vitis", min_version=None, edition=None, required=False, note="Optional HLS"),
]

_LICENSE_INFO_LIST = LicenseCheckInfo(
    design="alice/counter",
    version="1.0.0",
    tool_requirements=_LICENSE_TOOL_REQS,
    check=None,
)

_LICENSE_INFO_CHECK_PASS = LicenseCheckInfo(
    design="alice/counter",
    version="1.0.0",
    tool_requirements=_LICENSE_TOOL_REQS,
    check=LicenseCheckVerdict(
        tool="vivado",
        edition="enterprise",
        meets_requirements=True,
        notes=["Vivado 2023.2 >= 2023.1", "Edition enterprise matches"],
    ),
)

_LICENSE_INFO_CHECK_FAIL = LicenseCheckInfo(
    design="alice/counter",
    version="1.0.0",
    tool_requirements=_LICENSE_TOOL_REQS,
    check=LicenseCheckVerdict(
        tool="vivado",
        edition="standard",
        meets_requirements=False,
        notes=["Edition standard does not match enterprise"],
    ),
)

_LICENSE_INFO_EMPTY = LicenseCheckInfo(
    design="alice/counter",
    version="1.0.0",
    tool_requirements=[],
    check=None,
)


def test_license_check_list_mode(monkeypatch) -> None:
    """license-check リストモード — ツール要件が表示される。"""

    def _fake_license_check(*_args, **_kwargs):
        return _LICENSE_INFO_LIST

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(main, ["license-check", "alice/counter:1.0.0"])
    assert result.exit_code == 0
    assert "vivado" in result.output
    assert "vitis" in result.output
    assert "Tool Requirements:" in result.output
    assert "Disclaimer:" in result.output


def test_license_check_json_mode(monkeypatch) -> None:
    """license-check JSON出力 — 有効なJSONが返される。"""

    def _fake_license_check(*_args, **_kwargs):
        return _LICENSE_INFO_LIST

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "license-check", "alice/counter:1.0.0"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["design"] == "alice/counter"
    assert data["version"] == "1.0.0"
    assert len(data["tool_requirements"]) == 2
    assert data["tool_requirements"][0]["tool"] == "vivado"
    assert data["check"] is None


def test_license_check_with_tool_and_edition(monkeypatch) -> None:
    """--tool/--edition指定でチェックモード、要件を満たす場合exit 0。"""

    def _fake_license_check(*_args, **_kwargs):
        return _LICENSE_INFO_CHECK_PASS

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["license-check", "alice/counter:1.0.0", "--tool", "vivado", "--edition", "enterprise"],
    )
    assert result.exit_code == 0
    assert "MEETS REQUIREMENTS" in result.output
    assert "\u2713" in result.output


def test_license_check_does_not_meet(monkeypatch) -> None:
    """要件を満たさない場合exit 3。"""

    def _fake_license_check(*_args, **_kwargs):
        return _LICENSE_INFO_CHECK_FAIL

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(main, ["license-check", "alice/counter:1.0.0", "--tool", "vivado", "--edition", "standard"])
    assert result.exit_code == 3
    assert "DOES NOT MEET REQUIREMENTS" in result.output
    assert "\u2717" in result.output


def test_license_check_empty_requirements(monkeypatch) -> None:
    """tool_requirements が空の場合 exit 1: GENERIC。ADR-008 で PERMISSION=2 との衝突を回避。"""

    def _fake_license_check(*_args, **_kwargs):
        return _LICENSE_INFO_EMPTY

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(main, ["license-check", "alice/counter:1.0.0"])
    assert result.exit_code == 1
    assert "No tool requirements defined." in result.output


@pytest.mark.parametrize(
    ("info", "args", "code"),
    [
        ("_LICENSE_INFO_CHECK_FAIL", ["--tool", "vivado", "--edition", "standard"], 3),
        ("_LICENSE_INFO_EMPTY", [], 1),
    ],
)
def test_license_check_json_keeps_the_exit_code(monkeypatch, info: str, args: list[str], code: int) -> None:
    """--json prints the result and still exits like the text output (#67)."""
    result_info = globals()[info]
    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", lambda *_a, **_kw: result_info)
    result = CliRunner().invoke(main, ["--json", "license-check", "alice/counter:1.0.0", *args])
    assert result.exit_code == code
    assert json.loads(result.output)["design"] == result_info.design


def test_license_check_error(monkeypatch) -> None:
    """SDKError時にexit code 1。"""
    from fabricgate.sdk.api import SDKError

    def _fake_license_check(*_args, **_kwargs):
        raise SDKError("[404] NOT_FOUND: Design not found", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.license_check.sdk_api.license_check", _fake_license_check)
    runner = CliRunner()
    result = runner.invoke(main, ["license-check", "alice/counter:1.0.0"])
    assert result.exit_code == 1


# ===========================================================================
# CLI-DIFF-001: diff command
# ===========================================================================


_DIFF_RESULT = VersionDiffResponse(
    base="1.0.0",
    head="2.0.0",
    summary=VersionDiffSummary(
        platforms_added=["xczu7ev/nanopynq"],
        platforms_removed=[],
        platforms_changed=["xczu7ev/pynq"],
    ),
    diff=[
        VersionDiffPlatform(
            platform="xczu7ev/pynq",
            fields=[
                VersionDiffField(field="bitstream_type", base=None, head="partial"),
                VersionDiffField(field="artifacts[0].sha256", base="aabb", head="cafe"),
                VersionDiffField(field="artifacts[0].size", base=262144, head=524288),
                VersionDiffField(
                    field="tool_requirements",
                    base=[],
                    head=[{"tool": "vivado", "min_version": "2024.1"}],
                ),
            ],
        ),
        VersionDiffPlatform(platform="xczu7ev/nanopynq", fields="added"),
    ],
)


def test_diff_text_output(monkeypatch) -> None:
    def _fake_diff(*_args, **_kwargs):
        return _DIFF_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])

    assert result.exit_code == 0
    assert "Diff: alice/counter  1.0.0 → 2.0.0" in result.output
    assert "Platforms added:   xczu7ev/nanopynq" in result.output
    assert "Platforms changed: xczu7ev/pynq" in result.output
    assert 'bitstream_type      null → "partial"' in result.output
    assert "artifacts[0].size   256 KB → 512 KB" in result.output
    assert "(added in 2.0.0)" in result.output


def test_diff_json_output(monkeypatch) -> None:
    def _fake_diff(*_args, **_kwargs):
        return _DIFF_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "diff", "alice/counter:2.0.0", "--base", "1.0.0"])

    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["base"] == "1.0.0"
    assert data["head"] == "2.0.0"
    assert data["summary"]["platforms_changed"] == ["xczu7ev/pynq"]


def test_diff_no_changes(monkeypatch) -> None:
    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="1.0.0+build.2",
            summary=VersionDiffSummary(),
            diff=[],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:1.0.0+build.2", "--base", "1.0.0"])

    assert result.exit_code == 0
    assert "Platforms added:   (none)" in result.output
    assert "No differences found." in result.output


def test_diff_platform_filter(monkeypatch) -> None:
    captured_kwargs: dict[str, object] = {}

    def _fake_diff(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _DIFF_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["diff", "alice/counter:2.0.0", "--base", "1.0.0", "--platform", "xczu7ev/pynq"],
    )

    assert result.exit_code == 0
    assert captured_kwargs["platform"] == "xczu7ev/pynq"


def test_diff_not_found_exit_1(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_diff(*_args, **_kwargs):
        raise SDKError("[404] NOT_FOUND: Design not found", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/missing:2.0.0", "--base", "1.0.0"])

    assert result.exit_code == 1


def test_diff_network_error_exit_4(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_diff(*_args, **_kwargs):
        raise SDKError("Network error: Connection refused", code=sdk_api.ExitKind.INFRA)

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])

    assert result.exit_code == 4


def test_diff_text_sanitizes_control_characters(monkeypatch) -> None:
    poisoned = VersionDiffResponse.model_construct(
        base="1.0.0",
        head="2.0.0",
        summary=VersionDiffSummary.model_construct(
            platforms_added=[],
            platforms_removed=[],
            platforms_changed=["xczu7ev/pynq\n\x1b[31m"],
        ),
        diff=[
            VersionDiffPlatform.model_construct(
                platform="xczu7ev/pynq\n\x1b[31m",
                fields=[VersionDiffField(field="bad\nfield", base="a", head="b")],
            )
        ],
    )

    def _fake_diff(*_args, **_kwargs):
        return poisoned

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])

    assert result.exit_code == 0
    assert "\x1b" not in result.output
    assert "bad\nfield" not in result.output


# ---------------------------------------------------------------------------
# watch
# ---------------------------------------------------------------------------


def test_watch_sdk_error(monkeypatch) -> None:
    def _raise(*_args, **_kwargs) -> None:
        raise sdk_api.SDKError("network failure", code=sdk_api.ExitKind.INFRA)

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["watch", "ns/blink:1.0.0"])
    assert result.exit_code == 4
    assert "network failure" in result.output


def test_watch_json_new_version_found(monkeypatch) -> None:
    def _fake_watch(*_args, **_kwargs):
        return WatchResult(
            design_name="ns/blink",
            new_version_found=True,
            latest_version="2.0.0",
            new_versions=["2.0.0"],
            platforms=["xc7z020/pynq"],
        )

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _fake_watch)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "watch", "ns/blink:1.0.0"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["new_version_found"] is True
    assert data["latest_version"] == "2.0.0"


def test_watch_json_no_new_version(monkeypatch) -> None:
    def _fake_watch(*_args, **_kwargs):
        return WatchResult(
            design_name="ns/blink",
            new_version_found=False,
            latest_version="1.0.0",
        )

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _fake_watch)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "watch", "ns/blink:1.0.0"])
    assert result.exit_code == 1
    data = json.loads(result.output)
    assert data["new_version_found"] is False


def test_watch_text_new_version_found(monkeypatch) -> None:
    def _fake_watch(*_args, **_kwargs):
        return WatchResult(
            design_name="ns/blink",
            new_version_found=True,
            latest_version="2.0.0",
            new_versions=["2.0.0"],
            platforms=["xc7z020/pynq"],
        )

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _fake_watch)
    runner = CliRunner()
    result = runner.invoke(main, ["watch", "ns/blink:1.0.0"])
    assert result.exit_code == 0
    assert "New version found" in result.output
    assert "ns/blink" in result.output
    assert "2.0.0" in result.output
    assert "xc7z020/pynq" in result.output


def test_watch_shell_text_uses_shell_wording(monkeypatch) -> None:
    """#165: spec §3.8b prints "New shell version found: <ns/design>:<version>" for --shell."""

    def _fake_watch(*_args, **_kwargs):
        return WatchResult(
            design_name="community/zcu104-shell",
            new_version_found=True,
            latest_version="1.3.0",
            new_versions=["1.3.0"],
            platforms=["zcu104/pynq"],
        )

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _fake_watch)
    result = CliRunner().invoke(main, ["watch", "--shell", "community/zcu104-shell", "--since-version", "1.2.0"])
    assert result.exit_code == 0
    assert result.output == "New shell version found: community/zcu104-shell:1.3.0\n"


def test_watch_text_no_new_version(monkeypatch) -> None:
    def _fake_watch(*_args, **_kwargs):
        return WatchResult(
            design_name="ns/blink",
            new_version_found=False,
            latest_version="1.0.0",
        )

    monkeypatch.setattr("fabricgate.cli.commands.watch.sdk_api.watch", _fake_watch)
    runner = CliRunner()
    result = runner.invoke(main, ["watch", "ns/blink:1.0.0"])
    assert result.exit_code == 1
    assert "No new version found" in result.output
    assert "ns/blink" in result.output
    assert "1.0.0" in result.output


# ---------------------------------------------------------------------------
# info (additional paths)
# ---------------------------------------------------------------------------


def test_info_sdk_error(monkeypatch) -> None:
    def _raise(*_args, **_kwargs) -> None:
        raise sdk_api.SDKError("not found", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["info", "ns/blink:1.0.0"])
    assert result.exit_code == 1
    assert "not found" in result.output


def test_info_json_output(monkeypatch) -> None:
    def _fake_info(*_args, **_kwargs):
        return DesignInfo(
            name="ns/blink",
            version="1.0.0",
            platforms=[
                PlatformEntry(
                    platform="xc7z020/pynq",
                    digest="sha256:" + "aa" * 32,
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", _fake_info)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "info", "ns/blink:1.0.0"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["name"] == "ns/blink"
    assert data["version"] == "1.0.0"


def test_info_all_optional_fields(monkeypatch) -> None:
    def _fake_info(*_args, **_kwargs):
        return DesignInfo(
            name="ns/blink",
            version="1.0.0",
            summary="Blink demo",
            license="MIT",
            author="Alice",
            repository="https://github.com/alice/blink",
            tags=["fpga", "zynq"],
            platforms=[
                PlatformEntry(
                    platform="xc7z020/pynq",
                    digest="sha256:" + "aa" * 32,
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", _fake_info)
    runner = CliRunner()
    result = runner.invoke(main, ["info", "ns/blink:1.0.0"])
    assert result.exit_code == 0
    # #172: values aligned after the longest label and a blank line before Platforms (CLI spec §3.5).
    assert result.output.startswith(
        "Name:       ns/blink\n"
        "Version:    1.0.0\n"
        "Summary:    Blink demo\n"
        "License:    MIT\n"
        "Author:     Alice\n"
        "Repository: https://github.com/alice/blink\n"
        "Tags:       fpga, zynq\n"
        "\n"
        "Platforms:\n"
    )


# ---------------------------------------------------------------------------
# verify (additional paths)
# ---------------------------------------------------------------------------


def test_verify_sdk_error(monkeypatch, tmp_path) -> None:
    def _raise(*_args, **_kwargs) -> None:
        raise sdk_api.SDKError("corrupt manifest", code=sdk_api.ExitKind.INVALID)

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["verify", str(tmp_path)])
    assert result.exit_code == 3
    assert "corrupt manifest" in result.output


def test_verify_json_output(monkeypatch, tmp_path) -> None:
    def _fake_verify(*_args, **_kwargs):
        return VerificationResult(
            design_ref="ns/blink:1.0.0",
            platform="xc7z020/pynq",
            directory=str(tmp_path),
            artifacts=[VerificationItem(file="design.bit", sha256="abc123", verified=True)],
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "verify", str(tmp_path)])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["design_ref"] == "ns/blink:1.0.0"
    assert data["artifacts"][0]["verified"] is True


def test_verify_json_failure_uses_exit_code_3(monkeypatch, tmp_path) -> None:
    def _fake_verify(*_args, **_kwargs):
        return VerificationResult(
            design_ref="ns/blink:1.0.0",
            platform="xc7z020/pynq",
            directory=str(tmp_path),
            artifacts=[VerificationItem(file="design.bit", sha256="abc123", verified=False)],
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "verify", str(tmp_path)])
    assert result.exit_code == 3
    assert json.loads(result.output)["artifacts"][0]["verified"] is False


def test_verify_success(monkeypatch, tmp_path) -> None:
    def _fake_verify(*_args, **_kwargs):
        return VerificationResult(
            design_ref="ns/blink:1.0.0",
            platform="xc7z020/pynq",
            directory=str(tmp_path),
            artifacts=[VerificationItem(file="design.bit", sha256="abc123", verified=True)],
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    runner = CliRunner()
    result = runner.invoke(main, ["verify", str(tmp_path)])
    assert result.exit_code == 0
    assert "All artifacts verified." in result.output


def _verified(tmp_path, **fields) -> VerificationResult:
    return VerificationResult(
        design_ref="ns/blink:1.0.0",
        platform="xc7z020/pynq",
        directory=str(tmp_path),
        artifacts=[VerificationItem(file="design.bit", sha256="abc123", verified=True)],
        **fields,
    )


def test_verify_passes_options_and_names_what_it_checked(monkeypatch, tmp_path) -> None:
    calls: list[dict[str, object]] = []

    def _fake_verify(directory, **kwargs):
        calls.append(kwargs)
        return _verified(tmp_path, manifest_verified=True, checked_ref="ns/blink:1.0.0", checked_platform="zcu104/pynq")

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    runner = CliRunner()
    # The global --platform is not the expected platform: a generic fallback pull would fail.
    result = runner.invoke(main, ["--platform", "kv260/pynq", "verify", str(tmp_path)])
    assert result.exit_code == 0
    assert calls[0]["ref"] is None and calls[0]["platform"] is None and calls[0]["offline"] is False
    assert "manifest matches ns/blink:1.0.0 (zcu104/pynq) (version from the manifest's design_ref" in result.output

    result = runner.invoke(main, ["verify", str(tmp_path), "--ref", "ns/blink:1.0.0", "--platform", "zcu104/pynq"])
    assert result.exit_code == 0
    assert (calls[1]["ref"], calls[1]["platform"]) == ("ns/blink:1.0.0", "zcu104/pynq")
    assert "manifest matches ns/blink:1.0.0 (zcu104/pynq)\n" in result.output


def test_verify_offline_says_the_manifest_was_not_checked(monkeypatch, tmp_path) -> None:
    calls: list[dict[str, object]] = []

    def _fake_verify(directory, **kwargs):
        calls.append(kwargs)
        return _verified(tmp_path)

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    result = CliRunner().invoke(main, ["verify", str(tmp_path), "--offline"])
    assert result.exit_code == 0
    assert calls[0]["offline"] is True
    assert "manifest not checked against the registry (--offline)" in result.output


def test_verify_lists_dependencies_shell_and_missing(monkeypatch, tmp_path) -> None:
    def _fake_verify(*_args, **_kwargs):
        checked = {"manifest_verified": True, "checked_platform": "xc7z020/pynq"}
        dep = _verified(tmp_path, **checked, checked_ref="ns/lib:1.2.0", yanked=True, yanked_reason="Old")
        dep.design_ref = "ns/lib:1.2.0"
        dep.artifacts[0].verified = False
        shell = _verified(tmp_path, **checked, checked_ref="ns/shell:2.0.0")
        shell.design_ref = "ns/shell:2.0.0"
        return _verified(
            tmp_path, **checked, checked_ref="ns/blink:1.0.0", dependencies=[dep], shells=[shell], missing=["ns/x"]
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    result = CliRunner().invoke(main, ["verify", str(tmp_path)])
    # A failed dependency artifact fails the command like a root one.
    assert result.exit_code == 3
    assert "Verifying dependency ns/lib:1.2.0 (xc7z020/pynq) ..." in result.output
    # Only the root's version may come from its own manifest; the others come from their paths.
    assert "  manifest matches ns/lib:1.2.0 (xc7z020/pynq)\n" in result.output
    assert "Verifying shell ns/shell:2.0.0 (xc7z020/pynq) ..." in result.output
    assert "Not pulled, not checked: ns/x" in result.output
    assert "ns/lib:1.2.0 is yanked: Old" in result.stderr


def test_verify_warns_about_a_yanked_version(monkeypatch, tmp_path) -> None:
    def _fake_verify(*_args, **_kwargs):
        return _verified(
            tmp_path,
            manifest_verified=True,
            checked_ref="ns/blink:1.0.0",
            checked_platform="xc7z020/pynq",
            yanked=True,
            yanked_reason="Timing bug",
        )

    monkeypatch.setattr("fabricgate.cli.commands.verify.sdk_api.verify", _fake_verify)
    result = CliRunner().invoke(main, ["--json", "verify", str(tmp_path)])
    assert result.exit_code == 0
    assert "ns/blink:1.0.0 is yanked: Timing bug" in result.stderr
    data = json.loads(result.stdout)
    assert (data["manifest_verified"], data["checked_platform"], data["yanked"]) == (True, "xc7z020/pynq", True)


# ---------------------------------------------------------------------------
# deprecate (additional paths) — lines 32, 34, 66
# ---------------------------------------------------------------------------


def test_deprecate_undo_with_message_fails() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["deprecate", "--undo", "--message", "upgrade", "alice/counter:1.0.0"])
    assert result.exit_code == 2
    assert "--message cannot be used with --undo" in result.output


def test_deprecate_undo_with_successor_fails() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["deprecate", "--undo", "--successor", "alice/counter:2.0.0", "alice/counter:1.0.0"])
    assert result.exit_code == 2
    assert "--successor cannot be used with --undo" in result.output


def test_deprecate_multiple_versions_text(monkeypatch) -> None:
    """count > 1 → 'N versions of ...' branch (line 66)."""

    def _fake_deprecate(*_args, **_kwargs):
        return [
            DeprecateResult(
                name="alice/counter",
                version="1.0.0",
                deprecated=True,
                deprecation_message="Old",
                successor=None,
            ),
            DeprecateResult(
                name="alice/counter",
                version="1.1.0",
                deprecated=True,
                deprecation_message="Old",
                successor=None,
            ),
        ]

    monkeypatch.setattr("fabricgate.cli.commands.deprecate.sdk_api.deprecate", _fake_deprecate)
    runner = CliRunner()
    result = runner.invoke(main, ["deprecate", "alice/counter", "1.0.0", "1.1.0", "--message", "Old"])
    assert result.exit_code == 0
    assert "2 versions of alice/counter" in result.output


# ---------------------------------------------------------------------------
# login (additional paths) — lines 21-24 (_on_user_code callback body)
# ---------------------------------------------------------------------------


def test_login_triggers_user_code_callback(monkeypatch) -> None:
    def _fake_login(registry: str, on_user_code, **_kwargs):
        on_user_code("https://login.example.com/activate", "ABCD-1234")
        return LoginResult(registry=registry, storage="file (~/.fabricgate)")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    runner = CliRunner()
    result = runner.invoke(main, ["login"])
    assert result.exit_code == 0
    assert "https://login.example.com/activate" in result.output
    assert "ABCD-1234" in result.output
    assert "Waiting for authorization" in result.output


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_login_user_code_reaches_the_terminal_without_control_characters(monkeypatch, json_flag) -> None:
    """The verification URL and code come from the registry: escape sequences and line breaks become ``?``."""

    def _fake_login(registry: str, on_user_code, **_kwargs):
        on_user_code("https://login.example.com/\x1b[2J\nactivate", "AB\x1b]0;x\x07CD")
        return LoginResult(registry=registry, storage="file (~/.fabricgate)")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, [*json_flag, "login"])
    assert result.exit_code == 0
    assert "\x1b" not in result.output and "\x07" not in result.output
    assert "  https://login.example.com/?[2J?activate\n" in result.output
    assert "  and enter code: AB?]0;x?CD\n" in result.output


def test_login_json_stdout_is_only_json(monkeypatch) -> None:
    """#163: with --json the guidance goes to stderr, so stdout parses as JSON."""

    def _fake_login(registry: str, on_user_code, **_kwargs):
        on_user_code("https://login.example.com/activate", "ABCD-1234")
        return LoginResult(registry=registry, storage="file (~/.fabricgate)")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, ["--json", "login"])
    assert result.exit_code == 0
    assert json.loads(result.stdout)["storage"] == "file (~/.fabricgate)"
    for text in ("Using registry", "https://login.example.com/activate", "ABCD-1234", "Waiting for authorization", "✓"):
        assert text in result.stderr


def test_login_json_failure_keeps_stdout_empty(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_login(registry: str, on_user_code, **_kwargs):
        on_user_code("https://login.example.com/activate", "ABCD-1234")
        raise SDKError("device code expired")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, ["--json", "login"])
    assert result.exit_code == 1
    assert result.stdout == ""
    assert "Waiting for authorization ... ✗" in result.stderr
    assert "device code expired" in result.stderr


@pytest.mark.parametrize("json_flag", [[], ["--json"]])
def test_login_failure_before_the_user_code_prints_no_cross(monkeypatch, json_flag) -> None:
    """No "Waiting for authorization ..." line was printed, so there is nothing for " ✗" to end."""
    from fabricgate.sdk.api import SDKError

    def _fake_login(**_kwargs):
        raise SDKError("connection refused")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, [*json_flag, "login"])
    assert result.exit_code == 1
    assert "✗" not in result.stdout
    assert "✗" not in result.stderr
    assert "connection refused" in result.stderr


def test_login_failure_after_the_user_code_ends_the_waiting_line(monkeypatch) -> None:
    from fabricgate.sdk.api import SDKError

    def _fake_login(registry: str, on_user_code, **_kwargs):
        on_user_code("https://login.example.com/activate", "ABCD-1234")
        raise SDKError("device code expired")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fake_login)
    result = CliRunner().invoke(main, ["login"])
    assert result.exit_code == 1
    assert "Waiting for authorization ... ✗\n" in result.stdout
    assert "device code expired" in result.stderr


# ---------------------------------------------------------------------------
# pull (additional paths) — lines 66-67 (json output)
# ---------------------------------------------------------------------------


def test_pull_json_output(monkeypatch) -> None:
    def _fake_pull(*_args, **_kwargs):
        return PullResult(
            name="ns/blink",
            version="1.0.0",
            platform="xc7z020/pynq",
            path="/tmp/blink",
            artifacts=["design.bit"],
            cached=False,
        )

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "pull", "ns/blink:1.0.0"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["name"] == "ns/blink"
    assert data["version"] == "1.0.0"


# ---------------------------------------------------------------------------
# token (additional paths) — lines 63-65 (empty list), 103 (revoke declined)
# ---------------------------------------------------------------------------


def test_token_revoke_declined(monkeypatch) -> None:
    revoked = False

    def _fake_revoke(*_args, **_kwargs):
        nonlocal revoked
        revoked = True

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", _fake_revoke)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "revoke", "42"], input="n\n")
    assert result.exit_code == 0
    assert revoked is False


# ---------------------------------------------------------------------------
# stats (additional paths) — lines 16, 64-65, 72, 87
# ---------------------------------------------------------------------------


def test_stats_namespace_no_top_designs(monkeypatch) -> None:
    """NamespaceStatsInfo with empty top_designs → '(no data)' branch (line 72)."""

    def _fake_stats(**_kwargs):
        return NamespaceStatsInfo(
            namespace="alice",
            total_downloads=0,
            top_designs=[],
            last_7d=0,
            last_30d=0,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["stats", "--namespace", "alice"])
    assert result.exit_code == 0
    assert "(no data)" in result.output


def test_stats_design_empty_series(monkeypatch) -> None:
    """DesignStatsInfo with empty series → covers lines 64-65, 87 ('(no data)')."""

    def _fake_stats(**_kwargs):
        return DesignStatsInfo(
            name="alice/counter",
            version=None,
            total_downloads=0,
            period="daily",
            series=[],
            last_7d=0,
            last_30d=0,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["stats", "alice/counter"])
    assert result.exit_code == 0
    assert "(no data)" in result.output


def test_stats_design_series_with_zero_downloads(monkeypatch) -> None:
    """Series point with downloads=0 triggers _render_ascii_bar early return (line 16)."""

    def _fake_stats(**_kwargs):
        return DesignStatsInfo(
            name="alice/counter",
            version=None,
            total_downloads=50,
            period="daily",
            series=[
                StatsSeriesItem(date="2026-04-01", downloads=0),
                StatsSeriesItem(date="2026-04-02", downloads=50),
            ],
            last_7d=50,
            last_30d=50,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["stats", "alice/counter"])
    assert result.exit_code == 0
    assert "2026-04-01" in result.output
    assert "2026-04-02" in result.output


# ---------------------------------------------------------------------------
# token (additional SDKError paths) — lines 63-65, 103
# ---------------------------------------------------------------------------


def test_token_list_sdk_error(monkeypatch) -> None:
    def _raise(**_kwargs) -> None:
        raise sdk_api.SDKError("unauthorized", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_list", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "list"])
    assert result.exit_code == 2
    assert "unauthorized" in result.output


def test_token_revoke_sdk_error(monkeypatch) -> None:
    def _raise(*_args, **_kwargs) -> None:
        raise sdk_api.SDKError("forbidden", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", _raise)
    runner = CliRunner()
    result = runner.invoke(main, ["token", "revoke", "--force", "42"])
    assert result.exit_code == 2
    assert "forbidden" in result.output


def test_token_revoke_json_output(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.token.sdk_api.token_revoke", lambda *_a, **_kw: None)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "token", "revoke", "--force", "42"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["revoked"] is True
    assert data["id"] == 42


# ---------------------------------------------------------------------------
# stats (json output path) — lines 64-65
# ---------------------------------------------------------------------------


def test_stats_json_output(monkeypatch) -> None:
    def _fake_stats(**_kwargs):
        return DesignStatsInfo(
            name="alice/counter",
            version=None,
            total_downloads=100,
            period="daily",
            series=[StatsSeriesItem(date="2026-04-01", downloads=100)],
            last_7d=100,
            last_30d=100,
        )

    monkeypatch.setattr("fabricgate.cli.commands.stats.sdk_api.stats", _fake_stats)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "stats", "alice/counter"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["name"] == "alice/counter"
    assert data["total_downloads"] == 100


# ---------------------------------------------------------------------------
# diff — format_size / _format_value edge cases + removed platform
# ---------------------------------------------------------------------------


def test_diff_format_size_bytes(monkeypatch) -> None:
    """artifacts[0].size < 1024 → '512 B' (integer bytes path, line 29)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="artifacts[0].size", base=512, head=800)],
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "512 B" in result.output
    assert "800 B" in result.output


def test_diff_format_size_fractional_kb(monkeypatch) -> None:
    """artifacts[0].size = 1536 bytes → '1.5 KB' (non-integer float path, line 32)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="artifacts[0].size", base=1536, head=2560)],
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "1.5 KB" in result.output
    assert "2.5 KB" in result.output


def test_diff_format_value_bool(monkeypatch) -> None:
    """bool values → 'false → true' (line 41 in _format_value)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="verified", base=False, head=True)],
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "false → true" in result.output


def test_diff_format_value_non_size_int(monkeypatch) -> None:
    """int field not ending in 'size' → str(value) (line 45 in _format_value)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="pin_count", base=4, head=8)],
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "4 → 8" in result.output


def test_diff_format_value_float(monkeypatch) -> None:
    """float value → str(value) (line 47 in _format_value)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(),
            diff=[
                VersionDiffPlatform(
                    platform="xczu7ev/pynq",
                    fields=[VersionDiffField(field="clock_freq", base=100.5, head=200.75)],
                )
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "100.5" in result.output
    assert "200.75" in result.output


def test_diff_removed_platform(monkeypatch) -> None:
    """fields='removed' → '(removed from <base>)' (lines 86-87 in _render_text)。"""

    def _fake_diff(*_args, **_kwargs):
        return VersionDiffResponse(
            base="1.0.0",
            head="2.0.0",
            summary=VersionDiffSummary(platforms_removed=["xczu7ev/pynq"]),
            diff=[
                VersionDiffPlatform(platform="xczu7ev/pynq", fields="removed"),
            ],
        )

    monkeypatch.setattr("fabricgate.cli.commands.diff.sdk_api.diff", _fake_diff)
    runner = CliRunner()
    result = runner.invoke(main, ["diff", "alice/counter:2.0.0", "--base", "1.0.0"])
    assert result.exit_code == 0
    assert "(removed from 1.0.0)" in result.output


# ---------------------------------------------------------------------------
# quota — size formatting (cli/formatting.py format_size)
# ---------------------------------------------------------------------------


def test_quota_bytes_size(monkeypatch) -> None:
    """used_bytes < 1024 → '512 B' (the "B" unit path of format_size)。"""

    def _fake_quota(**_kwargs):
        return QuotaResponse(
            namespace="alice",
            storage=QuotaStorageInfo(used_bytes=512, limit_bytes=1023, used_percent=50.1),
            versions_per_design=QuotaVersionsInfo(limit=100),
            designs=QuotaDesignsInfo(used=1, limit=200),
            file_size_limit_bytes=524_288_000,
        )

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota)
    runner = CliRunner()
    result = runner.invoke(main, ["quota", "--namespace", "alice"])
    assert result.exit_code == 0
    assert "512 B" in result.output


@pytest.mark.parametrize(
    ("used", "limit", "file_limit", "expected"),
    [
        (1024**3, 5 * 1024**3, 500 * 1024**2, ["   1 GB /    5 GB", "Max file size: 500 MB"]),
        (int(4.4 * 1024**3), 5 * 1024**3, 1536, ["4.4 GB /    5 GB", "Max file size: 1.5 KB"]),
    ],
)
def test_quota_sizes_use_the_diff_format(monkeypatch, used, limit, file_limit, expected) -> None:
    """quota prints sizes like diff: no decimal for whole numbers (#100)."""

    def _fake_quota(**_kwargs):
        return QuotaResponse(
            namespace="alice",
            storage=QuotaStorageInfo(used_bytes=used, limit_bytes=limit, used_percent=used / limit * 100),
            versions_per_design=QuotaVersionsInfo(limit=100),
            designs=QuotaDesignsInfo(used=1, limit=200),
            file_size_limit_bytes=file_limit,
        )

    monkeypatch.setattr("fabricgate.cli.commands.quota.sdk_api.quota", _fake_quota)
    result = CliRunner().invoke(main, ["quota", "--namespace", "alice"])
    assert result.exit_code == 0, result.output
    for text in expected:
        assert text in result.output


# ---------------------------------------------------------------------------
# webhook CLI — missing coverage paths
# ---------------------------------------------------------------------------


def test_webhook_create_with_design_text(monkeypatch) -> None:
    """webhook create テキスト出力で optional design フィールドが表示される (line 52)。"""

    def _fake_webhook_create(**_kwargs):
        return WebhookCreateResult(
            id=10,
            url="https://example.com/hook",
            events=["design.published"],
            design="alice/blink",
            secret="whsec_abcdef1234567890",
            status="active",
            created_at=datetime(2026, 3, 29, tzinfo=UTC),
        )

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_create", _fake_webhook_create)
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "webhook",
            "create",
            "--namespace",
            "alice",
            "--url",
            "https://example.com/hook",
            "--events",
            "design.published",
        ],
    )
    assert result.exit_code == 0
    assert "alice/blink" in result.output


def test_webhook_list_sdk_error_cli(monkeypatch) -> None:
    """webhook list SDKError → exit code 2 (lines 69-71)。"""

    def _fake_webhook_list(**_kwargs):
        raise sdk_api.SDKError("Not authenticated.", code=sdk_api.ExitKind.PERMISSION)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_list", _fake_webhook_list)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "list", "--namespace", "alice"])
    assert result.exit_code == 2


def test_webhook_delete_sdk_error_cli(monkeypatch) -> None:
    """webhook delete SDKError → exit code 1 (lines 104-106)。"""

    def _fake_webhook_delete(*_args, **_kwargs):
        raise sdk_api.SDKError("Not found.", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_delete", _fake_webhook_delete)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "delete", "99", "--namespace", "alice", "--force"])
    assert result.exit_code == 1


def test_webhook_delete_json_output_cli(monkeypatch) -> None:
    """webhook delete --json → {"deleted": true, "id": N} (line 109)。"""

    def _fake_webhook_delete(*_args, **_kwargs):
        return None

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_delete", _fake_webhook_delete)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "webhook", "delete", "10", "--namespace", "alice"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["deleted"] is True
    assert data["id"] == 10


def test_webhook_test_sdk_error_cli(monkeypatch) -> None:
    """webhook test SDKError → exit code 1 (lines 127-129)。"""

    def _fake_webhook_test(*_args, **_kwargs):
        raise sdk_api.SDKError("Webhook not found.", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_test", _fake_webhook_test)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "test", "99", "--namespace", "alice"])
    assert result.exit_code == 1


def test_webhook_test_json_output_cli(monkeypatch) -> None:
    """webhook test --json → JSON出力 (line 132)。"""

    def _fake_webhook_test(*_args, **_kwargs):
        return WebhookTestResult(delivered=True, status_code=200, duration_ms=50)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_test", _fake_webhook_test)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "webhook", "test", "10", "--namespace", "alice"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert data["delivered"] is True
    assert data["status_code"] == 200


def test_webhook_deliveries_sdk_error_cli(monkeypatch) -> None:
    """webhook deliveries SDKError → exit code 1 (lines 153-155)。"""

    def _fake_webhook_deliveries(*_args, **_kwargs):
        raise sdk_api.SDKError("Webhook not found.", code=sdk_api.ExitKind.NOT_FOUND)

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_deliveries", _fake_webhook_deliveries)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "deliveries", "99", "--namespace", "alice"])
    assert result.exit_code == 1


def test_webhook_deliveries_json_output_cli(monkeypatch) -> None:
    """webhook deliveries --json → JSON配列出力 (line 158)。"""

    def _fake_webhook_deliveries(*_args, **_kwargs):
        return _WEBHOOK_DELIVERIES

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_deliveries", _fake_webhook_deliveries)
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "webhook", "deliveries", "10", "--namespace", "alice"])
    assert result.exit_code == 0
    data = json.loads(result.output)
    assert isinstance(data, list)
    assert data[0]["id"] == "d-001"


def test_webhook_deliveries_empty_cli(monkeypatch) -> None:
    """webhook deliveries 0件 → 'No deliveries found.' (lines 161-162)。"""

    def _fake_webhook_deliveries(*_args, **_kwargs):
        return []

    monkeypatch.setattr("fabricgate.cli.commands.webhook.sdk_api.webhook_deliveries", _fake_webhook_deliveries)
    runner = CliRunner()
    result = runner.invoke(main, ["webhook", "deliveries", "10", "--namespace", "alice"])
    assert result.exit_code == 0
    assert "No deliveries found." in result.output


def test_exit_code_table_covers_every_failure_kind() -> None:
    from fabricgate.cli.exit_codes import EXIT_CODE
    from fabricgate.client.errors import FailureKind

    # Every semantic kind must have an exit code (no KeyError fallthrough).
    assert set(EXIT_CODE) == set(FailureKind)
    assert EXIT_CODE[FailureKind.PERMISSION] == 2
    assert EXIT_CODE[FailureKind.UNRESOLVABLE] == 5
    assert EXIT_CODE[FailureKind.SHELL_NOT_FOUND] == 6


class TestUnsupportedCommandsAreHidden:
    """webhook calls registry endpoints that do not exist yet (issue #6).

    It stays importable so the implementation is not lost, but it must not
    appear in `--help`, where it would advertise a surface that 404s. token is
    listed again now that the registry implements API keys.
    """

    def test_hidden_from_help(self):
        result = CliRunner().invoke(main, ["--help"])
        assert result.exit_code == 0, result.output
        assert "token" in result.output
        assert "webhook" not in result.output

    def test_still_registered(self):
        from fabricgate.cli.commands.token import token_group
        from fabricgate.cli.commands.webhook import webhook_group

        assert token_group.hidden is False
        assert webhook_group.hidden is True
        assert {"token", "webhook"} <= set(main.commands)


# ---------------------------------------------------------------------------
# push — --artifact-url
# ---------------------------------------------------------------------------

_BIT_URL = "https://github.com/acme/blink/releases/download/v1/design.bit"
_HWH_URL = "https://raw.githubusercontent.com/acme/blink/main/design.hwh"


def test_push_artifact_url_forwards_mapping(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["push", str(tmp_path), "--artifact-url", f"design.bit={_BIT_URL}", "--artifact-url", f"design.hwh={_HWH_URL}"],
    )
    assert result.exit_code == 0, result.output
    assert captured_kwargs["artifact_urls"] == {"design.bit": _BIT_URL, "design.hwh": _HWH_URL}


def test_push_artifact_url_rejects_malformed_value(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_k: _PUSH_RESULT)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path), "--artifact-url", "design.bit"])
    assert result.exit_code == 2
    assert "<filename>=<url>" in result.output


def test_push_artifact_url_rejects_duplicate_filename(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_k: _PUSH_RESULT)
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["push", str(tmp_path), "--artifact-url", f"design.bit={_BIT_URL}", "--artifact-url", f"design.bit={_HWH_URL}"],
    )
    assert result.exit_code == 2
    assert "design.bit" in result.output


def test_push_without_artifact_url_passes_none(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    runner = CliRunner()
    result = runner.invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 0
    assert captured_kwargs["artifact_urls"] is None


# ---------------------------------------------------------------------------
# push — --add-platform
# ---------------------------------------------------------------------------


def test_push_add_platform_passes_ids_and_prints_added(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    # Adding a platform never offers promotion, so the project is not read for it.
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _d: pytest.fail("read for promotion"))
    result = CliRunner().invoke(
        main,
        ["push", str(tmp_path), "--add-platform", "xc7z020/pynq", "--add-platform", "xc7z020/linux-fpgamgr"],
    )
    assert result.exit_code == 0, result.output
    assert captured_kwargs["add_platforms"] == ["xc7z020/pynq", "xc7z020/linux-fpgamgr"]
    assert result.output.strip() == "Added to test-ns/blink:1.0.0: xc7z020/pynq, xc7z020/linux-fpgamgr"


def test_push_add_platform_json_output(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_k: _PUSH_RESULT)
    result = CliRunner().invoke(main, ["--json", "push", str(tmp_path), "--add-platform", "xc7z020/pynq"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.output) == _PUSH_RESULT.model_dump(mode="json")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        pytest.param(["--add-platform", "bad"], ["bad", "<board_id>/<runtime>"], id="not-a-platform-id"),
        pytest.param(["--add-platform", "a/b", "--add-platform", "a/b"], ["more than once"], id="duplicate"),
        pytest.param(["--add-platform", "a/b", "--yes"], ["--yes cannot be used with --add-platform"], id="yes"),
    ],
)
def test_push_add_platform_usage_errors(monkeypatch, tmp_path, args: list[str], expected: list[str]) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_k: pytest.fail("pushed"))
    result = CliRunner().invoke(main, ["push", str(tmp_path), *args])
    assert result.exit_code == 2, result.output
    for text in expected:
        assert text in result.output


def test_push_without_add_platform_passes_none(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}

    def _fake_push(*_args, **kwargs):
        captured_kwargs.update(kwargs)
        return _PUSH_RESULT

    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", _fake_push)
    result = CliRunner().invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert captured_kwargs["add_platforms"] is None


# ---------------------------------------------------------------------------
# info --json — artifacts[].source
# ---------------------------------------------------------------------------


def _info_with_artifact(source: str | None) -> DesignInfo:
    from fabricgate.models.api.responses import ApiPlatformEntry, ArtifactInfo

    artifact = {"filename": "design.bit", "sha256": "b" * 64, "size": 4}
    if source is not None:
        artifact["source"] = source
    return DesignInfo(
        name="test-ns/blink",
        version="1.0.0",
        platforms=[
            ApiPlatformEntry(
                platform="xc7z020/pynq",
                digest="sha256:" + "a" * 64,
                artifacts=[ArtifactInfo.model_validate(artifact)],
            )
        ],
    )


def test_info_json_surfaces_artifact_source(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", lambda *_a, **_k: _info_with_artifact("external"))
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    assert payload["platforms"][0]["artifacts"][0]["source"] == "external"


def test_info_json_artifact_source_absent_on_older_server(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", lambda *_a, **_k: _info_with_artifact(None))
    runner = CliRunner()
    result = runner.invoke(main, ["--json", "info", "test-ns/blink:1.0.0"])
    assert result.exit_code == 0
    payload = json.loads(result.output)
    artifact = payload["platforms"][0]["artifacts"][0]
    assert artifact["filename"] == "design.bit"
    assert artifact["source"] is None


def test_yank_uses_fabricgate_token_env_and_never_prints_it(monkeypatch) -> None:
    """FABRICGATE_TOKEN is sent as Bearer and appears in neither --json output nor error messages."""
    import fabricgate.client.auth as auth_module
    from fabricgate.client.registry_client import RegistryError
    from fabricgate.models.api.errors import ErrorDetail, ErrorResponse
    from fabricgate.models.api.responses import YankResponse
    from fabricgate.sdk.designs import lifecycle

    secret = "fgk_SecretKeyMustNotLeak123"
    monkeypatch.setenv("FABRICGATE_TOKEN", secret)
    monkeypatch.setattr(auth_module, "_try_keyring_load", lambda _registry: None)
    tokens: list[str | None] = []
    fail = {"on": False}

    class _FakeClient:
        def __init__(self, base_url: str, token: str | None = None) -> None:
            tokens.append(token)

        def __enter__(self):
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def yank_version(self, namespace, design, version, reason):
            if fail["on"]:
                raise RegistryError(401, ErrorResponse(error=ErrorDetail(code="UNAUTHORIZED", message="bad key")))
            return YankResponse(name=f"{namespace}/{design}", version=version, yanked=True, yanked_reason=reason)

    monkeypatch.setattr(lifecycle, "RegistryClient", _FakeClient)
    runner = CliRunner()

    result = runner.invoke(main, ["--json", "yank", "test-ns/blink:1.0.0", "--reason", "broken"])
    assert result.exit_code == 0, result.output
    assert tokens == [secret]
    assert secret not in result.output

    fail["on"] = True
    result = runner.invoke(main, ["--json", "yank", "test-ns/blink:1.0.0"])
    assert result.exit_code == 2
    assert secret not in result.output


@pytest.mark.parametrize(
    "config_text",
    [
        "registry_url: https://x\n",
        "registry: [\n",
        "https://x/api/v1\n",
        "- registry: https://x\n",
        pytest.param(_TOO_DEEP_YAML, id="nested-too-deeply"),
    ],
)
def test_invalid_config_is_reported_without_traceback(monkeypatch, tmp_path, config_text: str) -> None:
    """#69: an unknown key or a YAML error in config.yaml is one error line and exit 3."""
    import fabricgate.client.config as config_mod

    cfg = tmp_path / "config.yaml"
    cfg.write_text(config_text)
    monkeypatch.setattr(config_mod, "_DEFAULT_CONFIG_FILE", cfg)
    result = CliRunner().invoke(main, ["list"])
    assert result.exit_code == 3
    assert "invalid configuration" in result.output + result.stderr_bytes.decode()
    assert "Traceback" not in result.output


def test_invalid_fg_platform_is_reported_without_traceback(monkeypatch, tmp_path) -> None:
    import fabricgate.client.config as config_mod

    monkeypatch.setattr(config_mod, "_DEFAULT_CONFIG_FILE", tmp_path / "none.yaml")
    monkeypatch.setenv("FG_PLATFORM", "ZCU104/pynq")
    result = CliRunner().invoke(main, ["list"])
    assert result.exit_code == 3


def test_diff_handles_an_empty_field_list(monkeypatch) -> None:
    """#69: a platform entry with fields=[] does not crash max()."""
    from fabricgate.models.api.responses import VersionDiffPlatform, VersionDiffSummary

    monkeypatch.setattr(
        "fabricgate.cli.commands.diff.sdk_api.diff",
        lambda *_a, **_kw: VersionDiffResponse(
            base="1.0.0",
            head="1.1.0",
            summary=VersionDiffSummary(platforms_changed=["zcu104/pynq"]),
            diff=[VersionDiffPlatform(platform="zcu104/pynq", fields=[])],
        ),
    )
    result = CliRunner().invoke(main, ["diff", "a/b:1.1.0", "--base", "1.0.0"])
    assert result.exit_code == 0, result.output


def test_stats_weekly_omits_last_7d_line(monkeypatch) -> None:
    """#71: weekly / monthly results carry no last_7d / last_30d, and the line is left out."""
    monkeypatch.setattr(
        "fabricgate.cli.commands.stats.sdk_api.stats",
        lambda **_kw: DesignStatsInfo(
            name="alice/fpga-uart",
            total_downloads=200,
            period="weekly",
            series=[StatsSeriesItem(date="2026-03-01", downloads=200)],
        ),
    )
    result = CliRunner().invoke(main, ["stats", "alice/fpga-uart", "--period", "weekly"])
    assert result.exit_code == 0, result.output
    assert "Last 7d" not in result.output


# ---------------------------------------------------------------------------
# Registry-supplied text in the terminal (GHSA-52f8-qqmp-xqw6)
# ---------------------------------------------------------------------------

# An OSC title change, a bell, a bidi override and line breaks, as a publisher could write them.
_EVIL = "evil\x1b]0;pwned\x07\u202e\r\nx"
_CONTROLS = ("\x1b", "\x07", "\u202e", "\r")


def _evil_outputs() -> list[tuple[str, str, object, list[str]]]:
    from fabricgate.models.cli import (
        DesignInfo,
        LicenseCheckInfo,
        LicenseCheckToolReq,
        LicenseCheckVerdict,
        VerificationItem,
        VerificationResult,
        WatchResult,
    )

    platform = PlatformEntry.model_construct(platform=_EVIL, digest="sha256:" + "a" * 64)
    verified = VerificationResult.model_construct(
        design_ref="ns/x:1.0.0",
        platform="a/pynq",
        directory="d",
        artifacts=[VerificationItem(file=_EVIL, sha256="a" * 64, verified=True)],
        yanked=True,
        yanked_reason=_EVIL,
        checked_ref="ns/x:1.0.0",
        dependencies=[],
        shells=[],
        missing=[],
        manifest_verified=True,
        checked_platform="a/pynq",
    )
    req = LicenseCheckToolReq(tool=_EVIL, min_version=_EVIL, edition=_EVIL, note=_EVIL)
    when = datetime(2026, 1, 1, tzinfo=UTC)
    yanked = YankResult.model_construct(name=_EVIL, version=_EVIL, yanked=True, yanked_reason=_EVIL)
    deprecated = DeprecateResult.model_construct(
        name=_EVIL, version=_EVIL, deprecated=True, deprecation_message=_EVIL, successor=_EVIL
    )
    return [
        (
            "info.sdk_api.info",
            "info",
            DesignInfo.model_construct(
                name=_EVIL,
                version=_EVIL,
                summary=_EVIL,
                license=_EVIL,
                author=_EVIL,
                repository=_EVIL,
                tags=[_EVIL],
                platforms=[platform],
            ),
            ["info", "ns/x:1.0.0"],
        ),
        (
            "search.sdk_api.search",
            "search",
            SearchResults(
                [SearchResult.model_construct(name=_EVIL, version=_EVIL, summary=_EVIL, platforms=[_EVIL])], total=1
            ),
            ["search", "x"],
        ),
        (
            "list_cmd.sdk_api.list_remote",
            "list",
            RemoteDesigns(
                [
                    DesignSummary.model_construct(
                        name=_EVIL,
                        latest_version=_EVIL,
                        platforms=[_EVIL, _EVIL],
                        tags=[],
                        updated_at=datetime(2026, 3, 17, tzinfo=UTC),
                    )
                ],
                total=1,
            ),
            ["list", "--remote", "--namespace", "ns"],
        ),
        (
            "watch.sdk_api.watch",
            "watch",
            WatchResult.model_construct(
                design_name=_EVIL, new_version_found=True, latest_version=_EVIL, new_versions=[_EVIL], platforms=[_EVIL]
            ),
            ["watch", "ns/x:1.0.0"],
        ),
        (
            "pull.sdk_api.pull",
            "pull",
            PullResult.model_construct(
                name="ns/x",
                version="1.0.0",
                platform="a/pynq",
                path="/tmp/out",
                artifacts=[_EVIL],
                cached=False,
                dependencies=[_EVIL],
                shell=_EVIL,
                deprecated_warning=_EVIL,
                yanked_warning=_EVIL,
                shell_yanked_warning=_EVIL,
                dependency_yanked_warnings=[_EVIL],
                fallback_from=_EVIL,
            ),
            ["pull", "ns/x:1.0.0"],
        ),
        ("verify.sdk_api.verify", "verify", verified, ["verify", "."]),
        (
            "diff.sdk_api.diff",
            "diff",
            VersionDiffResponse.model_construct(
                base=_EVIL,
                head=_EVIL,
                summary=VersionDiffSummary.model_construct(
                    platforms_added=[_EVIL], platforms_removed=[], platforms_changed=[]
                ),
                diff=[
                    VersionDiffPlatform.model_construct(
                        platform=_EVIL, fields=[VersionDiffField(field=_EVIL, base=_EVIL, head=[_EVIL])]
                    )
                ],
            ),
            ["diff", "ns/x:2.0.0", "--base", "1.0.0"],
        ),
        (
            "license_check.sdk_api.license_check",
            "license-check list",
            LicenseCheckInfo(design=_EVIL, version=_EVIL, tool_requirements=[req], disclaimer=_EVIL),
            ["license-check", "ns/x:1.0.0"],
        ),
        (
            "license_check.sdk_api.license_check",
            "license-check no requirements",
            LicenseCheckInfo(design=_EVIL, version="1.0.0", tool_requirements=[], disclaimer=_EVIL),
            ["license-check", "ns/x:1.0.0"],
        ),
        (
            "license_check.sdk_api.license_check",
            "license-check --tool",
            LicenseCheckInfo(
                design="ns/x",
                version="1.0.0",
                tool_requirements=[req],
                check=LicenseCheckVerdict(tool=_EVIL, edition=_EVIL, meets_requirements=True, notes=[_EVIL]),
            ),
            ["license-check", "ns/x:1.0.0", "--tool", "vivado"],
        ),
        (
            "token.sdk_api.token_create",
            "token create",
            TokenCreateResult.model_construct(id=1, name=_EVIL, key=_EVIL, scopes=[_EVIL], expires_at=None),
            ["token", "create", "--name", "x"],
        ),
        (
            "token.sdk_api.token_list",
            "token list",
            [TokenInfo.model_construct(id=1, name=_EVIL, scopes=[_EVIL], created_at=when)],
            ["token", "list"],
        ),
        (
            "webhook.sdk_api.webhook_create",
            "webhook create",
            WebhookCreateResult.model_construct(
                id=1, url=_EVIL, events=[_EVIL], design=_EVIL, secret=_EVIL, status=_EVIL, created_at=when
            ),
            ["webhook", "create", "--namespace", "ns", "--url", "https://example.com/h", "--events", "x"],
        ),
        (
            "webhook.sdk_api.webhook_list",
            "webhook list",
            [WebhookItem.model_construct(id=1, url=_EVIL, events=[_EVIL], status=_EVIL, created_at=when)],
            ["webhook", "list", "--namespace", "ns"],
        ),
        (
            "webhook.sdk_api.webhook_deliveries",
            "webhook deliveries",
            [
                WebhookDeliveryItem.model_construct(
                    id=_EVIL, event=_EVIL, status_code=200, duration_ms=5, delivered_at=when
                )
            ],
            ["webhook", "deliveries", "1", "--namespace", "ns"],
        ),
        (
            "quota.sdk_api.quota",
            "quota",
            QuotaResponse.model_construct(
                namespace=_EVIL,
                storage=QuotaStorageInfo(used_bytes=1, limit_bytes=2, used_percent=50.0),
                versions_per_design=QuotaVersionsInfo(limit=1),
                designs=QuotaDesignsInfo(used=0, limit=1),
                file_size_limit_bytes=1,
            ),
            ["quota"],
        ),
        (
            "stats.sdk_api.stats",
            "stats --namespace",
            NamespaceStatsInfo.model_construct(
                namespace=_EVIL,
                total_downloads=1,
                top_designs=[StatsTopDesign.model_construct(name=_EVIL, total_downloads=1)],
                last_7d=1,
                last_30d=1,
            ),
            ["stats", "--namespace", "ns"],
        ),
        (
            "stats.sdk_api.stats",
            "stats design",
            DesignStatsInfo.model_construct(
                name=_EVIL,
                version=_EVIL,
                total_downloads=1,
                period=_EVIL,
                series=[StatsSeriesItem.model_construct(date=_EVIL, downloads=1)],
                last_7d=None,
                last_30d=None,
            ),
            ["stats", "ns/x"],
        ),
        ("yank.sdk_api.yank", "yank one", [yanked], ["yank", "ns/x", "1.0.0", "--reason", _EVIL]),
        ("yank.sdk_api.yank", "yank many", [yanked, yanked], ["yank", "ns/x", "--reason", _EVIL]),
        (
            "deprecate.sdk_api.deprecate",
            "deprecate one",
            [deprecated],
            ["deprecate", "--message", _EVIL, "--successor", _EVIL, "ns/x", "1.0.0"],
        ),
        (
            "deprecate.sdk_api.deprecate",
            "deprecate many",
            [deprecated, deprecated],
            ["deprecate", "--message", _EVIL, "--successor", _EVIL, "ns/x"],
        ),
    ]


@pytest.mark.parametrize(
    ("target", "label", "value", "args"), _evil_outputs(), ids=lambda v: v if isinstance(v, str) else ""
)
def test_registry_text_reaches_the_terminal_without_control_characters(
    monkeypatch, target: str, label: str, value: object, args: list[str]
) -> None:
    """GHSA-52f8-qqmp-xqw6: text a publisher controls is printed with control characters replaced."""
    monkeypatch.setattr(f"fabricgate.cli.commands.{target}", lambda *_a, **_kw: value)
    result = CliRunner().invoke(main, args)
    printed = result.stdout + result.stderr
    # A crash part way through would print only the fields before it; a deliberate exit code is fine.
    assert result.exception is None or isinstance(result.exception, SystemExit), (label, result.exception)
    assert "evil?" in printed, (label, printed)
    assert not any(c in printed for c in _CONTROLS), (label, printed)


def test_push_text_reaches_the_terminal_without_control_characters(monkeypatch, tmp_path) -> None:
    pushed = PushResult.model_construct(
        name=_EVIL,
        version=_EVIL,
        platforms=[],
        published_at=datetime(2026, 1, 1, tzinfo=UTC),
        quota_warning=_EVIL,
        sha_warning=_EVIL,
    )
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_kw: pushed)
    result = CliRunner().invoke(main, ["push", str(tmp_path)])
    printed = result.stdout + result.stderr
    assert result.exit_code == 0, printed
    assert "Published: evil?" in result.stdout
    assert not any(c in printed for c in _CONTROLS), printed


def test_error_messages_reach_the_terminal_without_control_characters(monkeypatch) -> None:
    """An SDKError can quote the registry (its message, a manifest's artifact name); its lines are sanitized."""

    def _fail(*_a, **_kw):
        raise sdk_api.SDKError(f"Digest mismatch for {_EVIL}\nsecond line")

    monkeypatch.setattr("fabricgate.cli.commands.info.sdk_api.info", _fail)
    result = CliRunner().invoke(main, ["info", "ns/x:1.0.0"])
    assert result.exit_code == 1
    assert "Digest mismatch for evil?" in result.stderr
    assert "\nsecond line" in result.stderr  # the message's own line break stays
    assert not any(c in result.stderr for c in _CONTROLS)


def test_pull_progress_label_is_plain_sanitized_text(monkeypatch) -> None:
    """The progress label names a manifest's file: no escape sequences and no Rich markup."""
    import io

    from rich.console import Console

    buffer = io.StringIO()
    monkeypatch.setattr(
        "fabricgate.cli.commands.pull.Console",
        lambda **_kw: Console(file=buffer, force_terminal=True, width=200),
    )

    def _fake_pull(*_a, on_progress, **_kw):
        on_progress(f"ns/x:1.0.0 [bold red]{_EVIL}", 1, 1)
        return PullResult(name="ns/x", version="1.0.0", platform="a/pynq", path="/tmp/out", artifacts=[], cached=False)

    monkeypatch.setattr("fabricgate.cli.commands.pull.sdk_api.pull", _fake_pull)
    result = CliRunner().invoke(main, ["pull", "ns/x:1.0.0"])
    assert result.exit_code == 0, result.output
    shown = buffer.getvalue()
    assert "[bold red]evil?" in shown
    assert "\x1b]0;pwned" not in shown  # the OSC introducer was replaced
    assert "\u202e" not in shown


def test_sanitize_keeps_spaces_and_replaces_controls() -> None:
    from fabricgate.cli.formatting import sanitize, sanitize_lines

    assert sanitize("日本語\u3000説明\u00a0x") == "日本語\u3000説明\u00a0x"
    assert sanitize("a\x1b[31mb\u202ec\nd\u2028e") == "a?[31mb?c?d?e"
    assert sanitize_lines("a\x07\nb") == "a?\nb"


def test_login_error_reaches_the_terminal_without_control_characters(monkeypatch) -> None:
    def _fail(**_kw):
        raise sdk_api.SDKError(f"[400] INVALID: {_EVIL}")

    monkeypatch.setattr("fabricgate.cli.commands.login.sdk_api.login", _fail)
    result = CliRunner().invoke(main, ["login"])
    assert "evil?" in result.stderr
    assert not any(c in result.stderr for c in _CONTROLS)


# ---------------------------------------------------------------------------
# Inputs that ended in a traceback (#158, #159, #161)
# ---------------------------------------------------------------------------

_CLOSED = {"FG_REGISTRY": "http://127.0.0.1:9/api/v1"}  # nothing leaves the machine


@pytest.mark.parametrize("args", [["search", "foo"], ["login"], ["verify", "."]], ids=["search", "login", "verify"])
def test_malformed_registry_url_exits_3(args: list[str]) -> None:
    """#158: a typo in the port is invalid configuration (exit 3), for login --registry too."""
    bad = "https://registry.example:80a/api/v1"
    full = ["--registry", bad, *args] if args[0] != "login" else ["login", "--registry", bad]
    result = CliRunner().invoke(main, full)
    assert result.exit_code == 3, result.output
    assert "Invalid registry URL" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize(
    "proxy",
    [
        "socks://127.0.0.1:1080/",
        "socks5://127.0.0.1:1080/",
        "http://alice:Pw0rd/X@127.0.0.1:3128",
        "http://alice:Pw0rd@a..b:3128",
    ],
    ids=["unknown-scheme", "socksio-missing", "slash-in-password", "idna-host"],
)
def test_unusable_proxy_setting_exits_3(monkeypatch, proxy: str) -> None:
    """#296: a traceback (exit 1), or an "Invalid registry URL" that quoted a part of the proxy password.

    #298: a proxy host IDNA cannot encode fails only when connecting, and was blamed on the registry URL.
    """
    import sys

    def _no_dns(host, *args, **kwargs):
        host.encode("idna")  # fails before any DNS request
        pytest.fail(f"{host} was looked up")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    monkeypatch.setitem(sys.modules, "socksio", None)
    monkeypatch.setattr("_socket.getaddrinfo", _no_dns)  # under socket.getaddrinfo, which the client looks for

    result = CliRunner().invoke(main, ["--registry", _CLOSED["FG_REGISTRY"], "search", "foo"], env={"ALL_PROXY": proxy})

    assert result.exit_code == 3, result.output
    assert "Cannot use the proxy settings" in result.stderr
    assert "Invalid registry URL" not in result.stderr
    assert "Pw0rd" not in result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


_INDEX = (
    "schema: fabricgate-index/v1\nname: ns/x\nversion: 1.0.0\n"
    "platforms:\n  - platform: zcu104/pynq\n    digest: sha256:" + "a" * 64 + "\n"
)


@pytest.mark.parametrize(
    ("index", "manifest"),
    [
        (b"name: [\n", None),
        (b"name: ns/x\nversion: v1\n", None),
        ("# \u65e5\u672c\n".encode("shift_jis") + _INDEX.encode(), None),
        (_INDEX.encode(), b"runtime: [\n"),
    ],
    ids=["index-yaml", "index-schema", "index-not-utf8", "manifest-yaml"],
)
def test_push_reports_a_broken_project_with_exit_3(tmp_path, index: bytes, manifest: bytes | None) -> None:
    """#159: the CLI's pre-scan leaves a broken index or manifest to the SDK, which exits 3."""
    (tmp_path / "fabricgate-index.yaml").write_bytes(index)
    if manifest is not None:
        (tmp_path / "zcu104" / "pynq").mkdir(parents=True)
        (tmp_path / "zcu104" / "pynq" / "manifest.yaml").write_bytes(manifest)
    result = CliRunner().invoke(main, ["push", str(tmp_path)], env=_CLOSED)
    assert result.exit_code == 3, result.output
    assert result.exception is None or isinstance(result.exception, SystemExit)


@pytest.mark.parametrize("args", [[], ["--yes"]], ids=["plain", "yes"])
def test_push_refuses_a_device_family_not_in_board_id_form(tmp_path, args: list[str]) -> None:
    """#243: exit 3 naming device_family, before anything is sent.

    With --yes, the promotion target would come from the board ID (generic-xczu7ev), so the
    manifest's own error must not be replaced by a promotion message.
    """
    board = "custom-xczu7ev-ffvc1156"
    platform_dir = tmp_path / board / "pynq"
    platform_dir.mkdir(parents=True)
    artifacts = {}
    for kind, name in (("bitstream", "design.bit"), ("hwh", "design.hwh")):
        (platform_dir / name).write_bytes(name.encode())
        artifacts[kind] = {"file": name, "sha256": hashlib.sha256(name.encode()).hexdigest()}
    manifest = {
        "runtime": "pynq",
        "board": board,
        "device_family": "XCZU7EV",
        "design_ref": "ns/x:1.0.0",
        "design_portability": "axi-only",
        "artifacts": artifacts,
    }
    (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    (tmp_path / "fabricgate-index.yaml").write_text(_INDEX.replace("zcu104/pynq", f"{board}/pynq"))

    result = CliRunner().invoke(main, ["push", str(tmp_path), *args], env=_CLOSED)

    assert result.exit_code == 3, result.output
    assert "Invalid platform manifest" in result.stderr
    assert "device_family" in result.stderr
    assert "--yes" not in result.stderr  # not "--yes requires axi-only design" (exit 1)


@pytest.mark.parametrize("args", [[], ["--yes"]], ids=["plain", "yes"])
@pytest.mark.parametrize(
    ("mutator", "expected_field"),
    [
        ("design_ref", "design_ref"),
        ("board", "board"),
        ("anchor", "YAML anchors and aliases"),
    ],
)
def test_push_rejects_manifest_precheck_failures_with_exit_3(
    tmp_path: Path, args: list[str], mutator: str, expected_field: str
) -> None:
    """#207: push fails with exit 3 naming the platform and mismatching field before any upload."""
    board = "custom-xczu7ev-ffvc1156"
    platform = f"{board}/pynq"
    platform_dir = tmp_path / board / "pynq"
    platform_dir.mkdir(parents=True)
    artifacts = {}
    for kind, name in (("bitstream", "design.bit"), ("hwh", "design.hwh")):
        (platform_dir / name).write_bytes(name.encode())
        artifacts[kind] = {"file": name, "sha256": hashlib.sha256(name.encode()).hexdigest()}
    manifest: dict[str, object] = {
        "runtime": "pynq",
        "board": "zcu104" if mutator == "board" else board,
        "device_family": "xczu7ev",
        "design_ref": "ns/x:0.9.0" if mutator == "design_ref" else "ns/x:1.0.0",
        "design_portability": "axi-only",
        "artifacts": artifacts,
    }
    manifest_text = yaml.safe_dump(manifest)
    if mutator == "anchor":
        manifest_text += "pynq_version: &v '>=3.0.1'\n"
    (platform_dir / "manifest.yaml").write_text(manifest_text)
    (tmp_path / "fabricgate-index.yaml").write_text(_INDEX.replace("zcu104/pynq", platform))

    result = CliRunner().invoke(main, ["push", str(tmp_path), *args], env=_CLOSED)

    assert result.exit_code == 3, result.output
    assert platform in result.stderr
    assert expected_field in result.stderr
    assert "--yes" not in result.stderr


def test_config_that_is_not_utf8_is_invalid_configuration(monkeypatch, tmp_path) -> None:
    """#161: a Shift-JIS comment in config.yaml is reported, not a UnicodeDecodeError."""
    import fabricgate.client.config as config_mod

    cfg = tmp_path / "config.yaml"
    cfg.write_bytes("# \u65e5\u672c\n".encode("shift_jis"))
    monkeypatch.setattr(config_mod, "_DEFAULT_CONFIG_FILE", cfg)
    result = CliRunner().invoke(main, ["list"])
    assert result.exit_code == 3
    assert "invalid configuration" in result.stderr


def test_stats_version_that_is_not_semver_exits_3() -> None:
    """#161: like a bad version in a design ref; '..' used to raise ValueError from the URL builder."""
    result = CliRunner().invoke(main, ["stats", "ns/d", "--version", ".."], env=_CLOSED)
    assert result.exit_code == 3, result.output
    assert "Invalid version" in result.stderr


@pytest.mark.parametrize(
    ("url", "message"),
    [
        ("https://[bad", "Invalid webhook URL"),
        ("https://example.com:abc/x", "Invalid webhook URL"),
        ("https://user:pw@example.com/x", "must not contain a user name or password"),
        ("https://exa mple.com/x", "must not contain spaces or control characters"),
        ("https://example.com/x\n", "must not contain spaces or control characters"),
        ("https://example.com/a\x01b", "must not contain spaces or control characters"),
    ],
)
def test_webhook_create_rejects_a_bad_url_with_exit_3(url: str, message: str) -> None:
    """#161: checked before credentials are read or anything is sent."""
    result = CliRunner().invoke(
        main,
        ["webhook", "create", "--namespace", "alice", "--url", url, "--events", "design.version.published"],
        env=_CLOSED,
    )
    assert result.exit_code == 3, result.output
    assert message in result.stderr


@pytest.mark.parametrize(
    ("token_body", "code", "message"),
    [
        # Deep enough for json to raise RecursionError on Python 3.11 to 3.13.
        (b"[" * 50_000, 4, "Unexpected response from the registry"),
        (json.dumps({"access_token": "at", "expires_in": 10**30}).encode(), 3, "expires_in"),
    ],
    ids=["too-deep", "huge-expires-in"],
)
def test_login_reports_an_unreadable_token_response(monkeypatch, token_body: bytes, code: int, message: str) -> None:
    """#246: a RecursionError / OverflowError from the token response is an error message and exit code."""
    import httpx2

    import fabricgate.sdk.auth as sdk_auth
    from fabricgate.client.registry_client import RegistryClient

    device = {"device_code": "D", "user_code": "U", "verification_uri": "https://x/d", "interval": 1}

    def _handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.endswith("/oauth/device_authorization"):
            return httpx2.Response(200, json=device)
        return httpx2.Response(200, content=token_body, headers={"Content-Type": "application/json"})

    class _MockTransportClient(RegistryClient):
        def __init__(self, base_url: str, token: str | None = None, **kwargs) -> None:
            super().__init__(base_url=base_url, token=token, **kwargs)
            self._client = httpx2.Client(base_url=base_url, transport=httpx2.MockTransport(_handler))

    monkeypatch.setattr(sdk_auth, "RegistryClient", _MockTransportClient)
    monkeypatch.setattr(sdk_auth.time, "sleep", lambda _seconds: None)
    result = CliRunner().invoke(main, ["login", "--registry", _CLOSED["FG_REGISTRY"]], env=_CLOSED)
    assert result.exit_code == code, result.output
    assert message in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


# ---------------------------------------------------------------------------
# search --limit (#160)
# ---------------------------------------------------------------------------


def _results(n: int, total: int) -> SearchResults:
    return SearchResults(
        [SearchResult(name=f"ns/d{i}", version="1.0.0", platforms=["a/pynq"]) for i in range(n)], total=total
    )


@pytest.mark.parametrize("json_output", [False, True])
def test_search_says_when_results_stop_at_the_limit(monkeypatch, json_output: bool) -> None:
    """#160: the note goes to stderr, so the table and the --json list stay as they are."""
    seen: dict[str, object] = {}

    def _fake_search(*_a, **kwargs):
        seen.update(kwargs)
        return _results(20, total=45)

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _fake_search)
    args = ["--json", "search", "x"] if json_output else ["search", "x"]
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 0, result.output
    assert seen["limit"] == 20
    assert "Showing 20 of 45 designs. Use --limit (up to 1000) or narrow the search." in result.stderr
    if json_output:
        assert len(json.loads(result.stdout)) == 20


def test_search_says_nothing_when_every_result_is_shown(monkeypatch) -> None:
    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", lambda *_a, **_kw: _results(3, total=3))
    result = CliRunner().invoke(main, ["search", "x", "--limit", "50"])
    assert result.exit_code == 0, result.output
    assert "Showing" not in result.stderr


@pytest.mark.parametrize("limit", ["0", "1001"])
def test_search_limit_out_of_range_exits_3(limit: str) -> None:
    result = CliRunner().invoke(
        main, ["search", "x", "--limit", limit], env={"FG_REGISTRY": "http://127.0.0.1:9/api/v1"}
    )
    assert result.exit_code == 3
    assert "--limit must be between 1 and 1000" in result.stderr


def test_search_passes_the_limit_to_the_sdk(monkeypatch) -> None:
    seen: dict[str, object] = {}

    def _fake_search(*_a, **kwargs):
        seen.update(kwargs)
        return _results(0, total=0)

    monkeypatch.setattr("fabricgate.cli.commands.search.sdk_api.search", _fake_search)
    assert CliRunner().invoke(main, ["search", "x", "--limit", "50"]).exit_code == 0
    assert seen["limit"] == 50


_CUSTOM_NANOPYNQ_INFO = _PlatformInfo(
    board_id="custom-gw1nr-9", runtime="nanopynq", device_family="gw1nr-9", design_portability="axi-only"
)


def test_push_yes_refuses_to_promote_a_nanopynq_platform(monkeypatch, tmp_path) -> None:
    """The .npq names the board and push does not rewrite it, so promotion would publish a mismatch."""
    monkeypatch.setattr("fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **_kw: pytest.fail("pushed"))
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_NANOPYNQ_INFO])

    result = CliRunner().invoke(main, ["push", str(tmp_path), "--yes"])

    assert result.exit_code == 1
    assert "--yes cannot promote a nanopynq platform" in result.output + result.stderr_bytes.decode()


def test_push_does_not_offer_promotion_for_a_nanopynq_platform(monkeypatch, tmp_path) -> None:
    captured_kwargs: dict = {}
    monkeypatch.setattr(
        "fabricgate.cli.commands.push.sdk_api.push", lambda *_a, **kw: captured_kwargs.update(kw) or _PUSH_RESULT
    )
    monkeypatch.setattr("fabricgate.cli.commands.push._detect_platforms", lambda _: [_CUSTOM_NANOPYNQ_INFO])
    monkeypatch.setattr("fabricgate.cli.commands.push._is_tty", lambda: True)

    result = CliRunner().invoke(main, ["push", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert "instead?" not in result.output
    assert captured_kwargs["board_override"] is None


@pytest.mark.parametrize("args", [["search", "foo"], ["login"]], ids=["search", "login"])
def test_idna_invalid_registry_exits_3_without_dns(monkeypatch, args) -> None:
    """Use getaddrinfo's IDNA encoding failure without making a DNS request."""

    def fail_idna(host, *positional, **kwargs):
        assert host == "a..b"
        host.encode("idna")
        pytest.fail("The invalid hostname unexpectedly encoded")

    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr("socket.getaddrinfo", fail_idna)
    bad = "https://a..b/api/v1"
    full = ["--registry", bad, *args] if args[0] != "login" else ["login", "--registry", bad]
    result = CliRunner().invoke(main, full)
    assert result.exit_code == 3, result.output
    assert "Invalid registry URL" in result.stderr
    assert result.exception is None or isinstance(result.exception, SystemExit)


def _make_build_args(tmp_path: Path, mode: str) -> list[str]:
    src = tmp_path / "proj"
    src.mkdir()
    if mode == "hwh":
        (src / "design.hwh").write_text(
            '<?xml version="1.0"?>'
            '<MODULE VLNV="x:y:z:1.0" BOARDPART="xilinx.com:zcu104:part0:1.1" PART="xczu7ev-ffvc1156-2-e">'
            "<EXTERNALINTERFACES/></MODULE>"
        )
        return ["build", str(src), "--namespace", "myns", "--version", "1.0.0"]
    bitstream = b"gowin-fs-bitstream"
    (src / "base.fs").write_bytes(bitstream)
    npq = src / "base.npq"
    npq.write_text(
        json.dumps(
            {
                "format": "nanopynq-design/1",
                "board": "tangnano9k",
                "bitstream": {"file": "base.fs", "sha256": hashlib.sha256(bitstream).hexdigest()},
                "ips": {"sys": {}},
            }
        )
    )
    return ["build", str(src), "--npq", str(npq), "--version", "1.0.0"]


def test_build_refuses_an_interface_name_with_a_bidi_override(tmp_path: Path) -> None:
    """Exit 3 with a message, not a traceback, as for anything else push would reject."""
    args = _make_build_args(tmp_path, "hwh")
    hwh = tmp_path / "proj" / "design.hwh"
    interfaces = '<EXTERNALINTERFACES><BUSINTERFACE NAME="a\u202eb"/></EXTERNALINTERFACES>'
    text = hwh.read_text(encoding="utf-8").replace("<EXTERNALINTERFACES/>", interfaces)
    hwh.write_text(text, encoding="utf-8")
    result = CliRunner().invoke(main, args, input="myns/blink\n1.0.0\npynq\n\n\n")
    assert result.exit_code == 3, result.output
    assert "The generated manifest.yaml would be rejected by push" in result.stderr
    assert "U+202E" in result.stderr
    assert "\u202e" not in result.output


def test_push_refuses_a_bidi_override_before_sending(tmp_path: Path, monkeypatch) -> None:
    def _no_request(*_args: object, **_kwargs: object) -> None:
        pytest.fail("push must not reach the registry")

    monkeypatch.setattr(httpx2.Client, "send", _no_request)
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
    index = {
        "schema": "fabricgate-index/v1",
        "name": "ns/blink",
        "version": "1.0.0",
        "summary": "safe\u202eexe",
        "platforms": [{"platform": "pynq-z2/pynq", "digest": "sha256:" + "a" * 64}],
    }
    (tmp_path / "fabricgate-index.yaml").write_text(json.dumps(index), encoding="utf-8")
    result = CliRunner().invoke(main, ["push", str(tmp_path)])
    assert result.exit_code == 3, result.output
    assert "U+202E" in result.output
    assert "\u202e" not in result.output


@pytest.mark.parametrize("mode", ["hwh", "npq"])
@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (OSError("cannot open"), 4),
        (ValueError("bad board db"), 3),
    ],
    ids=["oserror-exit4", "valueerror-exit3"],
)
def test_build_board_db_load_error_exit_code(
    monkeypatch, tmp_path: Path, mode: str, exc: Exception, expected_code: int
) -> None:
    """#275: BoardDb.load OSError exits 4 (INFRA) and ValueError exits 3 (INVALID) in both build paths."""

    def _raise(**_kw: object) -> None:
        raise exc

    monkeypatch.setattr("fabricgate.cli.commands.build.BoardDb.load", staticmethod(_raise))
    args = _make_build_args(tmp_path, mode)
    result = CliRunner().invoke(main, args)
    assert result.exit_code == expected_code, result.output
    assert f"Board DB load failed: {exc}" in result.stderr


@pytest.mark.parametrize("mode", ["hwh", "npq"])
def test_build_board_db_schema_violation_exits_3(monkeypatch, tmp_path: Path, mode: str) -> None:
    """#275: a readable Board DB custom.yaml that breaks the schema exits 3 (INVALID)."""
    custom = tmp_path / "custom.yaml"
    custom.write_text(
        "version: fabricgate-boarddb/v1\n"
        "boards:\n"
        "  - board_id: my-board\n"
        "    display_name: My Board\n"
        "    device_family: Zynq-7000\n",
        encoding="utf-8",
    )
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", custom)
    args = _make_build_args(tmp_path, mode)
    result = CliRunner().invoke(main, args)
    assert result.exit_code == 3, result.output
    assert f"Board DB load failed: {custom}:" in result.stderr


@pytest.mark.parametrize("mode", ["hwh", "npq"])
@pytest.mark.parametrize("exc_type", [TypeError, AttributeError])
def test_build_board_db_programming_error_propagates(
    monkeypatch, tmp_path: Path, mode: str, exc_type: type[Exception]
) -> None:
    """#274: programming errors from BoardDb.load propagate instead of being reported as 'Board DB load failed'."""

    def _raise(**_kw: object) -> None:
        raise exc_type("bug in board db")

    monkeypatch.setattr("fabricgate.cli.commands.build.BoardDb.load", staticmethod(_raise))
    args = _make_build_args(tmp_path, mode)
    result = CliRunner().invoke(main, args)
    assert isinstance(result.exception, exc_type)
    assert str(result.exception) == "bug in board db"
    assert "Board DB load failed" not in result.output
    assert "Board DB load failed" not in result.stderr
