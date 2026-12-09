"""Board resolution and YAML stubs for the fabricgate build command, without prompts or output."""

from __future__ import annotations

import yaml

from fabricgate.models.board_db import BoardDb
from fabricgate.models.platform_manifest import Interface
from fabricgate.sdk.hwh_parser import HwhInfo, ParsedInterface

# Artifact file names the manifest stub declares, next to manifest.yaml.
BITSTREAM_FILE = "design.bit"
HWH_FILE = "design.hwh"
# Of the runtimes build offers, only pynq's manifest has an hwh artifact.
HWH_RUNTIME = "pynq"


def resolve_board_id(
    hwh_info: HwhInfo,
    db: BoardDb,
) -> tuple[str, str | None]:
    """Return ``(board_id, device_family)`` from *hwh_info* and *db*.

    Resolution order:
    1. BOARDPART lookup in Board DB.
    2. Virtual board based on *design_portability*.
    """
    if hwh_info.boardpart:
        entry = db.lookup_by_boardpart(hwh_info.boardpart)
        if entry:
            return entry.board_id, entry.device_family

    portability = hwh_info.design_portability
    df = hwh_info.device_family
    pkg = hwh_info.package

    if portability == "board-specific" and df and pkg:
        return f"custom-{df}-{pkg}", df
    if portability == "board-specific" and df:
        return f"custom-{df}", df
    # axi-only or io-constrained
    if df:
        return f"generic-{df}", df
    return "generic-unknown", None


def interfaces_to_manifest(parsed: list[ParsedInterface]) -> list[Interface]:
    """Convert parsed HWH interfaces to manifest :class:`Interface` objects."""
    result: list[Interface] = []
    for p in parsed:
        iface_type = "axi-lite"
        if p.protocol:
            proto = p.protocol.lower()
            if "stream" in proto:
                iface_type = "axi-stream"
            elif "lite" in proto:
                iface_type = "axi-lite"
            elif "axi4" in proto:
                iface_type = "axi"
        elif "stream" in p.vlnv.lower() or "axis_rtl" in p.vlnv.lower():
            iface_type = "axi-stream"
        result.append(
            Interface(
                name=p.name,
                type=iface_type,
                base=p.base_address,
            )
        )
    return result


def make_manifest_stub(
    *,
    runtime: str,
    board: str,
    device_family: str | None,
    design_ref: str,
    interfaces: list[Interface],
    design_portability: str | None,
    bitstream_file: str = BITSTREAM_FILE,
    npq_file: str | None = None,
    simulation_file: str | None = None,
    notebook_file: str | None = None,
    ui_file: str | None = None,
) -> str:
    """Return a YAML string for a platform manifest stub.

    Artifact hashes are placeholder values; ``fabricgate push`` replaces them
    with the hashes of the files it uploads.
    """
    placeholder = "a" * 64
    artifacts = {"bitstream": {"file": bitstream_file, "sha256": placeholder}}
    if runtime == HWH_RUNTIME:
        artifacts["hwh"] = {"file": HWH_FILE, "sha256": placeholder}
    if npq_file is not None:
        artifacts["metadata"] = {"file": npq_file, "sha256": placeholder}
    data: dict[str, object] = {
        "schema": "fabricgate-platform/v1",
        "runtime": runtime,
        "board": board,
        "design_ref": design_ref,
        "artifacts": artifacts,
    }
    if simulation_file is not None:
        # At the top level, beside artifacts (platform-manifest-schema.md §5.2).
        data["simulation"] = {"file": simulation_file, "sha256": placeholder}
    if notebook_file is not None:
        # At the top level, beside artifacts (platform-manifest-schema.md §5.2).
        data["notebook"] = {"file": notebook_file, "sha256": placeholder}
    if ui_file is not None:
        # At the top level, beside artifacts (platform-manifest-schema.md §5.2).
        data["ui"] = {"file": ui_file, "sha256": placeholder}
    if device_family:
        data["device_family"] = device_family
    if design_portability:
        data["design_portability"] = design_portability
    if interfaces:
        data["interfaces"] = [
            {k: v for k, v in {"name": i.name, "type": i.type, "base": i.base}.items() if v is not None}
            for i in interfaces
        ]
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)


def make_index_stub(
    *,
    design_name: str,
    version: str,
    summary: str | None,
    tags: list[str],
    platform_id: str,
) -> str:
    """Return a YAML string for a design index stub."""
    placeholder = "sha256:" + "a" * 64
    data: dict[str, object] = {
        "schema": "fabricgate-index/v1",
        "name": design_name,
        "version": version,
        "platforms": [{"platform": platform_id, "digest": placeholder}],
    }
    if summary:
        data["summary"] = summary
    if tags:
        data["tags"] = tags
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
