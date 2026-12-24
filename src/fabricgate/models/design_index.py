"""Design Index model definitions."""

from __future__ import annotations

import logging
from typing import Annotated

from pydantic import AfterValidator, ConfigDict, Field, ValidationInfo, field_validator, model_validator

from fabricgate.models.common import (
    DesignName,
    FabricGateModel,
    LineText,
    PlatformId,
    SemVer,
    SHA256Digest,
    SpdxExpression,
    SpeedGrade,
    find_unknown_spdx_ids,
    is_published,
    load_yaml,
    reject_control_and_bidi,
    reject_unsafe_html,
)
from fabricgate.models.platform_manifest import ShellDependency

logger = logging.getLogger(__name__)

# The host part stops at the first "/", "?" or "#", so an "@" in a path or query is accepted.
# Whitespace is spelled out, not \s, which differs between pydantic (Rust regex) and JavaScript: this is the
# union of the two, without the ASCII control characters listed beside it (#328).
_SPACE = r" \u0085\u00A0\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\uFEFF"
_HTTP_LINK = rf"^https?://[^{_SPACE}/?#@\x00-\x1f\x7f]+([/?#][^{_SPACE}\x00-\x1f\x7f]*)?$"


class PlatformEntry(FabricGateModel):
    """A single platform entry within a Design Index."""

    platform: PlatformId
    digest: SHA256Digest
    size: int | None = Field(default=None, ge=0)
    speed_grade: SpeedGrade | None = None
    shell_dependency: ShellDependency | None = None


class DesignIndex(FabricGateModel):
    """Design Index — top-level descriptor for a versioned FPGA design.

    Lists all available platform-specific builds and provides metadata
    needed for platform resolution.
    """

    model_config = ConfigDict(populate_by_name=True, extra="ignore")

    schema_: str = Field(
        alias="schema",
        default="fabricgate-index/v1",
        pattern=r"^fabricgate-index/v1$",
    )
    name: DesignName
    version: SemVer
    summary: str | None = Field(default=None, max_length=200)
    license: SpdxExpression | None = None
    author: LineText | None = None
    # Shown as links (web UI, CLI), so only http(s): no javascript:, file: or data: URLs (#47).
    # No user name or password before the host, and no spaces or control characters anywhere.
    repository: str | None = Field(default=None, pattern=_HTTP_LINK)
    docs: str | None = Field(default=None, pattern=_HTTP_LINK)
    # Each tag is checked for HTML markup, JavaScript and control characters, as summary is.
    tags: list[Annotated[LineText, AfterValidator(reject_unsafe_html)]] = Field(default_factory=list, max_length=10)
    platforms: list[PlatformEntry] = Field(min_length=1)

    @field_validator("summary", mode="before")
    @classmethod
    def summary_no_unsafe_html(cls, v: object) -> object:
        """Reject HTML markup and JavaScript in the summary field."""
        if isinstance(v, str):
            return reject_unsafe_html(v)
        return v

    @field_validator("summary", "license")
    @classmethod
    def text_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject control and invisible format characters."""
        return reject_control_and_bidi(v)

    @field_validator("repository", "docs")
    @classmethod
    def link_no_control_or_bidi(cls, v: str | None) -> str | None:
        """Reject the control and invisible format characters that the pattern accepts, joiners included."""
        return reject_control_and_bidi(v, allow_joiners=False)

    @field_validator("platforms")
    @classmethod
    def speed_grades_no_control_or_bidi(cls, v: list[PlatformEntry], info: ValidationInfo) -> list[PlatformEntry]:
        """Reject control and invisible format characters in the speed grades.

        Checked here, not in ``SpeedGrade``: API responses share that model, and published ones must stay readable.
        """
        if not is_published(info):
            for entry in v:
                if entry.speed_grade is not None:
                    for grade in (entry.speed_grade.min, *entry.speed_grade.tested):
                        reject_control_and_bidi(grade)
        return v

    @model_validator(mode="after")
    def no_duplicate_platforms(self) -> DesignIndex:
        """Reject duplicate (platform, shell_dependency) combinations."""
        seen: set[tuple[str, str]] = set()
        for entry in self.platforms:
            sd = entry.shell_dependency
            shell_key = f"{sd.name}={sd.version}" if sd else ""
            key = (entry.platform, shell_key)
            if key in seen:
                raise ValueError(f"Duplicate platform: {entry.platform}")
            seen.add(key)
        return self

    @model_validator(mode="after")
    def warn_unknown_spdx_ids(self) -> DesignIndex:
        """Log a WARNING for SPDX identifiers not in the published list."""
        if self.license is not None:
            unknown = find_unknown_spdx_ids(self.license)
            for ident in unknown:
                logger.warning(
                    "SPDX identifier '%s' is not in the published SPDX license list (license=%s)",
                    ident,
                    self.license,
                )
        return self

    # ------------------------------------------------------------------
    # YAML helpers
    # ------------------------------------------------------------------

    def to_yaml(self) -> str:
        """Serialize to canonical YAML (for ``fabricgate push``)."""
        import yaml

        data = self.model_dump(by_alias=True, exclude_none=True)
        return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)

    @classmethod
    def from_yaml(cls, content: str) -> DesignIndex:
        """Parse a Design Index from YAML."""
        data = load_yaml(content)
        return cls.model_validate(data)
