"""API request models."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, EmailStr, Field, field_validator, model_validator

from fabricgate.models.common import (
    FabricGateModel,
    LineText,
    NamespaceName,
    PlatformId,
    ProseText,
    SemVer,
    reject_control_and_bidi,
    reject_document_control_and_bidi,
    reject_unsafe_html,
)

# ---------------------------------------------------------------------------
# Literal types
# ---------------------------------------------------------------------------

NamespaceStatus = Literal["active", "reserved", "verified", "suspended"]
SponsorTier = Literal["platinum", "gold", "silver"]

# Free text the registry stores and shows to people: no HTML markup or JavaScript, and no control or
# invisible format characters except line feeds and tabs.
_PlainText = Annotated[ProseText, AfterValidator(reject_unsafe_html)]

PLAYGROUND_SCHEMA = "fabricgate-playground/v1"
PlaygroundSchema = Literal["fabricgate-playground/v1"]
# The runtimes a browser notebook exists for, or is planned for.
PlaygroundRuntime = Literal["nanopynq", "pynq"]
PLAYGROUND_RUNTIMES: tuple[str, ...] = ("nanopynq", "pynq")
MAX_PLAYGROUND_CELLS = 20
# Of the document (``schema``, ``runtime`` and ``cells`` as compact JSON), in UTF-8. The registry
# checks it and answers ``413`` past it; the models do not.
MAX_PLAYGROUND_CELLS_BYTES = 64 * 1024


def _storable_text(value: str) -> str:
    """Refuse text PostgreSQL cannot hold: a NUL character, or a surrogate that is not UTF-8."""
    if "\x00" in value:
        raise ValueError("must not contain NUL characters")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"must be valid Unicode text (unpaired surrogate U+{ord(value[exc.start]):04X})") from None
    return value


StorableText = Annotated[str, AfterValidator(_storable_text)]


_DocumentText = Annotated[StorableText, AfterValidator(reject_document_control_and_bidi)]


def _readme_text(value: str) -> str:
    """Drop the one BOM that some editors write at the start of a file, then check the rest as a document."""
    return reject_document_control_and_bidi(value.removeprefix("\ufeff"))


_ReadmeText = Annotated[StorableText, AfterValidator(_readme_text)]


# ---------------------------------------------------------------------------
# Auth requests
# ---------------------------------------------------------------------------


class ExternalAuthPrincipal(FabricGateModel):
    """Authenticated principal from an external IdP (MVP: GitHub only)."""

    provider: Literal["github"]
    issuer: str
    subject: str
    username: str = Field(min_length=1, max_length=64)
    email: EmailStr | None = None


class ReservedNamespaceVerifyRequest(FabricGateModel):
    """Verification token input for reserved namespace unlock."""

    token: str = Field(min_length=16, max_length=256)


# ---------------------------------------------------------------------------
# Artifact upload requests
# ---------------------------------------------------------------------------


class ArtifactUploadItem(FabricGateModel):
    """One artifact the client intends to upload directly to object storage."""

    filename: LineText = Field(min_length=1, max_length=255, pattern=r"^[^/\\]+$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    size: int = Field(ge=0)


class ArtifactUploadRequest(FabricGateModel):
    """``POST .../designs/{design}/uploads`` request."""

    artifacts: list[ArtifactUploadItem] = Field(min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Namespace requests
# ---------------------------------------------------------------------------


class NamespaceCreateRequest(FabricGateModel):
    """Create a new namespace."""

    name: NamespaceName
    display_name: str = Field(max_length=128)
    description: str = Field(default="", max_length=500)

    @field_validator("display_name", "description", mode="before")
    @classmethod
    def text_no_unsafe_html(cls, v: object) -> object:
        """Reject HTML markup and JavaScript in the display name and description fields."""
        if isinstance(v, str):
            return reject_unsafe_html(v)
        return v

    @field_validator("display_name")
    @classmethod
    def display_name_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters."""
        return reject_control_and_bidi(v)

    @field_validator("description")
    @classmethod
    def description_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters, except line feeds and tabs."""
        return reject_control_and_bidi(v, allow_newlines=True)


class NamespaceUpdateRequest(FabricGateModel):
    """``PATCH /api/v1/namespaces/{ns}`` — change the display name, the description or both.

    A field that is omitted or ``null`` is left as it is; at least one must be given.
    An empty ``description`` clears it.
    """

    display_name: str | None = Field(default=None, max_length=128)
    description: str | None = Field(default=None, max_length=500)

    @field_validator("display_name", "description", mode="before")
    @classmethod
    def text_no_unsafe_html(cls, v: object) -> object:
        """Reject HTML markup and JavaScript in the display name and description fields."""
        if isinstance(v, str):
            return reject_unsafe_html(v)
        return v

    @field_validator("display_name")
    @classmethod
    def display_name_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters."""
        return reject_control_and_bidi(v)

    @field_validator("description")
    @classmethod
    def description_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters, except line feeds and tabs."""
        return reject_control_and_bidi(v, allow_newlines=True)

    @model_validator(mode="after")
    def at_least_one_field(self) -> NamespaceUpdateRequest:
        if self.display_name is None and self.description is None:
            raise ValueError("Give display_name, description or both")
        return self


# ---------------------------------------------------------------------------
# Design content (README, playground cells)
# ---------------------------------------------------------------------------


class DesignReadmeUpdateRequest(FabricGateModel):
    """``PUT /api/v1/namespaces/{ns}/designs/{d}/readme`` — set the design's README by hand.

    Markdown, at most 1 MB in UTF-8 (``413`` past it). An empty string is kept as it is:
    the design then shows no README until the next ``PUT`` or a ``DELETE``.
    """

    readme: _ReadmeText


class PlaygroundCell(FabricGateModel):
    """One initial cell: Markdown text to read, or code the reader may run."""

    kind: Literal["markdown", "code"]
    source: _DocumentText


class PlaygroundCellsRequest(FabricGateModel):
    """``PUT .../designs/{d}/playground-cells/{runtime}`` — the notebook's initial cells for one runtime.

    ``runtime`` must be the one in the path. The whole document is at most 64 KiB (``413`` past it).
    """

    # No populate_by_name: ``schema_`` in a request is an unknown field, refused like any other.
    schema_: PlaygroundSchema = Field(alias="schema")
    runtime: PlaygroundRuntime
    cells: list[PlaygroundCell] = Field(min_length=1, max_length=MAX_PLAYGROUND_CELLS)


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------


SortOrder = Literal["updated", "popular"]


class SearchParams(FabricGateModel):
    """Internal search parameter struct."""

    q: str | None = None
    platform: PlatformId | None = None
    board: str | None = None
    device_family: str | None = None
    runtime: str | None = None
    tag: str | None = None
    namespace: NamespaceName | None = None
    bitstream_type: str | None = Field(
        default=None,
        pattern=r"^(shell|partial|standalone)$",
    )
    page: int = Field(default=1, ge=1)
    per_page: int = Field(default=20, ge=1, le=100)
    sort: SortOrder = "updated"


# ---------------------------------------------------------------------------
# Yank
# ---------------------------------------------------------------------------


class YankRequest(FabricGateModel):
    """Soft-delete (yank) a version."""

    reason: _PlainText = Field(default="", max_length=500)


# ---------------------------------------------------------------------------
# Deprecate
# ---------------------------------------------------------------------------


class DeprecateRequest(FabricGateModel):
    """``POST .../versions/{v}/deprecate`` — mark a version as deprecated."""

    deprecation_message: _PlainText | None = Field(default=None, max_length=500)
    successor: SemVer | None = Field(
        default=None,
        description="Recommended successor version (semver string).",
    )


# ---------------------------------------------------------------------------
# Batch
# ---------------------------------------------------------------------------


class BatchYankRequest(FabricGateModel):
    """``POST .../designs/{d}/batch-yank`` — bulk yank up to 50 versions."""

    versions: list[SemVer] = Field(..., min_length=1, max_length=50)
    reason: _PlainText = Field(default="", max_length=500)

    @field_validator("versions")
    @classmethod
    def no_duplicates(cls, v: list[SemVer]) -> list[SemVer]:
        if len(v) != len(set(v)):
            raise ValueError("versions must not contain duplicates")
        return v


class BatchDeprecateRequest(FabricGateModel):
    """``POST .../designs/{d}/batch-deprecate`` — bulk deprecate up to 50 versions."""

    versions: list[SemVer] = Field(..., min_length=1, max_length=50)
    deprecation_message: _PlainText | None = Field(default=None, max_length=500)
    successor: SemVer | None = Field(
        default=None,
        description="Recommended successor version (semver string).",
    )

    @field_validator("versions")
    @classmethod
    def no_duplicates(cls, v: list[SemVer]) -> list[SemVer]:
        if len(v) != len(set(v)):
            raise ValueError("versions must not contain duplicates")
        return v


# ---------------------------------------------------------------------------
# Quota
# ---------------------------------------------------------------------------


class QuotaUpdateRequest(FabricGateModel):
    """``PATCH /api/v1/namespaces/{ns}/quota`` — all fields optional.

    A ``null`` value resets the field to the platform default.
    """

    storage_bytes_limit: int | None = Field(default=None, ge=1, le=10_995_116_277_760)
    versions_per_design_limit: int | None = Field(default=None, ge=1, le=100_000)
    designs_limit: int | None = Field(default=None, ge=1, le=100_000)
    file_size_limit: int | None = Field(default=None, ge=1, le=10_995_116_277_760)


# ---------------------------------------------------------------------------
# API keys
# ---------------------------------------------------------------------------


class ApiKeyCreateRequest(FabricGateModel):
    """``POST /api/v1/users/me/api-keys`` request.

    Scope strings are checked by the registry (``INVALID_SCOPE`` /
    ``SCOPE_EXCEEDS_CALLER``), not here, so callers get those codes rather
    than a generic validation error.
    """

    name: str = Field(min_length=1, max_length=128)
    scopes: list[str] = Field(min_length=1, max_length=32)
    expires_at: datetime | None = Field(default=None, strict=False)  # JSON sends an ISO 8601 string

    @field_validator("name", mode="before")
    @classmethod
    def name_no_unsafe_html(cls, v: object) -> object:
        """Reject HTML markup and JavaScript in the key name."""
        if isinstance(v, str):
            return reject_unsafe_html(v)
        return v

    @field_validator("name")
    @classmethod
    def name_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters."""
        return reject_control_and_bidi(v)


class ApiKeyUpdateRequest(FabricGateModel):
    """``PATCH /api/v1/users/me/api-keys/{key_id}`` — only the fields sent change.

    ``expires_at: null`` removes the expiry. Scopes cannot change (issue a new key).
    """

    name: str | None = Field(default=None, min_length=1, max_length=128)
    expires_at: datetime | None = Field(default=None, strict=False)  # JSON sends an ISO 8601 string

    @field_validator("name", mode="before")
    @classmethod
    def name_no_unsafe_html(cls, v: object) -> object:
        """Reject HTML markup and JavaScript in the key name."""
        if isinstance(v, str):
            return reject_unsafe_html(v)
        return v

    @field_validator("name")
    @classmethod
    def name_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters."""
        return reject_control_and_bidi(v)


# ---------------------------------------------------------------------------
# Admin
# ---------------------------------------------------------------------------


class SuspendRequest(FabricGateModel):
    """``POST /api/v1/admin/users/{username}/suspend`` request."""

    reason: _PlainText = Field(default="", max_length=500)
