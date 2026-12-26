"""The characters of ``README.md`` are checked before push sends anything."""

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
from fabricgate.client.publisher import MAX_README_BYTES, PublishError, collect_artifacts, load_design_index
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


@pytest.mark.parametrize("name", ["invalid-utf8", "too-large"])
def test_push_refuses_bad_size_or_encoding_readme_before_sending(
    project: Path, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    sent: list[httpx2.Request] = []

    def _record(_client: httpx2.Client, request: httpx2.Request, **_kwargs: object) -> httpx2.Response:
        sent.append(request)
        raise httpx2.ConnectError("no network in this test", request=request)

    monkeypatch.setattr(httpx2.Client, "send", _record)
    monkeypatch.setenv("FABRICGATE_TOKEN", "fgk_not_a_real_key")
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
