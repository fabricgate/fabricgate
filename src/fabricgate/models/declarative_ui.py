"""Declarative UI document (``fabricgate-ui/v1``) models.

A ``.fgui.json`` file published with a nanopynq platform (``NanopynqManifest.ui``) lays out panels of
widgets bound to the design's registers, which a client renders without running code from the
publisher (declarative-ui-schema.md).
"""

import json
from typing import Annotated, Literal, NoReturn, Self, Union

from pydantic import Field, FiniteFloat, ValidationInfo, field_validator, model_validator

from fabricgate.models.common import FabricGateModel, LineText, is_published, reject_control_and_bidi

UI_FORMAT: Literal["fabricgate-ui/v1"] = "fabricgate-ui/v1"
MAX_UI_BYTES = 256 * 1024
MAX_PANELS = 32
MAX_WIDGETS = 128
# Distinct register addresses a client polls for one document (declarative-ui-schema.md §6.5).
MAX_POLL_ADDRESSES = 32
ID_PATTERN = r"^[a-zA-Z0-9_-]{1,64}$"
TARGET_PATTERN = r"^[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)?$"

PollMs = Annotated[int, Field(ge=100, le=60000)]
Uint32 = Annotated[int, Field(ge=0, le=0xFFFFFFFF)]


class WidgetBase(FabricGateModel):
    """Fields every widget has; ``target`` is ``<ip>.<register>`` or ``<ip>.<register>.<field>``."""

    id: str = Field(pattern=ID_PATTERN)
    label: LineText = Field(min_length=1, max_length=80)
    target: str = Field(pattern=TARGET_PATTERN)
    description: str | None = Field(default=None, max_length=200)

    @field_validator("description")
    @classmethod
    def description_no_control_or_bidi(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject control and invisible format characters, except line feeds and tabs."""
        if not is_published(info):
            reject_control_and_bidi(value, allow_newlines=True)
        return value


class ScaledWidgetBase(WidgetBase):
    """A widget showing or taking a value in display units: ``display = raw * scale + offset``."""

    scale: FiniteFloat = Field(default=1.0, json_schema_extra={"not": {"const": 0}})
    offset: FiniteFloat = 0.0
    unit: str | None = Field(default=None, max_length=24)

    @field_validator("scale")
    @classmethod
    def check_scale_nonzero(cls, value: float) -> float:
        if value == 0:
            raise ValueError("scale must not be 0")
        return value

    @field_validator("unit")
    @classmethod
    def unit_no_control_or_bidi(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject control and invisible format characters."""
        if not is_published(info):
            reject_control_and_bidi(value)
        return value


class NumericDisplayWidget(ScaledWidgetBase):
    type: Literal["numeric_display"]
    format: Literal["dec", "hex", "fixed"] = "dec"
    # Decimal places of the "fixed" format; other formats ignore it.
    digits: int = Field(default=0, ge=0, le=6)
    poll_ms: PollMs | None = None


class LedWidget(WidgetBase):
    type: Literal["led"]
    color: Literal["green", "amber", "red", "blue"] = "green"
    active_low: bool = False
    poll_ms: PollMs | None = None


class ToggleWidget(WidgetBase):
    type: Literal["toggle"]
    active_low: bool = False


class SliderWidget(ScaledWidgetBase):
    type: Literal["slider"]
    min: FiniteFloat
    max: FiniteFloat
    step: FiniteFloat = Field(default=1.0, gt=0)
    live: bool = False

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.min >= self.max:
            raise ValueError(f"slider min ({self.min}) must be less than max ({self.max})")
        return self


class NumberInputWidget(ScaledWidgetBase):
    type: Literal["number_input"]
    min: FiniteFloat | None = None
    max: FiniteFloat | None = None
    radix: Literal["dec", "hex", "any"] = "any"

    @model_validator(mode="after")
    def check_range(self) -> Self:
        if self.min is not None and self.max is not None and self.min > self.max:
            raise ValueError(f"number_input min ({self.min}) must not be greater than max ({self.max})")
        return self


class SelectOption(FabricGateModel):
    label: LineText = Field(min_length=1, max_length=80)
    value: Uint32


class SelectWidget(WidgetBase):
    type: Literal["select"]
    options: list[SelectOption] = Field(min_length=1, max_length=32)

    @model_validator(mode="after")
    def check_unique_values(self) -> Self:
        values = [option.value for option in self.options]
        if len(set(values)) != len(values):
            raise ValueError("select option values must be unique")
        return self


class ButtonWidget(WidgetBase):
    type: Literal["button"]
    action: Literal["write", "pulse"] = "write"
    value: Uint32 = 1
    # Written pulse_ms after value by the "pulse" action.
    release_value: Uint32 = 0
    pulse_ms: int = Field(default=100, ge=10, le=5000)


UiWidget = Annotated[
    Union[  # noqa: UP007 — matches the PlatformManifest union
        NumericDisplayWidget,
        LedWidget,
        ToggleWidget,
        SliderWidget,
        NumberInputWidget,
        SelectWidget,
        ButtonWidget,
    ],
    Field(discriminator="type"),
]


class UiPanel(FabricGateModel):
    id: str = Field(pattern=ID_PATTERN)
    title: LineText = Field(min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    widgets: list[UiWidget] = Field(min_length=1)

    @field_validator("description")
    @classmethod
    def description_no_control_or_bidi(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject control and invisible format characters, except line feeds and tabs."""
        if not is_published(info):
            reject_control_and_bidi(value, allow_newlines=True)
        return value

    @model_validator(mode="after")
    def check_unique_widget_ids(self) -> Self:
        _check_unique([widget.id for widget in self.widgets], f"widget id in panel '{self.id}'")
        return self


class DeclarativeUi(FabricGateModel):
    """A declarative UI document (``fabricgate-ui/v1``, a ``.fgui.json`` file)."""

    format: Literal["fabricgate-ui/v1"] = UI_FORMAT
    title: str | None = Field(default=None, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    layout: Literal["stack", "grid"] = "stack"
    panels: list[UiPanel] = Field(min_length=1, max_length=MAX_PANELS)

    @field_validator("title")
    @classmethod
    def title_no_control_or_bidi(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject control and invisible format characters."""
        if not is_published(info):
            reject_control_and_bidi(value)
        return value

    @field_validator("description")
    @classmethod
    def description_no_control_or_bidi(cls, value: str | None, info: ValidationInfo) -> str | None:
        """Reject control and invisible format characters, except line feeds and tabs."""
        if not is_published(info):
            reject_control_and_bidi(value, allow_newlines=True)
        return value

    @model_validator(mode="after")
    def check_panels(self) -> Self:
        _check_unique([panel.id for panel in self.panels], "panel id")
        if (total := sum(len(panel.widgets) for panel in self.panels)) > MAX_WIDGETS:
            raise ValueError(f"the document has {total} widgets, more than {MAX_WIDGETS}")
        return self


def _check_unique(ids: list[str], what: str) -> None:
    seen: set[str] = set()
    for item in ids:
        if item in seen:
            raise ValueError(f"duplicate {what}: '{item}'")
        seen.add(item)


def _reject_constant(name: str) -> NoReturn:
    raise ValueError(f"{name} is not allowed in a declarative UI document")


def parse_declarative_ui_bytes(raw: bytes, *, published: bool = False) -> DeclarativeUi:
    """Parse and validate a ``.fgui.json`` document: UTF-8 JSON of at most :data:`MAX_UI_BYTES` bytes.

    *published*: the document is already in the registry. Text is then not checked for control and
    invisible format characters, so documents published earlier stay readable.

    Raises ``ValueError`` (a pydantic ``ValidationError`` among them) when *raw* is not a valid document.
    """
    if len(raw) > MAX_UI_BYTES:
        raise ValueError(f"larger than {MAX_UI_BYTES} bytes")
    try:
        # utf-8-sig: a leading BOM is allowed, as for the .npq; JSON in UTF-16 or UTF-32 is not.
        data = json.loads(raw.decode("utf-8-sig"), parse_constant=_reject_constant)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    return DeclarativeUi.model_validate(data, context={"published": published})
