"""Unit tests for HWH parser and fabricgate build command."""

from __future__ import annotations

import hashlib
import json
import os
import sys
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner, Result

from fabricgate.cli.commands.build import build_cmd
from fabricgate.client.publisher import MAX_NPQ_BYTES, collect_artifacts, load_design_index
from fabricgate.models.board_db import BoardDb, BoardEntry
from fabricgate.sdk.build import interfaces_to_manifest, make_index_stub, make_manifest_stub, resolve_board_id
from fabricgate.sdk.hwh_parser import (
    HwhInfo,
    HwhParseError,
    ParsedInterface,
    _extract_device_family_and_package,
    find_hwh_files,
    parse_hwh,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_hwh(
    boardpart: str = "xilinx.com:zcu104:part0:1.1",
    part: str = "xczu7ev-ffvc1156-2-e",
    interfaces: str = "",
) -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f'<MODULE VLNV="xilinx.com:design:wrapper:1.0" MODTYPE="DESIGN"'
        f' BOARDPART="{boardpart}" PART="{part}">'
        f"<EXTERNALINTERFACES>{interfaces.strip()}</EXTERNALINTERFACES>"
        "</MODULE>"
    )


_AXI_LITE_IFACE = (
    '<EXTERNALINTERFACE VLNV="xilinx.com:interface:aximm_rtl:1.0" NAME="S_AXI_0">'
    "<PARAMETERS>"
    '<PARAMETER NAME="PROTOCOL" VALUE="AXI4Lite"/>'
    "</PARAMETERS>"
    "<ADDRESSRANGES>"
    '<RANGE BASEADDRESS="0x41200000" HIGHADDRESS="0x4120FFFF"/>'
    "</ADDRESSRANGES>"
    "</EXTERNALINTERFACE>"
)

_AXI_STREAM_IFACE = (
    '<EXTERNALINTERFACE VLNV="xilinx.com:interface:axis_rtl:1.0" NAME="M_AXIS_0">'
    "<PARAMETERS>"
    '<PARAMETER NAME="PROTOCOL" VALUE="AXI4Stream"/>'
    "</PARAMETERS>"
    "</EXTERNALINTERFACE>"
)

_MIPI_IFACE = '<EXTERNALINTERFACE VLNV="xilinx.com:interface:mipi_csi2_rtl:1.0" NAME="MIPI_CSI_0"/>'


# ---------------------------------------------------------------------------
# hwh_parser tests
# ---------------------------------------------------------------------------


class TestExtractDeviceFamilyAndPackage:
    def test_full_part(self) -> None:
        df, pkg = _extract_device_family_and_package("xczu7ev-ffvc1156-2-e")
        assert df == "xczu7ev"
        assert pkg == "ffvc1156"

    def test_simple_part(self) -> None:
        df, pkg = _extract_device_family_and_package("xc7z020-clg400-1")
        assert df == "xc7z020"
        assert pkg == "clg400"

    def test_single_segment(self) -> None:
        df, pkg = _extract_device_family_and_package("ice40up5k")
        assert df == "ice40up5k"
        assert pkg is None

    def test_preserves_lowercase(self) -> None:
        df, _ = _extract_device_family_and_package("XCZU7EV-ffvc1156-2-e")
        assert df == "xczu7ev"

    @pytest.mark.parametrize(
        ("part", "expected"),
        [
            ("xc7z020clg400-1", ("xc7z020", "clg400")),
            ("xc7z010clg225-1", ("xc7z010", "clg225")),
            ("xc7a35ticsg324-1L", ("xc7a35ti", "csg324")),
            ("xc7a100tcsg324-1", ("xc7a100t", "csg324")),
            ("xc7k325tffg900-2", ("xc7k325t", "ffg900")),
            ("xc7s50csga324-1", ("xc7s50", "csga324")),
            ("xc7z007sclg225-1", ("xc7z007s", "clg225")),
            ("xc7z014sclg400-1", ("xc7z014s", "clg400")),
            ("xc7z030sbg485-1", ("xc7z030", "sbg485")),
            ("xc7vx485tffg1157-1", ("xc7vx485t", "ffg1157")),
            ("xc7z007s-clg225-1", ("xc7z007s", "clg225")),
        ],
    )
    def test_seven_series_part_without_dash_before_package(self, part: str, expected: tuple[str, str]) -> None:
        """#166: a 7-series root PART gives the same device / package as SYSTEMINFO's DEVICE / PACKAGE."""
        assert _extract_device_family_and_package(part) == expected


class TestParseHwh:
    def test_parses_boardpart_and_part(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text(_make_hwh())
        info = parse_hwh(hwh)
        assert info.boardpart == "xilinx.com:zcu104:part0:1.1"
        assert info.part == "xczu7ev-ffvc1156-2-e"
        assert info.device_family == "xczu7ev"
        assert info.package == "ffvc1156"

    def test_parses_axi_interface(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text(_make_hwh(interfaces=_AXI_LITE_IFACE))
        info = parse_hwh(hwh)
        assert len(info.interfaces) == 1
        iface = info.interfaces[0]
        assert iface.name == "S_AXI_0"
        assert iface.is_axi is True
        assert iface.is_board_specific is False
        assert iface.protocol == "AXI4Lite"
        assert iface.base_address == "0x41200000"

    def test_parses_mipi_interface(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text(_make_hwh(interfaces=_MIPI_IFACE))
        info = parse_hwh(hwh)
        assert len(info.interfaces) == 1
        assert info.interfaces[0].is_board_specific is True
        assert info.interfaces[0].is_axi is False

    def test_no_boardpart(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text('<?xml version="1.0"?><MODULE VLNV="x:y:z:1.0" PART="xczu7ev-ffvc1156-2-e"/>')
        info = parse_hwh(hwh)
        assert info.boardpart is None
        assert info.device_family == "xczu7ev"

    def test_parses_real_vivado_systeminfo(self, tmp_path: Path) -> None:
        # Shape of a real Vivado export: no root BOARDPART/PART, board and device under SYSTEMINFO.
        hwh = tmp_path / "design.hwh"
        hwh.write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<EDKSYSTEM EDWVERSION="1.2" TIMESTAMP="Thu Jan  1 00:00:00 2023" VIVADOVERSION="2022.1">'
            '<SYSTEMINFO ARCH="zynq" BOARD="tul.com.tw:pynq-z2:part0:1.0" DEVICE="7z020"'
            ' NAME="dma_axis_ip_example" PACKAGE="clg400" SPEEDGRADE="-1"/>'
            "</EDKSYSTEM>"
        )
        info = parse_hwh(hwh)
        assert info.boardpart == "tul.com.tw:pynq-z2:part0:1.0"
        assert info.part == "xc7z020clg400-1"
        assert info.device_family == "xc7z020"
        assert info.package == "clg400"

    def test_systeminfo_ultrascale_device_keeps_xc_prefix(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text(
            '<?xml version="1.0"?><EDKSYSTEM>'
            '<SYSTEMINFO ARCH="zynquplus" BOARD="xilinx.com:zcu104:part0:1.1" DEVICE="xczu7ev"'
            ' PACKAGE="ffvc1156" SPEEDGRADE="-2"/>'
            "</EDKSYSTEM>"
        )
        info = parse_hwh(hwh)
        assert info.boardpart == "xilinx.com:zcu104:part0:1.1"
        assert info.device_family == "xczu7ev"
        assert info.package == "ffvc1156"

    def test_neither_systeminfo_nor_root_attributes(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text('<?xml version="1.0"?><EDKSYSTEM VIVADOVERSION="2022.1"/>')
        info = parse_hwh(hwh)
        assert info.boardpart is None
        assert info.part is None
        assert info.device_family is None
        assert info.package is None

    def test_invalid_xml_raises(self, tmp_path: Path) -> None:
        hwh = tmp_path / "bad.hwh"
        hwh.write_text("<broken>")
        with pytest.raises(HwhParseError):
            parse_hwh(hwh)

    def test_no_external_interfaces(self, tmp_path: Path) -> None:
        hwh = tmp_path / "design.hwh"
        hwh.write_text(
            '<?xml version="1.0"?><MODULE VLNV="x:y:z:1.0" BOARDPART="a:b:c:1.0" PART="xczu7ev-ffvc1156-2-e"/>'
        )
        info = parse_hwh(hwh)
        assert info.interfaces == []

    def test_invalid_base_address_kept_as_raw(self, tmp_path: Path) -> None:
        """Cover hwh_parser.py L128-129: non-hex BASEADDRESS is kept as raw string."""
        iface_with_bad_addr = (
            '<EXTERNALINTERFACE VLNV="xilinx.com:interface:aximm_rtl:1.0" NAME="S_AXI_0">'
            "<PARAMETERS>"
            '<PARAMETER NAME="PROTOCOL" VALUE="AXI4Lite"/>'
            "</PARAMETERS>"
            "<ADDRESSRANGES>"
            '<RANGE BASEADDRESS="not_a_hex_value" HIGHADDRESS="0x4120FFFF"/>'
            "</ADDRESSRANGES>"
            "</EXTERNALINTERFACE>"
        )
        hwh = tmp_path / "design.hwh"
        hwh.write_text(_make_hwh(interfaces=iface_with_bad_addr))
        info = parse_hwh(hwh)
        assert len(info.interfaces) == 1
        assert info.interfaces[0].base_address == "not_a_hex_value"


class TestHwhInfoDesignPortability:
    def test_axi_only(self, tmp_path: Path) -> None:
        hwh = tmp_path / "d.hwh"
        hwh.write_text(_make_hwh(interfaces=_AXI_LITE_IFACE))
        info = parse_hwh(hwh)
        assert info.design_portability == "axi-only"

    def test_board_specific(self, tmp_path: Path) -> None:
        hwh = tmp_path / "d.hwh"
        hwh.write_text(_make_hwh(interfaces=_MIPI_IFACE + _AXI_LITE_IFACE))
        info = parse_hwh(hwh)
        assert info.design_portability == "board-specific"

    def test_no_interfaces_defaults_to_axi_only(self, tmp_path: Path) -> None:
        hwh = tmp_path / "d.hwh"
        hwh.write_text(_make_hwh())
        info = parse_hwh(hwh)
        assert info.design_portability == "axi-only"


class TestFindHwhFiles:
    def test_finds_hwh_recursively(self, tmp_path: Path) -> None:
        sub = tmp_path / "sub"
        sub.mkdir()
        (tmp_path / "top.hwh").touch()
        (sub / "nested.hwh").touch()
        (sub / "other.txt").touch()
        found = find_hwh_files(tmp_path)
        assert len(found) == 2
        assert all(f.suffix == ".hwh" for f in found)

    def test_empty_directory(self, tmp_path: Path) -> None:
        assert find_hwh_files(tmp_path) == []


# ---------------------------------------------------------------------------
# Board resolution tests
# ---------------------------------------------------------------------------


def _minimal_board_db(entries: list[BoardEntry]) -> BoardDb:
    """Build a BoardDb directly from a list of entries (bypassing file I/O)."""
    db = BoardDb.__new__(BoardDb)
    db._boards = entries  # type: ignore[attr-defined]
    return db


class TestResolveBoardId:
    def test_resolves_from_board_db(self) -> None:
        entry = BoardEntry(
            board_id="zcu104",
            display_name="Xilinx ZCU104",
            boardpart="xilinx.com:zcu104:part0:1.1",
            device_family="xczu7ev",
        )
        db = _minimal_board_db([entry])
        info = HwhInfo(
            boardpart="xilinx.com:zcu104:part0:1.1",
            part="xczu7ev-ffvc1156-2-e",
            device_family="xczu7ev",
            package="ffvc1156",
        )
        board_id, df = resolve_board_id(info, db)
        assert board_id == "zcu104"
        assert df == "xczu7ev"

    def test_generic_when_axi_only_and_not_in_db(self) -> None:
        db = _minimal_board_db([])
        info = HwhInfo(
            boardpart="unknown:vendor:part0:1.0",
            part="xczu7ev-ffvc1156-2-e",
            device_family="xczu7ev",
            package="ffvc1156",
        )
        board_id, df = resolve_board_id(info, db)
        assert board_id == "generic-xczu7ev"
        assert df == "xczu7ev"

    def test_custom_when_board_specific_and_not_in_db(self) -> None:
        db = _minimal_board_db([])
        info = HwhInfo(
            boardpart="unknown:vendor:part0:1.0",
            part="xczu7ev-ffvc1156-2-e",
            device_family="xczu7ev",
            package="ffvc1156",
            interfaces=[ParsedInterface(name="MIPI", vlnv="xilinx.com:interface:mipi_csi2_rtl:1.0")],
        )
        board_id, df = resolve_board_id(info, db)
        assert board_id == "custom-xczu7ev-ffvc1156"
        assert df == "xczu7ev"

    def test_custom_without_package_when_board_specific(self) -> None:
        db = _minimal_board_db([])
        info = HwhInfo(
            boardpart="unknown:vendor:part0:1.0",
            part=None,
            device_family="xczu7ev",
            package=None,
            interfaces=[ParsedInterface(name="MIPI", vlnv="xilinx.com:interface:mipi_csi2_rtl:1.0")],
        )
        board_id, df = resolve_board_id(info, db)
        assert board_id == "custom-xczu7ev"
        assert df == "xczu7ev"

    def test_no_boardpart_uses_virtual(self) -> None:
        db = _minimal_board_db([])
        info = HwhInfo(
            boardpart=None,
            part="xc7z020-clg400-1",
            device_family="xc7z020",
            package="clg400",
        )
        board_id, _ = resolve_board_id(info, db)
        assert board_id == "generic-xc7z020"

    def test_fallback_when_no_device_family(self) -> None:
        db = _minimal_board_db([])
        info = HwhInfo(boardpart=None, part=None, device_family=None, package=None)
        board_id, df = resolve_board_id(info, db)
        assert board_id == "generic-unknown"
        assert df is None


# ---------------------------------------------------------------------------
# Interface conversion tests
# ---------------------------------------------------------------------------


class TestInterfacesToManifest:
    def test_axi4lite_protocol(self) -> None:
        ifaces = [ParsedInterface(name="S_AXI", vlnv="xilinx.com:interface:aximm_rtl:1.0", protocol="AXI4Lite")]
        result = interfaces_to_manifest(ifaces)
        assert result[0].type == "axi-lite"

    def test_axi4stream_protocol_not_misclassified_as_axi(self) -> None:
        ifaces = [ParsedInterface(name="M_AXIS", vlnv="xilinx.com:interface:axis_rtl:1.0", protocol="AXI4Stream")]
        result = interfaces_to_manifest(ifaces)
        assert result[0].type == "axi-stream"

    def test_axi4_full_protocol(self) -> None:
        ifaces = [ParsedInterface(name="M_AXI", vlnv="xilinx.com:interface:aximm_rtl:1.0", protocol="AXI4")]
        result = interfaces_to_manifest(ifaces)
        assert result[0].type == "axi"

    def test_stream_detected_from_vlnv_when_no_protocol(self) -> None:
        ifaces = [ParsedInterface(name="M_AXIS", vlnv="xilinx.com:interface:axis_rtl:1.0", protocol=None)]
        result = interfaces_to_manifest(ifaces)
        assert result[0].type == "axi-stream"

    @pytest.mark.parametrize(
        ("vlnv", "protocol"),
        [("xilinx.com:interface:apb_rtl:1.0", "APB4"), ("xilinx.com:interface:aximm_rtl:1.0", None)],
        ids=["unknown-protocol", "no-protocol-not-stream"],
    )
    def test_falls_back_to_axi_lite(self, vlnv: str, protocol: str | None) -> None:
        result = interfaces_to_manifest([ParsedInterface(name="S", vlnv=vlnv, protocol=protocol)])
        assert result[0].type == "axi-lite"

    def test_base_address_forwarded(self) -> None:
        ifaces = [ParsedInterface(name="S_AXI", vlnv="x:y:aximm:1.0", protocol="AXI4Lite", base_address="0x41200000")]
        result = interfaces_to_manifest(ifaces)
        assert result[0].base == "0x41200000"


# ---------------------------------------------------------------------------
# YAML generation tests
# ---------------------------------------------------------------------------


class TestMakeManifestStub:
    def test_basic_fields_present(self) -> None:
        result = make_manifest_stub(
            runtime="pynq",
            board="zcu104",
            device_family="xczu7ev",
            design_ref="myns/blink:1.0.0",
            interfaces=[],
            design_portability="axi-only",
        )
        data = yaml.safe_load(result)
        assert data["schema"] == "fabricgate-platform/v1"
        assert data["runtime"] == "pynq"
        assert data["board"] == "zcu104"
        assert data["device_family"] == "xczu7ev"
        assert data["design_portability"] == "axi-only"
        assert data["design_ref"] == "myns/blink:1.0.0"
        assert "bitstream" in data["artifacts"]
        assert "hwh" in data["artifacts"]

    def test_no_device_family_omitted(self) -> None:
        result = make_manifest_stub(
            runtime="pynq",
            board="generic-xczu7ev",
            device_family=None,
            design_ref="myns/blink:1.0.0",
            interfaces=[],
            design_portability="axi-only",
        )
        data = yaml.safe_load(result)
        assert "device_family" not in data

    def test_interfaces_included(self) -> None:
        from fabricgate.models.platform_manifest import Interface

        ifaces = [Interface(name="S_AXI_0", type="axi-lite", base="0x41200000")]
        result = make_manifest_stub(
            runtime="pynq",
            board="zcu104",
            device_family="xczu7ev",
            design_ref="myns/blink:1.0.0",
            interfaces=ifaces,
            design_portability="axi-only",
        )
        data = yaml.safe_load(result)
        assert data["interfaces"][0]["name"] == "S_AXI_0"
        assert data["interfaces"][0]["base"] == "0x41200000"


class TestMakeIndexStub:
    def test_basic_fields_present(self) -> None:
        result = make_index_stub(
            design_name="myns/blink",
            version="1.0.0",
            summary="LED blink",
            tags=["demo"],
            platform_id="zcu104/pynq",
        )
        data = yaml.safe_load(result)
        assert data["schema"] == "fabricgate-index/v1"
        assert data["name"] == "myns/blink"
        assert data["version"] == "1.0.0"
        assert data["summary"] == "LED blink"
        assert data["tags"] == ["demo"]
        assert data["platforms"][0]["platform"] == "zcu104/pynq"
        assert data["platforms"][0]["digest"].startswith("sha256:")

    def test_no_summary_omitted(self) -> None:
        result = make_index_stub(
            design_name="myns/blink",
            version="1.0.0",
            summary=None,
            tags=[],
            platform_id="zcu104/pynq",
        )
        data = yaml.safe_load(result)
        assert "summary" not in data
        assert "tags" not in data


# ---------------------------------------------------------------------------
# CLI integration tests (using CliRunner)
# ---------------------------------------------------------------------------


class TestBuildCmd:
    def _make_hwh_file(self, directory: Path, interfaces: str = "", name: str = "design.hwh") -> Path:
        hwh = directory / name
        hwh.write_text(
            f'<?xml version="1.0"?>'
            f'<MODULE VLNV="x:y:z:1.0" BOARDPART="xilinx.com:zcu104:part0:1.1"'
            f' PART="xczu7ev-ffvc1156-2-e"><EXTERNALINTERFACES>{interfaces}</EXTERNALINTERFACES></MODULE>'
        )
        return hwh

    def _make_board_db_yaml(self, tmp_path: Path) -> Path:
        """Write a minimal board-db official.yaml."""
        db_file = tmp_path / "official.yaml"
        db_file.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: zcu104\n"
            "    display_name: Xilinx ZCU104\n"
            "    boardpart: xilinx.com:zcu104:part0:1.1\n"
            "    device_family: xczu7ev\n"
            "    pynq_supported: true\n"
        )
        return db_file

    def test_dry_run_no_files_written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        runner = CliRunner()
        result = runner.invoke(
            build_cmd,
            [str(src), "--namespace", "myns", "--version", "1.0.0", "--dry-run"],
            input="myns/my-design\n1.0.0\npynq\nLED blink\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert "(dry-run)" in result.output
        assert not (tmp_path / "my-design").exists()

    def test_writes_files_on_success(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        runner = CliRunner()
        result = runner.invoke(
            build_cmd,
            [str(src), "--namespace", "myns", "--version", "1.0.0"],
            input="myns/my-design\n1.0.0\npynq\nLED blink\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert (tmp_path / "my-design" / "fabricgate-index.yaml").exists()
        assert (tmp_path / "my-design" / "zcu104" / "pynq" / "manifest.yaml").exists()

    def test_exit_3_for_a_custom_yaml_family_not_in_board_id_form(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#257/#275: the Board DB refuses such a custom.yaml when loaded, exiting 3 (INVALID)."""
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        custom = tmp_path / "custom.yaml"
        custom.write_text(self._make_board_db_yaml(tmp_path).read_text().replace("xczu7ev", "XCZU7EV"))
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "official.yaml")
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", custom)
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(
            build_cmd,
            [str(src), "--namespace", "myns", "--version", "1.0.0"],
            input="myns/my-design\n1.0.0\npynq\nLED blink\n\n",
        )
        assert result.exit_code == 3, result.output
        assert f"Board DB load failed: {custom}: 1 validation error" in result.output  # #263: names the file
        assert "boards.0.device_family" in result.output
        assert "XCZU7EV" in result.output
        assert not (tmp_path / "my-design").exists()

    def test_exit_1_when_no_hwh(self, tmp_path: Path) -> None:
        runner = CliRunner()
        result = runner.invoke(build_cmd, [str(tmp_path)])
        assert result.exit_code == 1

    def test_exit_4_when_board_db_io_fails(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Board DB I/O failure → exit 4 (INFRA, ADR-008)."""
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        monkeypatch.chdir(tmp_path)

        def _raise(**_kw: object) -> BoardDb:
            raise OSError("cannot read board db")

        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(_raise)}),
        )

        runner = CliRunner()
        result = runner.invoke(build_cmd, [str(src), "--namespace", "myns", "--version", "1.0.0"])
        assert result.exit_code == 4
        assert "Board DB load failed" in result.output

    def test_exit_3_when_board_db_schema_invalid(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Board DB schema/YAML validation error → exit 3 (INVALID, ADR-008)."""
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        monkeypatch.chdir(tmp_path)

        def _raise(**_kw: object) -> BoardDb:
            raise ValueError("corrupt board db")

        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(_raise)}),
        )

        runner = CliRunner()
        result = runner.invoke(build_cmd, [str(src), "--namespace", "myns", "--version", "1.0.0"])
        assert result.exit_code == 3
        assert "Board DB load failed" in result.output

    def test_tags_option(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        runner = CliRunner()
        result = runner.invoke(
            build_cmd,
            [str(src), "--version", "0.1.0", "--tags", "dma,axi", "--dry-run"],
            input="myns/blink\n0.1.0\npynq\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert "dma" in result.output

    def test_output_option_writes_to_custom_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        self._make_hwh_file(src)
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        out = tmp_path / "custom_output"
        runner = CliRunner()
        result = runner.invoke(
            build_cmd,
            [str(src), "--version", "1.0.0", "--output", str(out)],
            input="myns/my-design\n1.0.0\npynq\nLED blink\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        # Files written under custom_output/, not under <design_slug>/
        assert (out / "fabricgate-index.yaml").exists()
        assert (out / "zcu104" / "pynq" / "manifest.yaml").exists()
        assert not (tmp_path / "my-design").exists()
        # The layout is the one push reads: <project>/<platform>/manifest.yaml for every index entry (#65).
        index, _ = load_design_index(out)
        assert all((out / str(entry.platform) / "manifest.yaml").exists() for entry in index.platforms)

    def test_hwh_option_selects_explicit_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        hwh1 = self._make_hwh_file(src, name="design_a.hwh")
        hwh2 = src / "design_b.hwh"
        hwh2.write_text(hwh1.read_text())  # second HWH file
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        runner = CliRunner()
        result = runner.invoke(
            build_cmd,
            [str(src), "--version", "1.0.0", "--hwh", str(hwh2), "--dry-run"],
            input="myns/my-design\n1.0.0\npynq\nLED blink\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert "(dry-run)" in result.output

    def test_multiple_hwh_prompts_for_selection(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        src = tmp_path / "vivado"
        src.mkdir()
        hwh1 = self._make_hwh_file(src, name="design_a.hwh")
        hwh2 = src / "design_b.hwh"
        hwh2.write_text(hwh1.read_text())
        db_file = self._make_board_db_yaml(tmp_path)
        monkeypatch.chdir(tmp_path)
        real_db = BoardDb.load(official_path=db_file)
        monkeypatch.setattr(
            "fabricgate.cli.commands.build.BoardDb",
            type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: real_db)}),
        )

        # Simulate TTY so the interactive selection prompt is shown.
        monkeypatch.setattr("fabricgate.cli.commands.build._stdin_is_tty", lambda: True)

        runner = CliRunner()
        # Input: select file 1, then answer design prompts
        result = runner.invoke(
            build_cmd,
            [str(src), "--version", "1.0.0", "--dry-run"],
            input="1\nmyns/my-design\n1.0.0\npynq\nLED blink\n\n",
            catch_exceptions=False,
        )
        assert result.exit_code == 0, result.output
        assert "Multiple HWH files found" in result.output
        assert "Select one:" in result.output
        assert "(dry-run)" in result.output

    def test_multiple_hwh_non_tty_errors(self, tmp_path: Path) -> None:
        """Non-TTY with multiple HWH files must exit 1 and suggest --hwh."""
        src = tmp_path / "vivado"
        src.mkdir()
        hwh1 = self._make_hwh_file(src, name="design_a.hwh")
        hwh2 = src / "design_b.hwh"
        hwh2.write_text(hwh1.read_text())

        # CliRunner uses mix_stderr=True by default, so err=True output appears in result.output.
        runner = CliRunner()
        # CliRunner stdin is not a TTY (default) — should trigger error path.
        result = runner.invoke(build_cmd, [str(src), "--version", "1.0.0"])
        assert result.exit_code == 1
        assert "Multiple HWH files found" in result.output
        assert "--hwh" in result.output


_BUILD_INPUT = "myns/my-design\n1.0.0\npynq\nLED blink\n\n"
_UNKNOWN_BOARDPART = "acme.com:board:part0:1.0"
_AXI_IFACE = ParsedInterface(name="S_AXI", vlnv="xilinx.com:interface:aximm_rtl:1.0", protocol="AXI4LITE")
_HDMI_IFACE = ParsedInterface(name="hdmi_out", vlnv="digilentinc.com:interface:hdmi_rtl:1.0")
# As in test_cli.py: an OSC title change, a bell, a bidi override and line breaks.
_EVIL = "evil\x1b]0;pwned\x07‮\r\nx"
_CONTROLS = ("\x1b", "\x07", "‮", "\r")


def _invoke_build(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    info: HwhInfo,
    args: list[str],
    stdin: str,
    display_name: str = "Xilinx ZCU104",
) -> Result:
    """Run ``build`` with *info* as the parsed HWH and a Board DB that only knows the ZCU104."""
    src = tmp_path / "vivado"
    src.mkdir(exist_ok=True)
    (src / "design.hwh").write_text("<unused/>")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("fabricgate.cli.commands.build.parse_hwh", lambda _path: info)
    db = _minimal_board_db(
        [
            BoardEntry(
                board_id="zcu104",
                display_name=display_name,
                boardpart="xilinx.com:zcu104:part0:1.1",
                device_family="xczu7ev",
            )
        ]
    )
    monkeypatch.setattr(
        "fabricgate.cli.commands.build.BoardDb",
        type("FakeBoardDb", (object,), {"load": staticmethod(lambda **_kw: db)}),
    )
    return CliRunner().invoke(build_cmd, [str(src), *args], input=stdin)


class TestBuildCmdBoardResolution:
    """Branches of ``build`` that the HWH fixtures above do not reach (#110)."""

    @pytest.mark.parametrize(
        ("interfaces", "board_id", "question"),
        [
            ([_AXI_IFACE], "generic-xc7z020", "Treat as generic-xc7z020 (AXI-only, any xc7z020 board)?"),
            ([_AXI_IFACE, _HDMI_IFACE], "custom-xc7z020-clg400", "registered as: custom-xc7z020-clg400/<runtime>"),
        ],
        ids=["axi-only", "board-specific"],
    )
    def test_unknown_board_accepted_by_default_uses_the_virtual_board(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        interfaces: list[ParsedInterface],
        board_id: str,
        question: str,
    ) -> None:
        info = HwhInfo(_UNKNOWN_BOARDPART, "xc7z020clg400-1", "xc7z020", "clg400", list(interfaces))
        # Enter alone answers the confirmation: the default is yes.
        result = _invoke_build(tmp_path, monkeypatch, info, [], "\n" + _BUILD_INPUT)

        assert result.exit_code == 0, result.output
        assert "→ Board DB: not found" in result.output
        assert f"→ Suggest: {board_id}" in result.output
        assert question in result.output
        manifest = yaml.safe_load((tmp_path / "my-design" / board_id / "pynq" / "manifest.yaml").read_text())
        assert manifest["board"] == board_id
        assert manifest["device_family"] == "xc7z020"

    @pytest.mark.parametrize(
        "interfaces", [[_AXI_IFACE], [_AXI_IFACE, _HDMI_IFACE]], ids=["axi-only", "board-specific"]
    )
    def test_unknown_board_declined_aborts(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interfaces: list[ParsedInterface]
    ) -> None:
        info = HwhInfo(_UNKNOWN_BOARDPART, "xc7z020clg400-1", "xc7z020", "clg400", list(interfaces))
        result = _invoke_build(tmp_path, monkeypatch, info, [], "n\n" + _BUILD_INPUT)

        assert result.exit_code == 1
        assert "Aborted." in result.output
        assert "Design name" not in result.output
        assert not (tmp_path / "my-design").exists()

    @pytest.mark.parametrize(
        ("interfaces", "summary"),
        [
            ([_AXI_IFACE, _HDMI_IFACE], "2 interface(s), 1 AXI, board-specific: hdmi_rtl"),
            ([_HDMI_IFACE], "1 interface(s), board-specific: hdmi_rtl"),
            # #205: a VLNV without ":" is shown whole, not an IndexError.
            ([ParsedInterface(name="hdmi_out", vlnv="hdmi_rtl")], "1 interface(s), board-specific: hdmi_rtl"),
        ],
        ids=["axi-and-hdmi", "hdmi-only", "vlnv-without-colons"],
    )
    def test_reports_the_interface_summary(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interfaces: list[ParsedInterface], summary: str
    ) -> None:
        info = HwhInfo(_UNKNOWN_BOARDPART, "xc7z020clg400-1", "xc7z020", "clg400", list(interfaces))
        result = _invoke_build(tmp_path, monkeypatch, info, ["--dry-run"], "y\n" + _BUILD_INPUT)

        assert result.exit_code == 0, result.output
        assert f"EXTERNALINTERFACES: {summary}\n" in result.output
        assert "design_portability: board-specific" in result.output

    def test_no_boardpart_uses_the_virtual_board_without_asking(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        info = HwhInfo(None, "xc7z020clg400-1", "xc7z020", "clg400")
        result = _invoke_build(tmp_path, monkeypatch, info, [], _BUILD_INPUT)

        assert result.exit_code == 0, result.output
        assert "BOARDPART: (not found)" in result.output
        assert "EXTERNALINTERFACES: (none)" in result.output
        assert "→ No BOARDPART; cannot look up board" in result.output
        assert "Continue?" not in result.output
        assert (tmp_path / "my-design" / "generic-xc7z020" / "pynq" / "manifest.yaml").exists()

    @pytest.mark.parametrize(
        "interfaces",
        [
            [_AXI_IFACE],
            [_AXI_IFACE, ParsedInterface(name="hdmi_out", vlnv=f"digilentinc.com:interface:hdmi_{_EVIL}:1.0")],
        ],
        ids=["axi-only", "board-specific"],
    )
    def test_hwh_text_is_printed_without_control_characters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, interfaces: list[ParsedInterface]
    ) -> None:
        """BOARDPART, the device family and interface VLNVs come from the .hwh: printed with controls replaced."""
        info = HwhInfo(_EVIL, "xc7z020clg400-1", _EVIL, "clg400", list(interfaces))
        result = _invoke_build(tmp_path, monkeypatch, info, [], "n\n")

        assert result.exit_code == 1, result.output  # declined at the confirmation
        assert "BOARDPART: evil?" in result.output
        assert "Suggest: " in result.output
        assert not any(c in result.output for c in _CONTROLS), result.output

    def test_board_db_display_name_is_printed_without_control_characters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--dry-run"], _BUILD_INPUT, display_name=_EVIL)

        assert result.exit_code == 0, result.output
        assert "Board DB match: zcu104 (evil?" in result.output
        assert not any(c in result.output for c in _CONTROLS), result.output

    def test_an_interface_name_with_control_characters_is_refused(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Interface names come from the .hwh; push would refuse these, and the message does not repeat them."""
        iface = ParsedInterface(name=_EVIL, vlnv="xilinx.com:interface:aximm_rtl:1.0", protocol="AXI4LITE")
        info = HwhInfo(None, "xc7z020clg400-1", "xc7z020", "clg400", [iface])
        result = _invoke_build(tmp_path, monkeypatch, info, ["--dry-run"], _BUILD_INPUT)

        assert result.exit_code == 3, result.output
        assert "The generated manifest.yaml would be rejected by push" in result.output
        assert "--- generic-xc7z020/pynq/manifest.yaml ---" not in result.output
        assert not any(c in result.output for c in _CONTROLS), result.output

    def test_parse_error_exits_1(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(_path: Path) -> HwhInfo:
            raise HwhParseError("broken hwh")

        src = tmp_path / "vivado"
        src.mkdir()
        (src / "design.hwh").write_text("<unused/>")
        monkeypatch.setattr("fabricgate.cli.commands.build.parse_hwh", _raise)

        result = CliRunner().invoke(build_cmd, [str(src)], input=_BUILD_INPUT)

        assert result.exit_code == 1
        assert "Error: broken hwh" in result.output

    def test_write_failure_exits_4(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A file where the board directory must go makes mkdir fail (INFRA)."""
        out = tmp_path / "out"
        out.mkdir()
        (out / "zcu104").write_text("not a directory")
        info = HwhInfo("xilinx.com:zcu104:part0:1.1", "xczu7ev-ffvc1156-2-e", "xczu7ev", "ffvc1156")
        result = _invoke_build(tmp_path, monkeypatch, info, ["--output", str(out)], _BUILD_INPUT)

        assert result.exit_code == 4
        assert "Error: Write failed" in result.output
        assert not (out / "fabricgate-index.yaml").exists()


_ZCU104_INFO = HwhInfo("xilinx.com:zcu104:part0:1.1", "xczu7ev-ffvc1156-2-e", "xczu7ev", "ffvc1156")


class TestBuildOutputIsPushable:
    """#143: ``build`` then placing the bitstream is enough for ``push``."""

    def test_push_collects_the_build_output_with_real_hashes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], _BUILD_INPUT)
        assert result.exit_code == 0, result.output
        out = tmp_path / "my-design"
        platform_dir = out / "zcu104" / "pynq"
        bit_path = platform_dir / "design.bit"
        assert f"Copy the bitstream to {bit_path.relative_to(tmp_path)}" in result.output
        # The HWH that build parsed sits next to the manifest under the declared name.
        assert (platform_dir / "design.hwh").read_text() == "<unused/>"
        bit_path.write_bytes(b"bitstream")

        index, _ = load_design_index(out)
        files = collect_artifacts(out, index)

        # What the registry checks: each upload against the manifest, the manifest against the index.
        manifest = files["platform:zcu104/pynq:manifest"]
        artifacts = yaml.safe_load(manifest)["artifacts"]
        for ref in artifacts.values():
            content = files[f"platform:zcu104/pynq:artifact:{ref['file']}"]
            assert ref["sha256"] == hashlib.sha256(content).hexdigest()
        (entry,) = yaml.safe_load(files["index"])["platforms"]
        assert entry["digest"] == f"sha256:{hashlib.sha256(manifest).hexdigest()}"

    def test_dry_run_does_not_copy_the_hwh(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--dry-run"], _BUILD_INPUT)
        assert result.exit_code == 0, result.output
        assert f"(dry-run) {Path('my-design/zcu104/pynq/design.hwh')}" in result.output
        assert not (tmp_path / "my-design").exists()

    def test_hwh_already_in_place_is_kept(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Building again from the HWH build copied must not fail on copying it onto itself."""
        assert _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], _BUILD_INPUT).exit_code == 0
        # Not a TTY: an existing index would not be overwritten (#205).
        (tmp_path / "my-design" / "fabricgate-index.yaml").unlink()
        copied = tmp_path / "my-design" / "zcu104" / "pynq" / "design.hwh"
        # The patches from the first run are still active.
        result = CliRunner().invoke(build_cmd, [str(tmp_path / "vivado"), "--hwh", str(copied)], input=_BUILD_INPUT)
        assert result.exit_code == 0, result.output
        assert copied.read_text() == "<unused/>"

    def test_rebuild_ignores_the_hwh_an_earlier_build_copied(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Building again with the output inside the scanned folder finds only the Vivado HWH."""
        out = tmp_path / "vivado" / "out"
        assert _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", str(out)], _BUILD_INPUT).exit_code == 0
        assert (out / "zcu104" / "pynq" / "design.hwh").exists()
        # Not a TTY: two HWH files would be an error, and an existing index would not be overwritten (#205).
        (out / "fabricgate-index.yaml").unlink()
        result = CliRunner().invoke(build_cmd, [str(tmp_path / "vivado"), "--output", str(out)], input=_BUILD_INPUT)
        assert result.exit_code == 0, result.output
        assert f"Found: {Path('vivado/design.hwh')}\n" in result.output
        assert str(Path("out/zcu104")) not in result.output.split("Parsing HWH")[0]

    def test_existing_index_is_not_overwritten_without_a_tty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#205: a second build into the same folder would drop the first build's platform from the index."""
        index = tmp_path / "out" / "fabricgate-index.yaml"
        index.parent.mkdir()
        index.write_text("earlier build\n")

        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", "out"], _BUILD_INPUT)

        assert result.exit_code == 1, result.output
        assert "already exists" in result.output
        assert index.read_text() == "earlier build\n"
        assert not (tmp_path / "out" / "zcu104").exists()

    @pytest.mark.parametrize(("answer", "exit_code"), [("y", 0), ("n", 1), ("", 1)])
    def test_existing_index_is_overwritten_only_when_confirmed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, exit_code: int
    ) -> None:
        index = tmp_path / "out" / "fabricgate-index.yaml"
        index.parent.mkdir()
        index.write_text("earlier build\n")
        monkeypatch.setattr("fabricgate.cli.commands.build._stdin_is_tty", lambda: True)

        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", "out"], _BUILD_INPUT + answer + "\n")

        assert result.exit_code == exit_code, result.output
        assert "Overwrite?" in result.output
        if exit_code == 0:
            assert load_design_index(tmp_path / "out")[0].name == "myns/my-design"
        else:
            assert "Aborted." in result.output
            assert index.read_text() == "earlier build\n"
            assert not (tmp_path / "out" / "zcu104").exists()

    def test_dry_run_with_an_existing_index_does_not_ask(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        index = tmp_path / "out" / "fabricgate-index.yaml"
        index.parent.mkdir()
        index.write_text("earlier build\n")

        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", "out", "--dry-run"], _BUILD_INPUT)

        assert result.exit_code == 0, result.output
        assert "Overwrite?" not in result.output
        assert index.read_text() == "earlier build\n"

    @pytest.mark.parametrize(
        ("args", "stdin", "expected"),
        [
            ([], "blink\nmyns\n1.0.0\npynq\n\n\n", "myns/blink"),  # asks for the namespace
            ([], "\nmyns\n1.0.0\npynq\n\n\n", "myns/my-design"),  # the default has no namespace
            (["--namespace", "myns"], "blink\n1.0.0\npynq\n\n\n", "myns/blink"),
            (["--namespace", "myns"], "other/blink\n1.0.0\npynq\n\n\n", "other/blink"),
        ],
        ids=["no-namespace", "default", "namespace-option", "typed-namespace-wins"],
    )
    def test_design_name_gets_a_namespace(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], stdin: str, expected: str
    ) -> None:
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [*args, "--output", "out"], stdin)
        assert result.exit_code == 0, result.output
        index, _ = load_design_index(tmp_path / "out")
        assert str(index.name) == expected

    def test_invalid_design_name_is_asked_again(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        stdin = "MyNS/My_Design\nmyns/my-design\n1.0.0\npynq\n\n\n"
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], stdin)
        assert result.exit_code == 0, result.output
        assert "'MyNS/My_Design' is not <namespace>/<design>" in result.output
        index, _ = load_design_index(tmp_path / "my-design")
        assert str(index.name) == "myns/my-design"

    def test_linux_fpgamgr_output_is_pushable_without_a_hwh(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """#152: the linux-fpgamgr manifest has no hwh artifact, so build neither declares nor copies one."""
        stdin = "myns/my-design\n1.0.0\nlinux-fpgamgr\n\n\n"
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], stdin)
        assert result.exit_code == 0, result.output
        platform_dir = tmp_path / "my-design" / "zcu104" / "linux-fpgamgr"
        assert not (platform_dir / "design.hwh").exists()
        assert "design.hwh" not in result.output.split("Generated:")[1]
        (platform_dir / "design.bit").write_bytes(b"bitstream")

        index, _ = load_design_index(tmp_path / "my-design")
        files = collect_artifacts(tmp_path / "my-design", index)
        artifacts = yaml.safe_load(files["platform:zcu104/linux-fpgamgr:manifest"])["artifacts"]
        assert list(artifacts) == ["bitstream"]

    def test_nanopynq_is_not_offered(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#152: nanopynq is built from a .npq (--npq), not from an HWH, so the runtime is asked again."""
        stdin = "myns/my-design\n1.0.0\nnanopynq\npynq\n\n\n"
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], stdin)
        assert result.exit_code == 0, result.output
        assert "'nanopynq' is not one of" in result.output
        assert (tmp_path / "my-design" / "zcu104" / "pynq" / "manifest.yaml").exists()

    def test_invalid_version_is_asked_again(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#152: push refuses a version that is not SemVer, so build asks again."""
        stdin = "myns/my-design\nv1.0\n1.0.0\npynq\n\n\n"
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], stdin)
        assert result.exit_code == 0, result.output
        assert "'v1.0' is not a SemVer version" in result.output
        index, _ = load_design_index(tmp_path / "my-design")
        assert str(index.version) == "1.0.0"

    def test_output_push_would_reject_is_not_written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#152: the generated index goes through push's checks before anything is written (here: > 10 tags)."""
        tags = ",".join(f"t{i}" for i in range(11))
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--tags", tags], "myns/my-design\n1.0.0\npynq\n\n")
        assert result.exit_code == 3, result.output
        assert "fabricgate-index.yaml would be rejected by push" in result.output
        assert not (tmp_path / "my-design").exists()

    def test_manifest_push_would_reject_is_not_written(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#152: the generated manifest goes through push's parser too (here: a stub missing the hwh)."""
        monkeypatch.setattr("fabricgate.sdk.build.HWH_RUNTIME", "none")
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], _BUILD_INPUT)
        assert result.exit_code == 3, result.output
        assert "manifest.yaml would be rejected by push" in result.output
        assert not (tmp_path / "my-design").exists()

    def test_explicit_hwh_next_to_a_manifest_is_used(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#152: --hwh is used as given, even where the scan would skip it as an earlier build's copy."""
        src = tmp_path / "vivado"
        src.mkdir()
        (src / "manifest.yaml").write_text("")
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--hwh", str(src / "design.hwh")], _BUILD_INPUT)
        assert result.exit_code == 0, result.output
        assert "No .hwh files found" not in result.output

    def test_input_ending_without_a_valid_design_name_exits_1(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], "Not Valid/x\n")
        assert result.exit_code == 1
        assert not (tmp_path / "my-design").exists()


def test_parse_hwh_refuses_entities_as_a_parse_error(tmp_path: Path) -> None:
    """#69: defusedxml's refusal and a missing file surface as HwhParseError, which build reports."""
    hwh = tmp_path / "evil.hwh"
    hwh.write_text('<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><EDKSYSTEM>&e;</EDKSYSTEM>')
    with pytest.raises(HwhParseError):
        parse_hwh(hwh)
    with pytest.raises(HwhParseError):
        parse_hwh(tmp_path / "missing.hwh")


# ---------------------------------------------------------------------------
# build --npq (nanopynq)
# ---------------------------------------------------------------------------

_FS = b"gowin-fs-bitstream"


def _write_npq(directory: Path, **overrides: object) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "base.fs").write_bytes(_FS)
    data: dict[str, object] = {
        "format": "nanopynq-design/1",
        "board": "tangnano9k",
        "bitstream": {"file": "base.fs", "sha256": hashlib.sha256(_FS).hexdigest()},
        "ips": {"sys": {}},
    }
    data.update(overrides)
    npq = directory / "base.npq"
    npq.write_text(json.dumps(data))
    return npq


def _invoke_npq_build(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, npq: Path, *args: str) -> Result:
    monkeypatch.chdir(tmp_path)
    return CliRunner().invoke(
        build_cmd, [str(npq.parent), "--npq", str(npq), "--version", "1.0.0", *args], input="myns/base\n\n\n\n"
    )


class TestBuildNpq:
    def test_builds_a_platform_that_push_accepts(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 0, result.output
        assert "Runtime" not in result.output

        platform_dir = tmp_path / "base" / "tangnano9k" / "nanopynq"
        assert sorted(p.name for p in platform_dir.iterdir()) == ["base.fs", "base.npq", "manifest.yaml"]
        manifest = yaml.safe_load((platform_dir / "manifest.yaml").read_text())
        assert manifest["runtime"] == "nanopynq"
        assert manifest["board"] == "tangnano9k"
        assert {k: v["file"] for k, v in manifest["artifacts"].items()} == {
            "bitstream": "base.fs",
            "metadata": "base.npq",
        }
        assert "design_portability" not in manifest

        index, _ = load_design_index(tmp_path / "base")
        files = collect_artifacts(tmp_path / "base", index)
        assert "platform:tangnano9k/nanopynq:artifact:base.npq" in files

    def test_simulation_is_published_with_the_platform(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        wasm = tmp_path / "elsewhere" / "base.wasm"
        wasm.parent.mkdir()
        wasm.write_bytes(b"\0asm\x01\0\0\0")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--simulation", str(wasm))
        assert result.exit_code == 0, result.output

        platform_dir = tmp_path / "base" / "tangnano9k" / "nanopynq"
        assert (platform_dir / "base.wasm").read_bytes() == wasm.read_bytes()
        manifest = yaml.safe_load((platform_dir / "manifest.yaml").read_text())
        assert manifest["simulation"]["file"] == "base.wasm"
        assert "simulation" not in manifest["artifacts"]

        index, _ = load_design_index(tmp_path / "base")
        files = collect_artifacts(tmp_path / "base", index)
        assert "platform:tangnano9k/nanopynq:artifact:base.wasm" in files
        pushed = yaml.safe_load(files["platform:tangnano9k/nanopynq:manifest"])
        assert pushed["simulation"]["sha256"] == hashlib.sha256(wasm.read_bytes()).hexdigest()

    def test_simulation_must_be_a_wasm_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        other = tmp_path / "gowin" / "sim.bin"
        other.write_bytes(b"x")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--simulation", str(other))
        assert result.exit_code == 3, result.output
        assert "must end in '.wasm'" in result.output
        assert not (tmp_path / "base").exists()

    def test_simulation_needs_npq(self, tmp_path: Path) -> None:
        wasm = tmp_path / "base.wasm"
        wasm.write_bytes(b"\0asm")
        result = CliRunner().invoke(build_cmd, [str(tmp_path), "--simulation", str(wasm)])
        assert result.exit_code == 2, result.output
        assert "--simulation needs --npq" in result.output

    def test_notebook_is_published_with_the_platform(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        nb = tmp_path / "elsewhere" / "demo.ipynb"
        nb.parent.mkdir()
        nb.write_bytes(b'{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}')
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--notebook", str(nb))
        assert result.exit_code == 0, result.output

        platform_dir = tmp_path / "base" / "tangnano9k" / "nanopynq"
        assert (platform_dir / "demo.ipynb").read_bytes() == nb.read_bytes()
        manifest = yaml.safe_load((platform_dir / "manifest.yaml").read_text())
        assert manifest["notebook"]["file"] == "demo.ipynb"
        assert "notebook" not in manifest["artifacts"]

        index, _ = load_design_index(tmp_path / "base")
        files = collect_artifacts(tmp_path / "base", index)
        assert "platform:tangnano9k/nanopynq:artifact:demo.ipynb" in files
        pushed = yaml.safe_load(files["platform:tangnano9k/nanopynq:manifest"])
        assert pushed["notebook"]["sha256"] == hashlib.sha256(nb.read_bytes()).hexdigest()

    def test_simulation_and_notebook_together(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        wasm = tmp_path / "elsewhere" / "base.wasm"
        wasm.parent.mkdir()
        wasm.write_bytes(b"\0asm\x01\0\0\0")
        nb = tmp_path / "elsewhere" / "demo.ipynb"
        nb.write_bytes(b'{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}')
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--simulation", str(wasm), "--notebook", str(nb))
        assert result.exit_code == 0, result.output

        platform_dir = tmp_path / "base" / "tangnano9k" / "nanopynq"
        assert (platform_dir / "base.wasm").read_bytes() == wasm.read_bytes()
        assert (platform_dir / "demo.ipynb").read_bytes() == nb.read_bytes()
        manifest = yaml.safe_load((platform_dir / "manifest.yaml").read_text())
        assert manifest["simulation"]["file"] == "base.wasm"
        assert manifest["notebook"]["file"] == "demo.ipynb"

    def test_notebook_must_be_an_ipynb_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        other = tmp_path / "gowin" / "demo.py"
        other.write_bytes(b"print(1)")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--notebook", str(other))
        assert result.exit_code == 3, result.output
        assert "must end in '.ipynb'" in result.output
        assert not (tmp_path / "base").exists()

    def test_notebook_needs_npq(self, tmp_path: Path) -> None:
        nb = tmp_path / "demo.ipynb"
        nb.write_bytes(b"{}")
        result = CliRunner().invoke(build_cmd, [str(tmp_path), "--notebook", str(nb)])
        assert result.exit_code == 2, result.output
        assert "--notebook needs --npq" in result.output

    def test_notebook_symlink_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        target = tmp_path / "real.ipynb"
        target.write_bytes(b"{}")
        link = tmp_path / "demo.ipynb"
        link.symlink_to(target)
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--notebook", str(link))
        assert result.exit_code == 3, result.output
        assert not (tmp_path / "base").exists()

    def test_notebook_dry_run_writes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        nb = tmp_path / "elsewhere" / "demo.ipynb"
        nb.parent.mkdir()
        nb.write_bytes(b'{"nbformat": 4, "nbformat_minor": 5, "metadata": {}, "cells": []}')
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--notebook", str(nb), "--dry-run")
        assert result.exit_code == 0, result.output
        assert "demo.ipynb" in result.output
        assert not (tmp_path / "base").exists()

    def test_ui_is_published_with_the_platform(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        ui = tmp_path / "elsewhere" / "panel.fgui.json"
        ui.parent.mkdir()
        ui.write_bytes(
            b'{"format":"fabricgate-ui/v1","panels":[{"id":"p","title":"P",'
            b'"widgets":[{"id":"w","type":"toggle","label":"Run","target":"ip.ctrl"}]}]}'
        )
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(ui))
        assert result.exit_code == 0, result.output

        platform_dir = tmp_path / "base" / "tangnano9k" / "nanopynq"
        assert (platform_dir / "panel.fgui.json").read_bytes() == ui.read_bytes()
        manifest = yaml.safe_load((platform_dir / "manifest.yaml").read_text())
        assert manifest["ui"]["file"] == "panel.fgui.json"
        assert "ui" not in manifest["artifacts"]

        index, _ = load_design_index(tmp_path / "base")
        files = collect_artifacts(tmp_path / "base", index)
        assert "platform:tangnano9k/nanopynq:artifact:panel.fgui.json" in files
        pushed = yaml.safe_load(files["platform:tangnano9k/nanopynq:manifest"])
        assert pushed["ui"]["sha256"] == hashlib.sha256(ui.read_bytes()).hexdigest()

    def test_ui_rejects_invalid_schema(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        ui = tmp_path / "gowin" / "bad.fgui.json"
        ui.write_bytes(b'{"format":"fabricgate-ui/v99","panels":[]}')
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(ui))
        assert result.exit_code == 3, result.output
        assert not (tmp_path / "base").exists()

    def test_ui_rejects_control_and_bidi_characters(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        ui = tmp_path / "gowin" / "spoof.fgui.json"
        ui.write_text(
            '{"format":"fabricgate-ui/v1","title":"Blink\\u202edemo","panels":[{"id":"p","title":"P",'
            '"widgets":[{"id":"w","type":"toggle","label":"Run","target":"ip.ctrl"}]}]}',
            encoding="utf-8",
        )
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(ui))
        assert result.exit_code == 3, result.output
        assert "U+202E" in result.output
        assert "\u202e" not in result.output
        assert not (tmp_path / "base").exists()

    def test_ui_rejects_oversized_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        ui = tmp_path / "gowin" / "big.fgui.json"
        ui.write_bytes(b" " * (256 * 1024 + 1))
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(ui))
        assert result.exit_code == 3, result.output
        assert not (tmp_path / "base").exists()

    def test_ui_must_be_a_fgui_json_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        other = tmp_path / "gowin" / "panel.json"
        other.write_bytes(
            b'{"format":"fabricgate-ui/v1","panels":[{"id":"p","title":"P",'
            b'"widgets":[{"id":"w","type":"toggle","label":"Run","target":"ip.ctrl"}]}]}'
        )
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(other))
        assert result.exit_code == 3, result.output
        assert "ends in '.fgui.json'" in result.output
        assert not (tmp_path / "base").exists()

    def test_ui_needs_npq(self, tmp_path: Path) -> None:
        ui = tmp_path / "panel.fgui.json"
        ui.write_bytes(b"{}")
        result = CliRunner().invoke(build_cmd, [str(tmp_path), "--ui", str(ui)])
        assert result.exit_code == 2, result.output
        assert "--ui needs --npq" in result.output

    def test_ui_symlink_is_rejected(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        target = tmp_path / "real.fgui.json"
        target.write_bytes(
            b'{"format":"fabricgate-ui/v1","panels":[{"id":"p","title":"P",'
            b'"widgets":[{"id":"w","type":"toggle","label":"Run","target":"ip.ctrl"}]}]}'
        )
        link = tmp_path / "panel.fgui.json"
        link.symlink_to(target)
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(link))
        assert result.exit_code == 3, result.output
        assert not (tmp_path / "base").exists()

    def test_ui_dry_run_writes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        ui = tmp_path / "elsewhere" / "panel.fgui.json"
        ui.parent.mkdir()
        ui.write_bytes(
            b'{"format":"fabricgate-ui/v1","panels":[{"id":"p","title":"P",'
            b'"widgets":[{"id":"w","type":"toggle","label":"Run","target":"ip.ctrl"}]}]}'
        )
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--ui", str(ui), "--dry-run")
        assert result.exit_code == 0, result.output
        assert "panel.fgui.json" in result.output
        assert not (tmp_path / "base").exists()

    @pytest.mark.parametrize(
        ("board", "expected_family"),
        [
            ("pico-ice", "ice40up5k"),
            ("tangnano9k", "gw1n-9c"),
            ("tangnano4k", "gw1ns-4"),
            ("tangnano20k", "gw2a-18c"),
            ("tangmega138kpro", "gw5ast-138c"),
        ],
    )
    def test_fills_device_family_for_a_listed_board(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, board: str, expected_family: str
    ) -> None:
        npq = _write_npq(tmp_path / board, board=board)
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 0, result.output
        manifest = yaml.safe_load((tmp_path / "base" / board / "nanopynq" / "manifest.yaml").read_text())
        assert manifest["device_family"] == expected_family

    def test_dry_run_writes_nothing(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--dry-run")
        assert result.exit_code == 0, result.output
        assert f"(dry-run) {Path('base/tangnano9k/nanopynq/base.npq')}" in result.output
        assert not (tmp_path / "base").exists()

    @pytest.mark.parametrize(
        ("overrides", "message"),
        [
            ({"bitstream": {"file": "base.fs", "sha256": "0" * 64}}, "bitstream.sha256"),
            ({"format": "other/1"}, "nanopynq-design/"),
            ({"bitstream": {"file": "missing.fs", "sha256": "0" * 64}}, "not found"),
            ({"bitstream": {"file": "../base.fs", "sha256": "0" * 64}}, "needs a board and a bitstream.file"),
            ({"board": None}, "needs a board and a bitstream.file"),
        ],
        ids=["sha256", "format", "missing-bitstream", "path", "no-board"],
    )
    def test_refuses_an_npq_push_would_reject(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, overrides: dict[str, object], message: str
    ) -> None:
        npq = _write_npq(tmp_path / "gowin", **overrides)
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 3, result.output
        assert message in result.output
        assert not (tmp_path / "base").exists()

    def test_unreadable_bitstream_exits_4(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#205: an OSError while hashing the bitstream is exit 4 with a message, not a traceback."""

        def _fail(_path: Path) -> str:
            raise PermissionError("Permission denied: 'base.fs'")

        npq = _write_npq(tmp_path / "gowin")
        monkeypatch.setattr("fabricgate.cli.commands.build.sha256_hex", _fail)
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 4, result.output
        assert "Permission denied" in result.output
        assert not (tmp_path / "base").exists()

    def test_not_json_exits_3(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        npq.write_text("{")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 3, result.output

    def test_board_with_escape_sequence_is_not_printed_raw(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        npq = _write_npq(tmp_path / "gowin", board="tang\x1b]0;PWNED\x07nano")
        result = _invoke_npq_build(tmp_path, monkeypatch, npq)
        assert result.exit_code == 3, result.output
        assert "\x1b" not in result.output
        assert not (tmp_path / "base").exists()

    def test_npq_and_hwh_are_exclusive(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "gowin")
        hwh = tmp_path / "gowin" / "design.hwh"
        hwh.write_text(_make_hwh())
        result = _invoke_npq_build(tmp_path, monkeypatch, npq, "--hwh", str(hwh))
        assert result.exit_code == 2
        assert "cannot be used together" in result.output


def test_build_npq_nested_too_deeply_exits_3(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    npq = _write_npq(tmp_path / "gowin")
    npq.write_bytes(b'{"a":' + b"[" * 200_000 + b"]" * 200_000 + b"}")
    result = _invoke_npq_build(tmp_path, monkeypatch, npq)
    assert result.exit_code == 3, result.output
    assert "Cannot read" in result.output


@pytest.mark.parametrize("where", ["npq", "bitstream"])
def test_build_npq_refuses_files_named_manifest_yaml(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    """Both files are copied next to the generated manifest.yaml, which they would overwrite."""
    src = tmp_path / "gowin"
    if where == "npq":
        npq = _write_npq(src).rename(src / "manifest.yaml")
    else:
        (src.mkdir(parents=True))
        (src / "manifest.yaml").write_bytes(_FS)
        npq = _write_npq(src, bitstream={"file": "manifest.yaml", "sha256": hashlib.sha256(_FS).hexdigest()})
    result = _invoke_npq_build(tmp_path, monkeypatch, npq)
    assert result.exit_code == 3, result.output
    assert "can be named manifest.yaml" in result.output
    assert not (tmp_path / "base").exists()


def test_build_npq_refuses_a_symlinked_bitstream(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The .npq names the bitstream; a symlink there would copy a file from elsewhere into the project (#202)."""
    npq = _write_npq(tmp_path / "gowin")
    (tmp_path / "base.fs").write_bytes(_FS)
    (npq.parent / "base.fs").unlink()
    (npq.parent / "base.fs").symlink_to(tmp_path / "base.fs")
    result = _invoke_npq_build(tmp_path, monkeypatch, npq)
    assert result.exit_code == 3, result.output
    assert "symbolic link" in result.output
    assert not (tmp_path / "base").exists()


def test_build_refuses_a_symlinked_hwh(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Copying through the symlink would hand push a file it refuses to read itself (#202)."""
    (tmp_path / "vivado").mkdir()
    (tmp_path / "vivado" / "design.hwh").symlink_to(tmp_path / "elsewhere.hwh")
    result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, [], _BUILD_INPUT)
    assert result.exit_code == 3, result.output
    assert "symbolic link" in result.output
    assert not (tmp_path / "my-design").exists()


@pytest.mark.parametrize("rel", ["zcu104/pynq/design.hwh", "zcu104/pynq/manifest.yaml", "zcu104"])
def test_build_does_not_write_through_a_symlink_in_the_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rel: str
) -> None:
    out = tmp_path / "out"
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "pynq").mkdir()
    (victim / "keep.txt").write_text("keep")
    link = out / rel
    link.parent.mkdir(parents=True)
    link.symlink_to(victim if rel == "zcu104" else victim / "keep.txt")
    result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", str(out)], _BUILD_INPUT)
    assert result.exit_code == 3, result.output
    assert sorted(p.name for p in victim.rglob("*")) == ["keep.txt", "pynq"]
    assert (victim / "keep.txt").read_text() == "keep"


def test_build_reports_a_symlink_loop_in_the_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A loop fails like any other write error (exit 4), not with a traceback, on every Python version."""
    out = tmp_path / "out"
    out.mkdir()
    (out / "zcu104").symlink_to("zcu104")
    result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", str(out)], _BUILD_INPUT)
    assert result.exit_code == 4, result.output
    assert "Write failed" in result.output


def test_build_npq_refuses_an_oversized_file_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    npq = _write_npq(tmp_path / "gowin")
    npq.write_bytes(b" " * (MAX_NPQ_BYTES + 1))
    original = Path.read_bytes

    def _read_bytes(self: Path) -> bytes:
        assert self.suffix != ".npq", "the oversized .npq was read"
        return original(self)

    monkeypatch.setattr(Path, "read_bytes", _read_bytes)
    result = _invoke_npq_build(tmp_path, monkeypatch, npq)
    assert result.exit_code == 3, result.output
    assert "larger than" in result.output


# ---------------------------------------------------------------------------
# build --append
# ---------------------------------------------------------------------------


def _append_npq(npq: Path, *args: str) -> Result:
    """Run ``build --npq <npq> --output out --append`` in the current directory, answering nothing."""
    return CliRunner().invoke(
        build_cmd, [str(npq.parent), "--npq", str(npq), "--output", "out", "--append", *args], input=""
    )


class TestBuildAppend:
    def test_append_adds_a_platform_to_the_index(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = _invoke_npq_build(tmp_path, monkeypatch, _write_npq(tmp_path / "g9"), "--output", "out")
        assert first.exit_code == 0, first.output

        result = _append_npq(_write_npq(tmp_path / "g20", board="tangnano20k"))

        assert result.exit_code == 0, result.output
        data = yaml.safe_load((tmp_path / "out" / "fabricgate-index.yaml").read_text())
        assert [entry["platform"] for entry in data["platforms"]] == ["tangnano9k/nanopynq", "tangnano20k/nanopynq"]
        assert (data["name"], data["version"]) == ("myns/base", "1.0.0")
        manifest = yaml.safe_load((tmp_path / "out" / "tangnano20k" / "nanopynq" / "manifest.yaml").read_text())
        assert manifest["design_ref"] == "myns/base:1.0.0"
        index, _ = load_design_index(tmp_path / "out")
        files = collect_artifacts(tmp_path / "out", index)
        assert "platform:tangnano9k/nanopynq:manifest" in files
        assert "platform:tangnano20k/nanopynq:manifest" in files
        # Nothing is asked, so no blank line is left for the questions.
        assert "\n\n\nGenerated:" not in result.output

    def test_append_keeps_hand_written_index_fields(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _invoke_npq_build(tmp_path, monkeypatch, _write_npq(tmp_path / "g9"), "--output", "out").exit_code == 0
        index_path = tmp_path / "out" / "fabricgate-index.yaml"
        index_path.write_text(index_path.read_text() + "license: MIT\nsummary: S\n")

        result = _append_npq(_write_npq(tmp_path / "g20", board="tangnano20k"))

        assert result.exit_code == 0, result.output
        data = yaml.safe_load(index_path.read_text())
        assert (data["license"], data["summary"]) == ("MIT", "S")
        assert len(data["platforms"]) == 2

    def test_append_hwh_asks_only_the_runtime(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        first = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", "out"], _BUILD_INPUT)
        assert first.exit_code == 0, first.output

        result = _invoke_build(tmp_path, monkeypatch, _ZCU104_INFO, ["--output", "out", "--append"], "linux-fpgamgr\n")

        assert result.exit_code == 0, result.output
        assert "Design name" not in result.output
        data = yaml.safe_load((tmp_path / "out" / "fabricgate-index.yaml").read_text())
        assert [entry["platform"] for entry in data["platforms"]] == ["zcu104/pynq", "zcu104/linux-fpgamgr"]

    @pytest.mark.parametrize(
        ("args", "expected"),
        [
            pytest.param(["--append"], ["--append", "--output"], id="no-output"),
            pytest.param(
                ["--output", "out", "--append", "--version", "1.0.0"], ["--version", "--append"], id="version"
            ),
            pytest.param(
                ["--output", "out", "--append", "--namespace", "x"], ["--namespace", "--append"], id="namespace"
            ),
            pytest.param(["--output", "out", "--append", "--tags", "a"], ["--tags", "--append"], id="tags"),
        ],
    )
    def test_append_usage_errors(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str], expected: list[str]
    ) -> None:
        npq = _write_npq(tmp_path / "g9")
        monkeypatch.chdir(tmp_path)

        result = CliRunner().invoke(build_cmd, [str(npq.parent), "--npq", str(npq), *args], input="")

        assert result.exit_code == 2, result.output
        for text in expected:
            assert text in result.output
        assert not (tmp_path / "out").exists()

    def test_append_without_an_index_exits_1(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "g9")
        (tmp_path / "out").mkdir()
        monkeypatch.chdir(tmp_path)

        result = _append_npq(npq)

        assert result.exit_code == 1, result.output
        assert "Nothing to append to" in result.output
        assert not (tmp_path / "out" / "tangnano9k").exists()

    def test_append_existing_platform_exits_1_and_writes_nothing(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        npq = _write_npq(tmp_path / "g9")
        assert _invoke_npq_build(tmp_path, monkeypatch, npq, "--output", "out").exit_code == 0
        written = [tmp_path / "out" / "fabricgate-index.yaml", tmp_path / "out" / "tangnano9k/nanopynq/manifest.yaml"]
        before = [(path.stat().st_mtime_ns, path.read_bytes()) for path in written]

        result = _append_npq(npq)

        assert result.exit_code == 1, result.output
        assert "tangnano9k/nanopynq is already in" in result.output
        assert [(path.stat().st_mtime_ns, path.read_bytes()) for path in written] == before

    def test_append_invalid_index_exits_3(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _invoke_npq_build(tmp_path, monkeypatch, _write_npq(tmp_path / "g9"), "--output", "out").exit_code == 0
        index_path = tmp_path / "out" / "fabricgate-index.yaml"
        data = yaml.safe_load(index_path.read_text())
        index_path.write_text(yaml.safe_dump({**data, "platforms": []}))

        result = _append_npq(_write_npq(tmp_path / "g20", board="tangnano20k"))

        assert result.exit_code == 3, result.output
        assert not (tmp_path / "out" / "tangnano20k").exists()

    def test_append_writes_back_to_a_yml_index(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _invoke_npq_build(tmp_path, monkeypatch, _write_npq(tmp_path / "g9"), "--output", "out").exit_code == 0
        yml = tmp_path / "out" / "fabricgate-index.yml"
        (tmp_path / "out" / "fabricgate-index.yaml").rename(yml)

        result = _append_npq(_write_npq(tmp_path / "g20", board="tangnano20k"))

        assert result.exit_code == 0, result.output
        data = yaml.safe_load(yml.read_text())
        assert [entry["platform"] for entry in data["platforms"]] == ["tangnano9k/nanopynq", "tangnano20k/nanopynq"]
        assert not (tmp_path / "out" / "fabricgate-index.yaml").exists()

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
    @pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root can look into any folder")
    def test_append_unreadable_output_exits_4(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        npq = _write_npq(tmp_path / "g9")
        out = tmp_path / "out"
        out.mkdir()
        out.chmod(0o600)  # no search permission: the index cannot even be looked up
        monkeypatch.chdir(tmp_path)
        try:
            result = _append_npq(npq)
        finally:
            out.chmod(0o700)

        assert result.exit_code == 4, result.output
        assert "Cannot read the design index" in result.output

    def test_append_index_symlink_exits_3(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """A dangling link is not "no index": push refuses it as a link, and so does --append."""
        npq = _write_npq(tmp_path / "g9")
        (tmp_path / "out").mkdir()
        (tmp_path / "out" / "fabricgate-index.yaml").symlink_to("missing.yaml")
        monkeypatch.chdir(tmp_path)

        result = _append_npq(npq)

        assert result.exit_code == 3, result.output
        assert "is a symbolic link" in result.output

    def test_append_dry_run_shows_the_merged_index(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        assert _invoke_npq_build(tmp_path, monkeypatch, _write_npq(tmp_path / "g9"), "--output", "out").exit_code == 0
        index_path = tmp_path / "out" / "fabricgate-index.yaml"
        before = index_path.read_bytes()

        result = _append_npq(_write_npq(tmp_path / "g20", board="tangnano20k"), "--dry-run")

        assert result.exit_code == 0, result.output
        shown = result.output.split("--- fabricgate-index.yaml ---", 1)[1].split("--- tangnano20k", 1)[0]
        assert [entry["platform"] for entry in yaml.safe_load(shown)["platforms"]] == [
            "tangnano9k/nanopynq",
            "tangnano20k/nanopynq",
        ]
        assert index_path.read_bytes() == before
        assert not (tmp_path / "out" / "tangnano20k").exists()
