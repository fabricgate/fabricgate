"""Artifact checks shared by push and pull: SHA-256 digests and manifest filenames."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from fabricgate.models.platform_manifest import ArtifactRef, KernelModule, PlatformManifest, top_level_file_refs


def sha256_hex(path: Path) -> str:
    """Compute SHA-256 hex digest of a file."""
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_digest(path: Path) -> str:
    """Return ``sha256:<hex>`` content-addressable digest."""
    return f"sha256:{sha256_hex(path)}"


def verify_artifact(path: Path, expected_sha256_hex: str) -> bool:
    """Return ``True`` if *path* matches *expected_sha256_hex*."""
    return sha256_hex(path) == expected_sha256_hex


def verify_digest(path: Path, expected_digest: str) -> bool:
    """Return ``True`` if *path* matches ``sha256:<hex>`` digest."""
    return sha256_digest(path) == expected_digest


def is_single_filename(name: str) -> bool:
    """Return True if *name* is one plain file name: not empty, no ``/``, ``\\`` or ``:``, no trailing ``.`` or space.

    The string is checked, not ``Path(name).parts``, which turns ``./a``, ``a/`` and ``a/.``
    into ``a`` and on POSIX keeps ``..\\a`` as one part. On Windows ``D:a`` is relative to
    another drive, and ``a::$DATA``, ``a.`` and ``a `` all name the file ``a``. Control and other
    non-printable characters are refused too: a manifest's file names end up in terminal output and on disk.
    """
    return bool(name) and name.isprintable() and not name.endswith((".", " ")) and not any(c in name for c in "/\\:")


# Pull writes manifest.yaml and the deps/ and shell/ directories next to the artifacts.
RESERVED_FILENAMES = frozenset({"manifest.yaml", "manifest.yml", "manifest.json", "deps", "shell"})


def manifest_filename_problem(manifest: PlatformManifest) -> str | None:
    """Return why the artifact and attestation bundle names of *manifest* cannot share one directory, or None.

    A reserved name or a name used twice would overwrite another file on pull. Names are
    compared case-insensitively, as a case-insensitive file system would.
    """
    names = [str(ref.file) for ref in artifact_refs(manifest)]
    if manifest.attestation is not None:
        names.append(manifest.attestation.bundle)
    seen: set[str] = set()
    for name in names:
        key = name.casefold()
        if key in RESERVED_FILENAMES:
            return f"file name {name!r} is reserved"
        if key in seen:
            return f"file name {name!r} is used more than once"
        seen.add(key)
    return None


def contained_file_problem(path: Path, base: Path) -> str | None:
    """Return why *path* may not be read as a file of *base*, or None.

    Refused: a symlink, a path that resolves outside *base* (through a symlinked
    directory), and anything but a regular file. A missing *path* is reported too.
    """
    if path.is_symlink():
        return f"{path} is a symbolic link"
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):  # RuntimeError: a symlink loop on Python 3.11
        return f"{path} not found"
    if not resolved.is_relative_to(base.resolve()):
        return f"{path} is outside {base}"
    if not resolved.is_file():
        return f"{path} is not a regular file"
    return None


def artifact_refs(manifest: PlatformManifest) -> list[ArtifactRef | KernelModule]:
    """Return every artifact entry (anything with a ``file``) declared by any manifest variant.

    The entries of ``artifacts`` come first, then the top-level file references (such as ``simulation``).
    """
    refs: list[Any] = []
    artifacts = getattr(manifest, "artifacts", None)
    if artifacts is not None:
        for field_name in type(artifacts).model_fields:
            value = getattr(artifacts, field_name, None)
            if value is None:
                continue
            if isinstance(value, list):
                refs.extend(item for item in value if hasattr(item, "file"))
            elif hasattr(value, "file"):
                refs.append(value)
    refs.extend(top_level_file_refs(manifest))
    return refs
