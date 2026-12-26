"""Push package assembly for `fabricgate push`."""

from __future__ import annotations

import functools
import hashlib
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from fabricgate.client.validator import (
    artifact_refs,
    contained_file_problem,
    is_single_filename,
    manifest_filename_problem,
    sha256_digest,
    sha256_hex,
)
from fabricgate.models.common import has_yaml_anchors_or_aliases, load_yaml, reject_document_control_and_bidi
from fabricgate.models.design_index import DesignIndex
from fabricgate.models.platform_manifest import (
    TOP_LEVEL_FILE_REFS,
    NanopynqManifest,
    PlatformManifest,
    parse_platform_manifest,
)

logger = logging.getLogger(__name__)


def _is_placeholder_sha256(sha256: str) -> bool:
    """Return True if *sha256* is 64 copies of one character, which no real hash is.

    ``fabricgate build`` fills artifact sha256 fields and the index digest with
    ``'a' * 64`` because the real hash is not known at generation time. Any single
    repeated character counts, so hand-written stand-ins such as ``'0' * 64`` are
    caught too. Push replaces them with the hash of the file it uploads.
    """
    return len(sha256) == 64 and len(set(sha256)) == 1


def _fill_placeholder_sha256(manifest: bytes, hashes: Mapping[str, str], name: str) -> bytes:
    """Return *manifest* (the file *name*) with each placeholder artifact sha256 replaced by ``hashes[file]``.

    Parsed from the bytes rather than dumped from the model, so the other fields keep the values written.
    """
    data = load_yaml(manifest)
    top_level = [data[name] for name in TOP_LEVEL_FILE_REFS if name in data]
    for value in [*data["artifacts"].values(), *top_level]:
        for entry in value if isinstance(value, list) else [value]:
            if (
                isinstance(entry, dict)
                and entry.get("file") in hashes
                and _is_placeholder_sha256(str(entry.get("sha256")))
            ):
                entry["sha256"] = hashes[entry["file"]]
    return _dump_yaml(data, name)


def _dump_yaml(data: object, name: str) -> bytes:
    """*data* (from *name*) as YAML; dumping recurses deeper per level than loading, so what loaded may not dump."""
    try:
        return yaml.safe_dump(data, sort_keys=False).encode()
    except RecursionError:
        pass
    # Raised outside the except: the RecursionError's frames hold the data.
    raise PublishError(f"{name} is nested too deeply to rewrite")


def _manifest_digest(manifest: bytes) -> str:
    """Return the index ``digest`` of *manifest*.

    The registry rejects a publish whose index digest is not the manifest it receives
    (``400 DIGEST_MISMATCH``), so push computes it instead of trusting the file.
    """
    return f"sha256:{hashlib.sha256(manifest).hexdigest()}"


class PublishError(Exception):
    """Raised when a push package cannot be assembled."""


MAX_NPQ_BYTES = 1024 * 1024
MAX_README_BYTES = 1024 * 1024  # the registry refuses a larger readme part (docs/specs/client-behavior.md)
MAX_YAML_PART_BYTES = 16 * 1024  # the registry refuses a larger index or manifest part (docs/specs/client-behavior.md)


def _check_yaml_part_size(content: bytes, label: str) -> None:
    """Refuse an index or manifest part past the registry's limit before artifacts are uploaded."""
    if len(content) > MAX_YAML_PART_BYTES:
        raise PublishError(f"{label} is larger than {MAX_YAML_PART_BYTES} bytes ({len(content)} bytes)")


def check_npq(content: bytes, *, name: str, board: str, bitstream_file: str, bitstream_sha256: str) -> None:
    """Check that the nanopynq design file *content* belongs to this manifest and bitstream.

    Only these top-level fields are read; the rest of the format belongs to nanopynq,
    so checking more would tie this contract to each revision of it.
    """
    try:
        data = json.loads(content.decode("utf-8-sig"))
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise PublishError(f"{name} is not valid JSON: {exc}") from None
    if not isinstance(data, dict):
        raise PublishError(f"{name} must be a JSON object")
    fmt = data.get("format")
    if not isinstance(fmt, str) or not fmt.startswith("nanopynq-design/"):
        raise PublishError(f"{name}: format must be a string starting with 'nanopynq-design/', got {fmt!r}")
    if data.get("board") != board:
        raise PublishError(f"{name}: board {data.get('board')!r} does not match the manifest board {board!r}")
    bitstream = data.get("bitstream")
    if not isinstance(bitstream, dict):
        raise PublishError(f"{name}: bitstream must be an object with file and sha256")
    if bitstream.get("file") != bitstream_file:
        raise PublishError(
            f"{name}: bitstream.file {bitstream.get('file')!r} does not match the manifest bitstream {bitstream_file!r}"
        )
    if bitstream.get("sha256") != bitstream_sha256:
        raise PublishError(
            f"{name}: bitstream.sha256 {bitstream.get('sha256')!r} does not match {bitstream_file} ({bitstream_sha256})"
        )


def _read_yaml(path: Path) -> dict[str, Any]:
    content = path.read_text(encoding="utf-8")
    if has_yaml_anchors_or_aliases(content):
        msg = f"{path}: YAML anchors and aliases are not allowed"
        raise PublishError(msg)
    data = load_yaml(content)
    if not isinstance(data, dict):
        msg = f"{path} is not a valid YAML mapping"
        raise PublishError(msg)
    return data


def _project_file(project_dir: Path, path: Path) -> bool:
    """Return whether *path* exists; raise if it is a symlink, resolves outside *project_dir* or is not a file.

    Push uploads what it reads, so a link in the project must not pull in a file from elsewhere.
    """
    if not (path.is_symlink() or path.exists()):
        return False
    if problem := contained_file_problem(path, project_dir):
        raise PublishError(problem)
    return True


def _find_index_path(project_dir: Path) -> Path | None:
    for candidate in ("fabricgate-index.yaml", "fabricgate-index.yml"):
        p = project_dir / candidate
        if _project_file(project_dir, p):
            return p
    return None


def load_design_index(project_dir: Path) -> tuple[DesignIndex, Path]:
    """Find and parse the Design Index in *project_dir*.

    Returns (parsed_index, index_path).
    """
    p = _find_index_path(project_dir)
    if p is None:
        msg = f"No fabricgate-index.yaml found in {project_dir}"
        raise PublishError(msg)
    return DesignIndex.model_validate(_read_yaml(p)), p


def load_platform_manifest(manifest_path: Path) -> PlatformManifest:
    """Parse a platform manifest file."""
    content = manifest_path.read_text(encoding="utf-8")
    return parse_platform_manifest(content)


def _board_db_families() -> frozenset[str] | None:
    """The device families of the boards in the Board DB, or None (after a warning) when it cannot be read."""
    from fabricgate.models.board_db import _load_or_warn

    # The family check is advice only: a damaged custom.yaml does not stop a push.
    db = _load_or_warn()
    return frozenset(board.device_family for board in db.boards) if db is not None else None


def collect_artifacts(
    project_dir: Path,
    index: DesignIndex,
    sha_warnings: list[str] | None = None,
    skip_sha_check: bool = False,
    artifact_urls: Mapping[str, str] | None = None,
    *,
    include_index: bool = True,
    include_readme: bool = True,
) -> dict[str, bytes]:
    """Collect all files required for a publish upload.

    Returns a mapping of ``{field_name: content}`` ready for multipart upload.
    Field names match the registry API contract:
    - ``index``                               → the design index YAML, when *include_index* is ``True``
    - ``readme``                              → ``README.md`` next to the index, when present
      and *include_readme* is ``True``
    - ``platform:{pid}:manifest``             → each platform manifest
    - ``platform:{pid}:artifact:{file}``      → artifact files referenced in manifests
    - ``platform:{pid}:artifact-url:{file}``  → the https URL for a file in *artifact_urls*
    - ``platform:{pid}:attestation:{bundle}`` → the cosign bundle named by the manifest's
      ``attestation.bundle``, when that file exists next to the manifest

    *artifact_urls* maps a manifest filename to a public ``https`` URL the registry
    fetches instead of receiving the bytes.  It applies to every platform that
    declares that filename.  A local copy is optional; when present its digest is
    still checked against the manifest.

    A placeholder artifact ``sha256`` (see :func:`_is_placeholder_sha256`) is replaced
    by the hash of the local file in the uploaded manifest; the file on disk is not
    changed. *skip_sha_check* has no effect and is kept for compatibility.

    When *include_index* is False (used by ``--add-platform``, which does not send
    the Design Index), the ``index`` part is omitted and its byte-length limit is
    not checked.
    """
    files: dict[str, bytes] = {}
    # Loaded at the first manifest with a device_family, and only once, so a broken Board DB warns once per push.
    board_db_families = functools.cache(_board_db_families)
    artifact_urls = dict(artifact_urls or {})
    for name, candidate in artifact_urls.items():
        if urlsplit(candidate).scheme != "https":
            msg = f"Artifact URL for {name} must use https: {candidate}"
            raise PublishError(msg)
    unmatched_urls = set(artifact_urls)

    # Parsed from the file rather than dumped from *index*, so only the digests change.
    index_path = _find_index_path(project_dir) if include_index else None
    index_data: dict[str, Any] | None = None
    if index_path is not None:
        files["index"] = index_path.read_bytes()
        index_data = load_yaml(files["index"])
    if include_readme:
        readme_path = project_dir / "README.md"
        if _project_file(project_dir, readme_path):
            # Checked here: push uploads the artifacts before the parts, so a refused readme would come too late.
            readme = readme_path.read_bytes()
            if len(readme) > MAX_README_BYTES:
                raise PublishError(f"{readme_path} is larger than {MAX_README_BYTES} bytes")
            try:
                readme_text = readme.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise PublishError(f"{readme_path} is not UTF-8: {exc}") from None
            try:
                # One leading BOM, which some editors write, is dropped, as DesignReadmeUpdateRequest does.
                reject_document_control_and_bidi(readme_text.removeprefix("\ufeff"))
            except ValueError as exc:
                raise PublishError(f"{readme_path}: {exc}") from None
            files["readme"] = readme.removeprefix(b"\xef\xbb\xbf")

    platform_keys = [str(entry.platform) for entry in index.platforms]
    if repeated := sorted({key for key in platform_keys if platform_keys.count(key) > 1}):
        # The index allows one platform per shell, but its parts are keyed by platform alone.
        msg = f"Push sends one manifest per platform, but {', '.join(repeated)} is listed more than once in the index"
        raise PublishError(msg)

    expected_design_ref = f"{index.name}:{index.version}"
    for entry in index.platforms:
        platform_key = str(entry.platform)  # e.g. "xc7z020/pynq"
        expected_board = platform_key.split("/", 1)[0]

        # Convention: manifest lives at <board_id>/<runtime>/manifest.yaml
        manifest_rel = f"{platform_key}/manifest.yaml"
        manifest_path = project_dir / manifest_rel
        if not _project_file(project_dir, manifest_path):
            msg = f"Manifest not found: {manifest_path}"
            raise PublishError(msg)

        manifest_bytes = manifest_path.read_bytes()
        manifest_text = manifest_bytes.decode("utf-8")
        if has_yaml_anchors_or_aliases(manifest_text):
            msg = f"{platform_key}: YAML anchors and aliases are not allowed in {manifest_rel}"
            raise PublishError(msg)

        manifest = parse_platform_manifest(manifest_text)
        if str(manifest.design_ref) != expected_design_ref:
            msg = (
                f"{platform_key}: manifest design_ref {manifest.design_ref!r} "
                f"does not match index {expected_design_ref!r}"
            )
            raise PublishError(msg)
        if manifest.board != expected_board:
            msg = f"{platform_key}: manifest board {manifest.board!r} does not match platform board {expected_board!r}"
            raise PublishError(msg)
        files[f"platform:{platform_key}:manifest"] = manifest_bytes
        # Pull would refuse it: the files would overwrite each other or the manifest.
        if problem := manifest_filename_problem(manifest):
            raise PublishError(f"{manifest_rel}: {problem}")
        if manifest.device_family is not None:
            # A warning, not an error: a custom-* board's family need not be in the Board DB (#243).
            known_families = board_db_families()
            if known_families is not None and manifest.device_family not in known_families:
                logger.warning(
                    "%s: device_family '%s' is not the family of any board in the Board DB "
                    "— accepted anyway; check the spelling",
                    manifest_rel,
                    manifest.device_family,
                )

        # Collect artifact files from the manifest
        artifact_dir = manifest_path.parent
        if isinstance(manifest, NanopynqManifest):
            npq_name = manifest.artifacts.metadata.file
            if npq_name in artifact_urls:
                # The check below needs the bytes, and a URL-published file is not read locally.
                raise PublishError(f"{npq_name} (nanopynq metadata) cannot be published by URL; upload it instead")
            npq_path = artifact_dir / npq_name
            if (
                is_single_filename(npq_name)
                and _project_file(project_dir, npq_path)
                and npq_path.stat().st_size > MAX_NPQ_BYTES
            ):
                raise PublishError(f"{npq_path} is larger than {MAX_NPQ_BYTES} bytes")
        filled: dict[str, str] = {}
        for ref in artifact_refs(manifest):
            # Checked before any read: a name that escapes the manifest directory
            # would otherwise upload an arbitrary local file.
            if not is_single_filename(ref.file):
                msg = f"Invalid artifact filename in {manifest_rel}: {ref.file!r}"
                raise PublishError(msg)
            artifact_path = artifact_dir / ref.file
            url = artifact_urls.get(ref.file)
            local = _project_file(project_dir, artifact_path)
            if url is None and not local:
                msg = f"Artifact not found: {artifact_path}"
                raise PublishError(msg)
            # Verify digest if declared
            if ref.sha256:
                if _is_placeholder_sha256(ref.sha256):
                    if url is not None:
                        # The registry compares the fetched bytes with this value, so a
                        # placeholder is a guaranteed DIGEST_MISMATCH — fail early.
                        msg = f"Artifact {ref.file} is published by URL but its sha256 is a placeholder"
                        raise PublishError(msg)
                    # The registry checks the upload against this value, so send the real hash.
                    filled[ref.file] = sha256_hex(artifact_path)
                elif local:
                    actual = sha256_digest(artifact_path)
                    expected = f"sha256:{ref.sha256}"
                    if actual != expected:
                        msg = f"Digest mismatch for {artifact_path}: expected {expected}, got {actual}"
                        raise PublishError(msg)
            if url is not None:
                unmatched_urls.discard(ref.file)
                files[f"platform:{platform_key}:artifact-url:{ref.file}"] = url.encode()
            else:
                files[f"platform:{platform_key}:artifact:{ref.file}"] = artifact_path.read_bytes()

        if isinstance(manifest, NanopynqManifest):
            bitstream = manifest.artifacts.bitstream
            npq_name = manifest.artifacts.metadata.file
            check_npq(
                files[f"platform:{platform_key}:artifact:{npq_name}"],
                name=f"{manifest_rel.rsplit('/', 1)[0]}/{npq_name}",
                board=manifest.board,
                bitstream_file=bitstream.file,
                bitstream_sha256=filled.get(bitstream.file, bitstream.sha256),
            )

        if filled:
            if manifest.attestation is not None:
                msg = (
                    f"{manifest_rel} is signed (attestation) but has placeholder sha256 values "
                    f"({', '.join(sorted(filled))}). Fill them in before signing."
                )
                raise PublishError(msg)
            manifest_bytes = _fill_placeholder_sha256(manifest_bytes, filled, manifest_rel)
            files[f"platform:{platform_key}:manifest"] = manifest_bytes

        # Checked after placeholder filling so the byte length matches what push sends.
        _check_yaml_part_size(manifest_bytes, str(manifest_path))

        # `fabricgate build` writes a placeholder digest; anything else that differs was written by hand.
        digest = _manifest_digest(manifest_bytes)
        declared = str(entry.digest)
        if declared != digest and not _is_placeholder_sha256(declared.removeprefix("sha256:")):
            if sha_warnings is not None:
                sha_warnings.append(
                    f"Index digest for {platform_key} does not match {manifest_rel}; push sends the manifest's digest"
                )
        if index_data is not None:
            for raw in index_data["platforms"]:
                if raw["platform"] == platform_key:
                    raw["digest"] = digest

        # The cosign bundle signs manifest.yaml, so the manifest cannot pin it by sha256
        # and it cannot use the direct upload; it travels as its own inline part and the
        # registry serves it from artifacts/{bundle}.
        if manifest.attestation is not None:
            bundle = manifest.attestation.bundle
            if not is_single_filename(bundle):
                msg = f"Invalid attestation bundle filename in {manifest_rel}: {bundle!r}"
                raise PublishError(msg)
            bundle_path = artifact_dir / bundle
            if _project_file(project_dir, bundle_path):
                files[f"platform:{platform_key}:attestation:{bundle}"] = bundle_path.read_bytes()
            elif sha_warnings is not None:
                # Earlier clients never uploaded the bundle, so a missing file stays a warning.
                sha_warnings.append(
                    f"Attestation bundle {bundle} not found next to {manifest_rel}; "
                    "pull --verify-attestation will fail for this platform"
                )

    if unmatched_urls:
        msg = f"Artifact URLs for files not declared in any platform manifest: {', '.join(sorted(unmatched_urls))}"
        raise PublishError(msg)

    if index_data is not None and index_path is not None:
        index_bytes = _dump_yaml(index_data, "The Design Index")
        _check_yaml_part_size(index_bytes, str(index_path))
        files["index"] = index_bytes
    return files


def promote_platforms(files: Mapping[str, bytes], promotions: Mapping[str, str]) -> dict[str, bytes]:
    """Rename platforms in the parts built by :func:`collect_artifacts`.

    *promotions* maps an old platform ID to the new one (e.g.
    ``"custom-xczu7ev-ffvc1156/pynq"`` → ``"generic-xczu7ev/pynq"``). The part
    keys, the manifest ``board`` and the index entry (platform and digest) all
    move together, so the registry sees one consistent platform. The files on
    disk are not touched.

    A manifest with an attestation cannot be promoted: rewriting ``board``
    changes the bytes its signature covers. Neither can a nanopynq manifest:
    its ``.npq`` names the board too and is not rewritten.
    """
    index = load_yaml(files["index"])
    targets = list(promotions.values())
    kept = {entry["platform"] for entry in index["platforms"]} - set(promotions)
    clash = sorted({t for t in targets if targets.count(t) > 1} | (set(targets) & kept))
    if clash:
        # Two parts under one platform key would silently overwrite each other.
        msg = f"Cannot promote: more than one platform would become {', '.join(clash)}"
        raise PublishError(msg)
    promoted: dict[str, bytes] = {}
    for key, data in files.items():
        if key == "index" or not key.startswith("platform:"):
            promoted[key] = data
            continue
        # Platform IDs contain "/" but never ":", so the first ":" ends the ID.
        platform_id, part = key.removeprefix("platform:").split(":", 1)
        new_id = promotions.get(platform_id)
        if new_id is None:
            promoted[key] = data
            continue
        if part == "manifest":
            manifest = load_yaml(data)
            if manifest.get("attestation"):
                msg = (
                    f"Cannot promote {platform_id}: its manifest is signed (attestation) and promotion "
                    "rewrites it. Promote before signing, or push without promotion."
                )
                raise PublishError(msg)
            if manifest.get("runtime") == "nanopynq":
                msg = (
                    f"Cannot promote {platform_id}: its .npq names the board, so it would no longer match the "
                    "manifest. Rebuild the .npq for the target board and push that platform, or push without promotion."
                )
                raise PublishError(msg)
            manifest["board"] = new_id.split("/", 1)[0]
            data = _dump_yaml(manifest, f"The manifest of {platform_id}")
            _check_yaml_part_size(data, f"The manifest of {new_id}")
            for entry in index["platforms"]:
                if entry["platform"] == platform_id:
                    entry["platform"] = new_id
                    entry["digest"] = _manifest_digest(data)
        promoted[f"platform:{new_id}:{part}"] = data
    index_bytes = _dump_yaml(index, "The Design Index")
    _check_yaml_part_size(index_bytes, "The Design Index")
    promoted["index"] = index_bytes
    return promoted
