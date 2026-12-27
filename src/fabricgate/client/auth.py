"""Credentials read/write.

Prefers OS keychain via ``keyring``; falls back to
``~/.fabricgate/credentials.json`` (mode 0600). ``FABRICGATE_TOKEN``
overrides both when reading (CLI spec §3.8).
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from pydantic import ValidationError

from fabricgate.client.registry_client import _is_loopback
from fabricgate.models.cli import Credentials

_log = logging.getLogger(__name__)

_DEFAULT_CRED_PATH = Path.home() / ".fabricgate" / "credentials.json"
_KEYRING_SERVICE = "fabricgate"
TOKEN_ENV = "FABRICGATE_TOKEN"


def _try_keyring_load(registry: str) -> Credentials | None:
    try:
        import keyring

        raw = keyring.get_password(_KEYRING_SERVICE, registry)
        if raw:
            return Credentials.model_validate_json(raw)
    except Exception:
        _log.debug("keyring unavailable, falling back to file")
    return None


def _try_keyring_save(cred: Credentials) -> bool:
    try:
        import keyring

        key, value = _keys(cred.registry)[0], cred.model_dump_json()
        keyring.set_password(_KEYRING_SERVICE, key, value)
        # Backends such as keyring's null backend accept the call and store nothing.
        if keyring.get_password(_KEYRING_SERVICE, key) == value:
            return True
        _log.debug("keyring did not keep the credentials, falling back to file")
        return False
    except Exception:
        _log.debug("keyring unavailable, falling back to file")
    return False


def _keyring_has(registry: str) -> bool:
    """Whether the keychain holds an entry for *registry*; False without a keyring.

    A keychain that cannot be read (locked, access denied) raises ``OSError``: it may hold one.
    """
    try:
        import keyring
        from keyring.errors import NoKeyringError
    except ImportError:
        return False

    try:
        return keyring.get_password(_KEYRING_SERVICE, registry) is not None
    except NoKeyringError:
        return False
    except Exception as exc:
        # Not only KeyringLocked: macOS reports a locked keychain without a prompt as a plain KeyringError.
        raise OSError(f"the OS keychain cannot be checked ({exc})") from exc


def _try_keyring_delete(registry: str) -> bool:
    try:
        import keyring

        # keyring's null backend "deletes" without an error; logout must not report a removal it did not make.
        if not _keyring_has(registry):
            return False
        keyring.delete_password(_KEYRING_SERVICE, registry)
        return True
    except Exception:
        # Not raised here: a login must not fail over an old entry. delete_credentials
        # clears the file either way and then checks whether the entry is still there.
        pass
    return False


# ---- File-based fallback ----


def _load_creds_file(path: Path) -> dict[str, Credentials]:
    if not path.exists():
        return {}
    data = _read_json(path)
    if not isinstance(data, dict):
        # Callers report a ValueError as a damaged credential store (exit 3), not a traceback.
        raise ValueError("the credentials file is not a JSON object")
    creds: dict[str, Credentials] = {}
    for key, value in data.items():
        try:
            creds[key] = Credentials.model_validate_json(json.dumps(value))
            continue
        except ValidationError as exc:
            problems = ", ".join(f"{_field_path(error['loc'])}: {error['type']}" for error in exc.errors())
        # Raised outside the except block: pydantic's message and the error itself quote the entry, token included.
        raise ValueError(f"an entry in the credentials file is not valid ({problems})")
    return creds


def _read_json(path: Path) -> object:
    """The JSON in *path*; a file that is not UTF-8 or not JSON is a ValueError that names only the position."""
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except UnicodeDecodeError as exc:
        problem = f"the credentials file is not UTF-8 (byte {exc.start})"
    except json.JSONDecodeError as exc:
        problem = f"the credentials file is not JSON (line {exc.lineno}, column {exc.colno})"
    except RecursionError:
        problem = "the credentials file is nested too deeply"
    # Raised outside the except blocks: UnicodeDecodeError.object and JSONDecodeError.doc hold the whole file,
    # and a RecursionError's frames hold it too.
    raise ValueError(problem)


def _field_path(loc: tuple[int | str, ...]) -> str:
    """*loc* without the keys taken from the file (an unknown field name, or the token itself in a malformed file)."""
    return ".".join(str(part) for part in loc if isinstance(part, int) or part in Credentials.model_fields) or "entry"


def _save_creds_file(creds: dict[str, Credentials], path: Path) -> None:
    text = json.dumps({k: v.model_dump(mode="json") for k, v in creds.items()}, indent=2)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    # mkstemp creates the file 0600. Replacing gives a new inode, so an fd opened
    # while an older file was readable never sees the new token.
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f"{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _keys(registry: str) -> tuple[str, str]:
    """The store key for *registry* (no trailing "/"), then the one an earlier version may have saved it under."""
    key = registry.rstrip("/")
    return key, f"{key}/"


def _warn_if_plain_http(registry: str) -> None:
    """Warn that ``FABRICGATE_TOKEN`` is loaded for a plain-http *registry* that is not the local machine.

    Only a hint at the cause: RegistryClient refuses to send the token there. Names the host alone, because the
    rest of the URL can carry a password.
    """
    try:
        url = urlparse(registry)
        host = url.hostname or ""
    except ValueError:
        return  # not a URL, which RegistryClient reports
    if url.scheme == "http" and not _is_loopback(host):
        _log.warning(
            "%s is being loaded for a non-localhost http:// registry URL (host %r); "
            "plain http would expose the token. Use an https:// registry URL.",
            TOKEN_ENV,
            host,
        )


# ---- Public API ----


def load_credentials(registry: str, path: Path | None = None, *, include_env: bool = True) -> Credentials | None:
    """Load credentials for *registry*.

    A non-empty ``FABRICGATE_TOKEN`` (an API key or any bearer token) wins over
    the stored credentials. Its scopes and expiry are known only to the
    registry, so ``scopes`` is empty and ``expires_at`` is a placeholder.
    With ``include_env=False`` only the credentials stored for *registry* are
    read: the variable is not tied to a registry. A warning is logged when the
    variable is used for a plain-http registry that is not the local machine.
    """
    if include_env and (token := os.getenv(TOKEN_ENV)):
        _warn_if_plain_http(registry)
        return Credentials(
            registry=registry,
            token=token,
            expires_at=datetime.max.replace(tzinfo=UTC),
            scopes=[],
        )
    keys = _keys(registry)
    for key in keys:
        cred = _try_keyring_load(key)
        if cred is not None:
            return cred
    creds = _load_creds_file(path or _DEFAULT_CRED_PATH)
    return next((creds[key] for key in keys if key in creds), None)


def _drop_file_entry(registry: str, file_path: Path) -> None:
    creds = _load_creds_file(file_path)
    removed = [key for key in _keys(registry) if creds.pop(key, None) is not None]
    if removed:
        _save_creds_file(creds, file_path)


def save_credentials(cred: Credentials, path: Path | None = None) -> Literal["keyring", "file"]:
    """Persist credentials for *cred.registry* and return where they were stored.

    After a keychain save, an entry left in the file by an earlier fallback login
    is removed so the old token does not stay on disk in plain text.
    """
    key, legacy_key = _keys(cred.registry)
    if _try_keyring_save(cred):
        _try_keyring_delete(legacy_key)
        try:
            _drop_file_entry(cred.registry, path or _DEFAULT_CRED_PATH)
        except (OSError, ValueError):
            # The login itself succeeded; a file we cannot read or rewrite must not undo that.
            _log.debug("credentials file unreadable, stale entry not removed")
        return "keyring"
    file_path = path or _DEFAULT_CRED_PATH
    creds = _load_creds_file(file_path)
    creds.pop(legacy_key, None)
    creds[key] = cred
    _save_creds_file(creds, file_path)
    return "file"


def delete_credentials(registry: str, path: Path | None = None) -> list[Literal["keyring", "file"]]:
    """Remove credentials for *registry* from both the keychain and the file.

    Both are cleared because an earlier login may have fallen back to the file;
    leaving that entry would bring the old token back once the keychain is empty.
    Returns where credentials were removed from (``"keyring"``, ``"file"``), empty if none were saved.
    Raises ``OSError`` when an entry may stay behind: the file cannot be rewritten, or the keychain kept
    it or cannot be read.
    """
    keys = _keys(registry)
    deleted = [_try_keyring_delete(key) for key in keys]
    removed: list[Literal["keyring", "file"]] = ["keyring"] if any(deleted) else []
    file_path = path or _DEFAULT_CRED_PATH
    try:
        creds = _load_creds_file(file_path)
    except (OSError, ValueError):
        # The keychain entry is already gone; an unreadable file must not turn
        # that into a failure (it could not be loaded either).
        if not removed:
            raise
        _log.debug("credentials file unreadable, keychain entry removed")
        creds = {}
    if [key for key in keys if creds.pop(key, None) is not None]:
        # Not caught: a file we cannot rewrite still gives the token to the next command.
        _save_creds_file(creds, file_path)
        removed.append("file")
    try:
        if not any(_keyring_has(key) for key in keys):
            return removed
        problem = "the OS keychain still holds credentials for this registry and did not remove them"
    except OSError as exc:
        problem = f"{exc}, so it may still hold credentials for this registry"
    # The caller gets no return value, so the message also says what was removed.
    raise OSError(f"{problem}; the entry in {file_path} was removed" if "file" in removed else problem)
