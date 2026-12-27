"""Unit tests for fabricgate.client sub-modules."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

from fabricgate.client import cache, config, resolver, validator
from fabricgate.client.auth import (
    delete_credentials,
    load_credentials,
    save_credentials,
)
from fabricgate.client.publisher import (
    MAX_NPQ_BYTES,
    PublishError,
    collect_artifacts,
    load_design_index,
)
from fabricgate.models.cli import CacheIndex, Credentials, RegistryConfig
from fabricgate.models.design_index import DesignIndex, PlatformEntry

_FAKE_DIGEST = "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd"


# ============================================================================
# config
# ============================================================================


class TestConfig:
    @pytest.fixture(autouse=True)
    def _no_fg_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """#215: a developer's FG_* overrides must not leak into default/file checks.

        Only this class clears them: elsewhere an unreachable FG_REGISTRY keeps a test
        that forgets its fake transport away from the real registry.
        """
        for name in ("FG_REGISTRY", "FG_PLATFORM", "FG_CACHE_DIR"):
            monkeypatch.delenv(name, raising=False)

    def test_load_config_defaults(self, tmp_path: Path) -> None:
        cfg = config.load_config(tmp_path / "non-existent.yaml")
        assert cfg.registry == "https://registry.fabricgate.dev/api/v1"
        assert cfg.platform is None

    @pytest.mark.parametrize("text", ["", "# only a comment\n"])
    def test_load_config_empty_file_is_defaults(self, tmp_path: Path, text: str) -> None:
        p = tmp_path / "cfg.yaml"
        p.write_text(text)
        assert config.load_config(p).registry == "https://registry.fabricgate.dev/api/v1"

    @pytest.mark.parametrize("text", ["https://private.example/api/v1\n", "- registry: https://x/api/v1\n"])
    def test_load_config_rejects_non_mapping(self, tmp_path: Path, text: str) -> None:
        """#162: a file that is not a mapping is an error, not the defaults."""
        p = tmp_path / "cfg.yaml"
        p.write_text(text)
        with pytest.raises(ValueError, match="must be a mapping"):
            config.load_config(p)

    def test_roundtrip(self, tmp_path: Path) -> None:
        p = tmp_path / "cfg.yaml"
        cfg = RegistryConfig(
            registry="https://example.com/api/v1",
            platform="xc7z020/pynq",
            cache_dir="~/.fabricgate/cache",
        )
        config.save_config(cfg, p)
        loaded = config.load_config(p)
        assert loaded.registry == cfg.registry
        assert loaded.platform == cfg.platform

    def test_save_creates_parent_dirs(self, tmp_path: Path) -> None:
        p = tmp_path / "sub" / "dir" / "cfg.yaml"
        config.save_config(RegistryConfig(), p)
        assert p.exists()

    def test_env_overrides_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        p = tmp_path / "cfg.yaml"
        config.save_config(RegistryConfig(registry="https://file.example/api/v1"), p)
        monkeypatch.setenv("FG_REGISTRY", "https://env.example/api/v1")
        loaded = config.load_config(p)
        assert loaded.registry == "https://env.example/api/v1"

    def test_env_overrides_platform(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        p = tmp_path / "cfg.yaml"
        config.save_config(RegistryConfig(), p)
        monkeypatch.setenv("FG_PLATFORM", "xc7z020/pynq")
        loaded = config.load_config(p)
        assert loaded.platform == "xc7z020/pynq"

    def test_env_overrides_cache_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        p = tmp_path / "cfg.yaml"
        config.save_config(RegistryConfig(), p)
        monkeypatch.setenv("FG_CACHE_DIR", "/tmp/my-cache")
        loaded = config.load_config(p)
        assert loaded.cache_dir == "/tmp/my-cache"


@pytest.fixture(autouse=True)
def _no_token_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A developer's exported FABRICGATE_TOKEN must not leak into credential tests."""
    monkeypatch.delenv("FABRICGATE_TOKEN", raising=False)


@pytest.fixture()
def file_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Force file-backed credential storage for tests that assert file behavior."""
    import fabricgate.client.auth as auth_module

    monkeypatch.setattr(auth_module, "_try_keyring_load", lambda _registry: None)
    monkeypatch.setattr(auth_module, "_try_keyring_save", lambda _cred: False)
    monkeypatch.setattr(auth_module, "_try_keyring_delete", lambda _registry: False)
    monkeypatch.setattr(auth_module, "_keyring_has", lambda _registry: False)


# ============================================================================
# auth (file-based fallback only — keyring is optional)
# ============================================================================


class TestAuth:
    def _cred(self, registry: str = "https://r.example.com") -> Credentials:
        return Credentials(
            registry=registry,
            token="tok-abc",
            expires_at=datetime(2025, 12, 31, tzinfo=UTC),
            scopes=["read", "write"],
        )

    def test_save_and_load(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        cred = self._cred()
        save_credentials(cred, p)
        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None
        assert loaded.token == "tok-abc"

    def test_delete(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        assert delete_credentials("https://r.example.com", p) == ["file"]
        assert load_credentials("https://r.example.com", p) is None

    def test_delete_reports_nothing_removed(self, tmp_path: Path, file_credentials: None) -> None:
        """#235: logout says what it removed, so an absent login is an empty list."""
        p = tmp_path / "creds.json"
        save_credentials(self._cred("https://other.example.com"), p)
        assert delete_credentials("https://r.example.com", p) == []
        assert load_credentials("https://other.example.com", p) is not None

    def test_save_reports_file_store(self, tmp_path: Path, file_credentials: None) -> None:
        assert save_credentials(self._cred(), tmp_path / "creds.json") == "file"

    def test_delete_clears_file_entry_even_when_keyring_delete_succeeds(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """keyring 無しで保存した古いトークンが、keyring 側の削除後に復活しない。"""
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        monkeypatch.setattr(auth_module, "_try_keyring_delete", lambda _registry: True)
        assert delete_credentials("https://r.example.com", p) == ["keyring", "file"]
        assert load_credentials("https://r.example.com", p) is None

    def test_delete_after_keyring_delete_tolerates_corrupt_file(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        p.write_text("{bad", encoding="utf-8")
        monkeypatch.setattr(auth_module, "_try_keyring_delete", lambda _registry: True)
        assert delete_credentials("https://r.example.com", p) == ["keyring"]
        assert p.read_text(encoding="utf-8") == "{bad"

    def test_delete_raises_when_the_file_cannot_be_rewritten(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#235: unlike an unreadable file, one that keeps its entry would give the token to the next command."""
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        monkeypatch.setattr(auth_module, "_try_keyring_delete", lambda _registry: True)

        def _read_only(_creds: object, _path: Path) -> None:
            raise PermissionError("read-only")

        monkeypatch.setattr(auth_module, "_save_creds_file", _read_only)
        with pytest.raises(OSError):
            delete_credentials("https://r.example.com", p)

    def test_delete_without_keyring_still_reports_corrupt_file(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        p.write_text("{bad", encoding="utf-8")
        with pytest.raises(ValueError):
            delete_credentials("https://r.example.com", p)

    def test_keyring_save_removes_stale_file_entry(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """keyring 無しで保存した古いトークンは、keyring に保存し直した時点でファイルから消える。"""
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        save_credentials(self._cred("https://other.example.com"), p)
        monkeypatch.setattr(auth_module, "_try_keyring_save", lambda _cred: True)
        assert save_credentials(self._cred(), p) == "keyring"
        assert load_credentials("https://r.example.com", p) is None
        assert load_credentials("https://other.example.com", p) is not None

    def test_keyring_save_tolerates_corrupt_file(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        p.write_text("{bad", encoding="utf-8")
        monkeypatch.setattr(auth_module, "_try_keyring_save", lambda _cred: True)
        assert save_credentials(self._cred(), p) == "keyring"

    def test_delete_without_entry_creates_no_file(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        delete_credentials("https://r.example.com", p)
        assert not p.exists()

    def test_load_missing(self, tmp_path: Path, file_credentials: None) -> None:
        assert load_credentials("x", tmp_path / "no.json") is None

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_file_permissions(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        # 0600 = owner-only read/write
        assert p.stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_file_never_readable_by_others_while_writing(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """既存の 0644 ファイルでも、トークンを書き込む時点で 0600 になっている。"""
        import os

        p = tmp_path / "creds.json"
        p.write_text("{}", encoding="utf-8")
        p.chmod(0o644)
        modes: list[int] = []
        real_write = Path.write_text

        def _write_text(self: Path, *args: object, **kwargs: object) -> int:
            modes.append(self.stat().st_mode & 0o777)
            return real_write(self, *args, **kwargs)  # type: ignore[arg-type]

        real_fdopen = os.fdopen

        class _Recording:
            def __init__(self, f: Any) -> None:
                self._f = f

            def __enter__(self) -> _Recording:
                return self

            def __exit__(self, *exc: object) -> None:
                self._f.close()

            def write(self, s: str) -> int:
                modes.append(os.fstat(self._f.fileno()).st_mode & 0o777)
                return int(self._f.write(s))

        def _fdopen(fd: int, *args: object, **kwargs: object) -> _Recording:
            return _Recording(real_fdopen(fd, *args, **kwargs))  # type: ignore[call-overload]

        monkeypatch.setattr(Path, "write_text", _write_text)
        monkeypatch.setattr(os, "fdopen", _fdopen)
        save_credentials(self._cred(), p)
        assert modes == [0o600]
        assert p.stat().st_mode & 0o777 == 0o600

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    def test_parent_dir_created_owner_only(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "sub" / "creds.json"
        save_credentials(self._cred(), p)
        assert p.parent.stat().st_mode & 0o777 == 0o700

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes; Windows cannot replace an open file")
    def test_fd_opened_while_0644_never_sees_new_token(self, tmp_path: Path, file_credentials: None) -> None:
        """0644 の間に開かれた fd は、chmod 後も有効なので新しいトークンが見えてはいけない。"""
        p = tmp_path / "creds.json"
        p.write_text("{}", encoding="utf-8")
        p.chmod(0o644)
        with p.open(encoding="utf-8") as held:
            save_credentials(self._cred(), p)
            assert "tok-abc" not in held.read()
        assert "tok-abc" in p.read_text(encoding="utf-8")
        assert [q.name for q in tmp_path.iterdir()] == ["creds.json"]

    def test_multiple_registries(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        save_credentials(self._cred("https://a.example.com"), p)
        save_credentials(self._cred("https://b.example.com"), p)
        assert load_credentials("https://a.example.com", p) is not None
        assert load_credentials("https://b.example.com", p) is not None

    @pytest.mark.parametrize(
        ("saved_as", "used_as"),
        [
            ("https://r.example.com/api/v1/", "https://r.example.com/api/v1"),
            ("https://r.example.com/api/v1", "https://r.example.com/api/v1/"),
        ],
    )
    def test_trailing_slash_names_the_same_registry(
        self, tmp_path: Path, file_credentials: None, saved_as: str, used_as: str
    ) -> None:
        """#205: a trailing "/" on --registry must not miss the stored login or leave it behind on logout."""
        p = tmp_path / "creds.json"
        save_credentials(self._cred(saved_as), p)
        loaded = load_credentials(used_as, p)
        assert loaded is not None
        assert loaded.token == "tok-abc"
        delete_credentials(used_as, p)
        assert json.loads(p.read_text()) == {}

    def test_entry_saved_with_a_trailing_slash_before_205_is_found_and_deleted(
        self, tmp_path: Path, file_credentials: None
    ) -> None:
        p = tmp_path / "creds.json"
        legacy = self._cred("https://r.example.com/")
        p.write_text(json.dumps({"https://r.example.com/": legacy.model_dump(mode="json")}))

        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None
        assert loaded.token == "tok-abc"
        delete_credentials("https://r.example.com", p)
        assert json.loads(p.read_text()) == {}

    def test_saving_replaces_an_entry_saved_with_a_trailing_slash(self, tmp_path: Path, file_credentials: None) -> None:
        p = tmp_path / "creds.json"
        p.write_text(
            json.dumps({"https://r.example.com/": self._cred("https://r.example.com/").model_dump(mode="json")})
        )

        save_credentials(self._cred("https://r.example.com"), p)
        assert list(json.loads(p.read_text())) == ["https://r.example.com"]

    def test_keyring_load_success(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """keyring.get_password が認証情報を返すとき、ファイルを読まずに返す。"""
        cred = self._cred()

        import keyring as _keyring_module

        monkeypatch.setattr(_keyring_module, "get_password", lambda _svc, _reg: cred.model_dump_json())
        loaded = load_credentials("https://r.example.com")
        assert loaded is not None
        assert loaded.token == "tok-abc"

    def test_keyring_save_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """keyring.set_password が成功するとき True を返す (ファイル書き込みなし)。"""
        saved: dict[str, str] = {}
        deleted: list[str] = []

        import keyring as _keyring_module

        saved["https://r.example.com/"] = "old login"
        monkeypatch.setattr(_keyring_module, "set_password", lambda _svc, _reg, _val: saved.update({_reg: _val}))
        monkeypatch.setattr(_keyring_module, "get_password", lambda _svc, _reg: saved.get(_reg))
        monkeypatch.setattr(_keyring_module, "delete_password", lambda _svc, _reg: deleted.append(saved.pop(_reg)))
        assert save_credentials(self._cred("https://r.example.com/"), tmp_path / "creds.json") == "keyring"
        # #205: stored without the trailing "/", and an entry an earlier version saved with it is removed.
        assert list(saved) == ["https://r.example.com"]
        assert deleted == ["old login"]

    @pytest.mark.parametrize("backend", ["null", "fail"])
    def test_keyring_backend_that_stores_nothing_falls_back_to_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
    ) -> None:
        """#221: 保存できないバックエンドではファイルに保存する (null は set_password を黙って受け付ける)。"""
        import keyring.core
        from keyring.backends import fail, null

        monkeypatch.setattr(keyring.core, "_keyring_backend", {"null": null.Keyring, "fail": fail.Keyring}[backend]())
        p = tmp_path / "creds.json"
        p.write_text(json.dumps({"https://r.example.com": self._cred().model_dump(mode="json")}))

        new = self._cred().model_copy(update={"token": "tok-new"})
        assert save_credentials(new, p) == "file"
        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None
        assert loaded.token == "tok-new"

    def test_keyring_delete_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """keyring.delete_password が成功するとき True を返す (ファイル読み込みなし)。"""
        deleted: list[str] = []
        stored = {"https://r.example.com": "new login", "https://r.example.com/": "old login"}

        import keyring as _keyring_module

        monkeypatch.setattr(_keyring_module, "get_password", lambda _svc, _reg: stored.get(_reg))
        monkeypatch.setattr(_keyring_module, "delete_password", lambda _svc, _reg: deleted.append(stored.pop(_reg)))
        assert delete_credentials("https://r.example.com", tmp_path / "creds.json") == ["keyring"]
        # #205: an entry saved under the URL with a trailing "/" before it was normalized goes too.
        assert deleted == ["new login", "old login"]

    @pytest.mark.parametrize("failing_key", ["https://r.example.com", "https://r.example.com/"])
    def test_keyring_delete_failure_is_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing_key: str
    ) -> None:
        """#235: an entry the keychain keeps is not reported as removed (or as never saved)."""
        import keyring as _keyring_module
        from keyring.errors import PasswordDeleteError

        stored = {"https://r.example.com": "new login", "https://r.example.com/": "old login"}

        def _delete(_svc: str, user: str) -> None:
            if user == failing_key:
                raise PasswordDeleteError("locked")
            stored.pop(user)

        monkeypatch.setattr(_keyring_module, "get_password", lambda _svc, user: stored.get(user))
        monkeypatch.setattr(_keyring_module, "delete_password", _delete)
        p = tmp_path / "creds.json"
        p.write_text(json.dumps({"https://r.example.com": self._cred().model_dump(mode="json")}))

        with pytest.raises(OSError, match="keychain"):
            delete_credentials("https://r.example.com", p)
        assert json.loads(p.read_text()) == {}

    @pytest.mark.parametrize("error", ["locked", "macos"])
    def test_keychain_that_cannot_be_read_is_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: str
    ) -> None:
        """#235: a keychain that cannot be read may still hold the login, so it is not "nothing saved".

        macOS reports a locked keychain without a prompt (-25308) as a plain KeyringError.
        """
        import keyring as _keyring_module
        from keyring.errors import KeyringError, KeyringLocked

        def _unreadable(_svc: str, _user: str) -> None:
            if error == "locked":
                raise KeyringLocked("unlock prompt dismissed")
            raise KeyringError("Can't get password from keychain: (-25308, 'Unknown Error')")

        monkeypatch.setattr(_keyring_module, "get_password", _unreadable)
        monkeypatch.setattr(_keyring_module, "delete_password", _unreadable)
        p = tmp_path / "creds.json"
        p.write_text(json.dumps({"https://r.example.com": self._cred().model_dump(mode="json")}))

        with pytest.raises(OSError, match="cannot be checked"):
            delete_credentials("https://r.example.com", p)
        assert json.loads(p.read_text()) == {}

    def test_locked_keychain_does_not_fail_a_keychain_login(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Removing the trailing-"/" entry after a keychain save stays best effort."""
        import fabricgate.client.auth as auth_module

        def _locked(_registry: str) -> bool:
            raise OSError("the OS keychain is locked")

        monkeypatch.setattr(auth_module, "_try_keyring_save", lambda _cred: True)
        monkeypatch.setattr(auth_module, "_keyring_has", _locked)
        assert save_credentials(self._cred(), tmp_path / "creds.json") == "keyring"

    @pytest.mark.parametrize("backend", ["null", "fail"])
    def test_keyring_backend_that_stores_nothing_reports_no_keychain_delete(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, backend: str
    ) -> None:
        """#235: null の delete_password はエラーなしで何もしないので、キーチェーンから消したと報告しない。"""
        import keyring.core
        from keyring.backends import fail, null

        monkeypatch.setattr(keyring.core, "_keyring_backend", {"null": null.Keyring, "fail": fail.Keyring}[backend]())
        p = tmp_path / "creds.json"
        assert delete_credentials("https://r.example.com", p) == []
        p.write_text(json.dumps({"https://r.example.com": self._cred().model_dump(mode="json")}))
        assert delete_credentials("https://r.example.com", p) == ["file"]

    def test_token_env_wins_over_stored(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """FABRICGATE_TOKEN が設定されていれば保存済みの資格情報より優先する (CLI 仕様 §3.8)。"""
        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None
        assert loaded.token == "fgk_from_env"
        assert loaded.registry == "https://r.example.com"
        # A key's scopes are only known to the registry; never guess a namespace from them.
        assert loaded.scopes == []

    def test_token_env_skips_keyring(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """環境変数があるときは keyring を読まない (CI でキーチェーンのプロンプトを出さない)。"""
        import fabricgate.client.auth as auth_module

        def _boom(_registry: str) -> None:
            raise AssertionError("keyring must not be read when FABRICGATE_TOKEN is set")

        monkeypatch.setattr(auth_module, "_try_keyring_load", _boom)
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        loaded = load_credentials("https://r.example.com")
        assert loaded is not None
        assert loaded.token == "fgk_from_env"

    def test_token_env_is_skipped_when_not_included(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """include_env=False: only what was stored for this registry (pull, #203)."""
        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        loaded = load_credentials("https://r.example.com", p, include_env=False)
        assert loaded is not None
        assert loaded.token == "tok-abc"
        assert load_credentials("https://other.example.com", p, include_env=False) is None

    def test_empty_token_env_falls_back_to_stored(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """空文字 (CI で secret が未設定のとき) は未設定と同じ扱い。"""
        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        monkeypatch.setenv("FABRICGATE_TOKEN", "")
        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None
        assert loaded.token == "tok-abc"

    @pytest.mark.parametrize(
        "registry",
        [
            "http://registry.example.com/api/v1",
            "HTTP://registry.example.com",
            "http://user:url-password@10.0.0.5:8000/api/v1",
            "http://localhost.example.com",
        ],
    )
    def test_token_env_for_a_plain_http_registry_is_warned_about(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, registry: str
    ) -> None:
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        with caplog.at_level(logging.DEBUG):
            loaded = load_credentials(registry)
        assert loaded is not None and loaded.token == "fgk_from_env"
        [record] = caplog.records
        assert record.levelno == logging.WARNING
        assert "FABRICGATE_TOKEN" in record.getMessage() and "http://" in record.getMessage()
        assert "fgk_from_env" not in caplog.text
        assert "url-password" not in caplog.text

    @pytest.mark.parametrize(
        "registry",
        [
            "https://registry.example.com/api/v1",
            "http://localhost:8000/api/v1",
            "http://127.0.0.1:8000/api/v1",
            "http://[::1]:8000/api/v1",
            "http://[::1",  # not a URL: RegistryClient reports it
        ],
    )
    def test_token_env_is_not_warned_about_for_https_or_the_local_machine(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, registry: str
    ) -> None:
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        assert load_credentials(registry) is not None
        assert caplog.records == []

    def test_stored_credentials_for_a_plain_http_registry_are_not_warned_about(
        self,
        tmp_path: Path,
        file_credentials: None,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """The warning is about the variable, which include_env=False does not read."""
        monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_from_env")
        assert load_credentials("http://r.example.com", tmp_path / "creds.json", include_env=False) is None
        assert caplog.records == []

    def test_without_the_keyring_package_the_file_is_used(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "keyring", None)  # makes "import keyring" an ImportError
        p = tmp_path / "creds.json"

        assert save_credentials(self._cred(), p) == "file"
        loaded = load_credentials("https://r.example.com", p)
        assert loaded is not None and loaded.token == "tok-abc"
        assert delete_credentials("https://r.example.com", p) == ["file"]
        assert load_credentials("https://r.example.com", p) is None

    @pytest.mark.parametrize("error", ["NoKeyringError", "RuntimeError"])
    def test_a_keyring_that_raises_falls_back_to_the_file(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, error: str
    ) -> None:
        import keyring as _keyring_module
        from keyring.errors import NoKeyringError

        exc = {"NoKeyringError": NoKeyringError, "RuntimeError": RuntimeError}[error]

        def _fail(*_args: str) -> None:
            raise exc("backend broke")

        for name in ("get_password", "set_password", "delete_password"):
            monkeypatch.setattr(_keyring_module, name, _fail)
        p = tmp_path / "creds.json"

        with caplog.at_level(logging.DEBUG):
            assert save_credentials(self._cred(), p) == "file"
            loaded = load_credentials("https://r.example.com", p)
            assert loaded is not None and loaded.token == "tok-abc"
            if error == "NoKeyringError":
                assert delete_credentials("https://r.example.com", p) == ["file"]
            else:
                # The keychain may still hold an entry, so the logout is not reported as complete.
                with pytest.raises(OSError, match="cannot be checked"):
                    delete_credentials("https://r.example.com", p)
        assert json.loads(p.read_text(encoding="utf-8")) == {}
        assert "falling back to file" in caplog.text
        assert "tok-abc" not in caplog.text

    @pytest.mark.parametrize("failing", ["write", "replace"])
    def test_a_failed_save_removes_its_temporary_file_and_keeps_the_old_one(
        self, tmp_path: Path, file_credentials: None, monkeypatch: pytest.MonkeyPatch, failing: str
    ) -> None:
        import fabricgate.client.auth as auth_module

        p = tmp_path / "creds.json"
        save_credentials(self._cred(), p)
        before = p.read_bytes()
        real_fdopen = os.fdopen

        def _fail(*_args: object) -> None:
            raise OSError("disk full")

        def _fdopen(*args: Any, **kwargs: Any) -> Any:
            f = real_fdopen(*args, **kwargs)
            f.write("{")
            f.write = _fail  # fails part way through
            return f

        if failing == "write":
            monkeypatch.setattr(auth_module.os, "fdopen", _fdopen)
        else:
            monkeypatch.setattr(auth_module.os, "replace", _fail)

        with pytest.raises(OSError, match="disk full"):
            save_credentials(self._cred("https://other.example.com"), p)
        assert p.read_bytes() == before
        assert [q.name for q in tmp_path.iterdir()] == ["creds.json"]


# ============================================================================
# validator
# ============================================================================


class TestValidator:
    def test_sha256_hex(self, tmp_path: Path) -> None:
        p = tmp_path / "blob"
        p.write_bytes(b"hello")
        expected = hashlib.sha256(b"hello").hexdigest()
        assert validator.sha256_hex(p) == expected

    def test_sha256_digest(self, tmp_path: Path) -> None:
        p = tmp_path / "blob"
        p.write_bytes(b"data")
        expected = f"sha256:{hashlib.sha256(b'data').hexdigest()}"
        assert validator.sha256_digest(p) == expected

    def test_verify_artifact(self, tmp_path: Path) -> None:
        p = tmp_path / "f"
        p.write_bytes(b"test")
        h = hashlib.sha256(b"test").hexdigest()
        assert validator.verify_artifact(p, h) is True
        assert validator.verify_artifact(p, "0" * 64) is False

    def test_verify_digest(self, tmp_path: Path) -> None:
        p = tmp_path / "f"
        p.write_bytes(b"test")
        d = f"sha256:{hashlib.sha256(b'test').hexdigest()}"
        assert validator.verify_digest(p, d) is True
        assert validator.verify_digest(p, "sha256:bad") is False


# ============================================================================
# resolver
# ============================================================================


class TestResolver:
    def _index(self, platforms: list[PlatformEntry]) -> DesignIndex:
        return DesignIndex.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": "test-ns/blink",
                "version": "1.0.0",
                "summary": "test",
                "platforms": [{"platform": e.platform, "digest": e.digest} for e in platforms],
            }
        )

    def _entry(self, platform: str = "xc7z020/pynq") -> PlatformEntry:
        return PlatformEntry.model_validate(
            {
                "platform": platform,
                "digest": _FAKE_DIGEST,
            }
        )

    def test_single_platform_auto_select(self) -> None:
        idx = self._index([self._entry()])
        result = resolver.resolve_platform(idx)
        assert result.platform == "xc7z020/pynq"

    def test_explicit_match(self) -> None:
        idx = self._index([self._entry(), self._entry("xczu3eg/linux-fpgamgr")])
        result = resolver.resolve_platform(idx, "xczu3eg/linux-fpgamgr")
        assert result.platform == "xczu3eg/linux-fpgamgr"

    def test_multiple_without_flag(self) -> None:
        idx = self._index([self._entry(), self._entry("xczu3eg/linux-fpgamgr")])
        with pytest.raises(resolver.ResolutionError, match="specify --platform"):
            resolver.resolve_platform(idx)

    def test_no_match(self) -> None:
        idx = self._index([self._entry()])
        with pytest.raises(resolver.ResolutionError, match="not found"):
            resolver.resolve_platform(idx, "nonexistent/platform")


class TestFamilyFallbackResolution:
    """Two-stage resolution: exact match first, then generic-{family} fallback.

    Spec: docs/specs/client-behavior.md §6
    (pynq-z2 / generic-xc7z020 exist in the bundled official board-db).
    """

    def _index_with(self, *platforms: str) -> DesignIndex:
        return DesignIndex.model_validate(
            {
                "schema": "fabricgate-index/v1",
                "name": "test-ns/blink",
                "version": "1.0.0",
                "summary": "test",
                "platforms": [{"platform": p, "digest": _FAKE_DIGEST} for p in platforms],
            }
        )

    def test_exact_match_takes_priority_over_generic(self) -> None:
        idx = self._index_with("pynq-z2/pynq", "generic-xc7z020/pynq")
        res = resolver.resolve_platform_detailed(idx, "pynq-z2/pynq")
        assert res.entry.platform == "pynq-z2/pynq"
        assert res.fallback_from is None

    def test_family_fallback_on_miss(self) -> None:
        idx = self._index_with("generic-xc7z020/pynq")
        res = resolver.resolve_platform_detailed(idx, "pynq-z2/pynq")  # pynq-z2 is xc7z020 family
        assert res.entry.platform == "generic-xc7z020/pynq"
        assert res.fallback_from == "pynq-z2/pynq"

    def test_unknown_board_no_fallback(self) -> None:
        idx = self._index_with("generic-xc7z020/pynq")
        with pytest.raises(resolver.ResolutionError, match="not found"):
            resolver.resolve_platform_detailed(idx, "no-such-board/pynq")

    def test_fallback_target_absent_raises(self) -> None:
        idx = self._index_with("generic-xczu7ev/pynq")
        with pytest.raises(resolver.ResolutionError, match="not found"):
            resolver.resolve_platform_detailed(idx, "pynq-z2/pynq")  # no generic-xc7z020 entry

    @pytest.mark.parametrize(
        ("board_id", "generic"),
        [
            ("pynq-z1", "generic-xc7z020"),
            ("zcu111", "generic-xczu28dr"),
            ("rfsoc2x2", "generic-xczu28dr"),
            ("rfsoc4x2", "generic-xczu48dr"),
            ("ultra96-v2", "generic-xczu3eg"),
            ("zcu208", "generic-xczu48dr"),
            ("zcu216", "generic-xczu49dr"),
            ("kv260", "generic-xck26"),
            ("kr260", "generic-xck26"),
            ("pynq-zu", "generic-xczu5eg"),
            ("zcu102", "generic-xczu9eg"),
            ("zcu106", "generic-xczu7ev"),
        ],
    )
    def test_pynq_curation_boards_are_known(self, board_id: str, generic: str) -> None:
        """Boards added for the PYNQ overlay index resolve exactly and via family fallback
        instead of failing as an unregistered board."""
        exact = f"{board_id}/pynq"
        idx = self._index_with(exact, f"{generic}/pynq")
        assert resolver.resolve_platform_detailed(idx, exact).fallback_from is None
        res = resolver.resolve_platform_detailed(self._index_with(f"{generic}/pynq"), exact)
        assert res.entry.platform == f"{generic}/pynq"
        assert res.fallback_from == exact

    def test_runtime_is_preserved_in_fallback(self) -> None:
        idx = self._index_with("generic-xc7z020/pynq", "generic-xc7z020/linux-fpgamgr")
        res = resolver.resolve_platform_detailed(idx, "pynq-z2/linux-fpgamgr")
        assert res.entry.platform == "generic-xc7z020/linux-fpgamgr"
        assert res.fallback_from == "pynq-z2/linux-fpgamgr"

    def test_resolve_platform_delegates_to_detailed(self) -> None:
        idx = self._index_with("generic-xc7z020/pynq")
        entry = resolver.resolve_platform(idx, "pynq-z2/pynq")
        assert entry.platform == "generic-xc7z020/pynq"

    @pytest.mark.parametrize(
        ("name", "text", "board_id"),
        [
            ("official.yaml", "boards: [unclosed", "pynq-z2"),
            # #257 refuses the whole custom.yaml, so its boards lose the fallback too (#263).
            (
                "custom.yaml",
                "version: fabricgate-boarddb/v1\nboards:\n"
                "  - {board_id: my-board, display_name: Mine, device_family: XC7Z020}\n",
                "my-board",
            ),
        ],
        ids=["official-yaml", "custom-family"],
    )
    def test_corrupt_board_db_falls_back_to_resolution_error(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        name: str,
        text: str,
        board_id: str,
    ) -> None:
        """壊れた user board-db は fallback をスキップし、従来の ResolutionError に落とす.

        fallback は加算的変更: board-db 破損 (不正 YAML / schema 不一致 / boardpart
        重複) が未処理トレースバックとして CLI まで漏れてはならない (早期
        レビュー S-1)。従来どおり exit 5 経路の ResolutionError になること。
        ただし黙っては捨てず、ファイル名と理由を 1 度だけ警告する (#263)。
        """
        bad_yaml = tmp_path / name
        bad_yaml.write_text(text, encoding="utf-8")
        other = tmp_path / "nope.yaml"
        official, custom = (bad_yaml, other) if name == "official.yaml" else (other, bad_yaml)
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", official)
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", custom)
        idx = self._index_with("generic-xc7z020/pynq")
        with caplog.at_level(logging.WARNING), pytest.raises(resolver.ResolutionError, match="not found"):
            resolver.resolve_platform_detailed(idx, f"{board_id}/pynq")
        [message] = caplog.messages
        assert message.startswith(f"The Board DB cannot be loaded, so none of its boards are used: {bad_yaml}: ")

    def test_programming_error_in_lookup_propagates(self) -> None:
        """lookup 中の TypeError 等のプログラミングエラーは ResolutionError に化けない.

        破損系 (OSError / ValueError / yaml.YAMLError) のみ捕捉する契約の固定
        (レビュー: broad except がバグを隠さないこと)。
        """

        class BrokenDb:
            def lookup(self, board_id: str) -> None:
                raise TypeError("bug in lookup")

        idx = self._index_with("generic-xc7z020/pynq")
        with pytest.raises(TypeError, match="bug in lookup"):
            resolver.resolve_platform_detailed(idx, "pynq-z2/pynq", board_db=BrokenDb())  # type: ignore[arg-type]


# ============================================================================
# cache
# ============================================================================


class TestCache:
    def test_roundtrip(self, tmp_path: Path) -> None:
        idx = CacheIndex()
        cache.save_index(idx, tmp_path)
        loaded = cache.load_index(tmp_path)
        assert loaded.entries == []

    def test_store_replaces_stale(self, tmp_path: Path) -> None:
        art_dir = tmp_path / "data"
        art_dir.mkdir()
        digest1 = "sha256:1111111111111111111111111111111111111111111111111111111111111111"
        digest2 = "sha256:2222222222222222222222222222222222222222222222222222222222222222"
        cache.store("a/b", "1.0.0", "d/r", digest1, art_dir, tmp_path)
        cache.store("a/b", "1.0.0", "d/r", digest2, art_dir, tmp_path)
        idx = cache.load_index(tmp_path)
        assert len(idx.entries) == 1
        assert idx.entries[0].digest == digest2

    def test_blob_roundtrip(self, tmp_path: Path) -> None:
        cache.put_blob(tmp_path, b"bits")
        assert cache.get_blob(tmp_path, hashlib.sha256(b"bits").hexdigest()) == b"bits"
        assert cache.get_blob(tmp_path, "0" * 64) is None

    def test_damaged_blob_is_a_miss_and_removed(self, tmp_path: Path) -> None:
        sha = hashlib.sha256(b"bits").hexdigest()
        cache.put_blob(tmp_path, b"bits")
        blob = tmp_path / "blobs" / "sha256" / sha
        blob.write_bytes(b"other")
        assert cache.get_blob(tmp_path, sha) is None
        assert not blob.exists()

    def test_blob_name_must_be_a_sha256(self, tmp_path: Path) -> None:
        with pytest.raises(ValueError):
            cache.get_blob(tmp_path, "../../etc/passwd")

    def test_blob_write_failure_is_not_raised(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _fail(*_a: object) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(cache.os, "replace", _fail)
        cache.put_blob(tmp_path, b"bits")
        assert list((tmp_path / "blobs" / "sha256").iterdir()) == []

    @pytest.mark.parametrize("known", [True, False])
    def test_blob_file_roundtrip(self, tmp_path: Path, known: bool) -> None:
        data = b"bits" * 600_000  # more than one chunk
        sha = hashlib.sha256(data).hexdigest()
        src, dest = tmp_path / "src", tmp_path / "out" / "dest"
        src.write_bytes(data)
        dest.parent.mkdir()
        dest.write_bytes(b"old")

        cache.put_blob_from_file(tmp_path, src, sha if known else None)
        cache.put_blob_from_file(tmp_path, src, sha if known else None)  # already there

        assert cache.get_blob(tmp_path, sha) == data
        assert cache.copy_blob_to(tmp_path, sha, dest) == len(data)
        assert dest.read_bytes() == data
        assert list(dest.parent.iterdir()) == [dest]
        assert [p.name for p in (tmp_path / "blobs" / "sha256").iterdir()] == [sha]

    def test_blob_from_file_is_named_by_its_content(self, tmp_path: Path) -> None:
        """A wrong sha256 from the caller cannot store other bytes under it."""
        src = tmp_path / "src"
        src.write_bytes(b"bits")
        cache.put_blob_from_file(tmp_path, src, "0" * 64)
        blobs = tmp_path / "blobs" / "sha256"
        assert [p.name for p in blobs.iterdir()] == [hashlib.sha256(b"bits").hexdigest()]

    def test_copy_of_a_missing_blob_is_a_miss(self, tmp_path: Path) -> None:
        assert cache.copy_blob_to(tmp_path, "0" * 64, tmp_path / "dest") is None
        assert not (tmp_path / "dest").exists()
        with pytest.raises(ValueError):
            cache.copy_blob_to(tmp_path, "../../etc/passwd", tmp_path / "dest")

    def test_copy_of_a_damaged_blob_is_a_miss_and_removes_it(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        sha = hashlib.sha256(b"bits").hexdigest()
        cache.put_blob(tmp_path / "cache", b"bits")
        blob = tmp_path / "cache" / "blobs" / "sha256" / sha
        blob.write_bytes(b"other")
        dest = tmp_path / "out" / "dest"
        dest.parent.mkdir()
        dest.write_bytes(b"old")

        assert cache.copy_blob_to(tmp_path / "cache", sha, dest) is None
        assert not blob.exists()
        assert dest.read_bytes() == b"old"
        assert list(dest.parent.iterdir()) == [dest]
        assert "removing damaged cache blob" in caplog.text

    @pytest.mark.parametrize("failing", ["open", "read"])
    def test_copy_of_an_unreadable_blob_is_a_miss(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failing: str
    ) -> None:
        import io

        class _BadDisk(io.BytesIO):
            def read(self, *_a: object) -> bytes:
                raise OSError("I/O error")

        def _open(*_a: object) -> _BadDisk:
            if failing == "open":
                raise PermissionError("denied")
            return _BadDisk()

        monkeypatch.setattr(cache, "open", _open, raising=False)
        assert cache.copy_blob_to(tmp_path, "0" * 64, tmp_path / "dest") is None
        assert "ignoring unreadable cache blob" in caplog.text
        assert list(tmp_path.iterdir()) == []

    def test_copy_that_cannot_write_the_destination_raises(self, tmp_path: Path) -> None:
        """Not a miss: downloading the artifact instead would fail the same way."""
        cache.put_blob(tmp_path, b"bits")
        with pytest.raises(FileNotFoundError):
            cache.copy_blob_to(tmp_path, hashlib.sha256(b"bits").hexdigest(), tmp_path / "missing" / "dest")

    def test_blob_from_file_failure_is_not_raised(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def _fail(*_a: object) -> None:
            raise OSError("disk full")

        src = tmp_path / "src"
        src.write_bytes(b"bits")
        monkeypatch.setattr(cache.os, "replace", _fail)
        cache.put_blob_from_file(tmp_path, src)
        assert list((tmp_path / "blobs" / "sha256").iterdir()) == []
        assert "disk full" in caplog.text


# ============================================================================
# publisher
# ============================================================================


class TestPublisher:
    def _write_project(self, root: Path) -> None:
        """Create a minimal publishable project."""
        platform_dir = root / "xc7z020" / "pynq"
        platform_dir.mkdir(parents=True)

        # Write a bitstream file
        bitstream_content = b"\x00\x01\x02\x03"
        (platform_dir / "design.bit").write_bytes(bitstream_content)
        bit_sha = hashlib.sha256(bitstream_content).hexdigest()

        # Write an hwh file
        hwh_content = b"<hwh/>"
        (platform_dir / "design.hwh").write_bytes(hwh_content)
        hwh_sha = hashlib.sha256(hwh_content).hexdigest()

        manifest_data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "pynq",
            "board": "xc7z020",
            "design_ref": "test-ns/blink:1.0.0",
            "artifacts": {
                "bitstream": {"file": "design.bit", "sha256": bit_sha},
                "hwh": {"file": "design.hwh", "sha256": hwh_sha},
            },
        }
        (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_data))

        manifest_bytes = (platform_dir / "manifest.yaml").read_bytes()
        manifest_digest = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"

        idx_data = {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Test design",
            "platforms": [
                {"platform": "xc7z020/pynq", "digest": manifest_digest},
            ],
        }
        (root / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))

    def test_load_design_index(self, tmp_path: Path) -> None:
        self._write_project(tmp_path)
        idx, p = load_design_index(tmp_path)
        assert idx.name == "test-ns/blink"
        assert "fabricgate-index" in p.name

    def test_load_design_index_not_found(self, tmp_path: Path) -> None:
        with pytest.raises(PublishError, match="No fabricgate-index"):
            load_design_index(tmp_path)

    def test_collect_artifacts(self, tmp_path: Path) -> None:
        self._write_project(tmp_path)
        idx, _ = load_design_index(tmp_path)
        files = collect_artifacts(tmp_path, idx)
        assert "index" in files
        assert "platform:xc7z020/pynq:manifest" in files
        assert "platform:xc7z020/pynq:artifact:design.bit" in files
        assert "platform:xc7z020/pynq:artifact:design.hwh" in files
        assert "readme" not in files

    def test_collect_artifacts_sends_readme(self, tmp_path: Path) -> None:
        """README.md next to the index is the readme part (docs/specs/cli-specification.md)."""
        self._write_project(tmp_path)
        (tmp_path / "README.md").write_bytes("# Blink\n\nSee the LED blink. ✓\n".encode())
        idx, _ = load_design_index(tmp_path)
        files = collect_artifacts(tmp_path, idx)
        assert files["readme"] == "# Blink\n\nSee the LED blink. ✓\n".encode()

    @pytest.mark.parametrize(
        ("content", "message"),
        [
            ("日本語".encode("shift_jis"), "is not UTF-8"),
            (b"a" * (1024 * 1024 + 1), "is larger than 1048576 bytes"),
        ],
        ids=["not-utf8", "too-large"],
    )
    def test_collect_artifacts_refuses_bad_readme(self, tmp_path: Path, content: bytes, message: str) -> None:
        """Refused before anything is sent: push uploads the artifacts before the readme part."""
        self._write_project(tmp_path)
        (tmp_path / "README.md").write_bytes(content)
        idx, _ = load_design_index(tmp_path)
        with pytest.raises(PublishError, match=message):
            collect_artifacts(tmp_path, idx)

    def test_collect_artifacts_accepts_readme_at_the_limit(self, tmp_path: Path) -> None:
        self._write_project(tmp_path)
        (tmp_path / "README.md").write_bytes(b"a" * (1024 * 1024))
        idx, _ = load_design_index(tmp_path)
        assert len(collect_artifacts(tmp_path, idx)["readme"]) == 1024 * 1024

    def test_collect_missing_manifest(self, tmp_path: Path) -> None:
        idx_data = {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Test",
            "platforms": [
                {"platform": "missing/platform", "digest": _FAKE_DIGEST},
            ],
        }
        (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))
        idx, _ = load_design_index(tmp_path)
        with pytest.raises(PublishError, match="Manifest not found"):
            collect_artifacts(tmp_path, idx)

    def test_read_yaml_non_dict(self, tmp_path: Path) -> None:
        """YAML ファイルが mapping でないとき PublishError を送出する (lines 35-36)。"""
        from fabricgate.client.publisher import _read_yaml

        f = tmp_path / "list.yaml"
        f.write_text("- item1\n- item2\n")
        with pytest.raises(PublishError, match="not a valid YAML mapping"):
            _read_yaml(f)

    def test_collect_artifact_not_found(self, tmp_path: Path) -> None:
        """アーティファクトファイルが存在しないとき PublishError を送出する (lines 104-105)。"""
        platform_dir = tmp_path / "xc7z020" / "pynq"
        platform_dir.mkdir(parents=True)
        manifest_data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "pynq",
            "board": "xc7z020",
            "design_ref": "test-ns/blink:1.0.0",
            "artifacts": {
                "bitstream": {"file": "missing.bit", "sha256": "a" * 64},
                "hwh": {"file": "missing.hwh", "sha256": "b" * 64},
            },
        }
        (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_data))
        manifest_bytes = (platform_dir / "manifest.yaml").read_bytes()
        manifest_digest = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"
        idx_data = {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Test",
            "platforms": [{"platform": "xc7z020/pynq", "digest": manifest_digest}],
        }
        (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))
        idx, _ = load_design_index(tmp_path)
        with pytest.raises(PublishError, match="Artifact not found"):
            collect_artifacts(tmp_path, idx)

    def test_collect_artifact_digest_mismatch(self, tmp_path: Path) -> None:
        """アーティファクトのsha256が合わないとき PublishError を送出する (lines 120-121)。"""
        platform_dir = tmp_path / "xc7z020" / "pynq"
        platform_dir.mkdir(parents=True)
        # Write real bitstream + hwh files
        (platform_dir / "design.bit").write_bytes(b"\x00\x01\x02\x03")
        (platform_dir / "design.hwh").write_bytes(b"<hwh/>")
        # Manifest with wrong (non-placeholder) sha256 — must not be all-same-char
        wrong_sha = "0" * 63 + "1"  # 64 chars, two distinct chars → not a placeholder
        manifest_data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "pynq",
            "board": "xc7z020",
            "design_ref": "test-ns/blink:1.0.0",
            "artifacts": {
                "bitstream": {"file": "design.bit", "sha256": wrong_sha},
                "hwh": {"file": "design.hwh", "sha256": wrong_sha},
            },
        }
        (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_data))
        manifest_bytes = (platform_dir / "manifest.yaml").read_bytes()
        manifest_digest = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"
        idx_data = {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Test",
            "platforms": [{"platform": "xc7z020/pynq", "digest": manifest_digest}],
        }
        (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))
        idx, _ = load_design_index(tmp_path)
        with pytest.raises(PublishError, match="Digest mismatch"):
            collect_artifacts(tmp_path, idx)

    def test_collect_kernel_module_artifacts(self, tmp_path: Path) -> None:
        """linux-fpgamgr の modules リスト型フィールドのアーティファクトも収集される (lines 138-141)。"""
        platform_dir = tmp_path / "xc7z020" / "linux-fpgamgr"
        platform_dir.mkdir(parents=True)
        # Write real bitstream and kernel module files
        bit_bytes = b"\x00\x01\x02\x03"
        (platform_dir / "design.bin").write_bytes(bit_bytes)
        ko_bytes = b"kernel-module-content"
        (platform_dir / "mymodule.ko").write_bytes(ko_bytes)
        # Compute real digests
        bit_sha = hashlib.sha256(bit_bytes).hexdigest()
        ko_sha = hashlib.sha256(ko_bytes).hexdigest()
        manifest_data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "xc7z020",
            "design_ref": "test-ns/blink:1.0.0",
            "artifacts": {
                "bitstream": {"file": "design.bin", "sha256": bit_sha},
                "modules": [{"file": "mymodule.ko", "sha256": ko_sha, "module_name": "mymodule"}],
            },
        }
        (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_data))
        manifest_bytes = (platform_dir / "manifest.yaml").read_bytes()
        manifest_digest = f"sha256:{hashlib.sha256(manifest_bytes).hexdigest()}"
        idx_data = {
            "schema": "fabricgate-index/v1",
            "name": "test-ns/blink",
            "version": "1.0.0",
            "summary": "Test",
            "platforms": [{"platform": "xc7z020/linux-fpgamgr", "digest": manifest_digest}],
        }
        (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))
        idx, _ = load_design_index(tmp_path)
        files = collect_artifacts(tmp_path, idx)
        platform_key = "xc7z020/linux-fpgamgr"
        assert f"platform:{platform_key}:artifact:design.bin" in files
        assert f"platform:{platform_key}:artifact:mymodule.ko" in files


# ============================================================================
# publisher — artifacts published by URL (push --artifact-url)
# ============================================================================

_BIT_URL = "https://github.com/acme/blink/releases/download/v1/design.bit"


def test_collect_artifacts_url_replaces_upload_part(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    idx, _ = load_design_index(tmp_path)
    files = collect_artifacts(tmp_path, idx, artifact_urls={"design.bit": _BIT_URL})
    assert files["platform:xc7z020/pynq:artifact-url:design.bit"] == _BIT_URL.encode()
    assert "platform:xc7z020/pynq:artifact:design.bit" not in files
    assert "platform:xc7z020/pynq:artifact:design.hwh" in files


def test_collect_artifacts_url_does_not_need_local_file(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    (tmp_path / "xc7z020" / "pynq" / "design.bit").unlink()
    idx, _ = load_design_index(tmp_path)
    files = collect_artifacts(tmp_path, idx, artifact_urls={"design.bit": _BIT_URL})
    assert "platform:xc7z020/pynq:artifact-url:design.bit" in files


def test_collect_artifacts_url_still_verifies_local_digest(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    (tmp_path / "xc7z020" / "pynq" / "design.bit").write_bytes(b"tampered")
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="Digest mismatch"):
        collect_artifacts(tmp_path, idx, artifact_urls={"design.bit": _BIT_URL})


def test_collect_artifacts_url_rejects_non_https(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="https"):
        collect_artifacts(tmp_path, idx, artifact_urls={"design.bit": "http://example.com/design.bit"})


def test_collect_artifacts_url_rejects_undeclared_filename(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=r"other\.bit"):
        collect_artifacts(tmp_path, idx, artifact_urls={"other.bit": _BIT_URL})


def test_collect_artifacts_url_rejects_placeholder_sha256(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["artifacts"]["bitstream"]["sha256"] = "a" * 64
    manifest_path.write_text(yaml.safe_dump(data))
    idx_path = tmp_path / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    idx_data["platforms"][0]["digest"] = f"sha256:{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}"
    idx_path.write_text(yaml.safe_dump(idx_data))
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="placeholder"):
        collect_artifacts(tmp_path, idx, artifact_urls={"design.bit": _BIT_URL})


@pytest.mark.parametrize("bad_name", ["../../../secret.txt", "/etc/hostname", "sub/design.bit", ""])
def test_collect_artifacts_rejects_unsafe_filename(tmp_path: Path, bad_name: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "secret.txt").write_text("SECRET")
    TestPublisher()._write_project(project)
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    # A placeholder sha256 skips the digest check, so only the name check can stop the read.
    data["artifacts"]["hwh"] = {"file": bad_name, "sha256": "0" * 64}
    manifest_path.write_text(yaml.safe_dump(data))
    idx_path = project / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    idx_data["platforms"][0]["digest"] = f"sha256:{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}"
    idx_path.write_text(yaml.safe_dump(idx_data))
    idx, _ = load_design_index(project)
    with pytest.raises(PublishError, match="Invalid artifact filename"):
        collect_artifacts(project, idx)


def _add_attestation(project: Path, bundle: str) -> None:
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["attestation"] = {"bundle": bundle, "transparency_log_url": "https://rekor.sigstore.dev"}
    manifest_path.write_text(yaml.safe_dump(data))
    idx_path = project / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    idx_data["platforms"][0]["digest"] = f"sha256:{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}"
    idx_path.write_text(yaml.safe_dump(idx_data))


def test_collect_artifacts_uploads_attestation_bundle(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    _add_attestation(tmp_path, "cosign.bundle")
    (tmp_path / "xc7z020" / "pynq" / "cosign.bundle").write_bytes(b"bundle")
    idx, _ = load_design_index(tmp_path)
    files = collect_artifacts(tmp_path, idx)
    # Its own part name keeps it out of the direct (presigned) upload of ":artifact:" parts.
    assert files["platform:xc7z020/pynq:attestation:cosign.bundle"] == b"bundle"
    assert not any(":artifact:cosign.bundle" in key for key in files)


def test_collect_artifacts_warns_on_missing_bundle(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    _add_attestation(tmp_path, "cosign.bundle")
    idx, _ = load_design_index(tmp_path)
    warnings: list[str] = []
    files = collect_artifacts(tmp_path, idx, sha_warnings=warnings)
    assert not any("cosign.bundle" in key for key in files)
    assert any("Attestation bundle cosign.bundle not found" in w for w in warnings)


def test_collect_artifacts_rejects_dot_dot_bundle(tmp_path: Path) -> None:
    TestPublisher()._write_project(tmp_path)
    _add_attestation(tmp_path, "..")
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="Invalid attestation bundle filename"):
        collect_artifacts(tmp_path, idx)


def test_collect_artifacts_rejects_signed_manifest_with_placeholder(tmp_path: Path) -> None:
    """#143: filling the placeholder would change the bytes the attestation signs."""
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["artifacts"]["bitstream"]["sha256"] = "a" * 64
    manifest_path.write_text(yaml.safe_dump(data))
    _add_attestation(tmp_path, "cosign.bundle")
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=r"signed \(attestation\) but has placeholder sha256 values \(design\.bit\)"):
        collect_artifacts(tmp_path, idx)


def test_collect_artifacts_fills_placeholder_in_lists(tmp_path: Path) -> None:
    """#143: list fields such as linux-fpgamgr ``modules`` are filled too; real hashes stay."""
    platform_dir = tmp_path / "xc7z020" / "linux-fpgamgr"
    platform_dir.mkdir(parents=True)
    (platform_dir / "design.bin").write_bytes(b"bit")
    (platform_dir / "mymodule.ko").write_bytes(b"ko")
    bit_sha = hashlib.sha256(b"bit").hexdigest()
    manifest_data = {
        "schema": "fabricgate-platform/v1",
        "runtime": "linux-fpgamgr",
        "board": "xc7z020",
        "design_ref": "test-ns/blink:1.0.0",
        "artifacts": {
            "bitstream": {"file": "design.bin", "sha256": bit_sha},
            "modules": [{"file": "mymodule.ko", "sha256": "0" * 64, "module_name": "mymodule"}],
        },
    }
    (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest_data))
    idx_data = {
        "schema": "fabricgate-index/v1",
        "name": "test-ns/blink",
        "version": "1.0.0",
        "platforms": [{"platform": "xc7z020/linux-fpgamgr", "digest": "sha256:" + "a" * 64}],
    }
    (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(idx_data))
    idx, _ = load_design_index(tmp_path)
    files = collect_artifacts(tmp_path, idx)
    artifacts = yaml.safe_load(files["platform:xc7z020/linux-fpgamgr:manifest"])["artifacts"]
    assert artifacts["modules"][0]["sha256"] == hashlib.sha256(b"ko").hexdigest()
    assert artifacts["bitstream"]["sha256"] == bit_sha


def test_cache_ignores_an_unreadable_index(tmp_path: Path) -> None:
    """#69: a half-written index.json no longer breaks pull / list."""
    from fabricgate.client import cache

    (tmp_path / "index.json").write_text('{"entries": [')
    assert cache.load_index(tmp_path).entries == []
    cache.save_index(cache.load_index(tmp_path), tmp_path)
    assert cache.load_index(tmp_path).entries == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["index.json"]


def test_cache_save_leaves_no_temp_file_on_failure(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from fabricgate.client import cache

    def _fail(*_a: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cache.os, "replace", _fail)
    with pytest.raises(OSError, match="disk full"):
        cache.save_index(cache.load_index(tmp_path), tmp_path)
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize(
    ("platforms", "promotions"),
    [
        (
            ["custom-xczu7ev-a/pynq", "custom-xczu7ev-b/pynq"],
            {"custom-xczu7ev-a/pynq": "generic-xczu7ev/pynq", "custom-xczu7ev-b/pynq": "generic-xczu7ev/pynq"},
        ),
        (
            ["custom-xczu7ev-a/pynq", "generic-xczu7ev/pynq"],
            {"custom-xczu7ev-a/pynq": "generic-xczu7ev/pynq"},
        ),
    ],
)
def test_promote_platforms_refuses_a_clash(platforms: list[str], promotions: dict[str, str]) -> None:
    """Two parts under one platform key would overwrite each other (#64)."""
    from fabricgate.client.publisher import promote_platforms

    index = yaml.safe_dump({"platforms": [{"platform": p, "digest": "sha256:" + "a" * 64} for p in platforms]})
    files = {"index": index.encode()} | {f"platform:{p}:manifest": b"board: x\n" for p in platforms}
    with pytest.raises(PublishError, match="more than one platform would become generic-xczu7ev/pynq"):
        promote_platforms(files, promotions)


@pytest.mark.parametrize(
    ("name", "expected"),
    [("design.bit", True), ("", False), ("/etc/passwd", False), ("../design.bit", False), ("sub/design.bit", False)],
)
def test_is_single_filename(name: str, expected: bool) -> None:
    assert validator.is_single_filename(name) is expected


def test_artifact_refs_include_kernel_modules() -> None:
    from fabricgate.models.platform_manifest import parse_platform_manifest

    manifest = parse_platform_manifest(
        yaml.safe_dump(
            {
                "schema": "fabricgate-platform/v1",
                "runtime": "linux-fpgamgr",
                "board": "pynq-z2",
                "design_ref": "test-ns/blink:1.0.0",
                "artifacts": {
                    "bitstream": {"file": "design.bit.bin", "sha256": "a" * 64},
                    "modules": [{"file": "blink.ko", "sha256": "b" * 64, "module_name": "blink"}],
                },
            }
        )
    )
    assert [ref.file for ref in validator.artifact_refs(manifest)] == ["design.bit.bin", "blink.ko"]


def test_artifact_refs_include_the_simulation_after_the_artifacts() -> None:
    from fabricgate.models.platform_manifest import parse_platform_manifest

    manifest = parse_platform_manifest(
        yaml.safe_dump(
            {
                "runtime": "nanopynq",
                "board": "tangnano9k",
                "design_ref": "test-ns/blink:1.0.0",
                "artifacts": {
                    "bitstream": {"file": "base.fs", "sha256": "a" * 64},
                    "metadata": {"file": "base.npq", "sha256": "b" * 64},
                },
                "simulation": {"file": "base.wasm", "sha256": "c" * 64},
            }
        )
    )
    assert [ref.file for ref in validator.artifact_refs(manifest)] == ["base.fs", "base.npq", "base.wasm"]


def test_find_index_path_prefers_yaml(tmp_path: Path) -> None:
    from fabricgate.client.publisher import _find_index_path

    assert _find_index_path(tmp_path) is None
    (tmp_path / "fabricgate-index.yml").write_text("x")
    assert _find_index_path(tmp_path) == tmp_path / "fabricgate-index.yml"
    (tmp_path / "fabricgate-index.yaml").write_text("x")
    assert _find_index_path(tmp_path) == tmp_path / "fabricgate-index.yaml"


@pytest.mark.parametrize("name", ["a\x1b]0;x\x07.bit", "a\u202e.bit", "a\n.bit", "a\x7f.bit"])
def test_is_single_filename_refuses_control_characters(name: str) -> None:
    """A manifest's file name ends up in terminal output, so non-printable characters are refused."""
    from fabricgate.client.validator import is_single_filename

    assert not is_single_filename(name)
    assert is_single_filename("design 1.bit")
    assert is_single_filename("回路.bit")


@pytest.mark.parametrize(
    "name", ["./design.bit", "design.bit/", "design.bit/.", "..\\evil.bit", "sub\\design.bit", ".", ".."]
)
def test_is_single_filename_refuses_path_forms(name: str) -> None:
    """``Path`` reduces these to one part, but none is a plain file name (#202)."""
    assert not validator.is_single_filename(name)
    assert validator.is_single_filename("..design.bit")


@pytest.mark.parametrize("name", ["D:evil.bit", "manifest.yaml::$DATA", "manifest.yaml.", "design.bit "])
def test_is_single_filename_refuses_windows_aliases(name: str) -> None:
    """On Windows ``D:x`` is on another drive; ``a::$DATA``, ``a.`` and ``a `` name the file ``a`` (#202)."""
    assert not validator.is_single_filename(name)


def _manifest_naming(hwh: str, bundle: str | None = None) -> Any:
    from fabricgate.models.platform_manifest import parse_platform_manifest

    data: dict[str, Any] = {
        "schema": "fabricgate-platform/v1",
        "runtime": "pynq",
        "board": "pynq-z2",
        "design_ref": "test-ns/blink:1.0.0",
        "artifacts": {
            "bitstream": {"file": "design.bit", "sha256": "a" * 64},
            "hwh": {"file": hwh, "sha256": "b" * 64},
        },
    }
    if bundle is not None:
        data["attestation"] = {"bundle": bundle, "transparency_log_url": "https://rekor.sigstore.dev"}
    return parse_platform_manifest(yaml.safe_dump(data))


@pytest.mark.parametrize(
    ("hwh", "bundle", "message"),
    [
        ("manifest.yaml", None, "reserved"),
        ("Manifest.YML", None, "reserved"),
        ("manifest.json", None, "reserved"),
        ("deps", None, "reserved"),
        ("shell", None, "reserved"),
        ("design.hwh", "manifest.yaml", "reserved"),
        ("design.bit", None, "more than once"),
        ("DESIGN.BIT", None, "more than once"),
        ("design.hwh", "design.hwh", "more than once"),
    ],
)
def test_manifest_filename_problem(hwh: str, bundle: str | None, message: str) -> None:
    """Pull writes these next to manifest.yaml and into deps/ and shell/, so one would overwrite another (#202)."""
    problem = validator.manifest_filename_problem(_manifest_naming(hwh, bundle))
    assert problem is not None and message in problem


def test_manifest_filename_problem_accepts_distinct_names() -> None:
    assert validator.manifest_filename_problem(_manifest_naming("design.hwh", "cosign.bundle")) is None


# ============================================================================
# publisher — files outside the project (#202)
# ============================================================================


def _redigest(project: Path) -> None:
    """Point the index digest at the manifest as it is now on disk."""
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    idx_path = project / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    idx_data["platforms"][0]["digest"] = f"sha256:{hashlib.sha256(manifest_path.read_bytes()).hexdigest()}"
    idx_path.write_text(yaml.safe_dump(idx_data))


def _move_out_and_link(path: Path, outside: Path) -> None:
    """Move *path* to *outside* and leave a symlink to it in its place."""
    outside.parent.mkdir(parents=True, exist_ok=True)
    path.rename(outside)
    path.symlink_to(outside)


@pytest.mark.parametrize(
    "rel",
    ["xc7z020/pynq/manifest.yaml", "xc7z020/pynq/design.hwh", "README.md", "xc7z020/pynq/cosign.bundle"],
)
def test_collect_artifacts_refuses_a_symlinked_file(tmp_path: Path, rel: str) -> None:
    project = tmp_path / "project"
    project.mkdir()
    TestPublisher()._write_project(project)
    _add_attestation(project, "cosign.bundle")
    (project / "xc7z020" / "pynq" / "cosign.bundle").write_bytes(b"bundle")
    (project / "README.md").write_text("# readme\n")
    idx, _ = load_design_index(project)
    _move_out_and_link(project / rel, tmp_path / "outside" / Path(rel).name)
    with pytest.raises(PublishError, match="symbolic link"):
        collect_artifacts(project, idx)


def test_load_design_index_refuses_a_symlinked_index(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    TestPublisher()._write_project(project)
    _move_out_and_link(project / "fabricgate-index.yaml", tmp_path / "outside" / "fabricgate-index.yaml")
    with pytest.raises(PublishError, match="symbolic link"):
        load_design_index(project)


def test_collect_artifacts_refuses_a_dangling_symlinked_bundle(tmp_path: Path) -> None:
    """A missing bundle is only a warning; a symlink in its place is not a missing bundle."""
    TestPublisher()._write_project(tmp_path)
    _add_attestation(tmp_path, "cosign.bundle")
    (tmp_path / "xc7z020" / "pynq" / "cosign.bundle").symlink_to(tmp_path / "nowhere")
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="symbolic link"):
        collect_artifacts(tmp_path, idx, sha_warnings=[])


def test_collect_artifacts_refuses_a_platform_directory_outside_the_project(tmp_path: Path) -> None:
    project = tmp_path / "project"
    project.mkdir()
    TestPublisher()._write_project(project)
    idx, _ = load_design_index(project)
    _move_out_and_link(project / "xc7z020", tmp_path / "outside" / "xc7z020")
    with pytest.raises(PublishError, match="outside"):
        collect_artifacts(project, idx)


@pytest.mark.parametrize("rel", ["xc7z020/pynq/manifest.yaml", "xc7z020/pynq/design.hwh"])
def test_collect_artifacts_refuses_a_directory_in_place_of_a_file(tmp_path: Path, rel: str) -> None:
    """Refused as invalid input, not left to fail later with IsADirectoryError."""
    TestPublisher()._write_project(tmp_path)
    idx, _ = load_design_index(tmp_path)
    (tmp_path / rel).unlink()
    (tmp_path / rel).mkdir()
    with pytest.raises(PublishError, match="not a regular file"):
        collect_artifacts(tmp_path, idx)


def test_collect_artifacts_refuses_a_platform_listed_twice(tmp_path: Path) -> None:
    """The index allows one platform with two shells, but push sends one manifest per platform."""
    TestPublisher()._write_project(tmp_path)
    idx_path = tmp_path / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    entry = idx_data["platforms"][0]
    idx_data["platforms"] = [
        {**entry, "shell_dependency": {"name": f"shell-ns/shell-{n}", "version": "=1.0.0", "sha256": "c" * 64}}
        for n in ("a", "b")
    ]
    idx_path.write_text(yaml.safe_dump(idx_data))
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match="xc7z020/pynq is listed more than once"):
        collect_artifacts(tmp_path, idx)


@pytest.mark.parametrize(("hwh", "message"), [("manifest.yaml", "reserved"), ("design.bit", "more than once")])
def test_collect_artifacts_refuses_names_pull_would_clobber(tmp_path: Path, hwh: str, message: str) -> None:
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["artifacts"]["hwh"] = {"file": hwh, "sha256": "0" * 64}
    manifest_path.write_text(yaml.safe_dump(data))
    _redigest(tmp_path)
    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=message):
        collect_artifacts(tmp_path, idx)


# ============================================================================
# publisher — device_family (#243)
# ============================================================================


def _family_project(root: Path, family: str, monkeypatch: pytest.MonkeyPatch, custom_db: str | None = None) -> None:
    """The publisher test project with *family* as device_family, and *custom_db* as the user's custom.yaml."""
    custom = root / "custom.yaml"
    if custom_db is not None:
        custom.write_text(custom_db)
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", root / "none.yaml")  # the bundled one
    monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", custom)
    project = root / "project"
    TestPublisher()._write_project(project)
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(yaml.safe_dump({**yaml.safe_load(manifest_path.read_text()), "device_family": family}))
    _redigest(project)


def _collect_family_project(root: Path, caplog: pytest.LogCaptureFixture) -> str:
    """Collect the project and return what the publisher logged."""
    import logging

    project = root / "project"
    idx, _ = load_design_index(project)
    with caplog.at_level(logging.WARNING, logger="fabricgate.client.publisher"):
        files = collect_artifacts(project, idx)
    assert "platform:xc7z020/pynq:manifest" in files
    return caplog.text


def test_collect_artifacts_warns_on_a_device_family_the_board_db_does_not_list(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A family no board has may be a new device or a typo: push says so and goes on."""
    _family_project(tmp_path, "xc7z02", monkeypatch)
    logged = _collect_family_project(tmp_path, caplog)
    assert "xc7z020/pynq/manifest.yaml: device_family 'xc7z02' is not the family of any board in the Board DB" in logged


@pytest.mark.parametrize(
    "custom_db",
    [
        None,
        "version: fabricgate-boarddb/v1\nboards:\n"
        "  - {board_id: my-board, display_name: Mine, device_family: xc7z02}\n",
    ],
    ids=["official", "custom"],
)
def test_collect_artifacts_does_not_warn_on_a_device_family_the_board_db_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, custom_db: str | None
) -> None:
    _family_project(tmp_path, "xc7z020" if custom_db is None else "xc7z02", monkeypatch, custom_db)
    assert _collect_family_project(tmp_path, caplog) == ""


@pytest.mark.parametrize(
    "custom_db",
    [
        "boards: [\n",
        # #257: a family not in board ID form makes the Board DB refuse the whole file.
        "version: fabricgate-boarddb/v1\nboards:\n"
        "  - {board_id: my-board, display_name: Mine, device_family: XC7Z02}\n",
    ],
    ids=["yaml", "family"],
)
def test_collect_artifacts_skips_the_family_check_with_a_damaged_board_db(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, custom_db: str
) -> None:
    """The check is advice: an unreadable custom.yaml does not stop the push, which says once why (#263)."""
    _family_project(tmp_path, "xc7z02", monkeypatch, custom_db=custom_db)
    # A second platform with a device_family: the Board DB is loaded, and the warning given, once per push.
    project = tmp_path / "project"
    shutil.copytree(project / "xc7z020" / "pynq", project / "pynq-z2" / "pynq")
    copied_manifest = project / "pynq-z2" / "pynq" / "manifest.yaml"
    copied_data = yaml.safe_load(copied_manifest.read_text())
    copied_data["board"] = "pynq-z2"
    copied_manifest.write_text(yaml.safe_dump(copied_data))
    idx_path = project / "fabricgate-index.yaml"
    idx_data = yaml.safe_load(idx_path.read_text())
    idx_data["platforms"].append({**idx_data["platforms"][0], "platform": "pynq-z2/pynq"})
    idx_path.write_text(yaml.safe_dump(idx_data))

    logged = _collect_family_project(tmp_path, caplog)
    assert "is not the family of any board" not in logged
    [message] = caplog.messages
    custom = tmp_path / "custom.yaml"
    assert message.startswith(f"The Board DB cannot be loaded, so none of its boards are used: {custom}: ")


def test_collect_artifacts_refuses_a_device_family_not_in_board_id_form(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _family_project(tmp_path, "XC7Z020", monkeypatch)
    idx, _ = load_design_index(tmp_path / "project")
    with pytest.raises(ValueError, match="device_family"):
        collect_artifacts(tmp_path / "project", idx)


# ============================================================================
# publisher — nanopynq .npq check
# ============================================================================

_FS = b"gowin-fs-bitstream"


def _npq(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "format": "nanopynq-design/1",
        "board": "tangnano9k",
        "bitstream": {"file": "base.fs", "sha256": hashlib.sha256(_FS).hexdigest()},
        "link": {"kind": "uart", "baudrate": 115200},
        "design_id": "0xabf78d8c",
        "ips": {"sys": {}},
    }
    data.update(overrides)
    return data


def _write_nanopynq_project(root: Path, npq: Any, *, bitstream_sha256: str | None = None) -> None:
    """Write a tangnano9k/nanopynq project whose .npq is *npq* (JSON-encoded unless bytes)."""
    platform_dir = root / "tangnano9k" / "nanopynq"
    platform_dir.mkdir(parents=True)
    (platform_dir / "base.fs").write_bytes(_FS)
    npq_bytes = npq if isinstance(npq, bytes) else json.dumps(npq).encode()
    (platform_dir / "base.npq").write_bytes(npq_bytes)
    manifest = {
        "runtime": "nanopynq",
        "board": "tangnano9k",
        "design_ref": "test-ns/blink:1.0.0",
        "artifacts": {
            "bitstream": {"file": "base.fs", "sha256": bitstream_sha256 or hashlib.sha256(_FS).hexdigest()},
            "metadata": {"file": "base.npq", "sha256": hashlib.sha256(npq_bytes).hexdigest()},
        },
    }
    (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest))
    index = {
        "schema": "fabricgate-index/v1",
        "name": "test-ns/blink",
        "version": "1.0.0",
        "platforms": [{"platform": "tangnano9k/nanopynq", "digest": "sha256:" + "a" * 64}],
    }
    (root / "fabricgate-index.yaml").write_text(yaml.safe_dump(index))


def _collect(root: Path, **kwargs: Any) -> dict[str, bytes]:
    idx, _ = load_design_index(root)
    return collect_artifacts(root, idx, **kwargs)


def test_npq_check_passes_and_uploads_the_npq(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    files = _collect(tmp_path)
    assert "platform:tangnano9k/nanopynq:artifact:base.fs" in files
    assert "platform:tangnano9k/nanopynq:artifact:base.npq" in files


@pytest.mark.parametrize(
    "npq",
    [
        _npq(ips="not-an-object"),
        {k: v for k, v in _npq().items() if k not in ("link", "design_id", "ips")},
        _npq(format="nanopynq-design/2"),
    ],
    ids=["broken-ips", "only-checked-fields", "future-format"],
)
def test_npq_check_reads_only_its_four_points(tmp_path: Path, npq: dict[str, Any]) -> None:
    """The rest of the .npq belongs to nanopynq, so push does not judge it."""
    _write_nanopynq_project(tmp_path, npq)
    _collect(tmp_path)


def test_npq_check_accepts_a_utf8_bom(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, b"\xef\xbb\xbf" + json.dumps(_npq()).encode())
    _collect(tmp_path)


@pytest.mark.parametrize(
    ("npq", "message"),
    [
        (b"{not json", "is not valid JSON"),
        (json.dumps(_npq()).encode("utf-16"), "is not valid JSON"),
        (b"[]", "must be a JSON object"),
        (b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}", "is not valid JSON"),
        ({k: v for k, v in _npq().items() if k != "format"}, "format must be a string"),
        (_npq(format=1), "format must be a string"),
        (_npq(format="other/1"), "starting with 'nanopynq-design/'"),
        (_npq(board="tangnano20k"), "board 'tangnano20k' does not match the manifest board 'tangnano9k'"),
        (_npq(bitstream="base.fs"), "bitstream must be an object"),
        (_npq(bitstream={"file": "other.fs", "sha256": hashlib.sha256(_FS).hexdigest()}), "bitstream.file"),
        (_npq(bitstream={"file": "base.fs", "sha256": "0" * 64}), "bitstream.sha256"),
    ],
    ids=[
        "not-json",
        "utf16",
        "array",
        "nested-too-deeply",
        "no-format",
        "format-int",
        "format-prefix",
        "board",
        "bitstream-str",
        "file",
        "sha256",
    ],
)
def test_npq_check_rejects(tmp_path: Path, npq: Any, message: str) -> None:
    _write_nanopynq_project(tmp_path, npq)
    with pytest.raises(PublishError, match=re.escape(message)):
        _collect(tmp_path)


def test_npq_check_compares_with_the_filled_placeholder(tmp_path: Path) -> None:
    """build writes a placeholder bitstream sha256; the .npq holds the real one, which push fills in."""
    _write_nanopynq_project(tmp_path, _npq(), bitstream_sha256="a" * 64)
    files = _collect(tmp_path)
    manifest = yaml.safe_load(files["platform:tangnano9k/nanopynq:manifest"])
    assert manifest["artifacts"]["bitstream"]["sha256"] == hashlib.sha256(_FS).hexdigest()


def test_npq_check_rejects_an_oversized_file_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _write_nanopynq_project(tmp_path, b" " * (MAX_NPQ_BYTES + 1))
    original = Path.read_bytes

    def _read_bytes(self: Path) -> bytes:
        assert self.suffix != ".npq", "the oversized .npq was read"
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    with pytest.raises(PublishError, match="larger than"):
        _collect(tmp_path)


def test_npq_cannot_be_published_by_url(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    with pytest.raises(PublishError, match="cannot be published by URL"):
        _collect(tmp_path, artifact_urls={"base.npq": "https://example.com/base.npq"})


_WASM = b"\x00asm\x01\x00\x00\x00"


def _add_simulation(root: Path, sha256: str | None = None) -> None:
    """Give the project of :func:`_write_nanopynq_project` a ``simulation`` (base.wasm)."""
    platform_dir = root / "tangnano9k" / "nanopynq"
    (platform_dir / "base.wasm").write_bytes(_WASM)
    manifest_path = platform_dir / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["simulation"] = {"file": "base.wasm", "sha256": sha256 or hashlib.sha256(_WASM).hexdigest()}
    manifest_path.write_text(yaml.safe_dump(data))


def test_collect_artifacts_uploads_the_simulation(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_simulation(tmp_path)
    assert _collect(tmp_path)["platform:tangnano9k/nanopynq:artifact:base.wasm"] == _WASM


def test_collect_artifacts_fills_a_placeholder_simulation_sha256(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_simulation(tmp_path, sha256="a" * 64)
    manifest = yaml.safe_load(_collect(tmp_path)["platform:tangnano9k/nanopynq:manifest"])
    assert manifest["simulation"]["sha256"] == hashlib.sha256(_WASM).hexdigest()


def test_collect_artifacts_checks_the_simulation_sha256(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_simulation(tmp_path, sha256="ab" * 32)
    with pytest.raises(PublishError, match=r"Digest mismatch for .*base\.wasm"):
        _collect(tmp_path)


def test_collect_artifacts_needs_the_simulation_file(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_simulation(tmp_path)
    (tmp_path / "tangnano9k" / "nanopynq" / "base.wasm").unlink()
    with pytest.raises(PublishError, match=r"Artifact not found: .*base\.wasm"):
        _collect(tmp_path)


_IPYNB = b'{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}'


def _add_notebook(root: Path, sha256: str | None = None) -> None:
    """Give the project of :func:`_write_nanopynq_project` a ``notebook`` (demo.ipynb)."""
    platform_dir = root / "tangnano9k" / "nanopynq"
    (platform_dir / "demo.ipynb").write_bytes(_IPYNB)
    manifest_path = platform_dir / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["notebook"] = {"file": "demo.ipynb", "sha256": sha256 or hashlib.sha256(_IPYNB).hexdigest()}
    manifest_path.write_text(yaml.safe_dump(data))


def test_collect_artifacts_uploads_the_notebook(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_notebook(tmp_path)
    assert _collect(tmp_path)["platform:tangnano9k/nanopynq:artifact:demo.ipynb"] == _IPYNB


def test_collect_artifacts_fills_a_placeholder_notebook_sha256(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_notebook(tmp_path, sha256="a" * 64)
    manifest = yaml.safe_load(_collect(tmp_path)["platform:tangnano9k/nanopynq:manifest"])
    assert manifest["notebook"]["sha256"] == hashlib.sha256(_IPYNB).hexdigest()


def test_collect_artifacts_checks_the_notebook_sha256(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_notebook(tmp_path, sha256="ab" * 32)
    with pytest.raises(PublishError, match=r"Digest mismatch for .*demo\.ipynb"):
        _collect(tmp_path)


def test_collect_artifacts_needs_the_notebook_file(tmp_path: Path) -> None:
    _write_nanopynq_project(tmp_path, _npq())
    _add_notebook(tmp_path)
    (tmp_path / "tangnano9k" / "nanopynq" / "demo.ipynb").unlink()
    with pytest.raises(PublishError, match=r"Artifact not found: .*demo\.ipynb"):
        _collect(tmp_path)


# ---------------------------------------------------------------------------
# Concurrent cache writes (#203)
# ---------------------------------------------------------------------------


def _replace_waiting_for(monkeypatch: pytest.MonkeyPatch, target: Path, parties: int):
    """Make os.replace onto *target* wait until *parties* threads have each written their temp file."""
    import os
    import threading

    barrier = threading.Barrier(parties)
    # Serialize the final replace after the barrier: on Windows, simultaneous MoveFileExW
    # calls onto the same target raise PermissionError (Access is denied) even when each
    # thread wrote a distinct temp file.
    replace_lock = threading.Lock()
    real_replace = os.replace

    def _replace(src, dst) -> None:
        if Path(dst) == target:
            barrier.wait(timeout=5)
            with replace_lock:
                real_replace(src, dst)
            return
        real_replace(src, dst)

    monkeypatch.setattr(os, "replace", _replace)


def _run_threads(target, args_list: list[tuple[Any, ...]]) -> list[BaseException]:
    import threading

    errors: list[BaseException] = []

    def _run(*args: Any) -> None:
        try:
            target(*args)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_run, args=args) for args in args_list]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    return errors


def test_concurrent_save_index_calls_do_not_share_a_temp_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _replace_waiting_for(monkeypatch, tmp_path / "index.json", parties=2)

    errors = _run_threads(cache.save_index, [(CacheIndex(), tmp_path), (CacheIndex(), tmp_path)])

    assert errors == []
    assert sorted(p.name for p in tmp_path.iterdir()) == ["index.json"]


def test_concurrent_put_blob_calls_do_not_share_a_temp_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    sha = hashlib.sha256(b"bits").hexdigest()
    _replace_waiting_for(monkeypatch, tmp_path / "blobs" / "sha256" / sha, parties=2)

    errors = _run_threads(cache.put_blob, [(tmp_path, b"bits"), (tmp_path, b"bits")])

    assert errors == []
    assert "could not write cache blob" not in caplog.text
    assert cache.get_blob(tmp_path, sha) == b"bits"
    assert sorted(p.name for p in (tmp_path / "blobs" / "sha256").iterdir()) == [sha]


def test_concurrent_stores_keep_every_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each store reads, changes and writes the index; without a lock, one would drop another's entry."""
    import time

    real_load = cache.load_index

    def _slow_load(cache_dir: Path | None = None) -> CacheIndex:
        index = real_load(cache_dir)
        time.sleep(0.02)  # widen the window between reading and writing the index
        return index

    monkeypatch.setattr(cache, "load_index", _slow_load)
    art_dir = tmp_path / "data"
    art_dir.mkdir()
    names = [f"a/d{i}" for i in range(8)]

    errors = _run_threads(cache.store, [(name, "1.0.0", "b/r", _FAKE_DIGEST, art_dir, tmp_path) for name in names])

    assert errors == []
    assert sorted(e.name for e in real_load(tmp_path).entries) == names


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_cache_files_follow_the_umask(tmp_path: Path) -> None:
    """A cache shared through group permissions stays readable: temp files are not created 0600."""
    old = os.umask(0o002)
    try:
        cache.save_index(CacheIndex(), tmp_path)
        cache.put_blob(tmp_path, b"bits")
    finally:
        os.umask(old)
    blob = tmp_path / "blobs" / "sha256" / hashlib.sha256(b"bits").hexdigest()
    assert (tmp_path / "index.json").stat().st_mode & 0o777 == 0o664
    assert blob.stat().st_mode & 0o777 == 0o664


def test_collect_artifacts_rejects_mismatched_design_ref(tmp_path: Path) -> None:
    """#207: manifest design_ref must match <index.name>:<index.version>."""
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["design_ref"] = "test-ns/blink:0.9.0"
    manifest_path.write_text(yaml.safe_dump(data))

    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=r"xc7z020/pynq.*design_ref") as exc_info:
        collect_artifacts(tmp_path, idx)
    assert "test-ns/blink:0.9.0" in str(exc_info.value)
    assert "test-ns/blink:1.0.0" in str(exc_info.value)


def test_collect_artifacts_rejects_mismatched_board(tmp_path: Path) -> None:
    """#207: manifest board must match the board ID of the platform entry."""
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text())
    data["board"] = "pynq-z2"
    manifest_path.write_text(yaml.safe_dump(data))

    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=r"xc7z020/pynq.*board") as exc_info:
        collect_artifacts(tmp_path, idx)
    assert "pynq-z2" in str(exc_info.value)
    assert "xc7z020" in str(exc_info.value)


@pytest.mark.parametrize(
    "extra_yaml",
    [
        "pynq_version: &ver '>=3.0.1'\n",
        "interfaces:\n  - &iface\n    name: gpio0\n    type: axi-lite\n  - *iface\n",
        "interfaces:\n  - &iface\n    name: gpio0\n    type: axi-lite\n  - <<: *iface\n    name: gpio1\n",
    ],
    ids=["anchor-only", "anchor-and-alias", "merge-alias"],
)
def test_collect_artifacts_rejects_yaml_anchors_and_aliases(tmp_path: Path, extra_yaml: str) -> None:
    """#207: platform manifests must not use YAML anchors or aliases."""
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(manifest_path.read_text() + extra_yaml)

    idx, _ = load_design_index(tmp_path)
    with pytest.raises(PublishError, match=r"xc7z020/pynq.*YAML anchors and aliases"):
        collect_artifacts(tmp_path, idx)


def test_collect_artifacts_allows_ampersand_and_asterisk_in_strings_and_comments(tmp_path: Path) -> None:
    """#207: & and * inside scalar strings or comments are not YAML anchors or aliases."""
    TestPublisher()._write_project(tmp_path)
    manifest_path = tmp_path / "xc7z020" / "pynq" / "manifest.yaml"
    manifest_path.write_text(
        "# comment with &anchor and *alias\n"
        + manifest_path.read_text()
        + "interfaces:\n  - name: gpio0\n    type: axi-lite\n    description: 'uses &a and *b'\n"
    )

    idx, _ = load_design_index(tmp_path)
    files = collect_artifacts(tmp_path, idx)
    assert "platform:xc7z020/pynq:manifest" in files


def test_load_design_index_rejects_yaml_anchors_and_aliases(tmp_path: Path) -> None:
    """#207: design index must not use YAML anchors or aliases."""
    TestPublisher()._write_project(tmp_path)
    index_path = tmp_path / "fabricgate-index.yaml"
    index_path.write_text(index_path.read_text().replace("summary: Test design", "summary: &s Test design"))

    with pytest.raises(PublishError, match="YAML anchors and aliases"):
        load_design_index(tmp_path)
