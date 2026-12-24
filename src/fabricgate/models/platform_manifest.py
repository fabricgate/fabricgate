"""Platform Manifest model definitions.

Supports four runtimes via a discriminated union on the ``runtime`` field:
- ``pynq``: PYNQ Overlay-based designs
- ``linux-fpgamgr``: Linux FPGA Manager designs
- ``nanopynq``: small FPGA boards driven from a host or MCU, with a ``.npq`` design file (Phase 3)
- ``programmer``: bitstream written by a host-side programming tool
"""

import logging
import posixpath
from typing import TYPE_CHECKING, Annotated, Any, Literal, Self, Union

from pydantic import (
    ConfigDict,
    Discriminator,
    Field,
    Tag,
    TypeAdapter,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from fabricgate.models.common import (
    ApiResponseModel,
    DesignName,
    DesignRef,
    DeviceFamily,
    FabricGateModel,
    LineText,
    PlatformId,
    ProseText,
    SemVer,
    UrlText,
    is_published,
    load_yaml,
    reject_control_and_bidi,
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

    file: LineText
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


# Files referenced at the top level of a manifest, beside ``artifacts`` (platform-manifest-schema.md §8).
# Each is an ``ArtifactRef`` field of the runtimes that define it; clients that predate a field ignore it.
TOP_LEVEL_FILE_REFS = ("simulation", "notebook", "ui")


def _is_artifact_ref(value: object, info: ValidationInfo) -> bool:
    try:
        ArtifactRef.model_validate(value, context=info.context)
    except ValidationError:
        return False
    return True


class KernelModule(FabricGateModel):
    """Kernel module reference (linux-fpgamgr)."""

    file: LineText
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    module_name: LineText


class Interface(FabricGateModel):
    """Declared IP interface (informational)."""

    name: LineText
    type: LineText
    base: LineText | None = None
    description: ProseText | None = None


# ---------------------------------------------------------------------------
# Dependency types
# ---------------------------------------------------------------------------


class Dependency(FabricGateModel):
    """Platform Manifest dependency entry."""

    name: DesignName
    version: LineText = Field(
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


# The license-check response shares this model, so its text is checked for control and invisible format
# characters by PlatformManifestBase, not here: what is already published must stay readable.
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
    transparency_log_url: UrlText = Field(
        pattern=r"^https://",
        max_length=512,
    )


# ---------------------------------------------------------------------------
# Base model shared by all runtime manifests
# ---------------------------------------------------------------------------

_SCHEMA_HEAD_PROPERTIES = ("schema", "runtime", "board", "device_family", "design_ref", "artifacts")
_SCHEMA_TAIL_PROPERTIES = (
    "bitstream_type",
    "status",
    "design_portability",
    "shell_dependency",
    "tool_requirements",
    "attestation",
    "interfaces",
    "dependencies",
)


def _reorder_manifest_schema_properties(schema: dict[str, Any]) -> None:
    """Keep generated JSON Schema properties in the canonical wire-contract order.

    Pydantic places inherited base-class fields before subclass fields; this
    restores ``head + runtime-specific + tail`` order so the published
    ``platform-manifest.schema.json`` stays byte-for-byte identical.
    """
    props = schema.get("properties")
    if not isinstance(props, dict):
        return
    ordered: dict[str, Any] = {}
    for key in _SCHEMA_HEAD_PROPERTIES:
        if key in props:
            ordered[key] = props[key]
    for key, val in props.items():
        if key not in _SCHEMA_HEAD_PROPERTIES and key not in _SCHEMA_TAIL_PROPERTIES:
            ordered[key] = val
    for key in _SCHEMA_TAIL_PROPERTIES:
        if key in props:
            ordered[key] = props[key]
    schema["properties"] = ordered


class PlatformManifestBase(FabricGateModel):
    """Common fields, configuration, and validators shared by all runtime manifests."""

    model_config = ConfigDict(
        populate_by_name=True,
        extra="ignore",
        json_schema_extra=_reorder_manifest_schema_properties,
    )

    if TYPE_CHECKING:
        runtime: str
        artifacts: "PynqArtifacts | LinuxFpgamgrArtifacts | NanopynqArtifacts | ProgrammerArtifacts"

    schema_: str = Field(
        alias="schema",
        default="fabricgate-platform/v1",
        pattern=r"^fabricgate-platform/v1$",
    )
    board: str = Field(pattern=r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?$")
    device_family: DeviceFamily | None = None
    design_ref: DesignRef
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
    def reject_unsupported_file_refs(cls, data: object, info: ValidationInfo) -> object:
        """Refuse a top-level file reference the runtime does not define, which ``extra="ignore"`` would drop.

        A published manifest loads without such a reference, or one that is not an ``ArtifactRef``:
        clients and registries before the field ignored it, so it may hold anything.
        """
        if not isinstance(data, dict):
            return data
        if is_published(info):
            return {
                key: value
                for key, value in data.items()
                if key not in TOP_LEVEL_FILE_REFS or (key in cls.model_fields and _is_artifact_ref(value, info))
            }
        if unsupported := [name for name in TOP_LEVEL_FILE_REFS if name in data and name not in cls.model_fields]:
            raise ValueError(f"{', '.join(unsupported)} is not supported for runtime '{data.get('runtime')}'")
        return data

    @field_validator("tool_requirements")
    @classmethod
    def tool_requirements_no_control_or_bidi(
        cls, v: list[ToolRequirement], info: ValidationInfo
    ) -> list[ToolRequirement]:
        """Reject control and invisible format characters; published manifests are not checked."""
        if not is_published(info):
            for requirement in v:
                reject_control_and_bidi(requirement.min_version)
                reject_control_and_bidi(requirement.edition)
                reject_control_and_bidi(requirement.note, allow_newlines=True)
        return v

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


class PynqManifest(PlatformManifestBase):
    """Platform Manifest — pynq runtime."""

    runtime: Literal["pynq"] = "pynq"
    artifacts: PynqArtifacts
    pynq_version: LineText | None = None


# ---------------------------------------------------------------------------
# Runtime: linux-fpgamgr
# ---------------------------------------------------------------------------


class HealthCheck(FabricGateModel):
    """Post-load health check definition."""

    type: LineText
    params: dict[LineText, LineText]


class PostLoad(FabricGateModel):
    """Actions to execute after FPGA programming."""

    services: list[LineText] = Field(default_factory=list)
    health_check: HealthCheck | None = None


class LinuxFpgamgrArtifacts(FabricGateModel):
    """Artifact set for the ``linux-fpgamgr`` runtime."""

    bitstream: ArtifactRef
    dtbo: ArtifactRef | None = None
    modules: list[KernelModule] = Field(default_factory=list)


class LinuxFpgamgrManifest(PlatformManifestBase):
    """Platform Manifest — linux-fpgamgr runtime."""

    runtime: Literal["linux-fpgamgr"] = "linux-fpgamgr"
    artifacts: LinuxFpgamgrArtifacts
    kernel_version: LineText | None = None
    post_load: PostLoad | None = None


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


class NanopynqManifest(PlatformManifestBase):
    """Platform Manifest — nanopynq runtime (Phase 3).

    ``simulation`` is an optional WebAssembly build of the design (``.wasm``) for a simulator in the
    browser, which finds it by that extension; no other file of the platform may end in ``.wasm``
    (platform-manifest-schema.md §5.2).

    ``notebook`` is an optional Jupyter notebook (``.ipynb``) published with the design for trying it
    in the browser, which finds it by that extension; no other file of the platform may end in
    ``.ipynb`` (platform-manifest-schema.md §5.2).

    ``ui`` is an optional declarative UI document (``.fgui.json``, declarative-ui-schema.md) that a
    client renders as panels of widgets bound to the design's registers; no other file of the platform
    may end in ``.fgui.json`` (platform-manifest-schema.md §5.2).
    """

    runtime: Literal["nanopynq"] = "nanopynq"
    artifacts: NanopynqArtifacts
    simulation: ArtifactRef | None = None
    notebook: ArtifactRef | None = None
    ui: ArtifactRef | None = None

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

    @model_validator(mode="after")
    def check_wasm_extension(self, info: ValidationInfo) -> Self:
        """``simulation`` must be the platform's only ``.wasm`` file; published manifests are not checked."""
        if is_published(info):
            return self
        if self.simulation is not None and not _is_wasm(self.simulation.file):
            raise ValueError(f"nanopynq simulation file '{self.simulation.file}' must end in '.wasm'")
        others = [("bitstream", self.artifacts.bitstream.file), ("metadata", self.artifacts.metadata.file)]
        if self.notebook is not None:
            others.append(("notebook", self.notebook.file))
        if self.ui is not None:
            others.append(("ui", self.ui.file))
        if self.attestation is not None:
            # The registry lists the bundle among the platform's files too.
            others.append(("attestation bundle", self.attestation.bundle))
        for name, filename in others:
            if _is_wasm(filename):
                raise ValueError(f"nanopynq {name} '{filename}' must not end in '.wasm', which marks the simulation")
        return self

    @model_validator(mode="after")
    def check_notebook_extension(self, info: ValidationInfo) -> Self:
        """``notebook`` must be the platform's only ``.ipynb`` file; published manifests are not checked."""
        if is_published(info):
            return self
        if self.notebook is not None and not _is_ipynb(self.notebook.file):
            raise ValueError(f"nanopynq notebook file '{self.notebook.file}' must end in '.ipynb'")
        others = [("bitstream", self.artifacts.bitstream.file), ("metadata", self.artifacts.metadata.file)]
        if self.simulation is not None:
            others.append(("simulation", self.simulation.file))
        if self.ui is not None:
            others.append(("ui", self.ui.file))
        if self.attestation is not None:
            # The registry lists the bundle among the platform's files too.
            others.append(("attestation bundle", self.attestation.bundle))
        for name, filename in others:
            if _is_ipynb(filename):
                raise ValueError(f"nanopynq {name} '{filename}' must not end in '.ipynb', which marks the notebook")
        return self

    @model_validator(mode="after")
    def check_ui_extension(self, info: ValidationInfo) -> Self:
        """``ui`` must be the platform's only ``.fgui.json`` file; published manifests are not checked."""
        if is_published(info):
            return self
        # Lowercase only, unlike .wasm and .ipynb: a client finds the document by this exact suffix.
        if self.ui is not None and (not self.ui.file.endswith(_FGUI_SUFFIX) or self.ui.file == _FGUI_SUFFIX):
            raise ValueError(f"nanopynq ui file '{self.ui.file}' must end in '{_FGUI_SUFFIX}' (lowercase)")
        others = [("bitstream", self.artifacts.bitstream.file), ("metadata", self.artifacts.metadata.file)]
        if self.simulation is not None:
            others.append(("simulation", self.simulation.file))
        if self.notebook is not None:
            others.append(("notebook", self.notebook.file))
        if self.attestation is not None:
            # The registry lists the bundle among the platform's files too.
            others.append(("attestation bundle", self.attestation.bundle))
        for name, filename in others:
            if filename.lower().endswith(_FGUI_SUFFIX):
                raise ValueError(f"nanopynq {name} '{filename}' must not end in '{_FGUI_SUFFIX}', which marks the ui")
        return self


_FGUI_SUFFIX = ".fgui.json"


def _is_wasm(filename: str) -> bool:
    # Not posixpath.splitext, which gives a file named just ".wasm" no extension.
    return filename.lower().endswith(".wasm")


def _is_ipynb(filename: str) -> bool:
    # Not posixpath.splitext, which gives a file named just ".ipynb" no extension.
    return filename.lower().endswith(".ipynb")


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


class ProgrammerManifest(PlatformManifestBase):
    """Platform Manifest — programmer runtime.

    The bitstream is written to the FPGA by a host-side programming tool
    (e.g. openFPGALoader), not by software on the target. Which tool, which
    cable and whether to write SRAM or flash are the user's choice and are not
    recorded in the manifest.
    """

    runtime: Literal["programmer"] = "programmer"
    artifacts: ProgrammerArtifacts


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
    Text is not checked for control and invisible format characters either.
    """
    data = load_yaml(content)
    if published and isinstance(data, dict) and isinstance(data.get("device_family"), str):
        try:
            _device_family_adapter.validate_python(data["device_family"])
        except ValidationError:
            data = {**data, "device_family": None}
    return _platform_manifest_adapter.validate_python(data, context={"published": published})


def top_level_file_refs(manifest: PlatformManifestBase) -> list[ArtifactRef]:
    """Return the top-level file references (``TOP_LEVEL_FILE_REFS``) that *manifest* sets."""
    refs = (getattr(manifest, name, None) for name in TOP_LEVEL_FILE_REFS)
    return [ref for ref in refs if isinstance(ref, ArtifactRef)]
