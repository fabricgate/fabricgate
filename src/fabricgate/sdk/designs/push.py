"""Publish (push) SDK function."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path

import yaml
from pydantic import TypeAdapter, ValidationError

from fabricgate.client.publisher import PublishError, collect_artifacts, load_design_index, promote_platforms
from fabricgate.client.registry_client import RegistryClient, RegistryError
from fabricgate.models.cli import PushResult
from fabricgate.models.common import PlatformId, load_yaml
from fabricgate.models.platform_manifest import TOP_LEVEL_FILE_REFS
from fabricgate.sdk._helpers import (
    ExitKind,
    SDKError,
    _registry_errors,
    _require_token,
    _validate_namespace_name,
    quota_warning_message,
)

# A board ID is a platform ID's part before the "/".
_PLATFORM_ID_ADAPTER: TypeAdapter[str] = TypeAdapter(PlatformId)


def _upload_artifacts_directly(
    client: RegistryClient,
    namespace: str,
    design: str,
    artifact_parts: dict[str, bytes],
) -> None:
    """PUT every artifact part to object storage via presigned URLs.

    ``artifact_parts`` is keyed by multipart field name
    (``platform:{pid}:artifact:{filename}``). Two platforms can ship the same
    filename with different content, and the same content under different
    names, so tickets are matched on ``(filename, sha256)`` — which is also
    what the registry deduplicates on.
    """
    digests: dict[str, tuple[str, str, int]] = {}
    for key, data in artifact_parts.items():
        filename = key.split(":artifact:", 1)[1]
        digests[key] = (filename, hashlib.sha256(data).hexdigest(), len(data))

    requested = {(filename, sha) for filename, sha, _ in digests.values()}
    sizes = {(filename, sha): size for filename, sha, size in digests.values()}
    response = client.create_artifact_uploads(
        namespace,
        design,
        [{"filename": f, "sha256": s, "size": sizes[(f, s)]} for f, s in sorted(requested)],
    )
    tickets = {(ticket.filename, ticket.sha256): ticket for ticket in response.uploads}

    uploaded: set[tuple[str, str]] = set()
    for key, (filename, sha, _size) in digests.items():
        ticket = tickets.get((filename, sha))
        if ticket is None:
            msg = f"Registry issued no upload ticket for {filename}"
            raise SDKError(msg, code=ExitKind.INFRA)
        if ticket.url is None or (filename, sha) in uploaded:
            continue  # already stored, or an identical part under another platform
        client.upload_artifact(ticket, artifact_parts[key])
        uploaded.add((filename, sha))


def _top_level_files(metadata_files: Mapping[str, bytes]) -> dict[str, list[str]]:
    """``{platform: [file]}`` of the top-level file references (such as ``simulation``) in the manifests to push."""
    expected: dict[str, list[str]] = {}
    for key, data in metadata_files.items():
        if not key.startswith("platform:"):
            continue
        # Platform IDs contain "/" but never ":", so the first ":" ends the ID.
        platform, part = key.removeprefix("platform:").split(":", 1)
        if part != "manifest":
            continue
        manifest = load_yaml(data)  # validated by collect_artifacts; a reference may still be null
        refs = [manifest.get(name) for name in TOP_LEVEL_FILE_REFS]
        if files := [ref["file"] for ref in refs if isinstance(ref, dict)]:
            expected[platform] = files
    return expected


def _check_top_level_files(
    client: RegistryClient,
    namespace: str,
    design: str,
    version: str,
    expected: Mapping[str, list[str]],
) -> None:
    """Fail when the registry did not store a top-level referenced file: registries that predate one drop it."""
    ref = f"{namespace}/{design}:{version}"
    try:
        detail = client.get_version(namespace, design, version)
    except RegistryError as exc:
        msg = f"Published {ref}, but could not check that the registry stored its top-level file references: {exc}"
        raise SDKError(msg, code=exc.kind) from exc
    stored = {str(entry.platform): {item.filename for item in entry.artifacts} for entry in detail.platforms}
    for platform, files in expected.items():
        if missing := [name for name in files if name not in stored.get(platform, set())]:
            msg = (
                f"Published {ref}, but the registry did not store {', '.join(missing)} for {platform}: "
                "it does not support top-level file references such as simulation. "
                f"Yank the version (fabricgate yank {ref}) and push a new version without the reference, "
                "or once the registry supports it."
            )
            raise SDKError(msg, code=ExitKind.INFRA)


def push(
    directory: str | Path,
    *,
    namespace: str | None = None,
    registry: str = "https://registry.fabricgate.dev/api/v1",
    token: str | None = None,
    board_override: str | None = None,
    skip_sha_check: bool = False,
    artifact_urls: Mapping[str, str] | None = None,
) -> PushResult:
    """Publish a design to the registry.

    Parameters
    ----------
    directory:
        Path to a directory containing ``fabricgate-index.yaml`` and
        platform subdirectories with manifests and artifacts.
    namespace:
        Override the namespace embedded in the Design Index name.
    registry:
        Base URL for the registry API.
    token:
        Bearer token for authentication.  When *None* the token is loaded
        from the credential store.
    board_override:
        When provided (e.g. ``"generic-xczu7ev"``), replace the ``custom-*``
        board prefix in all platform IDs before publishing.
    skip_sha_check:
        No effect; kept for compatibility.  A placeholder artifact ``sha256``
        is replaced by the hash of the local file in the uploaded manifest.
    artifact_urls:
        ``{filename: https_url}`` for artifacts the registry should fetch from an
        existing public URL instead of receiving an upload.  The manifest still
        declares the file's ``sha256``; the registry verifies the fetched bytes
        against it.

    Returns
    -------
    PushResult
        Published design metadata.
    """
    project_dir = Path(directory)
    try:
        index, _index_path = load_design_index(project_dir)
    except PublishError as exc:
        raise SDKError(str(exc), code=ExitKind.INVALID) from exc
    except (ValueError, yaml.YAMLError) as exc:  # ValidationError, or a file that is not UTF-8
        raise SDKError(f"Invalid design index: {exc}", code=ExitKind.INVALID) from exc
    except OSError as exc:
        raise SDKError(f"Cannot read the design index: {exc}", code=ExitKind.INFRA) from exc

    # Parse namespace / design from the index name (e.g. "myns/blink")
    name_parts = str(index.name).split("/", 1)
    if len(name_parts) != 2:
        raise SDKError(f"Invalid design name in index: {index.name}", code=ExitKind.INVALID)
    ns = namespace if namespace is not None else name_parts[0]
    design = name_parts[1]
    version = str(index.version)
    # The overrides end up in request paths and platform IDs: refuse what the registry could not take.
    _validate_namespace_name(ns)
    if board_override is not None:
        try:
            _PLATFORM_ID_ADAPTER.validate_python(f"{board_override}/runtime")
        except ValidationError as exc:
            raise SDKError(f"Invalid board override: {board_override!r}", code=ExitKind.INVALID) from exc

    try:
        sha_warnings: list[str] = []
        files = collect_artifacts(
            project_dir,
            index,
            sha_warnings=sha_warnings,
            skip_sha_check=skip_sha_check,
            artifact_urls=artifact_urls,
        )
        # Board promotion: files are collected from the custom-* directories on
        # disk, then the parts are renamed to the generic-* platform.
        if board_override is not None:
            promotions = {
                str(entry.platform): f"{board_override}/{str(entry.platform).split('/', 1)[1]}"
                for entry in index.platforms
                if str(entry.platform).startswith("custom-")
            }
            files = promote_platforms(files, promotions)
    except PublishError as exc:
        raise SDKError(str(exc), code=ExitKind.INVALID) from exc
    except (ValueError, yaml.YAMLError) as exc:  # ValidationError, or a file that is not UTF-8
        raise SDKError(f"Invalid platform manifest: {exc}", code=ExitKind.INVALID) from exc
    except OSError as exc:
        raise SDKError(f"Cannot read the project files: {exc}", code=ExitKind.INFRA) from exc

    effective_token = _require_token(registry, token)

    # Artifacts go straight to object storage; only metadata travels through
    # the API. Cloud Run caps a request at 32MiB while an artifact may be
    # 256MB, so the bytes cannot go through the registry at all.
    artifact_parts = {key: data for key, data in files.items() if ":artifact:" in key}
    metadata_files = {key: data for key, data in files.items() if key not in artifact_parts}
    top_level_files = _top_level_files(metadata_files)

    with _registry_errors(), RegistryClient(base_url=registry, token=effective_token) as client:
        if artifact_parts:
            _upload_artifacts_directly(client, ns, design, artifact_parts)
        response = client.publish_version(ns, design, version, metadata_files)
        if top_level_files:
            _check_top_level_files(client, ns, design, version, top_level_files)
        quota_warning: str | None = None
        try:
            quota_response = client.get_namespace_quota(ns)
            quota_warning = quota_warning_message(quota_response)
        except RegistryError:
            # The post-publish quota fetch is best-effort: a failed quota
            # lookup (including a transport NetworkError) must not turn a
            # successful publish into a command failure — just omit the warning.
            quota_warning = None

    return PushResult(
        name=response.name,
        version=response.version,
        platforms=response.platforms,
        published_at=response.published_at,
        quota_warning=quota_warning,
        sha_warning=("; ".join(sha_warnings) if sha_warnings else None),
    )
