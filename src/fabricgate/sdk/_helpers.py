"""Shared helpers and error types for the fabricgate SDK."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date, timedelta
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from fabricgate.client import auth
from fabricgate.client.errors import FailureKind as FailureKind
from fabricgate.client.registry_client import RegistryError
from fabricgate.models.api.responses import QuotaResponse
from fabricgate.models.cli import Credentials, StatsSeriesItem
from fabricgate.models.common import DesignName, NamespaceName, SemVer

# Backward-compatible alias: ExitKind is public SDK API (fg.SDKError.code).
# New code should use FailureKind. Targeted for removal at 1.0.
ExitKind = FailureKind

_NAMESPACE_NAME_ADAPTER: TypeAdapter[str] = TypeAdapter(NamespaceName)
_DESIGN_NAME_ADAPTER: TypeAdapter[str] = TypeAdapter(DesignName)
_SEMVER_ADAPTER: TypeAdapter[str] = TypeAdapter(SemVer)


class SDKError(Exception):
    """Raised when an SDK operation fails.

    Carries a semantic :class:`FailureKind` (``code``, aliased as ``ExitKind``
    for backward compatibility) — not a process exit code. The CLI maps
    ``code`` to an exit status; library callers inspect ``code``.
    """

    def __init__(self, message: str, code: ExitKind = ExitKind.GENERIC) -> None:
        self.code = code
        super().__init__(message)


def _stored_credentials(registry: str) -> Credentials | None:
    """Load stored credentials; a damaged credential store is an INVALID error, not a traceback."""
    try:
        return auth.load_credentials(registry)
    except (OSError, ValueError) as exc:
        raise SDKError(
            f"Cannot read stored credentials: {exc}. "
            "Fix or delete ~/.fabricgate/credentials.json, then run 'fabricgate login'.",
            code=ExitKind.INVALID,
        ) from exc


def _require_token(registry: str, token: str | None = None) -> str:
    """Return *token*, else the stored one; with neither, the caller is not logged in."""
    if token is None:
        creds = _stored_credentials(registry)
        token = creds.token if creds is not None else None
    if token is None:
        raise SDKError("Not authenticated. Run 'fabricgate login' first.", code=ExitKind.PERMISSION)
    return token


@contextmanager
def _registry_errors() -> Iterator[None]:
    """Re-raise a RegistryError from the block as an SDKError of the same kind."""
    try:
        yield
    except RegistryError as exc:
        raise SDKError(str(exc), code=exc.kind) from exc


# ---------------------------------------------------------------------------
# Design ref parsing and validation
# ---------------------------------------------------------------------------

# Shown in "Invalid design ref" errors, so the user sees what to type.
_REF_WITH_VERSION = "<namespace>/<design>:<version>"
_REF_OPTIONAL_VERSION = "<namespace>/<design>[:<version>]"
_REF_WITHOUT_VERSION = "<namespace>/<design>"


def _parse_design_ref(design_ref: str) -> tuple[str, str, str]:
    namespace, design, version = _parse_design_ref_optional_version(design_ref, expected=_REF_WITH_VERSION)
    if version is None:
        raise SDKError(f"Invalid design ref: {design_ref} (expected {_REF_WITH_VERSION})", code=ExitKind.INVALID)
    return namespace, design, version


def _parse_design_ref_optional_version(
    design_ref: str, *, expected: str = _REF_OPTIONAL_VERSION
) -> tuple[str, str, str | None]:
    version: str | None = None
    name = design_ref
    if ":" in design_ref:
        name, version = design_ref.split(":", 1)
        if not version:
            raise SDKError(f"Invalid design ref: {design_ref} (expected {expected})", code=ExitKind.INVALID)
    parts = name.split("/", 1)
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise SDKError(f"Invalid design ref: {design_ref} (expected {expected})", code=ExitKind.INVALID)
    namespace, design = parts

    _validate_design_name(namespace, design, design_ref, expected=expected)

    if version is not None:
        try:
            _SEMVER_ADAPTER.validate_python(version)
        except ValidationError as exc:
            raise SDKError(f"Invalid design ref: {design_ref} (expected {expected})", code=ExitKind.INVALID) from exc

    return namespace, design, version


def _validate_namespace_name(namespace: str) -> None:
    try:
        _NAMESPACE_NAME_ADAPTER.validate_python(namespace)
    except ValidationError as exc:
        raise SDKError(f"Invalid namespace: {namespace}", code=ExitKind.INVALID) from exc


def _validate_design_name(namespace: str, design: str, raw_ref: str, *, expected: str = _REF_OPTIONAL_VERSION) -> None:
    try:
        _DESIGN_NAME_ADAPTER.validate_python(f"{namespace}/{design}")
    except ValidationError as exc:
        raise SDKError(f"Invalid design ref: {raw_ref} (expected {expected})", code=ExitKind.INVALID) from exc


def _validate_semver(version: str) -> None:
    try:
        _SEMVER_ADAPTER.validate_python(version)
    except ValidationError as exc:
        raise SDKError(f"Invalid version: {version}", code=ExitKind.INVALID) from exc


def _validate_stats_date_range(from_date: str | None, to_date: str | None) -> None:
    parsed_from: date | None = None
    parsed_to: date | None = None

    if from_date:
        try:
            parsed_from = date.fromisoformat(from_date)
        except ValueError as exc:
            raise SDKError(f"Invalid from_date: {from_date}. Use YYYY-MM-DD.", code=ExitKind.INVALID) from exc

    if to_date:
        try:
            parsed_to = date.fromisoformat(to_date)
        except ValueError as exc:
            raise SDKError(f"Invalid to_date: {to_date}. Use YYYY-MM-DD.", code=ExitKind.INVALID) from exc

    if parsed_from is not None and parsed_to is not None and parsed_from > parsed_to:
        raise SDKError("Invalid date range: from_date must be <= to_date.", code=ExitKind.INVALID)


# ---------------------------------------------------------------------------
# Stats helpers
# ---------------------------------------------------------------------------


def _sum_days(series: list[StatsSeriesItem], days: int, end: date) -> int:
    """Downloads on the *days* calendar days up to and including *end* (daily series only).

    Dates are compared, not positions: the registry may leave out days without
    downloads, and a range in the past must not be read as "the last N points".
    """
    start = end - timedelta(days=days - 1)
    return sum(item.downloads for item in series if start <= date.fromisoformat(item.date) <= end)


# ---------------------------------------------------------------------------
# Design index / manifest helpers
# ---------------------------------------------------------------------------


def _find_manifest_path(directory: Path) -> Path:
    for candidate in ("manifest.yaml", "manifest.yml", "manifest.json"):
        path = directory / candidate
        if path.exists():
            return path
    raise SDKError(f"Manifest not found in {directory}", code=ExitKind.INVALID)


# ---------------------------------------------------------------------------
# Namespace / quota helpers
# ---------------------------------------------------------------------------


def _default_namespace_from_scopes(scopes: list[str]) -> str | None:
    namespaces: set[str] = set()
    for scope in scopes:
        if not scope.startswith("ns:"):
            continue
        parts = scope.split(":")
        if len(parts) >= 3 and parts[1]:
            namespaces.add(parts[1])
    if len(namespaces) == 1:
        return next(iter(namespaces))
    return None


def quota_warning_message(response: QuotaResponse) -> str | None:
    """Return a warning message when storage or design quota usage is >= 80%."""
    if response.storage.used_percent >= 80:
        return "Approaching quota limit"
    if response.designs.limit > 0 and (response.designs.used / response.designs.limit * 100) >= 80:
        return "Approaching quota limit"
    return None


# Internal backward-compatible alias.
_quota_warning_message = quota_warning_message


def _normalize_base_version(namespace: str, design: str, base: str) -> str:
    if "/" not in base:
        return base

    base_namespace, base_design, base_version = _parse_design_ref(base)
    if (base_namespace, base_design) != (namespace, design):
        raise SDKError(f"Base ref must target {namespace}/{design}: {base}", code=ExitKind.INVALID)
    return base_version
