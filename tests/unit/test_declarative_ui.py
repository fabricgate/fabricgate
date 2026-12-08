"""Declarative UI documents (fabricgate-ui/v1): the models and the conformance vectors.

``docs/contracts/ui_vectors.json`` is checked against the models, the published JSON Schema and the reference
implementation of declarative-ui-schema.md §5-§6 below, which exists only to keep the vectors and the spec in
agreement (clients implement planning in their own language).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from fabricgate.models.declarative_ui import (
    MAX_POLL_ADDRESSES,
    MAX_UI_BYTES,
    DeclarativeUi,
    NumberInputWidget,
    SliderWidget,
    parse_declarative_ui_bytes,
)

_CONTRACTS = Path(__file__).resolve().parents[2] / "docs" / "contracts"
VECTORS: dict[str, Any] = json.loads((_CONTRACTS / "ui_vectors.json").read_text(encoding="utf-8"))
SCHEMA = Draft202012Validator(
    json.loads((_CONTRACTS / "schemas" / "declarative-ui.schema.json").read_text(encoding="utf-8"))
)

# ---------------------------------------------------------------------------
# Reference implementation (declarative-ui-schema.md §5, §6)
# ---------------------------------------------------------------------------

_WRITERS = {"toggle", "slider", "number_input", "select", "button"}


def snap(x: float) -> float:
    n = round(x)  # a tie is never within 1e-9 of an integer, so half-to-even does not matter here
    return float(n) if abs(x - n) <= 1e-9 else x


def round_half_away(x: float) -> int:
    a = abs(x)
    r = math.floor(a)
    if a - r >= 0.5:
        r += 1
    return -r if x < 0 else r


def to_raw(value: float, scale: float, offset: float, bit_width: int) -> int | None:
    raw = round_half_away(snap((value - offset) / scale))
    return raw if 0 <= raw <= 2**bit_width - 1 else None


def format_value(raw: int, scale: float, offset: float, fmt: str, digits: int) -> str:
    if fmt == "hex" and scale == 1 and offset == 0:
        return f"0x{raw:X}"
    digits = digits if fmt == "fixed" else 0
    n = round_half_away((raw * scale + offset) * 10**digits)
    text = str(abs(n)).rjust(digits + 1, "0")
    if digits:
        text = f"{text[:-digits]}.{text[-digits:]}"
    return f"-{text}" if n < 0 else text


def raw_bounds(
    lo: float | None, hi: float | None, scale: float, offset: float, bit_width: int
) -> dict[str, int] | None:
    r_lo = None if lo is None else snap((lo - offset) / scale)
    r_hi = None if hi is None else snap((hi - offset) / scale)
    if scale < 0:
        r_lo, r_hi = r_hi, r_lo
    raw_min = 0 if r_lo is None else max(0, math.ceil(r_lo))
    raw_max = 2**bit_width - 1 if r_hi is None else min(2**bit_width - 1, math.floor(r_hi))
    return None if raw_min > raw_max else {"rawMin": raw_min, "rawMax": raw_max}


def plan_ui(ips: dict[str, Any], document: dict[str, Any]) -> list[dict[str, Any]]:
    doc = DeclarativeUi.model_validate(document)
    polled: set[int] = set()
    result: list[dict[str, Any]] = []
    for panel in doc.panels:
        for widget in panel.widgets:
            entry: dict[str, Any] = {"panel": panel.id, "id": widget.id}
            planned = _plan_widget(ips, widget)
            if isinstance(planned, str):
                result.append({**entry, "status": "invalid", "reason": planned})
                continue
            poll_ms = getattr(widget, "poll_ms", None)
            if planned["autoRead"] and poll_ms is not None:
                if planned["address"] in polled or len(polled) < MAX_POLL_ADDRESSES:
                    polled.add(planned["address"])
                    planned["pollMs"] = poll_ms
            result.append({**entry, "status": "valid", **planned})
    return result


def _plan_widget(ips: dict[str, Any], widget: Any) -> dict[str, Any] | str:
    """Return the planned widget without its panel and id, or the reason it is not valid."""
    ip_name, reg_name, *field_name = widget.target.split(".")
    # A dict has no inherited keys: "constructor" is looked up like any other name.
    reg = ips.get(ip_name, {}).get("registers", {}).get(reg_name)
    field = reg.get("fields", {}).get(field_name[0]) if reg is not None and field_name else None
    if reg is None or (field_name and field is None):
        return "unknown_target"
    bit_offset, bit_width = (field["bit_offset"], field["bit_width"]) if field else (0, reg["width"])
    access, read_effect = reg["access"], reg.get("read_effect", False)
    writes = widget.type in _WRITERS
    if widget.type in ("numeric_display", "led") and access == "wo":
        return "not_readable"
    if writes and access == "ro":
        return "not_writable"
    if writes and field and access == "wo" and not (widget.type == "button" and widget.action == "write"):
        return "wo_field"
    if writes and field and access == "rw" and read_effect:
        return "read_effect_field"
    if widget.type == "toggle" and bit_width != 1:
        return "bit_width"
    written = [option.value for option in widget.options] if widget.type == "select" else []
    if widget.type == "button":
        written = [widget.value, widget.release_value]
    if any(value > 2**bit_width - 1 for value in written):
        return "value_range"
    bounds = {"rawMin": None, "rawMax": None}
    if isinstance(widget, SliderWidget | NumberInputWidget):
        if (found := raw_bounds(widget.min, widget.max, widget.scale, widget.offset, bit_width)) is None:
            return "empty_range"
        bounds = found
    write_mode = None
    if writes:
        write_mode = "rmw" if field else "whole"
        write_mode = "wo_whole" if field and access == "wo" else write_mode
    return {
        "address": reg["address"],
        "bitOffset": bit_offset,
        "bitWidth": bit_width,
        "autoRead": widget.type != "button" and access != "wo" and not read_effect,
        "pollMs": None,
        "writeMode": write_mode,
        **bounds,
    }


# ---------------------------------------------------------------------------
# Conformance vectors
# ---------------------------------------------------------------------------


def _named(section: str) -> Any:
    return pytest.mark.parametrize("vector", VECTORS[section], ids=[v["name"] for v in VECTORS[section]])


@_named("schema_invalid")
def test_schema_invalid_vectors_are_rejected(vector: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DeclarativeUi.model_validate(vector["document"])
    # `semantic` says whether the JSON Schema alone accepts it; keep the flag honest both ways.
    assert SCHEMA.is_valid(vector["document"]) is vector["semantic"]


@_named("rounding")
def test_rounding_vectors(vector: dict[str, Any]) -> None:
    if vector["op"] == "round":
        assert round_half_away(vector["x"]) == vector["expected"]
    elif vector["op"] == "to_raw":
        assert to_raw(vector["value"], vector["scale"], vector["offset"], vector["bitWidth"]) == vector["expected"]
    else:
        assert vector["op"] == "format"
        args = (vector["raw"], vector["scale"], vector["offset"], vector["format"], vector["digits"])
        assert format_value(*args) == vector["expected"]


@_named("bounds")
def test_bounds_vectors(vector: dict[str, Any]) -> None:
    args = (vector["min"], vector["max"], vector["scale"], vector["offset"], vector["bitWidth"])
    assert raw_bounds(*args) == vector["expected"]


@_named("plan")
def test_plan_vectors(vector: dict[str, Any]) -> None:
    SCHEMA.validate(vector["document"])
    assert plan_ui(vector["ips"], vector["document"]) == vector["expected"]


def test_plan_vectors_cover_every_reason_and_widget_type() -> None:
    entries = [entry for vector in VECTORS["plan"] for entry in vector["expected"]]
    reasons = {entry["reason"] for entry in entries if entry["status"] == "invalid"}
    assert reasons == {
        "unknown_target",
        "not_readable",
        "not_writable",
        "wo_field",
        "read_effect_field",
        "bit_width",
        "value_range",
        "empty_range",
    }
    widgets = {
        widget["type"]
        for vector in VECTORS["plan"]
        for panel in vector["document"]["panels"]
        for widget in panel["widgets"]
    }
    assert len(widgets) == 7


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


def _doc(*widgets: dict[str, Any], **top: Any) -> dict[str, Any]:
    return {"panels": [{"id": "main", "title": "Main", "widgets": list(widgets)}], **top}


_TOGGLE = {"type": "toggle", "id": "led0", "label": "LED 0", "target": "gpio.ctrl.led0"}


def test_defaults() -> None:
    doc = DeclarativeUi.model_validate(_doc(_TOGGLE))
    assert (doc.format, doc.layout, doc.panels[0].widgets[0].active_low) == ("fabricgate-ui/v1", "stack", False)


@pytest.mark.parametrize(
    "widget",
    [
        {"type": "numeric_display", "id": "n", "label": "N", "target": "a.b", "scale": 0.0},
        {"type": "slider", "id": "s", "label": "S", "target": "a.b", "min": 1, "max": 0},
        {"type": "slider", "id": "s", "label": "S", "target": "a.b", "min": 0, "max": 1, "step": 0},
        {"type": "number_input", "id": "i", "label": "I", "target": "a.b", "min": 2, "max": 1},
        {"type": "numeric_display", "id": "n", "label": "N", "target": "a.b", "digits": 7},
        {"type": "button", "id": "b", "label": "B", "target": "a.b", "value": 0x1_0000_0000},
        {"type": "button", "id": "b", "label": "B", "target": "a.b", "value": True},
        {"type": "led", "id": "l", "label": "L", "target": "a.b", "poll_ms": 60001},
        {"type": "toggle", "id": "t", "label": "", "target": "a.b"},
        {"type": "toggle", "id": "t", "label": "T", "target": "a.b.c.d"},
    ],
)
def test_widget_rules(widget: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DeclarativeUi.model_validate(_doc(widget))


def test_number_input_allows_equal_bounds() -> None:
    widget = {"type": "number_input", "id": "i", "label": "I", "target": "a.b", "min": 1, "max": 1}
    DeclarativeUi.model_validate(_doc(widget))


def test_widget_ids_need_only_be_unique_in_their_panel() -> None:
    panel = {"title": "P", "widgets": [_TOGGLE]}
    DeclarativeUi.model_validate({"panels": [{**panel, "id": "a"}, {**panel, "id": "b"}]})


def test_parse_accepts_a_document_and_a_bom() -> None:
    raw = json.dumps(_doc(_TOGGLE)).encode()
    assert parse_declarative_ui_bytes(raw) == parse_declarative_ui_bytes(b"\xef\xbb\xbf" + raw)


@pytest.mark.parametrize(
    "raw",
    [
        b'{"panels": NaN}',
        b'{"panels": Infinity}',
        json.dumps(_doc({**_TOGGLE, "type": "slider", "min": 0, "max": 1})).replace("1}", "1e999}").encode(),
        json.dumps(_doc(_TOGGLE)).encode("utf-16"),
        b"[" * 100_000,
        b"[]",
        b"{",
    ],
    ids=["nan", "infinity", "overflow", "utf-16", "deep", "not-an-object", "truncated"],
)
def test_parse_rejects(raw: bytes) -> None:
    with pytest.raises(ValueError):
        parse_declarative_ui_bytes(raw)


def test_parse_size_limit() -> None:
    raw = json.dumps(_doc(_TOGGLE)).encode()
    parse_declarative_ui_bytes(raw.ljust(MAX_UI_BYTES))
    with pytest.raises(ValueError, match="larger than 262144 bytes"):
        parse_declarative_ui_bytes(raw.ljust(MAX_UI_BYTES + 1))
