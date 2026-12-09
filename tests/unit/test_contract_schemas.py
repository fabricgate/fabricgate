"""Conformance tests for the published wire-format JSON Schemas.

Guards that each schema is a valid draft-2020-12 document and faithfully
accepts real fixtures / rejects corrupted ones — so a new-language SDK can
trust the published schema for validation.
"""

from __future__ import annotations

import importlib.resources
import json
import re
from pathlib import Path
from typing import Any

import pytest
import yaml
from jsonschema import Draft202012Validator

SCHEMAS_DIR = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "schemas"
SPECS_DIR = Path(__file__).resolve().parents[2] / "docs" / "specs"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"


def _schema(name: str) -> dict[str, Any]:
    return json.loads((SCHEMAS_DIR / name).read_text(encoding="utf-8"))


def _yaml(path: Path) -> Any:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _bundled_board_db() -> Any:
    ref = importlib.resources.files("fabricgate.data") / "board-db" / "official.yaml"
    return yaml.safe_load(ref.read_text(encoding="utf-8"))


# --- schema validity ------------------------------------------------------


def test_all_schemas_are_valid_draft_2020_12() -> None:
    for name in (
        "design-index.schema.json",
        "platform-manifest.schema.json",
        "board-db.schema.json",
    ):
        Draft202012Validator.check_schema(_schema(name))


# --- good fixtures are accepted ------------------------------------------


def test_design_index_accepts_sample() -> None:
    Draft202012Validator(_schema("design-index.schema.json")).validate(_yaml(FIXTURES / "sample_index.yaml"))


def test_platform_manifest_accepts_sample() -> None:
    Draft202012Validator(_schema("platform-manifest.schema.json")).validate(_yaml(FIXTURES / "sample_manifest.yaml"))


def test_platform_manifest_accepts_programmer_runtime() -> None:
    data = {
        "runtime": "programmer",
        "board": "tang-nano-4k",
        "design_ref": "fabricgate/blink:1.0.0",
        "artifacts": {"bitstream": {"file": "blink.fs", "sha256": "ab" * 32}},
    }
    Draft202012Validator(_schema("platform-manifest.schema.json")).validate(data)


def test_design_index_accepts_hello_seed() -> None:
    """fabricgate/hello seed manifest passes the published wire schema (spec 2026-07-03 §5)."""
    Draft202012Validator(_schema("design-index.schema.json")).validate(_yaml(FIXTURES / "hello_design_index.yaml"))


def test_platform_manifest_accepts_hello_seed() -> None:
    """fabricgate/hello seed platform manifest passes the published wire schema (spec 2026-07-03 §5)."""
    Draft202012Validator(_schema("platform-manifest.schema.json")).validate(
        _yaml(FIXTURES / "hello_platform_manifest.yaml")
    )


def test_design_index_accepts_reference_shell_pair() -> None:
    """reference shell pair indexes pass the published wire schema (spec 2026-07-03 reference-shell §1/§8)."""
    validator = Draft202012Validator(_schema("design-index.schema.json"))
    validator.validate(_yaml(FIXTURES / "pynq_z2_shell_design_index.yaml"))
    validator.validate(_yaml(FIXTURES / "demo_adder_design_index.yaml"))


def test_platform_manifest_accepts_reference_shell_pair() -> None:
    """reference shell pair manifests (shell + partial with ADR-009 pin) pass the published wire schema."""
    validator = Draft202012Validator(_schema("platform-manifest.schema.json"))
    validator.validate(_yaml(FIXTURES / "pynq_z2_shell_platform_manifest.yaml"))
    validator.validate(_yaml(FIXTURES / "demo_adder_platform_manifest.yaml"))


def test_board_db_accepts_bundled_official() -> None:
    Draft202012Validator(_schema("board-db.schema.json")).validate(_bundled_board_db())


@pytest.mark.parametrize(
    ("board_id", "boardpart", "device", "device_family"),
    [
        ("zcu104", "xilinx.com:zcu104:part0:1.1", "xczu7ev-ffvc1156-2-e", "xczu7ev"),
        ("pynq-z2", "tul.com.tw:pynq-z2:part0:1.0", "xc7z020clg400-1", "xc7z020"),
        ("pynq-z1", "www.digilentinc.com:pynq-z1:part0:1.0", "xc7z020clg400-1", "xc7z020"),
        ("zcu111", "xilinx.com:zcu111:part0:1.4", "xczu28dr-ffvg1517-2-e", "xczu28dr"),
        ("rfsoc2x2", "xilinx.com:rfsoc2x2:part0:1.1", "xczu28dr-ffvg1517-2-e", "xczu28dr"),
        ("rfsoc4x2", "realdigital.org:rfsoc4x2:part0:1.0", "xczu48dr-ffvg1517-2-e", "xczu48dr"),
        ("ultra96-v2", "avnet.com:ultra96v2:part0:1.2", "xczu3eg-sbva484-1-i", "xczu3eg"),
        ("zcu208", "xilinx.com:zcu208:part0:2.0", "xczu48dr-fsvg1517-2-e", "xczu48dr"),
        ("zcu216", "xilinx.com:zcu216:part0:2.0", "xczu49dr-ffvf1760-2-e", "xczu49dr"),
        ("kv260", "xilinx.com:kv260_som:part0:1.4", "xck26-sfvc784-2LV-c", "xck26"),
        ("kr260", "xilinx.com:kr260_som:part0:1.1", "xck26-sfvc784-2LV-c", "xck26"),
        ("pynq-zu", "tul.com.tw:pynqzu:part0:1.1", "xczu5eg-sfvc784-1-e", "xczu5eg"),
        ("zcu102", "xilinx.com:zcu102:part0:3.4", "xczu9eg-ffvb1156-2-e", "xczu9eg"),
        ("zcu106", "xilinx.com:zcu106:part0:2.6", "xczu7ev-ffvc1156-2-e", "xczu7ev"),
    ],
)
def test_bundled_official_pynq_boards_resolve_both_ways(
    board_id: str, boardpart: str, device: str, device_family: str
) -> None:
    """Every PYNQ board ships with a unique boardpart so `.hwh` reverse lookup and
    `pull --platform {board_id}/pynq` agree on the same entry."""
    from fabricgate.models.board_db import BoardDb, BoardDbFile

    db = BoardDb(BoardDbFile.model_validate(_bundled_board_db()).boards)  # raises on duplicate boardpart
    entry = db.lookup(board_id)
    assert entry is not None
    assert entry.pynq_supported is True
    assert entry.device == device
    assert entry.device_family == device_family
    assert db.lookup_by_boardpart(boardpart) is entry


@pytest.mark.parametrize(
    ("board_id", "vendor", "device", "device_family"),
    [
        ("tangnano9k", "sipeed", "GW1NR-LV9QN88PC6/I5", "gw1n-9c"),
        ("tangnano4k", "sipeed", "GW1NSR-LV4CQN48PC6/I5", "gw1ns-4"),
        ("tangnano20k", "sipeed", "GW2AR-LV18QN88C8/I7", "gw2a-18c"),
        ("tangmega138kpro", "sipeed", "GW5AST-LV138FPG676AC1/I0", "gw5ast-138c"),
        ("shrike-lite", "vicharak", "SLG47910V", "slg47910"),
        ("ebaz4205", "ebang", "xc7z010clg400-1", "xc7z010"),
        ("te0802-2cg", "trenz", "xczu2cg-sbva484-1-e", "xczu2cg"),
    ],
)
def test_bundled_official_community_and_open_toolchain_boards(
    board_id: str, vendor: str, device: str, device_family: str
) -> None:
    """Bundled Gowin Tang, Renesas ForgeFPGA, and low-cost Zynq boards resolve cleanly by board_id."""
    from fabricgate.models.board_db import BoardDb, BoardDbFile

    db = BoardDb(BoardDbFile.model_validate(_bundled_board_db()).boards)
    entry = db.lookup(board_id)
    assert entry is not None
    assert entry.vendor == vendor
    assert entry.device == device
    assert entry.device_family == device_family
    assert entry.pynq_supported is False
    assert entry.virtual is False


def _spec_example_manifests() -> list[Any]:
    """Return each complete example manifest in platform-manifest-schema.md, with its line as the id.

    Schema outlines (with ``<placeholder>`` values) and fragments (no ``design_ref`` /
    ``artifacts``) are skipped.
    """
    text = (SPECS_DIR / "platform-manifest-schema.md").read_text(encoding="utf-8")
    examples = []
    for match in re.finditer(r"```yaml\n(.*?)```", text, re.S):
        block = match.group(1)
        if "design_ref:" in block and "artifacts:" in block and not re.search(r"<[a-z_-]+>", block):
            examples.append(pytest.param(block, id=f"line-{text.count(chr(10), 0, match.start()) + 1}"))
    return examples


@pytest.mark.parametrize("block", _spec_example_manifests())
def test_platform_manifest_spec_examples_validate(block: str) -> None:
    """A manifest copied from the spec's examples passes the same validation as push."""
    from fabricgate.models.platform_manifest import parse_platform_manifest

    parse_platform_manifest(block)


def test_platform_manifest_spec_examples_found() -> None:
    """Guards the test above: pytest would skip it, not fail, if no example matched."""
    assert _spec_example_manifests()


# --- corrupted fixtures are rejected -------------------------------------


def test_design_index_rejects_bad_version() -> None:
    data = _yaml(FIXTURES / "sample_index.yaml")
    data["version"] = "not-semver"
    errors = list(Draft202012Validator(_schema("design-index.schema.json")).iter_errors(data))
    assert errors


def test_platform_manifest_rejects_unknown_runtime() -> None:
    data = _yaml(FIXTURES / "sample_manifest.yaml")
    data["runtime"] = "no-such-runtime"
    errors = list(Draft202012Validator(_schema("platform-manifest.schema.json")).iter_errors(data))
    assert errors


@pytest.mark.parametrize("family", ["XCZU7EV", "xczu_7ev", "xczu7ev-", ""])
def test_platform_manifest_rejects_a_device_family_that_is_not_in_board_id_form(family: str) -> None:
    data = _yaml(FIXTURES / "sample_manifest.yaml")
    data["device_family"] = family
    errors = list(Draft202012Validator(_schema("platform-manifest.schema.json")).iter_errors(data))
    assert errors


def test_bundled_board_db_families_are_valid_manifest_families() -> None:
    """build copies these into manifests, and generic-{device_family} must stay a board ID (#243)."""
    validator = Draft202012Validator(_schema("platform-manifest.schema.json"))
    data = _yaml(FIXTURES / "sample_manifest.yaml")
    for board in _bundled_board_db()["boards"]:
        assert not list(validator.iter_errors({**data, "device_family": board["device_family"]})), board["board_id"]


def test_board_db_rejects_bad_board_id() -> None:
    data = _bundled_board_db()
    data["boards"][0]["board_id"] = "Bad_ID"  # uppercase/underscore violate the pattern
    errors = list(Draft202012Validator(_schema("board-db.schema.json")).iter_errors(data))
    assert errors


@pytest.mark.parametrize("family", ["XCZU7EV", "xczu_7ev", "xczu7ev-", ""])
def test_board_db_rejects_a_device_family_that_is_not_in_board_id_form(family: str) -> None:
    """#257: the same form as a Platform Manifest's device_family (#243)."""
    data = _bundled_board_db()
    data["boards"][0]["device_family"] = family
    errors = list(Draft202012Validator(_schema("board-db.schema.json")).iter_errors(data))
    assert errors


@pytest.mark.parametrize("field", ["repository", "docs"])
def test_design_index_link_pattern_matches_the_model(field: str) -> None:
    """#328: the schema's pattern is the model's, whitespace spelled out so pydantic and JavaScript agree."""
    from fabricgate.models.design_index import DesignIndex

    model_pattern = DesignIndex.model_fields[field].metadata
    schema = _schema("design-index.schema.json")["properties"][field]["anyOf"][0]
    assert [m.pattern for m in model_pattern if getattr(m, "pattern", None)] == [schema["pattern"]]
    assert "\\s" not in schema["pattern"]
    validator = Draft202012Validator(_schema("design-index.schema.json"))
    good = _yaml(FIXTURES / "sample_index.yaml")
    for url in ("https://example.com/a\ufeffb", "https://example.com/a\x85b"):
        assert not validator.is_valid({**good, field: url})
