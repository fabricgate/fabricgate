"""Control and invisible format characters in the text that publishers write."""

from __future__ import annotations

import copy
import json
import unicodedata
from collections.abc import Iterator
from typing import Any

import pytest
import yaml
from pydantic import BaseModel, ValidationError

from fabricgate.client.puller import _version_detail_to_index
from fabricgate.models.api import requests
from fabricgate.models.api.responses import ApiPlatformEntry, LicenseCheckResponse
from fabricgate.models.common import reject_control_and_bidi, reject_document_control_and_bidi
from fabricgate.models.declarative_ui import (
    DeclarativeUi,
    NumericDisplayWidget,
    SelectWidget,
    parse_declarative_ui_bytes,
)
from fabricgate.models.design_index import DesignIndex
from fabricgate.models.platform_manifest import parse_platform_manifest, top_level_file_refs

_MESSAGE = "Control and invisible format characters are not permitted"

# Refused in every field.
_ALWAYS_REFUSED = [
    "\x00", "\x07", "\x08", "\x0b", "\x0c", "\r", "\x1b", "\x7f", "\x80", "\x85", "\x9b", "\x9f",
    "\u00ad", "\u061c", "\u200b", "\u200e", "\u200f", "\u2028", "\u2029",
    "\u202a", "\u202b", "\u202c", "\u202d", "\u202e", "\u2060", "\u2064",
    "\u2066", "\u2067", "\u2068", "\u2069", "\ufeff",
    "\U000e0000", "\U000e0001", "\U000e0041", "\U000e007f",
]  # fmt: skip

# Refused in every field too, but in one with a length limit or a pattern by pydantic, with its own message.
_SURROGATES = ["\ud800", "\ud83d", "\udc00", "\udfff"]

_LEGITIMATE = [
    "Plain ASCII: ~!@#$%^&*()_+-=[]{}|;',.?",
    "ひらがな カタカナ 漢字\u3000全角スペース",
    "🔧 fast",
    "👨\u200d👩\u200d👧\u200d👦",
    "می\u200cخواهم",  # noqa: RUF001
    "क्\u200dष",
    "עברית العربية",
    "≥ 1.8 V, 50 Ω, café, cafe\u0301, no\u00a0break",
]


def _ids(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    return f"U+{ord(value):04X}" if len(value) == 1 else ascii(value)


class TestRejectControlAndBidi:
    @pytest.mark.parametrize("allow_newlines", [False, True])
    @pytest.mark.parametrize("char", _ALWAYS_REFUSED, ids=_ids)
    def test_refuses(self, char: str, allow_newlines: bool) -> None:
        with pytest.raises(ValueError, match=_MESSAGE) as exc:
            reject_control_and_bidi(f"a{char}b", allow_newlines=allow_newlines)
        # The message names the code point and does not repeat the character.
        assert f"(U+{ord(char):04X})" in str(exc.value)
        assert str(exc.value).isprintable()

    def test_covers_every_control_and_format_character(self) -> None:
        accepted = {"\u200c", "\u200d"}
        for char in map(chr, range(0x110000)):
            if unicodedata.category(char) not in ("Cc", "Cf", "Cs") or char in accepted:
                continue
            with pytest.raises(ValueError, match=_MESSAGE):
                reject_control_and_bidi(char)
            if char not in "\n\t":
                with pytest.raises(ValueError, match=_MESSAGE):
                    reject_control_and_bidi(char, allow_newlines=True)

    @pytest.mark.parametrize("allow_newlines", [False, True])
    @pytest.mark.parametrize("text", ["", *_LEGITIMATE], ids=_ids)
    def test_accepts_legitimate_text(self, text: str, allow_newlines: bool) -> None:
        assert reject_control_and_bidi(text, allow_newlines=allow_newlines) == text

    @pytest.mark.parametrize("char", ["\n", "\t"], ids=_ids)
    def test_newlines_and_tabs_only_when_allowed(self, char: str) -> None:
        assert reject_control_and_bidi(f"a{char}b", allow_newlines=True) == f"a{char}b"
        with pytest.raises(ValueError, match=_MESSAGE):
            reject_control_and_bidi(f"a{char}b")

    @pytest.mark.parametrize("char", ["\u200c", "\u200d"], ids=_ids)
    def test_joiners_can_be_refused(self, char: str) -> None:
        with pytest.raises(ValueError, match=_MESSAGE):
            reject_control_and_bidi(char, allow_joiners=False)

    def test_none_passes(self) -> None:
        assert reject_control_and_bidi(None) is None

    @pytest.mark.parametrize("options", [{}, {"allow_newlines": True}, {"allow_joiners": False}], ids=str)
    @pytest.mark.parametrize("char", _SURROGATES, ids=_ids)
    def test_refuses_a_lone_surrogate(self, char: str, options: dict[str, bool]) -> None:
        assert not char.isprintable()  # otherwise the check would return before it looks at the category
        with pytest.raises(ValueError, match=_MESSAGE) as exc:
            reject_control_and_bidi(f"a{char}", **options)
        assert f"(U+{ord(char):04X})" in str(exc.value)
        assert str(exc.value).isprintable()

    @pytest.mark.parametrize("char", [*_ALWAYS_REFUSED, *_SURROGATES], ids=_ids)
    def test_documents_refuse(self, char: str) -> None:
        with pytest.raises(ValueError, match=_MESSAGE) as exc:
            reject_document_control_and_bidi(f"a\r\n{char}b")
        assert f"(U+{ord(char):04X})" in str(exc.value)

    @pytest.mark.parametrize("text", ["", "a\r\n\tb\n", *_LEGITIMATE], ids=_ids)
    def test_documents_are_returned_unchanged(self, text: str) -> None:
        assert reject_document_control_and_bidi(text) == text


# ---------------------------------------------------------------------------
# Design Index
# ---------------------------------------------------------------------------


def _index(**fields: Any) -> dict[str, Any]:
    platform = {"platform": "pynq-z2/pynq", "digest": "sha256:" + "a" * 64}
    return {"schema": "fabricgate-index/v1", "name": "ns/blink", "version": "1.0.0", "platforms": [platform], **fields}


def _index_with_grade(minimum: str, tested: str) -> dict[str, Any]:
    data = _index()
    data["platforms"][0]["speed_grade"] = {"min": minimum, "tested": [tested]}
    return data


class TestDesignIndex:
    @pytest.mark.parametrize("char", [*_ALWAYS_REFUSED, "\n", "\t"], ids=_ids)
    @pytest.mark.parametrize("field", ["summary", "author", "tags"])
    def test_refuses_in_text(self, field: str, char: str) -> None:
        text = f"a{char}b"
        with pytest.raises(ValidationError, match=_MESSAGE) as exc:
            DesignIndex.model_validate(_index(**{field: [text] if field == "tags" else text}))
        assert exc.value.errors()[0]["loc"][0] == field

    @pytest.mark.parametrize("text", _LEGITIMATE, ids=_ids)
    def test_accepts_legitimate_text(self, text: str) -> None:
        index = DesignIndex.model_validate(_index(summary=text, author=text, tags=[text]))
        assert (index.summary, index.author, index.tags) == (text, text, [text])

    @pytest.mark.parametrize(
        ("fields", "code_point"),
        [({"author": "a\ud83d"}, "U+D83D"), ({"tags": ["ok\udc00"]}, "U+DC00")],
        ids=["author", "tags"],
    )
    def test_refuses_a_lone_surrogate(self, fields: dict[str, Any], code_point: str) -> None:
        """Refused by the model, not later by ``model_dump_json()``, which cannot encode it."""
        with pytest.raises(ValidationError, match=_MESSAGE) as exc:
            DesignIndex.model_validate(_index(**fields))
        assert code_point in str(exc.value)

    @pytest.mark.parametrize(
        ("field", "text"),
        [
            ("summary", "a\ud83d"),
            ("license", "MIT\ud83d"),
            ("repository", "https://example.com/\ud83d"),
            ("docs", "https://example.com/\ud83d"),
        ],
        ids=["summary", "license", "repository", "docs"],
    )
    def test_refuses_a_lone_surrogate_in_a_limited_field(self, field: str, text: str) -> None:
        with pytest.raises(ValidationError) as exc:
            DesignIndex.model_validate(_index(**{field: text}))
        assert exc.value.errors()[0]["loc"] == (field,)

    @pytest.mark.parametrize("char", [*_ALWAYS_REFUSED, "\n", "\t", "\u200c", "\u200d"], ids=_ids)
    @pytest.mark.parametrize("url", ["https://exa{}mple.com/", "https://example.com/a{}b"])
    @pytest.mark.parametrize("field", ["repository", "docs"])
    def test_refuses_in_links(self, field: str, url: str, char: str) -> None:
        with pytest.raises(ValidationError, match=field):
            DesignIndex.model_validate(_index(**{field: url.format(char)}))

    @pytest.mark.parametrize("field", ["repository", "docs"])
    def test_accepts_a_link_in_another_script(self, field: str) -> None:
        url = "https://例え.jp/ドキュメント"
        assert getattr(DesignIndex.model_validate(_index(**{field: url})), field) == url

    @pytest.mark.parametrize("space", ["\n", "\t", "\x85", "\u2028"], ids=_ids)
    def test_refuses_in_the_license(self, space: str) -> None:
        with pytest.raises(ValidationError, match=_MESSAGE):
            DesignIndex.model_validate(_index(license=f"MIT{space}AND Apache-2.0"))

    @pytest.mark.parametrize("grades", [("-2\u202e", "-2"), ("-2", "-2\x9b")], ids=["min", "tested"])
    def test_refuses_in_speed_grades(self, grades: tuple[str, str]) -> None:
        with pytest.raises(ValidationError, match=_MESSAGE):
            DesignIndex.model_validate(_index_with_grade(*grades))

    def test_a_published_version_with_such_text_still_pulls(self) -> None:
        data = {**_index_with_grade("-2\u202e", "-2\x9b"), "summary": "a\x1bb"}
        ApiPlatformEntry.model_validate(data["platforms"][0])
        grade = _version_detail_to_index(data).platforms[0].speed_grade
        assert grade is not None
        assert (grade.min, grade.tested) == ("-2\u202e", ["-2\x9b"])

    def test_the_length_limit_keeps_its_error(self) -> None:
        with pytest.raises(ValidationError) as exc:
            DesignIndex.model_validate(_index(summary="a" * 201))
        assert exc.value.errors()[0]["type"] == "string_too_long"


# ---------------------------------------------------------------------------
# Platform Manifest
# ---------------------------------------------------------------------------


def _ref(name: str) -> dict[str, str]:
    return {"file": name, "sha256": "a" * 64}


def _manifest(runtime: str, artifacts: dict[str, Any], **fields: Any) -> dict[str, Any]:
    """A manifest that sets every common field."""
    return {
        "schema": "fabricgate-platform/v1",
        "runtime": runtime,
        "board": "pynq-z2",
        "device_family": "xc7z020",
        "design_ref": "ns/blink:1.0.0",
        "artifacts": {"bitstream": _ref("design.bin"), **artifacts},
        "bitstream_type": "partial",
        "status": "deprecated",
        "design_portability": "axi-only",
        "shell_dependency": {"name": "ns/shell", "version": "=1.0.0", "sha256": "b" * 64},
        "tool_requirements": [{"tool": "vivado", "min_version": "2024.1", "edition": "standard", "note": "DFX"}],
        "attestation": {"bundle": "sig.json", "transparency_log_url": "https://rekor.sigstore.dev/x"},
        "interfaces": [{"name": "gpio", "type": "axi-lite", "base": "0x40000000", "description": "LEDs"}],
        "dependencies": [{"name": "ns/dep", "version": "^1.0.0 <2.0.0", "platform": "pynq-z2/pynq"}],
        **fields,
    }


_MANIFESTS = {
    "pynq": _manifest("pynq", {"hwh": _ref("design.hwh"), "dtbo": _ref("design.dtbo")}, pynq_version=">=3.0.1,<4"),
    "linux-fpgamgr": _manifest(
        "linux-fpgamgr",
        {"dtbo": _ref("design.dtbo"), "modules": [{**_ref("drv.ko"), "module_name": "drv"}]},
        kernel_version=">=5.15",
        post_load={"services": ["a.service"], "health_check": {"type": "http", "params": {"port": "8080"}}},
    ),
    "nanopynq": _manifest(
        "nanopynq",
        {"metadata": _ref("design.npq")},
        simulation=_ref("sim.wasm"),
        notebook=_ref("try.ipynb"),
        ui=_ref("panel.fgui.json"),
    ),
    "programmer": _manifest("programmer", {}),
}

_Path = tuple[str | int, ...]

# Limited by a pattern, an enumeration or a digest form, so such a character never fits, published or not.
_CONSTRAINED_KEYS = {
    "schema", "runtime", "board", "design_ref", "sha256", "bitstream_type", "status", "design_portability",
    "tool", "bundle", "platform",
}  # fmt: skip
_CONSTRAINED_PATHS: set[_Path] = {
    ("shell_dependency", "name"),
    ("shell_dependency", "version"),
    ("dependencies", 0, "name"),
    ("device_family",),  # a published one that does not fit is read as None
}
_PROSE_PATHS: set[_Path] = {("interfaces", 0, "description"), ("tool_requirements", 0, "note")}


def _strings(value: Any, path: _Path = ()) -> Iterator[_Path]:
    if isinstance(value, str):
        yield path
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(item, (*path, key))
    elif isinstance(value, list):
        for i, item in enumerate(value):
            yield from _strings(item, (*path, i))


_ALL_STRINGS = [(runtime, path) for runtime, data in _MANIFESTS.items() for path in _strings(data)]
_FREE_TEXT = [(r, p) for r, p in _ALL_STRINGS if p[-1] not in _CONSTRAINED_KEYS and p not in _CONSTRAINED_PATHS]


def _with(runtime: str, path: _Path, char: str) -> str:
    """The manifest as YAML, with *char* put inside the string at *path*, where a pattern would accept it."""
    data = copy.deepcopy(_MANIFESTS[runtime])
    parent = _get(data, path[:-1])
    text = parent[path[-1]]
    at = next((len(prefix) for prefix in ("https://", "^1.0.0 <") if text.startswith(prefix)), 1)
    parent[path[-1]] = text[:at] + char + text[at:]
    return yaml.safe_dump(data)


def _get(value: Any, path: _Path) -> Any:
    for key in path:
        value = value[key]
    return value


class TestPlatformManifest:
    @pytest.mark.parametrize("runtime", _MANIFESTS)
    def test_the_manifests_here_set_every_field(self, runtime: str) -> None:
        """So that a field added later is covered by these tests, or fails here."""

        def unset(value: Any, path: str = "") -> Iterator[str]:
            if isinstance(value, BaseModel):
                for name in type(value).model_fields:
                    yield from unset(getattr(value, name), f"{path}.{name}")
            elif isinstance(value, list) and value:
                for item in value:
                    yield from unset(item, path)
            elif value is None or value == [] or value == {}:
                yield path

        assert list(unset(parse_platform_manifest(yaml.safe_dump(_MANIFESTS[runtime])))) == []

    @pytest.mark.parametrize("char", ["\x07", "\r", "\x9b", "\u200b", "\u202e", "\u2066", "\u2028"], ids=_ids)
    @pytest.mark.parametrize(("runtime", "path"), _ALL_STRINGS)
    def test_no_string_accepts_a_spoofing_character(self, runtime: str, path: _Path, char: str) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_platform_manifest(_with(runtime, path, char))
        if (runtime, path) in _FREE_TEXT:
            assert _MESSAGE in str(exc.value)

    @pytest.mark.parametrize("char", ["\n", "\t"], ids=_ids)
    @pytest.mark.parametrize(("runtime", "path"), _FREE_TEXT)
    def test_newlines_and_tabs_only_in_prose(self, runtime: str, path: _Path, char: str) -> None:
        content = _with(runtime, path, char)
        if path in _PROSE_PATHS:
            assert char in _get(parse_platform_manifest(content).model_dump(by_alias=True), path)
        else:
            with pytest.raises(ValidationError):
                parse_platform_manifest(content)

    @pytest.mark.parametrize("char", ["\x07", "\u202e"], ids=_ids)
    @pytest.mark.parametrize(("runtime", "path"), _FREE_TEXT)
    def test_a_published_manifest_is_still_read(self, runtime: str, path: _Path, char: str) -> None:
        manifest = parse_platform_manifest(_with(runtime, path, char), published=True)
        assert char in _get(manifest.model_dump(by_alias=True), path)

    def test_a_published_top_level_ref_is_not_dropped(self) -> None:
        """It would otherwise read as absent, and pull would skip the file without a word."""
        content = _with("nanopynq", ("notebook", "file"), "\u202e")
        assert len(top_level_file_refs(parse_platform_manifest(content, published=True))) == 3

    @pytest.mark.parametrize("char", ["\ud83d", "\udc00"], ids=_ids)
    @pytest.mark.parametrize(("runtime", "path"), _FREE_TEXT)
    def test_refuses_a_lone_surrogate(self, runtime: str, path: _Path, char: str) -> None:
        """A YAML escape can write one."""
        with pytest.raises(ValidationError) as exc:
            parse_platform_manifest(_with(runtime, path, char))
        (error,) = exc.value.errors()
        if path[0] in ("tool_requirements", "attestation", "dependencies"):  # a length limit or a pattern
            assert error["type"] == "string_unicode"
        else:
            assert _MESSAGE in error["msg"]
            assert f"U+{ord(char):04X}" in error["msg"]

    def test_health_check_parameter_names(self) -> None:
        data = copy.deepcopy(_MANIFESTS["linux-fpgamgr"])
        data["post_load"]["health_check"]["params"] = {"u\u202erl": "x"}
        with pytest.raises(ValidationError, match=_MESSAGE):
            parse_platform_manifest(yaml.safe_dump(data))
        parse_platform_manifest(yaml.safe_dump(data), published=True)

    @pytest.mark.parametrize("text", _LEGITIMATE, ids=_ids)
    def test_accepts_legitimate_text(self, text: str) -> None:
        data = copy.deepcopy(_MANIFESTS["pynq"])
        data["interfaces"][0].update(name=text, description=text)
        data["tool_requirements"][0]["note"] = text
        manifest = parse_platform_manifest(yaml.safe_dump(data))
        assert manifest.interfaces[0].name == manifest.interfaces[0].description == text
        assert manifest.tool_requirements[0].note == text

    def test_refuses_a_joiner_in_the_log_url(self) -> None:
        content = _with("pynq", ("attestation", "transparency_log_url"), "\u200d")
        with pytest.raises(ValidationError, match=_MESSAGE):
            parse_platform_manifest(content)

    def test_the_license_check_response_is_not_checked(self) -> None:
        """It shares ToolRequirement with the manifest, and reads what was published before."""
        requirement = {"tool": "vivado", "min_version": "2024\x9b", "edition": "a\u202eb", "note": "a\x1bb"}
        response = LicenseCheckResponse.model_validate(
            {"design": "ns/blink", "version": "1.0.0", "tool_requirements": [requirement]}
        )
        assert response.tool_requirements[0].note == "a\x1bb"


# ---------------------------------------------------------------------------
# API requests
# ---------------------------------------------------------------------------

_Field = tuple[type[BaseModel], str, dict[str, Any]]

_VERSIONS = {"versions": ["1.0.0"]}
_LINE_FIELDS: list[_Field] = [
    (requests.NamespaceCreateRequest, "display_name", {"name": "ns"}),
    (requests.NamespaceUpdateRequest, "display_name", {}),
    (requests.ApiKeyCreateRequest, "name", {"scopes": ["read"]}),
    (requests.ApiKeyUpdateRequest, "name", {}),
    (requests.ArtifactUploadItem, "filename", {"sha256": "a" * 64, "size": 1}),
]
_PROSE_FIELDS: list[_Field] = [
    (requests.NamespaceCreateRequest, "description", {"name": "ns", "display_name": "NS"}),
    (requests.NamespaceUpdateRequest, "description", {}),
    (requests.YankRequest, "reason", {}),
    (requests.BatchYankRequest, "reason", _VERSIONS),
    (requests.SuspendRequest, "reason", {}),
    (requests.DeprecateRequest, "deprecation_message", {}),
    (requests.BatchDeprecateRequest, "deprecation_message", _VERSIONS),
]
_DOCUMENT_FIELDS: list[_Field] = [
    (requests.DesignReadmeUpdateRequest, "readme", {}),
    (requests.PlaygroundCell, "source", {"kind": "code"}),
    (requests.PlaygroundCell, "source", {"kind": "markdown"}),
]
_ALL_FIELDS = [*_LINE_FIELDS, *_PROSE_FIELDS, *_DOCUMENT_FIELDS]


class TestRequests:
    @pytest.mark.parametrize("char", _ALWAYS_REFUSED, ids=_ids)
    @pytest.mark.parametrize(("model", "field", "base"), _ALL_FIELDS)
    def test_refuses(self, model: type[BaseModel], field: str, base: dict[str, Any], char: str) -> None:
        with pytest.raises(ValidationError) as exc:
            model.model_validate({**base, field: f"a{char}b"})
        assert exc.value.errors()[0]["loc"] == (field,)

    @pytest.mark.parametrize("char", _SURROGATES, ids=_ids)
    @pytest.mark.parametrize(("model", "field", "base"), _ALL_FIELDS)
    def test_refuses_a_lone_surrogate(
        self, model: type[BaseModel], field: str, base: dict[str, Any], char: str
    ) -> None:
        with pytest.raises(ValidationError) as exc:
            model.model_validate({**base, field: f"a{char}"})
        assert exc.value.errors()[0]["loc"] == (field,)
        if (model, field, base) in _DOCUMENT_FIELDS:
            assert f"U+{ord(char):04X}" in str(exc.value)

    @pytest.mark.parametrize("char", ["\n", "\t"], ids=_ids)
    @pytest.mark.parametrize(("model", "field", "base"), _LINE_FIELDS)
    def test_one_line_fields_refuse_newlines_and_tabs(
        self, model: type[BaseModel], field: str, base: dict[str, Any], char: str
    ) -> None:
        with pytest.raises(ValidationError, match=_MESSAGE):
            model.model_validate({**base, field: f"a{char}b"})

    @pytest.mark.parametrize(("model", "field", "base"), [*_PROSE_FIELDS, *_DOCUMENT_FIELDS])
    def test_prose_accepts_newlines_and_tabs(self, model: type[BaseModel], field: str, base: dict[str, Any]) -> None:
        text = "first\n\tsecond"
        assert getattr(model.model_validate({**base, field: text}), field) == text

    @pytest.mark.parametrize(("model", "field", "base"), _PROSE_FIELDS)
    def test_prose_refuses_crlf(self, model: type[BaseModel], field: str, base: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match=_MESSAGE):
            model.model_validate({**base, field: "a\r\nb"})

    @pytest.mark.parametrize(("model", "field", "base"), _DOCUMENT_FIELDS)
    def test_documents_accept_crlf_unchanged(self, model: type[BaseModel], field: str, base: dict[str, Any]) -> None:
        assert getattr(model.model_validate({**base, field: "a\r\nb\r\n"}), field) == "a\r\nb\r\n"
        for text in ("a\r\r\nb", "a\n\rb", "a\r"):
            with pytest.raises(ValidationError, match=_MESSAGE):
                model.model_validate({**base, field: text})

    @pytest.mark.parametrize(("model", "field", "base"), [f for f in _ALL_FIELDS if f[1] != "readme"])
    def test_other_fields_refuse_a_leading_bom(self, model: type[BaseModel], field: str, base: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match=r"U\+FEFF"):
            model.model_validate({**base, field: "\ufeffa"})

    @pytest.mark.parametrize(("text", "stripped"), [("\ufeff# Title\n", "# Title\n"), ("\ufeff", "")])
    def test_a_readme_loses_a_single_leading_bom(self, text: str, stripped: str) -> None:
        assert requests.DesignReadmeUpdateRequest(readme=text).readme == stripped

    @pytest.mark.parametrize("text", ["\ufeff\ufeff# Title\n", "# Ti\ufefftle\n", "\ufeff# Title\n\ufeff"], ids=_ids)
    def test_a_readme_refuses_any_other_bom(self, text: str) -> None:
        with pytest.raises(ValidationError, match=r"U\+FEFF"):
            requests.DesignReadmeUpdateRequest(readme=text)

    @pytest.mark.parametrize("value", [1, None, b"# Title\n", ["# Title\n"]], ids=repr)
    def test_a_readme_must_be_a_string(self, value: object) -> None:
        with pytest.raises(ValidationError) as exc:
            requests.DesignReadmeUpdateRequest.model_validate({"readme": value})
        assert exc.value.errors()[0]["loc"] == ("readme",)

    def test_the_readme_schema_is_a_plain_string(self) -> None:
        schema = requests.DesignReadmeUpdateRequest.model_json_schema()
        assert schema["properties"]["readme"] == {"title": "Readme", "type": "string"}

    @pytest.mark.parametrize("text", _LEGITIMATE, ids=_ids)
    @pytest.mark.parametrize(("model", "field", "base"), _ALL_FIELDS)
    def test_accepts_legitimate_text(self, model: type[BaseModel], field: str, base: dict[str, Any], text: str) -> None:
        assert getattr(model.model_validate({**base, field: text}), field) == text


# ---------------------------------------------------------------------------
# Declarative UI (.fgui.json)
# ---------------------------------------------------------------------------

_UI_DOCUMENT: dict[str, Any] = {
    "format": "fabricgate-ui/v1",
    "title": "Blink demo",
    "description": "Control panel for the blink design",
    "layout": "grid",
    "panels": [
        {
            "id": "main",
            "title": "Main panel",
            "description": "Primary registers",
            "widgets": [
                {
                    "type": "numeric_display",
                    "id": "w_num",
                    "label": "Voltage",
                    "target": "adc.ch0",
                    "description": "Supply voltage",
                    "scale": 0.01,
                    "offset": 0.5,
                    "unit": "V",
                    "format": "fixed",
                    "digits": 2,
                    "poll_ms": 500,
                },
                {
                    "type": "led",
                    "id": "w_led",
                    "label": "Ready",
                    "target": "gpio.status.ready",
                    "description": "Status LED",
                    "color": "amber",
                    "active_low": True,
                    "poll_ms": 250,
                },
                {
                    "type": "toggle",
                    "id": "w_tog",
                    "label": "Enable",
                    "target": "gpio.ctrl.en",
                    "description": "Enable output",
                    "active_low": True,
                },
                {
                    "type": "slider",
                    "id": "w_sld",
                    "label": "Duty",
                    "target": "pwm.duty",
                    "description": "PWM duty cycle",
                    "scale": 0.5,
                    "offset": 1.0,
                    "unit": "%",
                    "min": 0.0,
                    "max": 100.0,
                    "step": 0.5,
                    "live": True,
                },
                {
                    "type": "number_input",
                    "id": "w_inp",
                    "label": "Threshold",
                    "target": "cmp.thresh",
                    "description": "Trigger threshold",
                    "scale": 1.0,
                    "offset": 0.0,
                    "unit": "mV",
                    "min": 0.0,
                    "max": 3300.0,
                    "radix": "dec",
                },
                {
                    "type": "select",
                    "id": "w_sel",
                    "label": "Mode",
                    "target": "gpio.ctrl.mode",
                    "description": "Operating mode",
                    "options": [{"label": "Normal", "value": 0}, {"label": "Burst", "value": 1}],
                },
                {
                    "type": "button",
                    "id": "w_btn",
                    "label": "Reset",
                    "target": "gpio.cmd.reset",
                    "description": "Pulse reset line",
                    "action": "pulse",
                    "value": 1,
                    "release_value": 0,
                    "pulse_ms": 200,
                },
            ],
        }
    ],
}

_UI_CONSTRAINED_KEYS = {"format", "layout", "id", "type", "target", "color", "radix", "action"}
_UI_ALL_STRINGS = list(_strings(_UI_DOCUMENT))
_UI_FREE_TEXT = [path for path in _UI_ALL_STRINGS if path[-1] not in _UI_CONSTRAINED_KEYS]
_UI_PROSE_PATHS = {path for path in _UI_FREE_TEXT if path[-1] == "description"}
# One representative path for each free-text field kind (document, panel, widget, scaled unit, select option).
_UI_REPRESENTATIVE_FREE_TEXT: list[_Path] = [
    ("title",),
    ("description",),
    ("panels", 0, "title"),
    ("panels", 0, "description"),
    ("panels", 0, "widgets", 0, "label"),
    ("panels", 0, "widgets", 0, "description"),
    ("panels", 0, "widgets", 0, "unit"),
    ("panels", 0, "widgets", 5, "options", 0, "label"),
]


def _ui_with(path: _Path, char: str) -> bytes:
    """The UI document as UTF-8 JSON bytes, with *char* inserted into the string at *path*."""
    data = copy.deepcopy(_UI_DOCUMENT)
    parent = _get(data, path[:-1])
    text = parent[path[-1]]
    parent[path[-1]] = text[:1] + char + text[1:]
    return json.dumps(data, ensure_ascii=False).encode("utf-8")


class TestDeclarativeUi:
    def test_the_document_here_sets_every_field(self) -> None:
        """So that a field added later is covered by these tests, or fails here."""

        def unset(value: Any, path: str = "") -> Iterator[str]:
            if isinstance(value, BaseModel):
                for name in type(value).model_fields:
                    yield from unset(getattr(value, name), f"{path}.{name}")
            elif isinstance(value, list) and value:
                for item in value:
                    yield from unset(item, path)
            elif value is None or value == [] or value == {}:
                yield path

        assert list(unset(DeclarativeUi.model_validate(_UI_DOCUMENT))) == []

    @pytest.mark.parametrize("char", ["\x07", "\r", "\x1b", "\x9b", "\u200b", "\u202e", "\u2066", "\u2028"], ids=_ids)
    @pytest.mark.parametrize("path", _UI_ALL_STRINGS)
    def test_no_string_accepts_a_spoofing_character(self, path: _Path, char: str) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_declarative_ui_bytes(_ui_with(path, char))
        if path in _UI_FREE_TEXT:
            msg = exc.value.errors()[0]["msg"]
            assert _MESSAGE in msg
            assert f"(U+{ord(char):04X})" in msg
            assert msg.isprintable()

    @pytest.mark.parametrize("char", _ALWAYS_REFUSED, ids=_ids)
    @pytest.mark.parametrize("path", _UI_REPRESENTATIVE_FREE_TEXT)
    def test_refuses_every_control_bidi_and_invisible_char(self, path: _Path, char: str) -> None:
        with pytest.raises(ValidationError) as exc:
            parse_declarative_ui_bytes(_ui_with(path, char))
        msg = exc.value.errors()[0]["msg"]
        assert _MESSAGE in msg
        assert f"(U+{ord(char):04X})" in msg
        assert msg.isprintable()

    @pytest.mark.parametrize("char", ["\n", "\t"], ids=_ids)
    @pytest.mark.parametrize("path", _UI_FREE_TEXT)
    def test_newlines_and_tabs_only_in_descriptions(self, path: _Path, char: str) -> None:
        raw = _ui_with(path, char)
        if path in _UI_PROSE_PATHS:
            doc = parse_declarative_ui_bytes(raw)
            assert char in _get(doc.model_dump(), path)
        else:
            with pytest.raises(ValidationError, match=_MESSAGE) as exc:
                parse_declarative_ui_bytes(raw)
            assert f"(U+{ord(char):04X})" in exc.value.errors()[0]["msg"]

    @pytest.mark.parametrize("text", ["line1\rline2", "line1\r\nline2"], ids=["cr", "crlf"])
    @pytest.mark.parametrize("path", sorted(_UI_PROSE_PATHS))
    def test_descriptions_refuse_carriage_return(self, path: _Path, text: str) -> None:
        data = copy.deepcopy(_UI_DOCUMENT)
        _get(data, path[:-1])[path[-1]] = text
        with pytest.raises(ValidationError, match=_MESSAGE) as exc:
            parse_declarative_ui_bytes(json.dumps(data).encode("utf-8"))
        assert "(U+000D)" in exc.value.errors()[0]["msg"]

    @pytest.mark.parametrize("char", ["\x07", "\x1b", "\r", "\u200b", "\u202e", "\ufeff", "\n", "\t"], ids=_ids)
    @pytest.mark.parametrize("path", _UI_FREE_TEXT)
    def test_a_published_document_is_still_read(self, path: _Path, char: str) -> None:
        doc = parse_declarative_ui_bytes(_ui_with(path, char), published=True)
        assert char in _get(doc.model_dump(), path)

    @pytest.mark.parametrize("escape", [r"\ud83d", r"\udc00"])
    @pytest.mark.parametrize("path", _UI_REPRESENTATIVE_FREE_TEXT)
    def test_refuses_a_lone_surrogate(self, path: _Path, escape: str) -> None:
        """A JSON escape can write a lone surrogate; pydantic rejects it before encoding."""
        data = copy.deepcopy(_UI_DOCUMENT)
        _get(data, path[:-1])[path[-1]] = "SENTINEL"
        raw = json.dumps(data).replace("SENTINEL", f"a{escape}").encode("utf-8")
        with pytest.raises(ValidationError) as exc:
            parse_declarative_ui_bytes(raw)
        (error,) = exc.value.errors()
        assert error["loc"][-1] == path[-1]
        assert error["type"] == "string_unicode"

    @pytest.mark.parametrize("text", _LEGITIMATE, ids=_ids)
    def test_accepts_legitimate_text(self, text: str) -> None:
        unit = text[:24]
        data = copy.deepcopy(_UI_DOCUMENT)
        data["title"] = text
        data["description"] = text
        data["panels"][0]["title"] = text
        data["panels"][0]["description"] = text
        data["panels"][0]["widgets"][0]["label"] = text
        data["panels"][0]["widgets"][0]["description"] = text
        data["panels"][0]["widgets"][0]["unit"] = unit
        data["panels"][0]["widgets"][5]["options"][0]["label"] = text
        doc = parse_declarative_ui_bytes(json.dumps(data, ensure_ascii=False).encode("utf-8"))
        assert doc.title == text
        assert doc.description == text
        assert doc.panels[0].title == text
        assert doc.panels[0].description == text
        first_widget = doc.panels[0].widgets[0]
        assert isinstance(first_widget, NumericDisplayWidget)
        assert first_widget.label == text
        assert first_widget.description == text
        assert first_widget.unit == unit
        select_widget = doc.panels[0].widgets[5]
        assert isinstance(select_widget, SelectWidget)
        assert select_widget.options[0].label == text

    def test_leading_file_bom_is_allowed_but_bom_in_text_is_refused(self) -> None:
        raw = json.dumps(_UI_DOCUMENT).encode("utf-8")
        assert parse_declarative_ui_bytes(b"\xef\xbb\xbf" + raw) == parse_declarative_ui_bytes(raw)
        with pytest.raises(ValidationError, match=r"U\+FEFF"):
            parse_declarative_ui_bytes(_ui_with(("title",), "\ufeff"))

    @pytest.mark.parametrize(
        ("path", "value", "expected_type"),
        [
            (("title",), "a" * 121, "string_too_long"),
            (("description",), "a" * 501, "string_too_long"),
            (("panels", 0, "title"), "", "string_too_short"),
            (("panels", 0, "title"), "a" * 121, "string_too_long"),
            (("panels", 0, "description"), "a" * 501, "string_too_long"),
            (("panels", 0, "widgets", 0, "label"), "", "string_too_short"),
            (("panels", 0, "widgets", 0, "label"), "a" * 81, "string_too_long"),
            (("panels", 0, "widgets", 0, "description"), "a" * 201, "string_too_long"),
            (("panels", 0, "widgets", 0, "unit"), "a" * 25, "string_too_long"),
            (("panels", 0, "widgets", 5, "options", 0, "label"), "", "string_too_short"),
            (("panels", 0, "widgets", 5, "options", 0, "label"), "a" * 81, "string_too_long"),
        ],
    )
    def test_length_limits_keep_their_error_types(self, path: _Path, value: str, expected_type: str) -> None:
        data = copy.deepcopy(_UI_DOCUMENT)
        _get(data, path[:-1])[path[-1]] = value
        with pytest.raises(ValidationError) as exc:
            DeclarativeUi.model_validate(data)
        assert exc.value.errors()[0]["type"] == expected_type
