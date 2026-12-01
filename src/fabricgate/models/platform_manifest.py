"""Platform Manifest model definitions.

Supports four runtimes via a discriminated union on the ``runtime`` field:
- ``pynq``: PYNQ Overlay-based designs
- ``linux-fpgamgr``: Linux FPGA Manager designs
- ``nanopynq``: small FPGA boards driven from a host or MCU, with a ``.npq`` design file (Phase 3)
- ``programmer``: bitstream written by a host-side programming tool
"""

import logging
import posixpath
from typing import TYPE_CHECKING, Annotated, Literal, Self, Union

from pydantic import ConfigDict, Discriminator, Field, Tag, TypeAdapter, ValidationError, model_validator

from fabricgate.models.common import (
    ApiResponseModel,
    DesignName,
    DesignRef,
    DeviceFamily,
    FabricGateModel,
    PlatformId,
    SemVer,
    load_yaml,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Bitstream container format (ADR-011)
# ---------------------------------------------------------------------------
#
# The container format has no type dimension in the contract: the file
# extension of ``ArtifactRef.file`` is authoritative. At publish time the
# extension is checked against a per-runtime allowlist of known extensions;
# unknown extensions produce a WARNING only (never a rejection). The allowlist
# is an operational value, not part of the public contract — new formats
# (e.g. ``.pdi`` / ``.rbf``) only require updating this dict and the docs.

KNOWN_BITSTREAM_EXTENSIONS: dict[str, frozenset[str]] = {
    "pynq": frozenset({".bit"}),
    "linux-fpgamgr": frozenset({".bit", ".bin"}),
    # platform-manifest-schema.md §5.2: raw `.bin` (iCE40) and Gowin `.fs` (Tang Nano);
    # not `.bit`, so `.bit` surfaces the ADR-011 warning.
    "nanopynq": frozenset({".bin", ".fs"}),
    # Xilinx `.bit`/`.bin`, Lattice `.bin`, Gowin `.fs`, Intel `.rbf`.
    "programmer": frozenset({".bit", ".bin", ".fs", ".rbf"}),
}


def _warn_unknown_bitstream_extension(runtime: str, filename: str) -> None:
    """Log a WARNING when the bitstream extension is outside the runtime allowlist.

    ADR-011: warning only — the manifest is never rejected for its extension.
    """
    allowlist = KNOWN_BITSTREAM_EXTENSIONS.get(runtime)
    if allowlist is None:
        return
    extension = posixpath.splitext(filename)[1].lower()
    if extension not in allowlist:
        logger.warning(
            "Bitstream file '%s' has extension '%s' outside the known allowlist for runtime '%s' (%s) "
            "— accepted anyway (ADR-011)",
            filename,
            extension,
            runtime,
            ", ".join(sorted(allowlist)),
        )


# ---------------------------------------------------------------------------
# Shared artifact / interface types
# ---------------------------------------------------------------------------


class ArtifactRef(FabricGateModel):
    """Reference to a single artifact file."""

    file: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


class KernelModule(FabricGateModel):
    """Kernel module reference (linux-fpgamgr)."""

    file: str
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    module_name: str


class Interface(FabricGateModel):
    """Declared IP interface (informational)."""

    name: str
    type: str
    base: str | None = None
    description: str | None = None


# ---------------------------------------------------------------------------
# Dependency types
# ---------------------------------------------------------------------------


class Dependency(FabricGateModel):
    """Platform Manifest dependency entry."""

    name: DesignName
    version: str = Field(
        pattern=r"^(\*|[~^]?(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)([ <>=!]+.+)?)$",
        max_length=256,
    )
    platform: PlatformId | None = None
    optional: bool = False


class ResolvedDependency(ApiResponseModel):
    """Resolved dependency entry (API response / SDK internal).

    ``yanked`` / ``yanked_reason``: an exact constraint still resolves to a yanked version,
    which can be pulled with a warning. Unknown fields are ignored, so that fields a newer
    registry adds do not break older clients.
    """

    name: DesignName
    resolved_version: SemVer
    platform: PlatformId
    optional: bool
    depth: int = Field(ge=1, le=100)
    required_by: str = Field(max_length=256)
    yanked: bool = False
    yanked_reason: str | None = None


class ShellDependency(FabricGateModel):
    """PR bitstream static shell dependency (exact version match only).

    ``sha256`` is the mandatory ADR-009 pin: the SHA-256 of the referenced
    shell's distributed bitstream artifact on the same platform.
    """

    name: DesignName
    version: str = Field(
        pattern=r"^=(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$",
        max_length=64,
    )
    sha256: str = Field(
        pattern=r"^[0-9a-f]{64}$",
    )


class ToolRequirement(FabricGateModel):
    """Tool requirement metadata (informational)."""

    tool: str = Field(
        pattern=r"^[a-z][a-z0-9-]*$",
        max_length=64,
    )
    min_version: str | None = Field(default=None, max_length=64)
    edition: str | None = Field(default=None, max_length=64)
    required: bool = True
    note: str | None = Field(default=None, max_length=256)


class Attestation(FabricGateModel):
    """Sigstore / cosign attestation bundle reference."""

    bundle: str = Field(
        pattern=r"^[A-Za-z0-9._-]{1,256}$",
    )
    transparency_log_url: str = Field(
        pattern=r"^https://",
        max_length=512,
    )


# ---------------------------------------------------------------------------
# Validators shared by the runtime manifests
# ---------------------------------------------------------------------------


class _ManifestValidators:
    """Model validators common to every runtime manifest.

    A plain mixin rather than a base model: the fields stay declared in each
    manifest class, so the generated JSON Schema keeps its property order.
    """

    if TYPE_CHECKING:
        runtime: str
        artifacts: "PynqArtifacts | LinuxFpgamgrArtifacts | NanopynqArtifacts | ProgrammerArtifacts"
        bitstream_type: str | None
        shell_dependency: ShellDependency | None

    @model_validator(mode="after")
    def validate_shell_dependency_consistency(self) -> Self:
        """Validate bitstream_type / shell_dependency consistency."""
        if self.bitstream_type == "partial" and self.shell_dependency is None:
            raise ValueError("shell_dependency is required when bitstream_type is 'partial'")
        if self.bitstream_type != "partial" and self.shell_dependency is not None:
            raise ValueError("shell_dependency must not be set when bitstream_type is not 'partial'")
        return self

    @model_validator(mode="after")
    def warn_unknown_bitstream_extension(self) -> Self:
        """ADR-011: WARNING (not rejection) for unknown bitstream container extensions."""
        _warn_unknown_bitstream_extension(self.runtime, self.artifacts.bitstream.file)
        return self


# ---------------------------------------------------------------------------
# Runtime: pynq
# ---------------------------------------------------------------------------


class PynqArtifacts(FabricGateModel):
    """Artifact set for the ``pynq`` runtime."""

    bitstream: ArtifactRef
    hwh: ArtifactRef
    dtbo: ArtifactRef | None = None


class PynqManifest(_ManifestValidators, FabricGateModel):
    """Platform Manifest — pynq runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(
        alias="schema",
        default="fabricgate-platform/v1",
        pattern=r"^fabricgate-platform/v1$",
    )
    runtime: Literal["pynq"] = "pynq"
    board: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    device_family: DeviceFamily | None = None
    design_ref: DesignRef
    artifacts: PynqArtifacts
    pynq_version: str | None = None
    bitstream_type: str | None = Field(
        default=None,
        pattern=r"^(shell|partial)$",
    )
    status: Literal["deprecated", "yanked"] | None = None
    design_portability: Literal["axi-only", "board-specific", "io-constrained"] | None = None
    shell_dependency: ShellDependency | None = None
    tool_requirements: list[ToolRequirement] = Field(default_factory=list)
    attestation: Attestation | None = None
    interfaces: list[Interface] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list, max_length=20)


# ---------------------------------------------------------------------------
# Runtime: linux-fpgamgr
# ---------------------------------------------------------------------------


class HealthCheck(FabricGateModel):
    """Post-load health check definition."""

    type: str
    params: dict[str, str]


class PostLoad(FabricGateModel):
    """Actions to execute after FPGA programming."""

    services: list[str] = Field(default_factory=list)
    health_check: HealthCheck | None = None


class LinuxFpgamgrArtifacts(FabricGateModel):
    """Artifact set for the ``linux-fpgamgr`` runtime."""

    bitstream: ArtifactRef
    dtbo: ArtifactRef | None = None
    modules: list[KernelModule] = Field(default_factory=list)


class LinuxFpgamgrManifest(_ManifestValidators, FabricGateModel):
    """Platform Manifest — linux-fpgamgr runtime."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(
        alias="schema",
        default="fabricgate-platform/v1",
        pattern=r"^fabricgate-platform/v1$",
    )
    runtime: Literal["linux-fpgamgr"] = "linux-fpgamgr"
    board: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    device_family: DeviceFamily | None = None
    design_ref: DesignRef
    artifacts: LinuxFpgamgrArtifacts
    kernel_version: str | None = None
    post_load: PostLoad | None = None
    bitstream_type: str | None = Field(
        default=None,
        pattern=r"^(shell|partial)$",
    )
    status: Literal["deprecated", "yanked"] | None = None
    design_portability: Literal["axi-only", "board-specific", "io-constrained"] | None = None
    shell_dependency: ShellDependency | None = None
    tool_requirements: list[ToolRequirement] = Field(default_factory=list)
    attestation: Attestation | None = None
    interfaces: list[Interface] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list, max_length=20)


# ---------------------------------------------------------------------------
# Runtime: nanopynq (Phase 3)
# ---------------------------------------------------------------------------

# Fields of the nanopynq manifest before its metadata moved to the ``.npq`` artifact.
_LEGACY_NANOPYNQ_FIELDS = ("ips", "transport", "mtu", "mcu")


class NanopynqArtifacts(FabricGateModel):
    """Artifact set for the ``nanopynq`` runtime.

    ``metadata`` is the nanopynq design file (``.npq``, JSON) paired with the bitstream:
    IP and register definitions, host link settings and the design ID. Its format is
    defined by nanopynq, and FabricGate does not interpret it beyond the publish-time
    consistency check (platform-manifest-schema.md §5), as with ``.hwh`` for ``pynq``.
    """

    bitstream: ArtifactRef
    metadata: ArtifactRef


class NanopynqManifest(_ManifestValidators, FabricGateModel):
    """Platform Manifest — nanopynq runtime (Phase 3)."""

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(
        alias="schema",
        default="fabricgate-platform/v1",
        pattern=r"^fabricgate-platform/v1$",
    )
    runtime: Literal["nanopynq"] = "nanopynq"
    board: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    device_family: DeviceFamily | None = None
    design_ref: DesignRef
    artifacts: NanopynqArtifacts
    bitstream_type: str | None = Field(
        default=None,
        pattern=r"^(shell|partial)$",
    )
    status: Literal["deprecated", "yanked"] | None = None
    design_portability: Literal["axi-only", "board-specific", "io-constrained"] | None = None
    shell_dependency: ShellDependency | None = None
    tool_requirements: list[ToolRequirement] = Field(default_factory=list)
    attestation: Attestation | None = None
    interfaces: list[Interface] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def reject_legacy_layout(cls, data: object) -> object:
        """Name the migration for a manifest in the old layout, which ``extra="ignore"`` would hide."""
        if not isinstance(data, dict):
            return data
        artifacts = data.get("artifacts")
        has_metadata = isinstance(artifacts, dict) and "metadata" in artifacts
        legacy = [name for name in _LEGACY_NANOPYNQ_FIELDS if name in data]
        if legacy and not has_metadata:
            raise ValueError(
                f"nanopynq manifest uses the removed field(s) {', '.join(legacy)}: the nanopynq manifest "
                "now declares the design's .npq file as artifacts.metadata instead of ips / transport / mtu / mcu"
            )
        return data

    @model_validator(mode="after")
    def warn_unknown_metadata_extension(self) -> Self:
        """Warn (never reject, as for the bitstream) when the metadata file is not ``.npq``."""
        filename = self.artifacts.metadata.file
        if posixpath.splitext(filename)[1].lower() != ".npq":
            logger.warning("nanopynq metadata file '%s' does not have the '.npq' extension — accepted anyway", filename)
        return self


# ---------------------------------------------------------------------------
# Runtime: programmer
# ---------------------------------------------------------------------------


class ProgrammerArtifacts(FabricGateModel):
    """Artifact set for the ``programmer`` runtime: the bitstream alone.

    The design must work from the programmable-logic bitstream alone; processor
    software (FSBL, ELF, MCU firmware) is not part of the set
    (platform-manifest-schema.md §6).
    """

    bitstream: ArtifactRef


class ProgrammerManifest(_ManifestValidators, FabricGateModel):
    """Platform Manifest — programmer runtime.

    The bitstream is written to the FPGA by a host-side programming tool
    (e.g. openFPGALoader), not by software on the target. Which tool, which
    cable and whether to write SRAM or flash are the user's choice and are not
    recorded in the manifest.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(
        alias="schema",
        default="fabricgate-platform/v1",
        pattern=r"^fabricgate-platform/v1$",
    )
    runtime: Literal["programmer"] = "programmer"
    board: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    device_family: DeviceFamily | None = None
    design_ref: DesignRef
    artifacts: ProgrammerArtifacts
    bitstream_type: str | None = Field(
        default=None,
        pattern=r"^(shell|partial)$",
    )
    status: Literal["deprecated", "yanked"] | None = None
    design_portability: Literal["axi-only", "board-specific", "io-constrained"] | None = None
    shell_dependency: ShellDependency | None = None
    tool_requirements: list[ToolRequirement] = Field(default_factory=list)
    attestation: Attestation | None = None
    interfaces: list[Interface] = Field(default_factory=list)
    dependencies: list[Dependency] = Field(default_factory=list, max_length=20)


# ---------------------------------------------------------------------------
# Discriminated union
# ---------------------------------------------------------------------------

PlatformManifest = Annotated[
    Union[  # noqa: UP007 — Union required for TypeAdapter at runtime
        Annotated[PynqManifest, Tag("pynq")],
        Annotated[LinuxFpgamgrManifest, Tag("linux-fpgamgr")],
        Annotated[NanopynqManifest, Tag("nanopynq")],
        Annotated[ProgrammerManifest, Tag("programmer")],
    ],
    Discriminator("runtime"),
]
"""Union of all runtime manifests, discriminated by the ``runtime`` field."""

_platform_manifest_adapter: TypeAdapter[PlatformManifest] = TypeAdapter(PlatformManifest)
_device_family_adapter: TypeAdapter[str] = TypeAdapter(DeviceFamily)


def parse_platform_manifest(content: str, *, published: bool = False) -> PlatformManifest:
    """Parse a Platform Manifest from YAML, selecting the correct runtime model.

    *published*: the manifest is already in the registry (pull, verify). A ``device_family``
    string that is not in board ID form is then read as ``None`` instead of refused: push
    accepted any string before the form was checked (#243), and readers do not use the value.
    """
    data = load_yaml(content)
    if published and isinstance(data, dict) and isinstance(data.get("device_family"), str):
        try:
            _device_family_adapter.validate_python(data["device_family"])
        except ValidationError:
            data = {**data, "device_family": None}
    return _platform_manifest_adapter.validate_python(data)
