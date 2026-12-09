"""Version lifecycle SDK functions: yank, deprecate, undeprecate."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from typing import TypeVar

from fabricgate.client.registry_client import RegistryClient
from fabricgate.models.api.responses import BatchResultItem, VersionDetailResponse
from fabricgate.models.cli import DeprecateResult, YankResult
from fabricgate.sdk._helpers import (
    ExitKind,
    SDKError,
    _parse_design_ref,
    _parse_design_ref_optional_version,
    _registry_errors,
    _require_token,
    _validate_semver,
)


def _parse_versions(design_ref: str, versions: list[str] | None, operation: str) -> tuple[str, str, list[str]]:
    """Split ``ns/design[:version]`` plus *versions* into (namespace, design, versions), validated."""
    version_list: list[str] = []
    if ":" in design_ref:
        # Single version form: namespace/design:version
        namespace, design, ver = _parse_design_ref(design_ref)
        version_list.append(ver)
    else:
        # Multi version form: namespace/design version1 version2 ...
        namespace, design, _ = _parse_design_ref_optional_version(design_ref)

    if versions:
        version_list.extend(versions)

    for ver in version_list:
        _validate_semver(ver)
    # A version given twice is one version: the batch requests refuse duplicates.
    version_list = list(dict.fromkeys(version_list))

    if not version_list:
        raise SDKError("No versions specified.", code=ExitKind.INVALID)

    if len(version_list) > 50:
        raise SDKError(f"Maximum 50 versions per {operation} operation.", code=ExitKind.INVALID)

    return namespace, design, version_list


@contextmanager
def _name_done_versions(done: Sequence[YankResult | DeprecateResult], past: str) -> Iterator[None]:
    """On an SDKError, add the versions in *done* (already *past*, e.g. "yanked") to its message.

    One by one, the first failure stops the loop and the earlier versions stay changed.
    A batch request changes all of its versions or none, but reading back a skipped
    version comes after it, so a failure there leaves the batch's changes in place.
    """
    try:
        yield
    except SDKError as exc:
        if not done:
            raise
        versions = ", ".join(r.version for r in done)
        verb = "was" if len(done) == 1 else "were"
        raise SDKError(f"{exc} ({versions} {verb} {past} before this error)", code=exc.code) from exc


_R = TypeVar("_R", YankResult, DeprecateResult)


def _batch_results(
    client: RegistryClient,
    namespace: str,
    design: str,
    items: Sequence[BatchResultItem],
    done: list[_R],
    changed: Callable[[str], _R],
    skipped: Callable[[VersionDetailResponse], _R],
) -> list[_R]:
    """The results of a batch request, in its order, with each skipped version's state read back.

    The changed versions go into *done* before anything is read, so that an error while
    reading names them (:func:`_name_done_versions`).
    """
    done.extend(changed(item.version) for item in items if item.status != "skipped")
    return [
        skipped(client.get_version(namespace, design, item.version))
        if item.status == "skipped"
        else changed(item.version)
        for item in items
    ]


def yank(
    design_ref: str,
    versions: list[str] | None = None,
    *,
    reason: str = "",
    registry: str = "https://registry.fabricgate.dev/api/v1",
) -> list[YankResult]:
    """Yank one or more versions of a design.

    Parameters
    ----------
    design_ref:
        ``namespace/design:version`` (single) or ``namespace/design`` (multi).
    versions:
        Additional versions to yank (for multi-version form).
    reason:
        Reason for yanking.
    registry:
        Base URL for the registry API.

    Returns
    -------
    list[YankResult]
        One result per version. Two or more versions are yanked with one request, so
        either all of them change or none; a version the registry skipped has
        ``status="skipped"`` and its state read back.
    """
    token = _require_token(registry)

    namespace, design, version_list = _parse_versions(design_ref, versions, "yank")

    results: list[YankResult] = []
    with (
        _name_done_versions(results, "yanked"),
        _registry_errors(),
        RegistryClient(base_url=registry, token=token) as client,
    ):
        if len(version_list) > 1:
            batch = client.batch_yank_versions(namespace, design, version_list, reason)
            return _batch_results(
                client,
                namespace,
                design,
                batch.results,
                results,
                changed=lambda ver: YankResult(name=batch.name, version=ver, yanked_reason=reason),
                skipped=lambda d: YankResult(
                    name=batch.name,
                    version=d.version,
                    yanked=d.yanked,
                    yanked_reason=d.yanked_reason or "",
                    status="skipped",
                ),
            )
        for ver in version_list:
            resp = client.yank_version(namespace, design, ver, reason)
            results.append(
                YankResult(
                    name=resp.name,
                    version=resp.version,
                    yanked=resp.yanked,
                    yanked_reason=resp.yanked_reason,
                )
            )

    return results


def deprecate(
    design_ref: str,
    versions: list[str] | None = None,
    *,
    message: str,
    successor: str | None = None,
    registry: str = "https://registry.fabricgate.dev/api/v1",
) -> list[DeprecateResult]:
    """Set one or more versions to deprecated state.

    Two or more versions are deprecated with one request, as in :func:`yank`.
    """
    token = _require_token(registry)

    if not message.strip():
        raise SDKError("--message is required unless --undo is used.", code=ExitKind.INVALID)

    namespace, design, version_list = _parse_versions(design_ref, versions, "deprecate")

    if successor is not None:
        # The API takes a successor version of the same design (DeprecateRequest.successor), not a design ref.
        try:
            _validate_semver(successor)
        except SDKError as exc:
            raise SDKError(
                f"Invalid successor: {successor!r}. Give a version (X.Y.Z) of {namespace}/{design}.",
                code=ExitKind.INVALID,
            ) from exc

    results: list[DeprecateResult] = []
    with (
        _name_done_versions(results, "deprecated"),
        _registry_errors(),
        RegistryClient(base_url=registry, token=token) as client,
    ):
        if len(version_list) > 1:
            batch = client.batch_deprecate_versions(
                namespace, design, version_list, message=message, successor=successor
            )
            return _batch_results(
                client,
                namespace,
                design,
                batch.results,
                results,
                changed=lambda ver: DeprecateResult(
                    name=batch.name, version=ver, deprecated=True, deprecation_message=message, successor=successor
                ),
                skipped=lambda d: DeprecateResult(
                    name=batch.name,
                    version=d.version,
                    deprecated=d.deprecated,
                    deprecation_message=d.deprecation_message,
                    successor=d.successor,
                    status="skipped",
                    yanked=d.yanked,
                ),
            )
        for ver in version_list:
            resp = client.deprecate_version(
                namespace,
                design,
                ver,
                message=message,
                successor=successor,
            )
            results.append(
                DeprecateResult(
                    name=resp.name,
                    version=resp.version,
                    deprecated=resp.deprecated,
                    deprecation_message=resp.deprecation_message,
                    successor=resp.successor,
                )
            )

    return results


def undeprecate(
    design_ref: str,
    versions: list[str] | None = None,
    *,
    registry: str = "https://registry.fabricgate.dev/api/v1",
) -> list[DeprecateResult]:
    """Clear deprecated state for one or more versions."""
    token = _require_token(registry)

    namespace, design, version_list = _parse_versions(design_ref, versions, "deprecate")

    results: list[DeprecateResult] = []
    with (
        _name_done_versions(results, "undeprecated"),
        _registry_errors(),
        RegistryClient(base_url=registry, token=token) as client,
    ):
        for ver in version_list:
            resp = client.undeprecate_version(namespace, design, ver)
            results.append(
                DeprecateResult(
                    name=resp.name,
                    version=resp.version,
                    deprecated=resp.deprecated,
                    deprecation_message=resp.deprecation_message,
                    successor=resp.successor,
                    status="undeprecated",
                )
            )

    return results
