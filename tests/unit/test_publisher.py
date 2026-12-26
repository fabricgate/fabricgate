"""Pre-flight checks in ``publisher.py`` before push sends anything."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx2
import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from fabricgate.cli.main import main
from fabricgate.client.publisher import (
    MAX_README_BYTES,
    MAX_YAML_PART_BYTES,
    PublishError,
    collect_artifacts,
    load_design_index,
    promote_platforms,
)
from fabricgate.models.api.requests import DesignReadmeUpdateRequest

_REFUSED = {
    "double-bom": ("\ufeff\ufeff# Blink\n", "\ufeff"),
    "mid-text-bom": ("# Bl\ufeffink\n", "\ufeff"),
    "leading-and-later-bom": ("\ufeff# Blink\n\ufeff", "\ufeff"),
    "zero-width-space": ("# Bl\u200bink\n", "\u200b"),
    "bidi-override": ("# Blink\n\nsafe\u202eexe\n", "\u202e"),
    "escape": ("# Blink\x1b[2J\n", "\x1b"),
    "nul": ("# Blink\x00\n", "\x00"),
    "lone-cr": ("# Blink\rBlank\n", "\r"),
}

_ACCEPTED = {
    "empty": "",
    "crlf": "# Blink\r\n\r\nSee the LED blink.\r\n",
    "lf-and-tab": "# Blink\n\n\tmake\n",
    "japanese": "# 点滅\n\nLED\u3000が点滅します。\n",
    "zwj-emoji": "👨\u200d👩\u200d👧\u200d👦\n",
    "zwnj": "می\u200cخواهم\n",  # noqa: RUF001
}


@pytest.fixture
def project(tmp_path: Path) -> Path:
    """A project that push accepts, without a README."""
    platform_dir = tmp_path / "xc7z020" / "pynq"
    platform_dir.mkdir(parents=True)
    artifacts = {}
    for key, name, content in (("bitstream", "design.bit", b"\x00\x01"), ("hwh", "design.hwh", b"<hwh/>")):
        (platform_dir / name).write_bytes(content)
        artifacts[key] = {"file": name, "sha256": hashlib.sha256(content).hexdigest()}
    manifest = {
        "schema": "fabricgate-platform/v1",
        "runtime": "pynq",
        "board": "xc7z020",
        "design_ref": "ns/blink:1.0.0",
        "artifacts": artifacts,
    }
    (platform_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest), encoding="utf-8")
    index = {
        "schema": "fabricgate-index/v1",
        "name": "ns/blink",
        "version": "1.0.0",
        "platforms": [{"platform": "xc7z020/pynq", "digest": "sha256:" + "a" * 64}],
    }
    (tmp_path / "fabricgate-index.yaml").write_text(yaml.safe_dump(index), encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize(("text", "char"), _REFUSED.values(), ids=_REFUSED)
def test_refuses_what_the_readme_request_refuses(project: Path, text: str, char: str) -> None:
    (project / "README.md").write_bytes(text.encode())
    index, _ = load_design_index(project)
    with pytest.raises(PublishError) as exc:
        collect_artifacts(project, index)
    assert "README.md" in str(exc.value)
    assert f"(U+{ord(char):04X})" in str(exc.value)
    assert char not in str(exc.value)
    with pytest.raises(ValidationError):
        DesignReadmeUpdateRequest(readme=text)


@pytest.mark.parametrize("text", _ACCEPTED.values(), ids=_ACCEPTED)
def test_sends_an_accepted_readme_unchanged(project: Path, text: str) -> None:
    (project / "README.md").write_bytes(text.encode())
    index, _ = load_design_index(project)
    assert collect_artifacts(project, index)["readme"] == text.encode()
    assert DesignReadmeUpdateRequest(readme=text).readme == text


@pytest.mark.parametrize("text", _ACCEPTED.values(), ids=_ACCEPTED)
def test_strips_a_single_leading_bom(project: Path, text: str) -> None:
    content = b"\xef\xbb\xbf" + text.encode()
    (project / "README.md").write_bytes(content)
    index, _ = load_design_index(project)
    assert collect_artifacts(project, index)["readme"] == text.encode()
    assert DesignReadmeUpdateRequest(readme=content.decode()).readme == text
    assert (project / "README.md").read_bytes() == content  # the file on disk is not changed


@pytest.mark.parametrize("name", ["double-bom", "mid-text-bom", "zero-width-space", "bidi-override"])
def test_push_sends_nothing(project: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    sent: list[httpx2.Request] = []

    def _record(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
        sent.append(request)
        raise httpx2.ConnectError("no network in this test", request=request)

    monkeypatch.setattr(httpx2.Client, "send", _record)
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
    text, char = _REFUSED[name]
    (project / "README.md").write_bytes(text.encode())
    result = CliRunner().invoke(main, ["push", str(project)])
    assert result.exit_code == 3, result.output
    assert sent == []
    assert f"U+{ord(char):04X}" in result.output
    assert char not in result.output

    # Without the README the same project does get as far as a request, so the README is what stopped it.
    (project / "README.md").unlink()
    CliRunner().invoke(main, ["push", str(project)])
    assert sent


_BAD_README_BYTES = {
    "double-bom": "\ufeff\ufeff# Blink\n".encode(),
    "mid-text-bom": "# Bl\ufeffink\n".encode(),
    "zero-width-space": "# Bl\u200bink\n".encode(),
    "bidi-override": "# Blink\n\nsafe\u202eexe\n".encode(),
    "escape": b"# Blink\x1b[2J\n",
    "nul": b"# Blink\x00\n",
    "lone-cr": b"# Blink\rBlank\n",
    "invalid-utf8": b"\xff\xfe# Blink\n",
    "too-large": b"a" * (MAX_README_BYTES + 1),
}


@pytest.mark.parametrize(
    "content",
    [*_BAD_README_BYTES.values(), b"\xef\xbb\xbf# Blink\n", b"# Blink\n"],
    ids=[*_BAD_README_BYTES, "leading-bom", "valid"],
)
def test_collect_artifacts_skips_readme_when_excluded(project: Path, content: bytes) -> None:
    (project / "README.md").write_bytes(content)
    index, _ = load_design_index(project)
    files = collect_artifacts(project, index, include_readme=False)
    assert "readme" not in files
    assert "platform:xc7z020/pynq:manifest" in files


@pytest.mark.parametrize("kind", ["symlink", "directory"])
def test_collect_artifacts_skips_non_regular_readme_when_excluded(
    project: Path, tmp_path_factory: pytest.TempPathFactory, kind: str
) -> None:
    readme = project / "README.md"
    if kind == "symlink":
        outside = tmp_path_factory.mktemp("outside") / "README.md"
        outside.write_text("# outside\n", encoding="utf-8")
        readme.symlink_to(outside)
    else:
        readme.mkdir()
    index, _ = load_design_index(project)

    files = collect_artifacts(project, index, include_readme=False)
    assert "readme" not in files
    with pytest.raises(PublishError):
        collect_artifacts(project, index)


def _block_http(monkeypatch: pytest.MonkeyPatch) -> list[httpx2.Request]:
    sent: list[httpx2.Request] = []

    def _record(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
        sent.append(request)
        raise httpx2.ConnectError("no network in this test", request=request)

    monkeypatch.setattr(httpx2.Client, "send", _record)
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
    return sent


@pytest.mark.parametrize("name", ["invalid-utf8", "too-large"])
def test_push_refuses_bad_size_or_encoding_readme_before_sending(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    sent = _block_http(monkeypatch)
    (project / "README.md").write_bytes(_BAD_README_BYTES[name])
    result = CliRunner().invoke(main, ["push", str(project)])
    assert result.exit_code == 3, result.output
    assert sent == []


@pytest.mark.parametrize(
    "content",
    [
        b"\xef\xbb\xbf# Blink\n",
        _BAD_README_BYTES["double-bom"],
        _BAD_README_BYTES["mid-text-bom"],
        _BAD_README_BYTES["zero-width-space"],
        _BAD_README_BYTES["bidi-override"],
        _BAD_README_BYTES["invalid-utf8"],
        _BAD_README_BYTES["too-large"],
    ],
    ids=[
        "leading-bom",
        "double-bom",
        "mid-text-bom",
        "zero-width-space",
        "bidi-override",
        "invalid-utf8",
        "too-large",
    ],
)
def test_push_add_platform_succeeds_regardless_of_readme(
    project: Path, monkeypatch: pytest.MonkeyPatch, content: bytes
) -> None:
    requests: list[httpx2.Request] = []

    def _respond(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
        requests.append(request)
        path = request.url.path
        if path.endswith("/uploads"):
            payload = json.loads(request.content)
            uploads = [
                {
                    "filename": item["filename"],
                    "sha256": item["sha256"],
                    "url": None,
                    "headers": {},
                    "expires_in": 900,
                }
                for item in payload["artifacts"]
            ]
            return httpx2.Response(200, json={"uploads": uploads}, request=request)
        if path.endswith("/platforms/xc7z020/pynq"):
            return httpx2.Response(
                201,
                json={
                    "name": "ns/blink",
                    "version": "1.0.0",
                    "platform": "xc7z020/pynq",
                    "published_at": "2026-01-01T00:00:00Z",
                },
                request=request,
            )
        return httpx2.Response(404, json={"error": {"code": "NOT_FOUND", "message": "not found"}}, request=request)

    monkeypatch.setattr(httpx2.Client, "send", _respond)
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
    (project / "README.md").write_bytes(content)

    result = CliRunner().invoke(main, ["push", str(project), "--add-platform", "xc7z020/pynq"])
    assert result.exit_code == 0, result.output
    assert "Added to ns/blink:1.0.0: xc7z020/pynq" in result.output
    add_requests = [req for req in requests if req.url.path.endswith("/platforms/xc7z020/pynq")]
    assert len(add_requests) == 1
    body = add_requests[0].read()
    assert b'name="manifest"' in body
    assert b'name="readme"' not in body


def _pad_yaml_to_exact_bytes(path: Path, target_bytes: int) -> bytes:
    """Pad a YAML mapping with top-level extra items so ``yaml.safe_dump(..., sort_keys=False)`` hits *target_bytes*."""
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # Top-level unknown keys are ignored by DesignIndex / PlatformManifest models while kept by load_yaml / safe_dump.
    data["padding"] = []
    header_len = len(yaml.safe_dump({**data, "padding": ["a"]}, sort_keys=False).encode("utf-8")) - len(b"- a\n")
    remaining = target_bytes - header_len
    assert remaining >= 64, f"target_bytes={target_bytes} too small for {path}"
    # Each `- <60 chars>\n` item is 63 bytes and never line-wraps under PyYAML's 80-char width.
    full, rem = divmod(remaining, 63)
    items = ["a" * 60] * full
    if rem == 0:
        pass
    elif rem >= 4:
        items.append("a" * (rem - 3))
    else:
        # Split the last 63-byte item + remainder into two safe short items so each has at least 1 char.
        items.pop()
        total = 63 + rem
        first = total // 2
        second = total - first
        items.extend(["a" * (first - 3), "a" * (second - 3)])
    data["padding"] = items
    rendered = yaml.safe_dump(data, sort_keys=False).encode("utf-8")
    assert len(rendered) == target_bytes
    path.write_bytes(rendered)
    return rendered


def test_accepts_index_and_manifest_at_exact_16_kib_limit(project: Path) -> None:
    _pad_yaml_to_exact_bytes(project / "fabricgate-index.yaml", MAX_YAML_PART_BYTES)
    _pad_yaml_to_exact_bytes(project / "xc7z020" / "pynq" / "manifest.yaml", MAX_YAML_PART_BYTES)
    index, _ = load_design_index(project)
    files = collect_artifacts(project, index)
    assert len(files["index"]) == MAX_YAML_PART_BYTES
    assert len(files["platform:xc7z020/pynq:manifest"]) == MAX_YAML_PART_BYTES


def test_rejects_oversized_design_index_before_any_http_request(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index_path = project / "fabricgate-index.yaml"
    _pad_yaml_to_exact_bytes(index_path, MAX_YAML_PART_BYTES + 1)
    index, _ = load_design_index(project)
    with pytest.raises(PublishError, match=f"fabricgate-index\\.yaml.*{MAX_YAML_PART_BYTES}"):
        collect_artifacts(project, index)

    sent = _block_http(monkeypatch)
    result = CliRunner().invoke(main, ["push", str(project)])
    assert result.exit_code == 3, result.output
    assert sent == []
    assert str(MAX_YAML_PART_BYTES) in result.output

    # Shrinking to the exact 16 KiB limit lets push proceed to the first HTTP request.
    _pad_yaml_to_exact_bytes(index_path, MAX_YAML_PART_BYTES)
    CliRunner().invoke(main, ["push", str(project)])
    assert sent


def test_rejects_oversized_platform_manifest_before_any_http_request(
    project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    _pad_yaml_to_exact_bytes(manifest_path, MAX_YAML_PART_BYTES + 1)
    index, _ = load_design_index(project)
    with pytest.raises(PublishError, match=f"manifest\\.yaml.*{MAX_YAML_PART_BYTES}"):
        collect_artifacts(project, index)

    sent = _block_http(monkeypatch)
    result = CliRunner().invoke(main, ["push", str(project)])
    assert result.exit_code == 3, result.output
    assert sent == []
    assert str(MAX_YAML_PART_BYTES) in result.output

    # Shrinking to the exact 16 KiB limit lets push proceed to the first HTTP request.
    _pad_yaml_to_exact_bytes(manifest_path, MAX_YAML_PART_BYTES)
    CliRunner().invoke(main, ["push", str(project)])
    assert sent


def test_add_platform_checks_manifest_size_but_skips_index_size(project: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    sent = _block_http(monkeypatch)
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    index_path = project / "fabricgate-index.yaml"

    # Oversized manifest is refused before any HTTP request even with --add-platform.
    _pad_yaml_to_exact_bytes(manifest_path, MAX_YAML_PART_BYTES + 1)
    result = CliRunner().invoke(main, ["push", str(project), "--add-platform", "xc7z020/pynq"])
    assert result.exit_code == 3, result.output
    assert sent == []
    assert str(MAX_YAML_PART_BYTES) in result.output

    # Once the manifest fits, an oversized index does not block --add-platform because index is not sent.
    _pad_yaml_to_exact_bytes(manifest_path, MAX_YAML_PART_BYTES)
    _pad_yaml_to_exact_bytes(index_path, MAX_YAML_PART_BYTES + 1)
    CliRunner().invoke(main, ["push", str(project), "--add-platform", "xc7z020/pynq"])
    assert sent


def test_promote_platforms_rejects_oversized_rewritten_manifest(project: Path) -> None:
    # Start with a custom-* platform whose manifest is right at 16 KiB; promoting to a longer board_id pushes it over.
    custom_dir = project / "custom-a" / "pynq"
    custom_dir.mkdir(parents=True)
    for name in ("design.bit", "design.hwh"):
        (custom_dir / name).write_bytes((project / "xc7z020" / "pynq" / name).read_bytes())
    manifest = yaml.safe_load((project / "xc7z020" / "pynq" / "manifest.yaml").read_text(encoding="utf-8"))
    manifest["board"] = "custom-a"
    (custom_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    _pad_yaml_to_exact_bytes(custom_dir / "manifest.yaml", MAX_YAML_PART_BYTES)

    index_data = yaml.safe_load((project / "fabricgate-index.yaml").read_text(encoding="utf-8"))
    index_data["platforms"] = [{"platform": "custom-a/pynq", "digest": "sha256:" + "a" * 64}]
    (project / "fabricgate-index.yaml").write_text(yaml.safe_dump(index_data, sort_keys=False), encoding="utf-8")

    index, _ = load_design_index(project)
    files = collect_artifacts(project, index)
    with pytest.raises(PublishError, match=str(MAX_YAML_PART_BYTES)):
        promote_platforms(files, {"custom-a/pynq": "generic-very-long-device-family/pynq"})


def test_rejects_multibyte_utf8_manifest_and_post_placeholder_fill_growth(project: Path) -> None:
    manifest_path = project / "xc7z020" / "pynq" / "manifest.yaml"
    data = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
    # Japanese characters are 3 UTF-8 bytes each, so < 16384 chars still exceeds 16384 UTF-8 bytes.
    data["padding"] = ["あ" * 20] * 265
    rendered = yaml.safe_dump(data, sort_keys=False, allow_unicode=True)
    assert len(rendered) < MAX_YAML_PART_BYTES
    assert len(rendered.encode("utf-8")) > MAX_YAML_PART_BYTES
    manifest_path.write_text(rendered, encoding="utf-8")

    index, _ = load_design_index(project)
    with pytest.raises(PublishError, match=f"manifest\\.yaml.*{MAX_YAML_PART_BYTES}"):
        collect_artifacts(project, index)

    # A manifest that starts below 16 KiB with a short placeholder sha256 (`"0" * 64` or `"pending"`)
    # must also be checked AFTER placeholder replacement expands/rewrites it.
    data = yaml.safe_load(
        yaml.safe_dump(
            {
                "schema": "fabricgate-platform/v1",
                "runtime": "pynq",
                "board": "xc7z020",
                "design_ref": "ns/blink:1.0.0",
                "artifacts": {
                    "bitstream": {"file": "design.bit", "sha256": "0" * 64},
                    "hwh": {"file": "design.hwh", "sha256": "0" * 64},
                },
            },
            sort_keys=False,
        )
    )
    manifest_path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
    # Pad to exact 16 KiB with compact single-quoted placeholder that yaml.safe_dump rewrites as 64-hex + longer line
    # or with compact inline mapping (`{file: design.bit, sha256: ...}`) that expands across lines on safe_dump.
    compact_text = (
        "schema: fabricgate-platform/v1\n"
        "runtime: pynq\n"
        "board: xc7z020\n"
        "design_ref: ns/blink:1.0.0\n"
        "artifacts: {bitstream: {file: design.bit, sha256: '" + "0" * 64 + "'}, "
        "hwh: {file: design.hwh, sha256: '" + "0" * 64 + "'}}\n"
        "padding:\n"
    )
    # Build raw file <= 16 KiB whose expanded safe_dump output after placeholder fill exceeds 16 KiB.
    line = "- " + "a" * 60 + "\n"
    count = (MAX_YAML_PART_BYTES - len(compact_text.encode("utf-8"))) // len(line)
    raw = (compact_text + line * count).encode("utf-8")
    assert len(raw) <= MAX_YAML_PART_BYTES
    manifest_path.write_bytes(raw)
    with pytest.raises(PublishError, match=f"manifest\\.yaml.*{MAX_YAML_PART_BYTES}"):
        collect_artifacts(project, index)


def test_promote_platforms_rejects_oversized_rewritten_design_index(project: Path) -> None:
    custom_dir = project / "custom-a" / "pynq"
    custom_dir.mkdir(parents=True)
    for name in ("design.bit", "design.hwh"):
        (custom_dir / name).write_bytes((project / "xc7z020" / "pynq" / name).read_bytes())
    manifest = yaml.safe_load((project / "xc7z020" / "pynq" / "manifest.yaml").read_text(encoding="utf-8"))
    manifest["board"] = "custom-a"
    (custom_dir / "manifest.yaml").write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")

    index_path = project / "fabricgate-index.yaml"
    index_data = yaml.safe_load(index_path.read_text(encoding="utf-8"))
    index_data["platforms"] = [{"platform": "custom-a/pynq", "digest": "sha256:" + "a" * 64}]
    index_path.write_text(yaml.safe_dump(index_data, sort_keys=False), encoding="utf-8")
    _pad_yaml_to_exact_bytes(index_path, MAX_YAML_PART_BYTES)

    index, _ = load_design_index(project)
    files = collect_artifacts(project, index)
    assert len(files["index"]) == MAX_YAML_PART_BYTES
    with pytest.raises(PublishError, match=f"Design Index.*{MAX_YAML_PART_BYTES}"):
        promote_platforms(files, {"custom-a/pynq": "generic-very-long-device-family/pynq"})
