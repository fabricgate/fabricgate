"""The characters of ``README.md`` are checked before push sends anything."""

from __future__ import annotations

import hashlib
from pathlib import Path

import httpx2
import pytest
import yaml
from click.testing import CliRunner
from pydantic import ValidationError

from fabricgate.cli.main import main
from fabricgate.client.publisher import PublishError, collect_artifacts, load_design_index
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
