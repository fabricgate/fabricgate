"""Unit tests for models."""

from __future__ import annotations

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

import pytest
import yaml
from pydantic import ValidationError

from fabricgate._version import __version__
from fabricgate.models.cli import (
    CacheEntry,
    CacheIndex,
    Credentials,
    DesignInfo,
    PullResult,
    RegistryConfig,
    SearchResult,
    VerificationItem,
    VerificationResult,
)
from fabricgate.models.common import (
    SPDX_LICENSE_IDS,
    Pagination,
    SpdxExpression,
    SpeedGrade,
    extract_spdx_identifiers,
    find_unknown_spdx_ids,
)
from fabricgate.models.design_index import DesignIndex, PlatformEntry
from fabricgate.models.platform_manifest import (
    ArtifactRef,
    Interface,
    LinuxFpgamgrManifest,
    NanopynqManifest,
    ProgrammerManifest,
    PynqManifest,
    parse_platform_manifest,
    top_level_file_refs,
)

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
_NPQ_REF = {"file": "blink.npq", "sha256": "33" * 32}


# ---------------------------------------------------------------------------
# Version
# ---------------------------------------------------------------------------


def test_version_is_a_release_version():
    # The literal lives in pyproject.toml; test_release_hygiene.py asserts the two
    # agree. Pinning the number here too would just break on every bump.
    assert re.fullmatch(r"\d+\.\d+\.\d+(\.dev\d+)?", __version__), __version__


# ---------------------------------------------------------------------------
# common.py
# ---------------------------------------------------------------------------


class TestCommonTypes:
    def test_speed_grade(self):
        sg = SpeedGrade(min="-2", tested=["-2", "-3"])
        assert sg.min == "-2"
        assert sg.tested == ["-2", "-3"]

    def test_pagination(self):
        p = Pagination(total=100, page=1, per_page=20)
        assert p.total == 100

    def test_pagination_invalid(self):
        with pytest.raises(ValidationError):
            Pagination(total=-1, page=1, per_page=20)

    def test_fabricgate_model_forbids_extra(self):
        with pytest.raises(ValidationError):
            SpeedGrade(min="-1", unknown_field="bad")


class TestApiResponseExtraPolicy:
    """ADR-014: API response models tolerate unknown fields (tolerant reader);
    request / local-validation models keep extra="forbid"."""

    @staticmethod
    def _minimal_version_detail_payload() -> dict:
        return {
            "schema": "fabricgate-index/v1",
            "name": "acme/blink",
            "version": "1.0.0",
            "platforms": [
                {
                    "platform": "xczu7ev/pynq",
                    "digest": "sha256:" + "ab" * 32,
                }
            ],
            "published_at": datetime(2026, 1, 1, tzinfo=UTC),
        }

    def test_version_detail_response_unknown_top_level_field_ignored(self):
        """Unknown top-level field in an API response payload is ignored, not rejected."""
        from fabricgate.models.api.responses import VersionDetailResponse

        payload = self._minimal_version_detail_payload()
        payload["x_future_field"] = "added-by-newer-registry"

        resp = VersionDetailResponse.model_validate(payload)

        assert resp.name == "acme/blink"
        assert not hasattr(resp, "x_future_field")

    def test_api_platform_entry_unknown_nested_field_ignored(self):
        """Unknown field nested in platforms[] (ApiPlatformEntry) is ignored."""
        from fabricgate.models.api.responses import VersionDetailResponse

        payload = self._minimal_version_detail_payload()
        payload["platforms"][0]["x_future_field"] = "ignored"

        resp = VersionDetailResponse.model_validate(payload)

        assert resp.platforms[0].platform == "xczu7ev/pynq"
        assert not hasattr(resp.platforms[0], "x_future_field")

    def test_error_response_unknown_fields_ignored(self):
        """ErrorResponse tolerates unknown fields at both nesting levels."""
        from fabricgate.models.api.errors import ErrorResponse

        resp = ErrorResponse.model_validate(
            {
                "error": {
                    "code": "NOT_FOUND",
                    "message": "design not found",
                    "unknown": "extra-detail",
                },
                "unknown_top": True,
            }
        )

        assert resp.error.code == "NOT_FOUND"
        assert resp.error.message == "design not found"

    def test_request_model_still_forbids_extra(self):
        """Request models keep extra="forbid" (strict external input validation)."""
        from fabricgate.models.api.requests import YankRequest

        with pytest.raises(ValidationError):
            YankRequest.model_validate({"reason": "bad build", "unknown_field": "x"})

    def test_local_platform_entry_still_forbids_extra(self):
        """Local Design Index PlatformEntry keeps extra="forbid" (contrast to ApiPlatformEntry)."""
        with pytest.raises(ValidationError):
            PlatformEntry.model_validate(
                {
                    "platform": "xczu7ev/pynq",
                    "digest": "sha256:" + "ab" * 32,
                    "unknown_field": "x",
                }
            )

    def test_api_response_model_inherits_strict(self):
        """ApiResponseModel inherits strict=True: type coercion stays disallowed."""
        from fabricgate.models.api.errors import ErrorDetail

        with pytest.raises(ValidationError):
            ErrorDetail(code=123, message="x")

    def test_api_platform_entry_inherits_strict(self):
        """ApiPlatformEntry keeps strict=True despite its own ConfigDict override."""
        from fabricgate.models.api.responses import ApiPlatformEntry

        entry = self._minimal_version_detail_payload()["platforms"][0]
        entry["size"] = "123"  # str where int expected

        with pytest.raises(ValidationError):
            ApiPlatformEntry.model_validate(entry)


class TestSpdxExpression:
    """SPDX license expression validation (MODEL-SPDX-001)."""

    @pytest.mark.parametrize(
        "expr",
        [
            "MIT",
            "Apache-2.0",
            "GPL-2.0-only",
            "BSD-3-Clause",
            "MIT AND Apache-2.0",
            "MIT OR GPL-2.0-only",
            "GPL-2.0-only WITH Classpath-exception-2.0",
            "LicenseRef-custom",
            "MIT AND Apache-2.0 AND BSD-3-Clause",
        ],
    )
    def test_valid_expressions(self, expr):
        """Valid SPDX expressions pass validation."""
        from pydantic import TypeAdapter

        ta = TypeAdapter(SpdxExpression)
        assert ta.validate_python(expr) == expr

    @pytest.mark.parametrize(
        "expr",
        [
            "",
            " ",
            "MIT AND",
            "AND MIT",
            "MIT and Apache-2.0",
            "MIT/Apache-2.0",
        ],
    )
    def test_invalid_expressions(self, expr):
        """Invalid SPDX expressions fail validation."""
        from pydantic import TypeAdapter

        ta = TypeAdapter(SpdxExpression)
        with pytest.raises(ValidationError):
            ta.validate_python(expr)

    def test_none_allowed(self):
        """None is allowed (license unspecified)."""
        data = _minimal_index_data()
        data["license"] = None
        idx = DesignIndex.model_validate(data)
        assert idx.license is None

    def test_omitted_allowed(self):
        """Omitting license entirely is allowed."""
        data = _minimal_index_data()
        assert "license" not in data
        idx = DesignIndex.model_validate(data)
        assert idx.license is None

    def test_empty_string_rejected(self):
        """Empty string is not permitted for license."""
        data = _minimal_index_data()
        data["license"] = ""
        with pytest.raises(ValidationError):
            DesignIndex.model_validate(data)

    def test_max_length_512(self):
        """License field respects max_length=512."""
        from pydantic import TypeAdapter

        ta = TypeAdapter(SpdxExpression)
        long_expr = "MIT" + " AND Apache-2.0" * 40  # Well over 512 chars
        assert len(long_expr) > 512
        with pytest.raises(ValidationError):
            ta.validate_python(long_expr)

    def test_design_detail_response_spdx(self):
        """DesignDetailResponse also validates SPDX."""
        from fabricgate.models.api.responses import DesignDetailResponse

        with pytest.raises(ValidationError):
            DesignDetailResponse(
                name="test-ns/test",
                license="",
                versions=[],
                created_at=datetime.now(tz=UTC),
            )

    def test_design_info_spdx(self):
        """DesignInfo also validates SPDX."""
        with pytest.raises(ValidationError):
            DesignInfo(
                name="fabricgate/blink",
                version="1.0.0",
                license="",
                platforms=[
                    PlatformEntry(
                        platform="xczu7ev/pynq",
                        digest="sha256:" + "aa" * 32,
                    )
                ],
            )

    def test_version_detail_response_spdx(self):
        """VersionDetailResponse also validates SPDX."""
        from fabricgate.models.api.responses import VersionDetailResponse

        with pytest.raises(ValidationError):
            VersionDetailResponse(
                name="test-ns/test",
                version="1.0.0",
                license="",
                platforms=[],
                published_at=datetime.now(tz=UTC),
            )


# ---------------------------------------------------------------------------
# design_index.py
# ---------------------------------------------------------------------------


def _minimal_index_data() -> dict:
    return {
        "schema": "fabricgate-index/v1",
        "name": "test-ns/test-design",
        "version": "1.0.0",
        "platforms": [
            {
                "platform": "xczu7ev/pynq",
                "digest": "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
            }
        ],
    }


class TestSpdxKnownIdentifiers:
    """SCH-SPDX-001: SPDX known-identifier warning validation."""

    def test_known_id_no_warning(self, caplog):
        """Known SPDX identifier does not produce a warning."""
        import logging

        data = _minimal_index_data()
        data["license"] = "MIT"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            DesignIndex.model_validate(data)
        assert caplog.text == ""

    def test_unknown_id_warning(self, caplog):
        """Unknown SPDX identifier produces a warning."""
        import logging

        data = _minimal_index_data()
        data["license"] = "UnknownLicense-99"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            idx = DesignIndex.model_validate(data)
        assert idx.license == "UnknownLicense-99"
        assert "UnknownLicense-99" in caplog.text
        assert "not in the published SPDX license list" in caplog.text

    def test_unknown_id_not_rejected(self):
        """Unknown SPDX identifier is accepted (not rejected)."""
        data = _minimal_index_data()
        data["license"] = "FooBar-1.0"
        idx = DesignIndex.model_validate(data)
        assert idx.license == "FooBar-1.0"

    def test_compound_with_unknown_warns_only_unknown(self, caplog):
        """Compound expression warns only for the unknown part."""
        import logging

        data = _minimal_index_data()
        data["license"] = "MIT AND FakeLicense-2.0"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            DesignIndex.model_validate(data)
        assert "FakeLicense-2.0" in caplog.text
        assert "MIT" not in caplog.text.replace("MIT AND FakeLicense-2.0", "")

    def test_licenseref_always_accepted(self, caplog):
        """LicenseRef-* user-defined references produce no warning."""
        import logging

        data = _minimal_index_data()
        data["license"] = "LicenseRef-proprietary"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            idx = DesignIndex.model_validate(data)
        assert idx.license == "LicenseRef-proprietary"
        assert caplog.text == ""

    def test_none_license_no_warning(self, caplog):
        """None license produces no warning."""
        import logging

        data = _minimal_index_data()
        data["license"] = None
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            DesignIndex.model_validate(data)
        assert caplog.text == ""

    def test_omitted_license_no_warning(self, caplog):
        """Omitted license produces no warning."""
        import logging

        data = _minimal_index_data()
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.design_index"):
            DesignIndex.model_validate(data)
        assert caplog.text == ""


class TestExtractSpdxIdentifiers:
    """Unit tests for extract_spdx_identifiers."""

    def test_single(self):
        assert extract_spdx_identifiers("MIT") == ["MIT"]

    def test_compound_and(self):
        assert extract_spdx_identifiers("MIT AND Apache-2.0") == ["MIT", "Apache-2.0"]

    def test_compound_or(self):
        assert extract_spdx_identifiers("MIT OR GPL-2.0-only") == [
            "MIT",
            "GPL-2.0-only",
        ]

    def test_with_exception(self):
        result = extract_spdx_identifiers("GPL-2.0-only WITH Classpath-exception-2.0")
        assert result == ["GPL-2.0-only", "Classpath-exception-2.0"]

    def test_triple(self):
        result = extract_spdx_identifiers("MIT AND Apache-2.0 AND BSD-3-Clause")
        assert result == ["MIT", "Apache-2.0", "BSD-3-Clause"]


class TestFindUnknownSpdxIds:
    """Unit tests for find_unknown_spdx_ids."""

    def test_all_known(self):
        assert find_unknown_spdx_ids("MIT AND Apache-2.0") == []

    def test_one_unknown(self):
        assert find_unknown_spdx_ids("MIT AND FakeLicense-1.0") == ["FakeLicense-1.0"]

    def test_licenseref_accepted(self):
        assert find_unknown_spdx_ids("LicenseRef-custom") == []

    def test_spdx_list_has_common_ids(self):
        common = {"MIT", "Apache-2.0", "GPL-3.0-only", "BSD-3-Clause", "ISC"}
        assert common.issubset(SPDX_LICENSE_IDS)

    def test_unknown_spdx_exception_id(self):
        """未知の WITH 例外 ID → unknown リストに含まれる (lines 318-320)。"""
        result = find_unknown_spdx_ids("GPL-2.0-only WITH UnknownException-1.0")
        assert "UnknownException-1.0" in result


class TestDesignIndex:
    """Design Index model tests."""

    def test_minimal_valid(self):
        idx = DesignIndex.model_validate(_minimal_index_data())
        assert idx.name == "test-ns/test-design"
        assert idx.version == "1.0.0"
        assert len(idx.platforms) == 1

    def test_full_metadata(self):
        data = _minimal_index_data()
        data.update(
            summary="Test design",
            license="MIT",
            author="Test Author",
            tags=["test", "demo"],
        )
        idx = DesignIndex.model_validate(data)
        assert idx.summary == "Test design"
        assert idx.tags == ["test", "demo"]

    @pytest.mark.parametrize("field", ["repository", "docs"])
    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/fabricgate/blink",
            "http://example.com/docs#intro",
            "https://example.com/@user/repo",
            "https://example.com:8443/a?b=c@d#e",
            "http://[::1]:8080/x",
        ],
    )
    def test_http_links_accepted(self, field: str, url: str):
        idx = DesignIndex.model_validate({**_minimal_index_data(), field: url})
        assert getattr(idx, field) == url

    @pytest.mark.parametrize("field", ["repository", "docs"])
    @pytest.mark.parametrize(
        "url",
        [
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,<script>alert(1)</script>",
            "ftp://example.com/x",
            "https://",
            "https://example.com/a b",
            " https://example.com",
            "https://user@example.com/x",
            "https://user:pw@example.com/x",
            "https://example.com\\@evil.com/",
            "https:///x",
            "https://example.com/a\x01b",
            "https://exa\x7fmple.com/",
            "https://exa\ufeffmple.com/",  # in \s of JavaScript only (#328)
            "https://example.com/a\ufeffb",
            "https://example.com/a\x85b",  # in \s of pydantic only (#328)
            "https://exa\x85mple.com/",
        ],
    )
    def test_non_http_links_rejected(self, field: str, url: str):
        """repository / docs are shown as links, so only http(s) URLs are accepted (#47).

        No user name or password either, and no control characters.
        """
        with pytest.raises(ValidationError, match=field):
            DesignIndex.model_validate({**_minimal_index_data(), field: url})

    def test_duplicate_platform_rejected(self):
        data = _minimal_index_data()
        data["platforms"].append(data["platforms"][0].copy())
        with pytest.raises(ValidationError, match="Duplicate platform"):
            DesignIndex.model_validate(data)

    def test_empty_platforms_rejected(self):
        data = _minimal_index_data()
        data["platforms"] = []
        with pytest.raises(ValidationError):
            DesignIndex.model_validate(data)

    def test_invalid_name_format(self):
        data = _minimal_index_data()
        data["name"] = "UPPERCASE/bad"
        with pytest.raises(ValidationError):
            DesignIndex.model_validate(data)

    def test_invalid_version_format(self):
        data = _minimal_index_data()
        data["version"] = "1.0.0-alpha"
        with pytest.raises(ValidationError):
            DesignIndex.model_validate(data)

    def test_invalid_schema(self):
        data = _minimal_index_data()
        data["schema"] = "fabricgate-index/v2"
        with pytest.raises(ValidationError):
            DesignIndex.model_validate(data)

    def test_yaml_roundtrip(self):
        idx = DesignIndex.model_validate(_minimal_index_data())
        yaml_str = idx.to_yaml()
        idx2 = DesignIndex.from_yaml(yaml_str)
        assert idx2.name == idx.name
        assert idx2.version == idx.version
        assert idx2.platforms[0].digest == idx.platforms[0].digest

    def test_from_fixture_yaml(self):
        content = (FIXTURES / "sample_index.yaml").read_text()
        idx = DesignIndex.from_yaml(content)
        assert idx.name == "fabricgate/blink"
        assert idx.version == "1.0.0"
        assert len(idx.platforms) == 2

    def test_extra_fields_ignored(self):
        data = _minimal_index_data()
        data["future_field"] = "should be ignored"
        idx = DesignIndex.model_validate(data)
        assert idx.name == "test-ns/test-design"

    # ------------------------------------------------------------------
    # XSS / unsafe HTML rejection tests
    # ------------------------------------------------------------------

    @pytest.mark.parametrize(
        "payload",
        [
            "<script>alert(1)</script>",
            "<Script SRC=http://evil.com/xss.js></Script>",
            "<img src=x onerror=alert(1)>",
            "<svg onload=alert(document.cookie)>",
            "<iframe src=javascript:alert(1)>",
            "<b>bold</b>",
            "onclick=alert(1)",
            "onerror=evil()",
            "onmouseover = bad()",
            "javascript:void(0)",
            "JAVASCRIPT:alert('xss')",
            "vbscript:msgbox(1)",
            "<!--comment-->",
            "<!DOCTYPE html>",
        ],
    )
    def test_summary_rejects_unsafe_html(self, payload: str) -> None:
        data = _minimal_index_data()
        data["summary"] = payload
        with pytest.raises(ValidationError, match="HTML tags and unsafe content"):
            DesignIndex.model_validate(data)

    @pytest.mark.parametrize(
        "safe_text",
        [
            "# Markdown heading",
            "**bold** and *italic*",
            "`code snippet`",
            "A & B comparison",
            "Score: 100%",
            "Works with voltage ≥ 1.8V",
            "High-speed FPGA design v2.0",
            "Supports on-board LEDs",
        ],
    )
    def test_summary_allows_safe_text(self, safe_text: str) -> None:
        data = _minimal_index_data()
        data["summary"] = safe_text
        idx = DesignIndex.model_validate(data)
        assert idx.summary == safe_text

    def test_summary_none_allowed(self) -> None:
        data = _minimal_index_data()
        # summary defaults to None — should pass validation
        idx = DesignIndex.model_validate(data)
        assert idx.summary is None


@pytest.mark.parametrize(
    ("model", "field", "base"),
    [
        ("fabricgate.models.api.requests:NamespaceCreateRequest", "display_name", {"name": "test-ns"}),
        ("fabricgate.models.api.requests:NamespaceUpdateRequest", "display_name", {}),
        ("fabricgate.models.api.requests:YankRequest", "reason", {}),
        ("fabricgate.models.api.requests:BatchYankRequest", "reason", {"versions": ["1.0.0"]}),
        ("fabricgate.models.api.requests:DeprecateRequest", "deprecation_message", {}),
        ("fabricgate.models.api.requests:BatchDeprecateRequest", "deprecation_message", {"versions": ["1.0.0"]}),
        ("fabricgate.models.api.requests:SuspendRequest", "reason", {}),
    ],
)
def test_free_text_rejects_unsafe_html(model: str, field: str, base: dict[str, object]) -> None:
    """Free text the registry stores and shows to people is checked like summary and description."""
    import importlib

    module, name = model.split(":")
    cls = getattr(importlib.import_module(module), name)
    assert getattr(cls.model_validate({**base, field: "fine text, v < 2.0"}), field) == "fine text, v < 2.0"
    with pytest.raises(ValidationError, match="HTML tags and unsafe content"):
        cls.model_validate({**base, field: "<b>bold</b>"})


@pytest.mark.parametrize("text", ["online=false in 1.0.0", "ONLINE =", "once=", "only=", "ongoing = true"])
def test_reject_unsafe_html_allows_ordinary_words_before_equals(text: str) -> None:
    """A few ordinary words that start with "on" are not refused before "=" (#328)."""
    from fabricgate.models.common import reject_unsafe_html

    assert reject_unsafe_html(text) == text


@pytest.mark.parametrize(
    "text",
    [
        "onclick=",
        "ononline=",
        "onlinex=",
        "onbeforecopy=",
        '" onbeforecopy=alert(1) x="',
        "online=false onclick=alert(1)",
        "on\u017fet=",  # U+017F folds to "s" without re.ASCII
        "onl\u0131ne=",
        "ONL\u0130NE =",
        "online\u00a0=",
    ],
)
def test_reject_unsafe_html_refuses_other_on_attributes(text: str) -> None:
    from fabricgate.models.common import reject_unsafe_html

    with pytest.raises(ValueError, match="HTML tags and unsafe content"):
        reject_unsafe_html(text)


def test_yank_reason_and_tags_take_online_equals() -> None:
    from fabricgate.models.api.requests import YankRequest

    assert YankRequest.model_validate({"reason": "online=false in 1.0.0"}).reason == "online=false in 1.0.0"
    assert DesignIndex.model_validate({**_minimal_index_data(), "tags": ["online=true"]}).tags == ["online=true"]


def test_design_index_author_takes_a_name_with_an_email() -> None:
    """The common "Name <email>" form is not HTML, so author is not checked for markup."""
    author = "Jane Doe <jane@example.com>"
    assert DesignIndex.model_validate({**_minimal_index_data(), "author": author}).author == author


def test_design_index_tags_reject_unsafe_html() -> None:
    assert DesignIndex.model_validate({**_minimal_index_data(), "tags": ["axi", "dma"]}).tags == ["axi", "dma"]
    with pytest.raises(ValidationError, match="HTML tags and unsafe content") as exc_info:
        DesignIndex.model_validate({**_minimal_index_data(), "tags": ["axi", "<img src=x>"]})
    assert exc_info.value.errors()[0]["loc"] == ("tags", 1)


class TestNamespaceCreateRequestHtmlSafety:
    """HTML safety validation tests for NamespaceCreateRequest."""

    @pytest.mark.parametrize(
        "payload",
        [
            "<script>alert('xss')</script>",
            "<img src=x onerror=alert(1)>",
            "onclick=stealCookies()",
            "javascript:alert(document.cookie)",
            "vbscript:evil()",
            "<b>some bold text</b>",
        ],
    )
    def test_description_rejects_unsafe_html(self, payload: str) -> None:
        from fabricgate.models.api.requests import NamespaceCreateRequest

        with pytest.raises(ValidationError, match="HTML tags and unsafe content"):
            NamespaceCreateRequest.model_validate({"name": "test-ns", "display_name": "Test", "description": payload})

    @pytest.mark.parametrize(
        "safe_text",
        [
            "A simple namespace for FPGA designs.",
            "Supports ## Markdown and **bold** text.",
            "Temperature range: -40°C to +85°C",
            "Power consumption < 5W",
            "",
        ],
    )
    def test_description_allows_safe_text(self, safe_text: str) -> None:
        from fabricgate.models.api.requests import NamespaceCreateRequest

        req = NamespaceCreateRequest.model_validate(
            {"name": "test-ns", "display_name": "Test", "description": safe_text}
        )
        assert req.description == safe_text

    def test_with_speed_grade(self):
        entry = PlatformEntry.model_validate(
            {
                "platform": "zcu104/pynq",
                "digest": "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
                "size": 256000,
                "speed_grade": {"min": "-2", "tested": ["-2"]},
            }
        )
        assert entry.speed_grade is not None
        assert entry.speed_grade.min == "-2"

    def test_with_shell_dependency(self):
        entry = PlatformEntry.model_validate(
            {
                "platform": "zcu104/pynq",
                "digest": "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
                "shell_dependency": {"name": "acme/shell", "version": "=1.2.3", "sha256": "ab" * 32},
            }
        )
        assert entry.shell_dependency is not None
        assert entry.shell_dependency.name == "acme/shell"
        assert entry.shell_dependency.version == "=1.2.3"
        assert entry.shell_dependency.sha256 == "ab" * 32

    def test_shell_dependency_requires_sha256(self):
        """SG-1: the ADR-009 sha256 pin is mandatory on shell_dependency."""
        with pytest.raises(ValidationError):
            PlatformEntry.model_validate(
                {
                    "platform": "zcu104/pynq",
                    "digest": "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
                    "shell_dependency": {"name": "acme/shell", "version": "=1.2.3"},
                }
            )

    def test_without_shell_dependency(self):
        entry = PlatformEntry.model_validate(
            {
                "platform": "zcu104/pynq",
                "digest": "sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
            }
        )
        assert entry.shell_dependency is None

    def test_invalid_digest(self):
        with pytest.raises(ValidationError):
            PlatformEntry.model_validate(
                {
                    "platform": "zcu104/pynq",
                    "digest": "md5:abc123",
                }
            )


# ---------------------------------------------------------------------------
# platform_manifest.py
# ---------------------------------------------------------------------------


def _pynq_manifest_data() -> dict:
    return {
        "schema": "fabricgate-platform/v1",
        "runtime": "pynq",
        "board": "zcu104",
        "design_ref": "fabricgate/blink:1.0.0",
        "artifacts": {
            "bitstream": {
                "file": "blink.bit",
                "sha256": "aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
            },
            "hwh": {
                "file": "blink.hwh",
                "sha256": "11223344112233441122334411223344112233441122334411223344112233aa",
            },
        },
    }


class TestApiKeyRequests:
    """API key request models."""

    def test_create_requires_name_and_scopes(self) -> None:
        from fabricgate.models.api.requests import ApiKeyCreateRequest

        with pytest.raises(ValidationError):
            ApiKeyCreateRequest.model_validate({"name": "", "scopes": ["public:read"]})
        with pytest.raises(ValidationError):
            ApiKeyCreateRequest.model_validate({"name": "ci", "scopes": []})
        req = ApiKeyCreateRequest.model_validate({"name": "ci", "scopes": ["ns:alice:write"]})
        assert req.expires_at is None

    @pytest.mark.parametrize(
        "model,extra",
        [("ApiKeyCreateRequest", {"scopes": ["public:read"]}), ("ApiKeyUpdateRequest", {})],
    )
    def test_name_rejects_unsafe_html(self, model: str, extra: dict[str, object]) -> None:
        from fabricgate.models.api import requests

        with pytest.raises(ValidationError, match="HTML tags and unsafe content"):
            getattr(requests, model).model_validate({"name": "<b>ci</b>", **extra})

    def test_expires_at_accepts_iso_strings_from_parsed_json(self) -> None:
        """FastAPI validates the parsed dict, so the field must take the ISO string (strict models reject it)."""
        from fabricgate.models.api.requests import ApiKeyCreateRequest, ApiKeyUpdateRequest

        raw = {"name": "ci", "scopes": ["public:read"], "expires_at": "2027-03-27T00:00:00+00:00"}
        assert ApiKeyCreateRequest.model_validate(raw).expires_at == datetime(2027, 3, 27, tzinfo=UTC)
        assert ApiKeyUpdateRequest.model_validate({"expires_at": "2027-03-27T00:00:00Z"}).expires_at is not None

    def test_update_distinguishes_null_expiry_from_unset(self) -> None:
        from fabricgate.models.api.requests import ApiKeyUpdateRequest

        assert "expires_at" in ApiKeyUpdateRequest.model_validate({"expires_at": None}).model_fields_set
        assert "expires_at" not in ApiKeyUpdateRequest.model_validate({"name": "ci"}).model_fields_set

    def test_update_rejects_scopes(self) -> None:
        from fabricgate.models.api.requests import ApiKeyUpdateRequest

        with pytest.raises(ValidationError):
            ApiKeyUpdateRequest.model_validate({"scopes": ["public:read"]})


class TestPynqManifest:
    def test_valid(self):
        m = PynqManifest.model_validate(_pynq_manifest_data())
        assert m.runtime == "pynq"
        assert m.board == "zcu104"

    def test_device_family_optional(self):
        data = {**_pynq_manifest_data(), "device_family": "xczu7ev"}
        m = PynqManifest.model_validate(data)
        assert m.device_family == "xczu7ev"

    def test_status_deprecated(self):
        data = {**_pynq_manifest_data(), "bitstream_type": "shell", "status": "deprecated"}
        m = PynqManifest.model_validate(data)
        assert m.status == "deprecated"

    def test_status_yanked(self):
        data = {**_pynq_manifest_data(), "bitstream_type": "shell", "status": "yanked"}
        m = PynqManifest.model_validate(data)
        assert m.status == "yanked"

    def test_status_invalid_rejected(self):
        data = {**_pynq_manifest_data(), "status": "active"}
        with pytest.raises(ValidationError):
            PynqManifest.model_validate(data)

    def test_design_portability_valid(self):
        data = {**_pynq_manifest_data(), "design_portability": "axi-only"}
        m = PynqManifest.model_validate(data)
        assert m.design_portability == "axi-only"

    def test_design_portability_invalid_rejected(self):
        data = {**_pynq_manifest_data(), "design_portability": "unknown"}
        with pytest.raises(ValidationError):
            PynqManifest.model_validate(data)

    def test_virtual_board_allowed(self):
        data = {**_pynq_manifest_data(), "board": "generic-xczu7ev"}
        m = PynqManifest.model_validate(data)
        assert m.board == "generic-xczu7ev"

    def test_missing_hwh_rejected(self):
        data = _pynq_manifest_data()
        del data["artifacts"]["hwh"]
        with pytest.raises(ValidationError):
            PynqManifest.model_validate(data)

    def test_from_fixture_yaml(self):
        content = (FIXTURES / "sample_manifest.yaml").read_text()
        m = parse_platform_manifest(content)
        assert isinstance(m, PynqManifest)
        assert m.board == "zcu104"
        assert m.device_family == "xczu7ev"
        assert len(m.tool_requirements) == 1
        assert m.tool_requirements[0].tool == "vivado"

    def test_extra_fields_ignored(self):
        data = _pynq_manifest_data()
        data["future_field"] = "ignored"
        m = PynqManifest.model_validate(data)
        assert m.runtime == "pynq"


class TestLinuxFpgamgrManifest:
    def test_valid_with_post_load(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011",
                },
            },
            "post_load": {
                "health_check": {
                    "type": "register-read",
                    "params": {"address": "0x41200000", "expected": "0x00000001"},
                },
            },
        }
        m = LinuxFpgamgrManifest.model_validate(data)
        assert m.post_load is not None
        assert m.post_load.health_check is not None
        assert m.post_load.health_check.type == "register-read"

    def test_device_family_optional(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "device_family": "xczu7ev",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011",
                },
            },
        }
        m = LinuxFpgamgrManifest.model_validate(data)
        assert m.device_family == "xczu7ev"

    def test_shell_dependency_not_allowed_with_non_partial(self):
        """bitstream_type != 'partial' かつ shell_dependency がある → ValidationError (line 231)。"""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "bitstream_type": "shell",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011",
                },
            },
            "shell_dependency": {"name": "acme/shell", "version": "=1.0.0", "sha256": "ab" * 32},
        }
        with pytest.raises(ValidationError, match="must not be set"):
            LinuxFpgamgrManifest.model_validate(data)


class TestBitstreamExtensionWarning:
    """ADR-011: unknown bitstream container extension warns (does not reject)."""

    _LOGGER = "fabricgate.models.platform_manifest"

    def test_pynq_bit_no_warning(self, caplog):
        """`.bit` is in the pynq allowlist — no warning."""
        import logging

        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            PynqManifest.model_validate(_pynq_manifest_data())
        assert caplog.text == ""

    def test_linux_fpgamgr_bin_no_warning(self, caplog):
        """`.bin` is in the linux-fpgamgr allowlist — no warning."""
        import logging

        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bin",
                    "sha256": "eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011",
                },
            },
        }
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            LinuxFpgamgrManifest.model_validate(data)
        assert caplog.text == ""

    def test_pynq_unknown_extension_warns_but_validates(self, caplog):
        """Unknown extension on pynq produces a WARNING; validation still succeeds."""
        import logging

        data = _pynq_manifest_data()
        data["artifacts"]["bitstream"]["file"] = "blink.xyz"
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            m = PynqManifest.model_validate(data)
        assert m.artifacts.bitstream.file == "blink.xyz"
        assert "blink.xyz" in caplog.text
        assert "pynq" in caplog.text

    def test_nanopynq_bin_no_warning(self, caplog):
        """`.bin` is in the nanopynq allowlist (raw iCE40 bitstream) — no warning."""
        import logging

        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bin",
                    "sha256": "2233445522334455223344552233445522334455223344552233445522334455",
                },
                "metadata": _NPQ_REF,
            },
        }
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            NanopynqManifest.model_validate(data)
        assert caplog.text == ""

    def test_nanopynq_bit_warns_but_validates(self, caplog):
        """§5.2: nanopynq's formats are `.bin` / `.fs`, not `.bit` — `.bit` warns (still validates)."""
        import logging

        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "2233445522334455223344552233445522334455223344552233445522334455",
                },
                "metadata": _NPQ_REF,
            },
        }
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            m = NanopynqManifest.model_validate(data)
        assert m.artifacts.bitstream.file == "blink.bit"
        assert "blink.bit" in caplog.text
        assert "nanopynq" in caplog.text

    @pytest.mark.parametrize("filename", ["blink.bit", "blink.bin", "blink.fs", "blink.rbf"])
    def test_programmer_known_extensions_no_warning(self, caplog, filename):
        """Xilinx `.bit`/`.bin`, Gowin `.fs` and Intel `.rbf` are in the programmer allowlist."""
        import logging

        data = _programmer_manifest_data()
        data["artifacts"]["bitstream"]["file"] = filename
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            ProgrammerManifest.model_validate(data)
        assert caplog.text == ""

    def test_programmer_unknown_extension_warns_but_validates(self, caplog):
        import logging

        data = _programmer_manifest_data()
        data["artifacts"]["bitstream"]["file"] = "blink.xyz"
        with caplog.at_level(logging.WARNING, logger=self._LOGGER):
            ProgrammerManifest.model_validate(data)
        assert "blink.xyz" in caplog.text
        assert "programmer" in caplog.text


def _programmer_manifest_data() -> dict:
    return {
        "schema": "fabricgate-platform/v1",
        "runtime": "programmer",
        "board": "tang-nano-4k",
        "design_ref": "fabricgate/blink:1.0.0",
        "artifacts": {
            "bitstream": {
                "file": "blink.fs",
                "sha256": "3344556633445566334455663344556633445566334455663344556633445566",
            },
        },
    }


class TestProgrammerManifest:
    def test_valid_with_bitstream_only(self):
        m = ProgrammerManifest.model_validate(_programmer_manifest_data())
        assert m.runtime == "programmer"
        assert m.artifacts.bitstream.file == "blink.fs"

    def test_bitstream_required(self):
        data = _programmer_manifest_data()
        data["artifacts"] = {}
        with pytest.raises(ValidationError, match="bitstream"):
            ProgrammerManifest.model_validate(data)

    def test_other_artifacts_rejected(self):
        """v1 distributes the bitstream only; firmware etc. are not part of the artifact set."""
        data = _programmer_manifest_data()
        data["artifacts"]["firmware"] = {"file": "fw.elf", "sha256": "ab" * 32}
        with pytest.raises(ValidationError, match="firmware"):
            ProgrammerManifest.model_validate(data)

    def test_dispatch(self):
        import yaml

        m = parse_platform_manifest(yaml.safe_dump(_programmer_manifest_data(), sort_keys=False))
        assert isinstance(m, ProgrammerManifest)


def _nanopynq_manifest_data() -> dict:
    return {
        "runtime": "nanopynq",
        "board": "tangnano9k",
        "design_ref": "fabricgate/blink:1.0.0",
        "artifacts": {
            "bitstream": {"file": "blink.fs", "sha256": "22" * 32},
            "metadata": {"file": "blink.npq", "sha256": "33" * 32},
        },
    }


class TestNanopynqManifest:
    def test_valid(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bin",
                    "sha256": "2233445522334455223344552233445522334455223344552233445522334455",
                },
                "metadata": _NPQ_REF,
            },
        }
        m = NanopynqManifest.model_validate(data)
        assert m.artifacts.metadata.file == "blink.npq"

    def test_metadata_is_required(self):
        data = _nanopynq_manifest_data()
        del data["artifacts"]["metadata"]
        with pytest.raises(ValidationError, match="metadata"):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize("legacy", [{"transport": "spi", "mtu": 1024}, {"ips": {}}, {"mcu": "rp2040"}])
    def test_legacy_layout_names_the_migration(self, legacy):
        """A manifest in the layout before .npq is not silently accepted with its fields dropped."""
        data = _nanopynq_manifest_data()
        del data["artifacts"]["metadata"]
        data.update(legacy)
        with pytest.raises(ValidationError, match=r"now declares the design's \.npq file as artifacts\.metadata"):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_legacy_fields_beside_metadata_are_ignored(self):
        data = _nanopynq_manifest_data()
        data.update({"transport": "spi", "mtu": 1024})
        m = NanopynqManifest.model_validate(data)
        assert not hasattr(m, "transport")

    def test_fs_bitstream_no_warning(self, caplog):
        import logging

        data = _nanopynq_manifest_data()
        data["artifacts"]["bitstream"]["file"] = "base.fs"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.platform_manifest"):
            NanopynqManifest.model_validate(data)
        assert caplog.text == ""

    def test_metadata_without_npq_extension_warns_but_validates(self, caplog):
        import logging

        data = _nanopynq_manifest_data()
        data["artifacts"]["metadata"]["file"] = "blink.json"
        with caplog.at_level(logging.WARNING, logger="fabricgate.models.platform_manifest"):
            m = NanopynqManifest.model_validate(data)
        assert m.artifacts.metadata.file == "blink.json"
        assert "'.npq'" in caplog.text

    def test_shell_dependency_not_allowed_with_non_partial(self):
        """bitstream_type != 'partial' かつ shell_dependency がある → ValidationError (line 305)。"""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "bitstream_type": "shell",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bin",
                    "sha256": "2233445522334455223344552233445522334455223344552233445522334455",
                },
                "metadata": _NPQ_REF,
            },
            "shell_dependency": {"name": "acme/shell", "version": "=1.0.0", "sha256": "ab" * 32},
        }
        with pytest.raises(ValidationError, match="must not be set"):
            NanopynqManifest.model_validate(data)


def _linux_fpgamgr_manifest_data() -> dict:
    data = _pynq_manifest_data()
    del data["artifacts"]["hwh"]
    return {**data, "runtime": "linux-fpgamgr"}


_MANIFEST_DATA = pytest.mark.parametrize(
    "data",
    [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _nanopynq_manifest_data, _programmer_manifest_data],
    ids=lambda make: make()["runtime"],
)


_SIM_REF = {"file": "blink.wasm", "sha256": "44" * 32}


class TestSimulationRef:
    """The top-level ``simulation`` reference: nanopynq only, the platform's only ``.wasm`` file."""

    def test_nanopynq_accepts_a_wasm_simulation(self):
        manifest = parse_platform_manifest(yaml.safe_dump({**_nanopynq_manifest_data(), "simulation": _SIM_REF}))
        assert manifest.simulation == ArtifactRef(**_SIM_REF)
        assert top_level_file_refs(manifest) == [ArtifactRef(**_SIM_REF)]

    def test_simulation_is_optional(self):
        manifest = parse_platform_manifest(yaml.safe_dump(_nanopynq_manifest_data()))
        assert manifest.simulation is None
        assert top_level_file_refs(manifest) == []

    @pytest.mark.parametrize("data", [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _programmer_manifest_data])
    def test_other_runtimes_refuse_it(self, data):
        """``extra="ignore"`` would drop it silently, and the file would never be uploaded."""
        with pytest.raises(ValidationError, match="simulation is not supported for runtime"):
            parse_platform_manifest(yaml.safe_dump({**data(), "simulation": _SIM_REF}))

    @pytest.mark.parametrize("name", ["blink.bin", "blink", "blink.wasm.gz"])
    def test_the_simulation_must_end_in_wasm(self, name):
        data = {**_nanopynq_manifest_data(), "simulation": {**_SIM_REF, "file": name}}
        with pytest.raises(ValidationError, match=r"must end in '\.wasm'"):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_extension_is_compared_case_insensitively(self):
        data = {**_nanopynq_manifest_data(), "simulation": {**_SIM_REF, "file": "blink.WASM"}}
        assert parse_platform_manifest(yaml.safe_dump(data)).simulation.file == "blink.WASM"

    @pytest.mark.parametrize("name", ["blink.Wasm", ".wasm"])
    @pytest.mark.parametrize("artifact", ["bitstream", "metadata"])
    def test_no_other_file_may_end_in_wasm(self, artifact, name):
        """The frontend finds the simulation by its extension in the version's file list."""
        data = _nanopynq_manifest_data()
        data["artifacts"][artifact]["file"] = name
        with pytest.raises(ValidationError, match=re.escape(f"{artifact} '{name}' must not end in '.wasm'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_attestation_bundle_may_not_end_in_wasm(self):
        """The registry lists the bundle among the platform's files."""
        bundle = {"bundle": "sig.wasm", "transparency_log_url": "https://rekor.sigstore.dev"}
        data = {**_nanopynq_manifest_data(), "simulation": _SIM_REF, "attestation": bundle}
        with pytest.raises(ValidationError, match=re.escape("attestation bundle 'sig.wasm' must not end in '.wasm'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_a_null_simulation_is_absent(self):
        manifest = parse_platform_manifest(yaml.safe_dump({**_nanopynq_manifest_data(), "simulation": None}))
        assert top_level_file_refs(manifest) == []

    def test_the_simulation_is_an_artifact_ref(self):
        data = {**_nanopynq_manifest_data(), "simulation": {**_SIM_REF, "extra": 1}}
        with pytest.raises(ValidationError, match="simulation"):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize("data", [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _programmer_manifest_data])
    def test_a_published_manifest_of_another_runtime_loads_without_it(self, data):
        """Clients and registries before the field ignored it on any runtime."""
        manifest = parse_platform_manifest(yaml.safe_dump({**data(), "simulation": _SIM_REF}), published=True)
        assert top_level_file_refs(manifest) == []

    @pytest.mark.parametrize("value", ["blink.wasm", {"file": "blink.wasm"}, {**_SIM_REF, "sha256": "x"}, None])
    def test_a_published_manifest_loads_without_a_simulation_that_is_not_an_artifact_ref(self, value):
        content = yaml.safe_dump({**_nanopynq_manifest_data(), "simulation": value})
        assert parse_platform_manifest(content, published=True).simulation is None

    def test_a_published_manifest_skips_the_extension_checks(self):
        data = {**_nanopynq_manifest_data(), "simulation": {**_SIM_REF, "file": "blink.bin"}}
        data["artifacts"]["metadata"]["file"] = "blink.wasm"
        manifest = parse_platform_manifest(yaml.safe_dump(data), published=True)
        assert manifest.simulation.file == "blink.bin"
        assert manifest.artifacts.metadata.file == "blink.wasm"


_NOTEBOOK_REF = {"file": "demo.ipynb", "sha256": "55" * 32}


class TestNotebookRef:
    """The top-level ``notebook`` reference: nanopynq only, the platform's only ``.ipynb`` file."""

    def test_nanopynq_accepts_an_ipynb_notebook(self):
        manifest = parse_platform_manifest(yaml.safe_dump({**_nanopynq_manifest_data(), "notebook": _NOTEBOOK_REF}))
        assert manifest.notebook == ArtifactRef(**_NOTEBOOK_REF)
        assert top_level_file_refs(manifest) == [ArtifactRef(**_NOTEBOOK_REF)]

    def test_nanopynq_accepts_simulation_and_notebook_together(self):
        manifest = parse_platform_manifest(
            yaml.safe_dump({**_nanopynq_manifest_data(), "simulation": _SIM_REF, "notebook": _NOTEBOOK_REF})
        )
        assert top_level_file_refs(manifest) == [ArtifactRef(**_SIM_REF), ArtifactRef(**_NOTEBOOK_REF)]

    def test_notebook_is_optional(self):
        manifest = parse_platform_manifest(yaml.safe_dump(_nanopynq_manifest_data()))
        assert manifest.notebook is None

    @pytest.mark.parametrize("data", [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _programmer_manifest_data])
    def test_other_runtimes_refuse_it(self, data):
        """``extra="ignore"`` would drop it silently, and the file would never be uploaded."""
        with pytest.raises(ValidationError, match="notebook is not supported for runtime"):
            parse_platform_manifest(yaml.safe_dump({**data(), "notebook": _NOTEBOOK_REF}))

    @pytest.mark.parametrize("name", ["demo.py", "demo", "demo.ipynb.gz"])
    def test_the_notebook_must_end_in_ipynb(self, name):
        data = {**_nanopynq_manifest_data(), "notebook": {**_NOTEBOOK_REF, "file": name}}
        with pytest.raises(ValidationError, match=r"must end in '\.ipynb'"):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_notebook_may_not_end_in_wasm(self):
        data = {**_nanopynq_manifest_data(), "notebook": {**_NOTEBOOK_REF, "file": "demo.wasm"}}
        with pytest.raises(ValidationError, match=re.escape("notebook 'demo.wasm' must not end in '.wasm'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_extension_is_compared_case_insensitively(self):
        data = {**_nanopynq_manifest_data(), "notebook": {**_NOTEBOOK_REF, "file": "demo.IPYNB"}}
        assert parse_platform_manifest(yaml.safe_dump(data)).notebook.file == "demo.IPYNB"

    @pytest.mark.parametrize("name", ["demo.Ipynb", ".ipynb"])
    @pytest.mark.parametrize("artifact", ["bitstream", "metadata"])
    def test_no_other_file_may_end_in_ipynb(self, artifact, name):
        """The frontend finds the notebook by its extension in the version's file list."""
        data = _nanopynq_manifest_data()
        data["artifacts"][artifact]["file"] = name
        with pytest.raises(ValidationError, match=re.escape(f"{artifact} '{name}' must not end in '.ipynb'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_attestation_bundle_may_not_end_in_ipynb(self):
        """The registry lists the bundle among the platform's files."""
        bundle = {"bundle": "sig.ipynb", "transparency_log_url": "https://rekor.sigstore.dev"}
        data = {**_nanopynq_manifest_data(), "notebook": _NOTEBOOK_REF, "attestation": bundle}
        with pytest.raises(ValidationError, match=re.escape("attestation bundle 'sig.ipynb' must not end in '.ipynb'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_a_null_notebook_is_absent(self):
        manifest = parse_platform_manifest(yaml.safe_dump({**_nanopynq_manifest_data(), "notebook": None}))
        assert top_level_file_refs(manifest) == []

    def test_the_notebook_is_an_artifact_ref(self):
        data = {**_nanopynq_manifest_data(), "notebook": {**_NOTEBOOK_REF, "extra": 1}}
        with pytest.raises(ValidationError, match="notebook"):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize("data", [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _programmer_manifest_data])
    def test_a_published_manifest_of_another_runtime_loads_without_it(self, data):
        """Clients and registries before the field ignored it on any runtime."""
        manifest = parse_platform_manifest(yaml.safe_dump({**data(), "notebook": _NOTEBOOK_REF}), published=True)
        assert top_level_file_refs(manifest) == []

    @pytest.mark.parametrize("value", ["demo.ipynb", {"file": "demo.ipynb"}, {**_NOTEBOOK_REF, "sha256": "x"}, None])
    def test_a_published_manifest_loads_without_a_notebook_that_is_not_an_artifact_ref(self, value):
        content = yaml.safe_dump({**_nanopynq_manifest_data(), "notebook": value})
        assert parse_platform_manifest(content, published=True).notebook is None

    def test_a_published_manifest_skips_the_extension_checks(self):
        data = {**_nanopynq_manifest_data(), "notebook": {**_NOTEBOOK_REF, "file": "demo.py"}}
        data["artifacts"]["metadata"]["file"] = "demo.ipynb"
        manifest = parse_platform_manifest(yaml.safe_dump(data), published=True)
        assert manifest.notebook.file == "demo.py"
        assert manifest.artifacts.metadata.file == "demo.ipynb"


_UI_REF = {"file": "panel.fgui.json", "sha256": "66" * 32}


class TestUiRef:
    """The top-level ``ui`` reference: nanopynq only, the platform's only ``.fgui.json`` file."""

    def test_nanopynq_accepts_a_ui(self):
        manifest = parse_platform_manifest(yaml.safe_dump({**_nanopynq_manifest_data(), "ui": _UI_REF}))
        assert manifest.ui == ArtifactRef(**_UI_REF)
        assert top_level_file_refs(manifest) == [ArtifactRef(**_UI_REF)]

    def test_nanopynq_accepts_all_top_level_refs_together(self):
        data = {**_nanopynq_manifest_data(), "simulation": _SIM_REF, "notebook": _NOTEBOOK_REF, "ui": _UI_REF}
        manifest = parse_platform_manifest(yaml.safe_dump(data))
        assert top_level_file_refs(manifest) == [ArtifactRef(**ref) for ref in (_SIM_REF, _NOTEBOOK_REF, _UI_REF)]

    @pytest.mark.parametrize("data", [_pynq_manifest_data, _linux_fpgamgr_manifest_data, _programmer_manifest_data])
    def test_other_runtimes_refuse_it(self, data):
        with pytest.raises(ValidationError, match="ui is not supported for runtime"):
            parse_platform_manifest(yaml.safe_dump({**data(), "ui": _UI_REF}))

    @pytest.mark.parametrize("name", ["panel.json", "panel.FGUI.JSON", "panel.Fgui.json", ".fgui.json", "panel"])
    def test_the_ui_must_end_in_lowercase_fgui_json(self, name):
        data = {**_nanopynq_manifest_data(), "ui": {**_UI_REF, "file": name}}
        with pytest.raises(ValidationError, match=re.escape("must end in '.fgui.json'")):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize(("name", "marks"), [("panel.wasm", "simulation"), ("panel.ipynb", "notebook")])
    def test_the_ui_may_not_take_another_refs_extension(self, name, marks):
        data = {**_nanopynq_manifest_data(), "ui": {**_UI_REF, "file": name}}
        with pytest.raises(ValidationError, match=f"ui '{re.escape(name)}' must not end in .*marks the {marks}"):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize("name", ["x.FGUI.JSON", ".fgui.json"])
    @pytest.mark.parametrize("artifact", ["bitstream", "metadata"])
    def test_no_other_file_may_end_in_fgui_json(self, artifact, name):
        data = _nanopynq_manifest_data()
        data["artifacts"][artifact]["file"] = name
        with pytest.raises(ValidationError, match=re.escape(f"{artifact} '{name}' must not end in '.fgui.json'")):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize(("ref", "ext"), [("simulation", ".wasm"), ("notebook", ".ipynb")])
    def test_the_other_top_level_refs_may_not_end_in_fgui_json(self, ref, ext):
        data = {**_nanopynq_manifest_data(), ref: {**_SIM_REF, "file": "x.fgui.json"}}
        with pytest.raises(ValidationError, match=re.escape(f"{ref} file 'x.fgui.json' must end in '{ext}'")):
            parse_platform_manifest(yaml.safe_dump(data))

    def test_the_attestation_bundle_may_not_end_in_fgui_json(self):
        bundle = {"bundle": "sig.fgui.json", "transparency_log_url": "https://rekor.sigstore.dev"}
        data = {**_nanopynq_manifest_data(), "attestation": bundle}
        with pytest.raises(ValidationError, match=re.escape("attestation bundle 'sig.fgui.json' must not end in")):
            parse_platform_manifest(yaml.safe_dump(data))

    @pytest.mark.parametrize("value", ["panel.fgui.json", {"file": "panel.fgui.json"}, None])
    def test_a_published_manifest_loads_without_a_ui_that_is_not_an_artifact_ref(self, value):
        content = yaml.safe_dump({**_nanopynq_manifest_data(), "ui": value})
        assert parse_platform_manifest(content, published=True).ui is None

    def test_a_published_manifest_of_another_runtime_loads_without_it(self):
        content = yaml.safe_dump({**_pynq_manifest_data(), "ui": _UI_REF})
        assert top_level_file_refs(parse_platform_manifest(content, published=True)) == []

    def test_a_published_manifest_skips_the_extension_checks(self):
        data = {**_nanopynq_manifest_data(), "ui": {**_UI_REF, "file": "panel.JSON"}}
        data["artifacts"]["metadata"]["file"] = "x.fgui.json"
        manifest = parse_platform_manifest(yaml.safe_dump(data), published=True)
        assert manifest.ui.file == "panel.JSON"


class TestDeviceFamilyForm:
    """#243: device_family has the form of a board ID, so generic-{device_family} is a valid board ID."""

    @_MANIFEST_DATA
    @pytest.mark.parametrize("family", ["Zynq-7000", "XCZU7EV", "xczu_7ev", "-xczu7ev", "xczu7ev-", "xc zu7ev", ""])
    def test_rejects_a_family_that_is_not_in_board_id_form(self, data, family):
        with pytest.raises(ValidationError, match="device_family"):
            parse_platform_manifest(yaml.safe_dump({**data(), "device_family": family}))

    @_MANIFEST_DATA
    @pytest.mark.parametrize("family", ["xczu7ev", "gw1n-9c", "ice40up5k", "x", None])
    def test_accepts_a_family_in_board_id_form_or_none(self, data, family):
        manifest = parse_platform_manifest(yaml.safe_dump({**data(), "device_family": family}))
        assert manifest.device_family == family

    @_MANIFEST_DATA
    def test_family_may_be_omitted(self, data):
        assert parse_platform_manifest(yaml.safe_dump(data())).device_family is None

    @_MANIFEST_DATA
    @pytest.mark.parametrize(("family", "read"), [("Zynq-7000", None), ("", None), ("xczu7ev", "xczu7ev")])
    def test_a_published_manifest_reads_a_family_not_in_board_id_form_as_none(self, data, family, read):
        """pull and verify read versions pushed before the form was checked."""
        manifest = parse_platform_manifest(yaml.safe_dump({**data(), "device_family": family}), published=True)
        assert manifest.device_family == read

    def test_a_published_manifest_is_checked_otherwise(self):
        content = yaml.safe_dump({**_pynq_manifest_data(), "device_family": "Zynq-7000", "board": "ZCU104"})
        with pytest.raises(ValidationError, match="board"):
            parse_platform_manifest(content, published=True)


class TestDiscriminatedUnion:
    def test_pynq_dispatch(self):
        import yaml

        content = yaml.safe_dump(_pynq_manifest_data(), sort_keys=False)
        m = parse_platform_manifest(content)
        assert isinstance(m, PynqManifest)

    def test_linux_dispatch(self):
        import yaml

        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011eeff0011",
                },
            },
        }
        content = yaml.safe_dump(data, sort_keys=False)
        m = parse_platform_manifest(content)
        assert isinstance(m, LinuxFpgamgrManifest)


class TestArtifactRef:
    def test_valid(self):
        a = ArtifactRef.model_validate(
            {
                "file": "design.bit",
                "sha256": "aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
            }
        )
        assert a.file == "design.bit"

    def test_invalid_sha256(self):
        with pytest.raises(ValidationError):
            ArtifactRef.model_validate(
                {
                    "file": "design.bit",
                    "sha256": "sha256:aabbccdd",  # should NOT have prefix
                }
            )


class TestInterface:
    def test_valid(self):
        i = Interface.model_validate(
            {
                "name": "axi_gpio_0",
                "type": "axi-lite",
                "base": "0x41200000",
            }
        )
        assert i.name == "axi_gpio_0"


# ---------------------------------------------------------------------------
# cli.py — CLI / SDK models (MODEL-CLI-001)
# ---------------------------------------------------------------------------


class TestRegistryConfig:
    def test_defaults(self):
        cfg = RegistryConfig()
        assert cfg.registry == "https://registry.fabricgate.dev/api/v1"
        assert cfg.platform is None
        assert cfg.cache_dir == "~/.fabricgate/cache"

    def test_custom_values(self):
        cfg = RegistryConfig(
            registry="https://custom.example.com/api/v1",
            platform="xczu7ev/pynq",
            cache_dir="/tmp/fg-cache",
        )
        assert cfg.registry == "https://custom.example.com/api/v1"
        assert cfg.platform == "xczu7ev/pynq"
        assert cfg.cache_dir == "/tmp/fg-cache"

    def test_invalid_platform_format(self):
        with pytest.raises(ValidationError):
            RegistryConfig(platform="INVALID")

    def test_extra_field_forbidden(self):
        with pytest.raises(ValidationError):
            RegistryConfig(unknown="bad")


class TestCredentials:
    def test_valid(self):

        cred = Credentials(
            registry="https://registry.fabricgate.dev/api/v1",
            token="eyJhbGci...",
            expires_at=datetime(2026, 12, 31, tzinfo=UTC),
            scopes=["public:read", "ns:alice:write"],
        )
        assert cred.registry == "https://registry.fabricgate.dev/api/v1"
        assert cred.token == "eyJhbGci..."
        assert len(cred.scopes) == 2

    def test_missing_required_field(self):
        with pytest.raises(ValidationError):
            Credentials(registry="https://r.example.com", token="t")  # missing expires_at, scopes


class TestCacheEntry:
    def test_valid(self):

        entry = CacheEntry(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/home/user/.fabricgate/cache/fabricgate/blink/1.0.0/xczu7ev/pynq",
            pulled_at=datetime(2026, 3, 17, tzinfo=UTC),
            digest="sha256:aabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccddaabbccdd",
        )
        assert entry.name == "fabricgate/blink"
        assert entry.version == "1.0.0"
        assert entry.platform == "xczu7ev/pynq"

    def test_invalid_digest(self):

        with pytest.raises(ValidationError):
            CacheEntry(
                name="fabricgate/blink",
                version="1.0.0",
                platform="xczu7ev/pynq",
                path="/some/path",
                pulled_at=datetime(2026, 1, 1, tzinfo=UTC),
                digest="md5:abc",
            )

    def test_invalid_name_format(self):

        with pytest.raises(ValidationError):
            CacheEntry(
                name="INVALID",
                version="1.0.0",
                platform="xczu7ev/pynq",
                path="/p",
                pulled_at=datetime(2026, 1, 1, tzinfo=UTC),
                digest="sha256:" + "aa" * 32,
            )


class TestCacheIndex:
    def test_empty(self):
        idx = CacheIndex()
        assert idx.entries == []

    def test_with_entries(self):

        entry = CacheEntry(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/p",
            pulled_at=datetime(2026, 1, 1, tzinfo=UTC),
            digest="sha256:" + "aa" * 32,
        )
        idx = CacheIndex(entries=[entry])
        assert len(idx.entries) == 1


class TestPullResult:
    def test_valid(self):
        r = PullResult(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/home/user/designs/blink",
            artifacts=["bitstream.bit", "design.hwh"],
            cached=False,
        )
        assert r.name == "fabricgate/blink"
        assert len(r.artifacts) == 2
        assert r.cached is False

    def test_cached_hit(self):
        r = PullResult(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/cache/path",
            artifacts=["bitstream.bit"],
            cached=True,
        )
        assert r.cached is True

    def test_empty_artifacts(self):
        r = PullResult(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/p",
            artifacts=[],
            cached=False,
        )
        assert r.artifacts == []


class TestDesignInfoModel:
    def test_minimal(self):
        info = DesignInfo(
            name="fabricgate/blink",
            version="1.0.0",
            platforms=[
                PlatformEntry(
                    platform="xczu7ev/pynq",
                    digest="sha256:" + "aa" * 32,
                )
            ],
        )
        assert info.name == "fabricgate/blink"
        assert info.summary is None
        assert info.license is None
        assert info.tags == []

    def test_full_metadata(self):
        info = DesignInfo(
            name="fabricgate/blink",
            version="1.0.0",
            summary="LED blink",
            license="Apache-2.0",
            author="Test Author",
            repository="https://github.com/test/blink",
            tags=["blink", "led"],
            platforms=[
                PlatformEntry(
                    platform="xczu7ev/pynq",
                    digest="sha256:" + "aa" * 32,
                )
            ],
        )
        assert info.summary == "LED blink"
        assert info.license == "Apache-2.0"
        assert info.author == "Test Author"
        assert len(info.tags) == 2


class TestSearchResultModel:
    def test_valid(self):
        r = SearchResult(
            name="fabricgate/blink",
            version="1.0.0",
            summary="LED blink",
            platforms=["xczu7ev/pynq", "xczu7ev/linux-fpgamgr"],
        )
        assert r.name == "fabricgate/blink"
        assert len(r.platforms) == 2

    def test_optional_summary(self):
        r = SearchResult(
            name="fabricgate/blink",
            version="1.0.0",
            platforms=["xczu7ev/pynq"],
        )
        assert r.summary is None


class TestVerificationItem:
    def test_verified(self):
        v = VerificationItem(file="bitstream.bit", sha256="aa" * 32, verified=True)
        assert v.verified is True

    def test_not_verified(self):
        v = VerificationItem(file="bitstream.bit", sha256="aa" * 32, verified=False)
        assert v.verified is False


class TestVerificationResult:
    def test_valid(self):
        r = VerificationResult(
            design_ref="fabricgate/blink:1.0.0",
            platform="xczu7ev/pynq",
            directory="/home/user/designs/blink",
            artifacts=[
                VerificationItem(file="bitstream.bit", sha256="aa" * 32, verified=True),
                VerificationItem(file="design.hwh", sha256="bb" * 32, verified=True),
            ],
        )
        assert r.design_ref == "fabricgate/blink:1.0.0"
        assert len(r.artifacts) == 2
        assert all(a.verified for a in r.artifacts)

    def test_with_failed_artifact(self):
        r = VerificationResult(
            design_ref="fabricgate/blink:1.0.0",
            platform="xczu7ev/pynq",
            directory="/d",
            artifacts=[
                VerificationItem(file="bitstream.bit", sha256="aa" * 32, verified=True),
                VerificationItem(file="design.hwh", sha256="bb" * 32, verified=False),
            ],
        )
        assert not all(a.verified for a in r.artifacts)


class TestCLIModelSerialization:
    def test_registry_config_roundtrip(self):
        cfg = RegistryConfig(platform="xczu7ev/pynq")
        data = cfg.model_dump()
        cfg2 = RegistryConfig.model_validate(data)
        assert cfg2.platform == cfg.platform

    def test_cache_index_json_roundtrip(self):

        entry = CacheEntry(
            name="fabricgate/blink",
            version="1.0.0",
            platform="xczu7ev/pynq",
            path="/p",
            pulled_at=datetime(2026, 1, 1, tzinfo=UTC),
            digest="sha256:" + "aa" * 32,
        )
        idx = CacheIndex(entries=[entry])
        json_str = idx.model_dump_json()
        idx2 = CacheIndex.model_validate_json(json_str)
        assert len(idx2.entries) == 1
        assert idx2.entries[0].name == "fabricgate/blink"


# ---------------------------------------------------------------------------
# Dependency / ResolvedDependency / ShellDependency
# ---------------------------------------------------------------------------


class TestDependency:
    """MODEL-DEPS-001: Dependency model validation."""

    def test_valid_minimal(self):
        from fabricgate.models.platform_manifest import Dependency

        d = Dependency(name="acme/core", version="^1.0.0")
        assert d.name == "acme/core"
        assert d.version == "^1.0.0"
        assert d.platform is None
        assert d.optional is False

    @pytest.mark.parametrize(
        "version",
        [
            "*",
            "1.0.0",
            "^1.2.3",
            "~0.9.0",
            "^0.0.1",
            "~1.0.0",
        ],
    )
    def test_valid_version_constraints(self, version: str):
        from fabricgate.models.platform_manifest import Dependency

        d = Dependency(name="acme/core", version=version)
        assert d.version == version

    @pytest.mark.parametrize(
        "version",
        [
            "",
            "latest",
            "v1.0.0",
            ">=1.0",
            "abc",
        ],
    )
    def test_invalid_version_constraints(self, version: str):
        from fabricgate.models.platform_manifest import Dependency

        with pytest.raises(ValidationError):
            Dependency(name="acme/core", version=version)

    def test_with_platform_and_optional(self):
        from fabricgate.models.platform_manifest import Dependency

        d = Dependency(
            name="acme/dsp",
            version="~2.0.0",
            platform="xczu7ev/pynq",
            optional=True,
        )
        assert d.platform == "xczu7ev/pynq"
        assert d.optional is True

    def test_invalid_name_rejected(self):
        from fabricgate.models.platform_manifest import Dependency

        with pytest.raises(ValidationError):
            Dependency(name="INVALID", version="*")


class TestResolvedDependency:
    """MODEL-DEPS-001: ResolvedDependency model validation."""

    def test_valid(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        rd = ResolvedDependency(
            name="acme/core",
            resolved_version="1.2.3",
            platform="xczu7ev/pynq",
            optional=False,
            depth=1,
            required_by="acme/top:2.0.0",
        )
        assert rd.resolved_version == "1.2.3"
        assert rd.depth == 1

    def test_depth_zero_rejected(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        with pytest.raises(ValidationError):
            ResolvedDependency(
                name="acme/core",
                resolved_version="1.0.0",
                platform="xczu7ev/pynq",
                optional=False,
                depth=0,
                required_by="acme/top:1.0.0",
            )

    def test_invalid_resolved_version(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        with pytest.raises(ValidationError):
            ResolvedDependency(
                name="acme/core",
                resolved_version="not-semver",
                platform="xczu7ev/pynq",
                optional=False,
                depth=1,
                required_by="acme/top:1.0.0",
            )

    def test_depth_negative_rejected(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        with pytest.raises(ValidationError):
            ResolvedDependency(
                name="acme/core",
                resolved_version="1.0.0",
                platform="xczu7ev/pynq",
                optional=False,
                depth=-1,
                required_by="acme/top:1.0.0",
            )

    def test_depth_upper_bound_accepted(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        rd = ResolvedDependency(
            name="acme/core",
            resolved_version="1.0.0",
            platform="xczu7ev/pynq",
            optional=False,
            depth=100,
            required_by="acme/top:1.0.0",
        )
        assert rd.depth == 100

    def test_depth_over_upper_bound_rejected(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        with pytest.raises(ValidationError):
            ResolvedDependency(
                name="acme/core",
                resolved_version="1.0.0",
                platform="xczu7ev/pynq",
                optional=False,
                depth=101,
                required_by="acme/top:1.0.0",
            )

    def test_required_by_max_length_accepted(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        long_val = "a" * 256
        rd = ResolvedDependency(
            name="acme/core",
            resolved_version="1.0.0",
            platform="xczu7ev/pynq",
            optional=False,
            depth=1,
            required_by=long_val,
        )
        assert rd.required_by == long_val

    def test_required_by_over_max_length_rejected(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        with pytest.raises(ValidationError):
            ResolvedDependency(
                name="acme/core",
                resolved_version="1.0.0",
                platform="xczu7ev/pynq",
                optional=False,
                depth=1,
                required_by="a" * 257,
            )

    def test_yanked_defaults_to_false(self):
        from fabricgate.models.platform_manifest import ResolvedDependency

        rd = ResolvedDependency(
            name="acme/core",
            resolved_version="1.0.0",
            platform="xczu7ev/pynq",
            optional=False,
            depth=1,
            required_by="acme/top:1.0.0",
        )
        assert rd.yanked is False
        assert rd.yanked_reason is None

    def test_unknown_field_ignored(self):
        """An API response model: a field added by a newer registry must not break this client."""
        from fabricgate.models.platform_manifest import ResolvedDependency

        rd = ResolvedDependency.model_validate(
            {
                "name": "acme/core",
                "resolved_version": "1.0.0",
                "platform": "xczu7ev/pynq",
                "optional": False,
                "depth": 1,
                "required_by": "acme/top:1.0.0",
                "yanked": True,
                "yanked_reason": "Timing bug",
                "added_later": "x",
            }
        )
        assert rd.yanked is True
        assert rd.yanked_reason == "Timing bug"
        assert "added_later" not in rd.model_dump()


class TestShellDependency:
    """MODEL-DEPS-001: ShellDependency model validation."""

    def test_valid_minimal(self):
        from fabricgate.models.platform_manifest import ShellDependency

        sd = ShellDependency(name="acme/shell", version="=1.0.0", sha256="ab" * 32)
        assert sd.version == "=1.0.0"
        assert sd.sha256 == "ab" * 32

    def test_rejects_missing_sha256(self):
        """SG-1: the ADR-009 sha256 pin is mandatory."""
        from fabricgate.models.platform_manifest import ShellDependency

        with pytest.raises(ValidationError):
            ShellDependency(name="acme/shell", version="=1.0.0")

    def test_valid_with_sha256(self):
        from fabricgate.models.platform_manifest import ShellDependency

        sd = ShellDependency(
            name="acme/shell",
            version="=2.3.4",
            sha256="aa" * 32,
        )
        assert sd.sha256 == "aa" * 32

    @pytest.mark.parametrize(
        "version",
        [
            "1.0.0",
            "^1.0.0",
            "~1.0.0",
            "*",
            ">=1.0.0",
            "=01.0.0",
            "=1.002.3",
            "=1.0.00",
        ],
    )
    def test_rejects_non_exact_version(self, version: str):
        from fabricgate.models.platform_manifest import ShellDependency

        with pytest.raises(ValidationError):
            ShellDependency(name="acme/shell", version=version, sha256="ab" * 32)

    @pytest.mark.parametrize("version", ["=0.0.0", "=0.10.0", "=10.20.30"])
    def test_accepts_semver_pin(self, version: str):
        """#166: a pin is SemVer without leading zeros, so it can match a published shell."""
        from fabricgate.models.platform_manifest import ShellDependency

        assert ShellDependency(name="acme/shell", version=version, sha256="ab" * 32).version == version

    def test_rejects_invalid_sha256(self):
        from fabricgate.models.platform_manifest import ShellDependency

        with pytest.raises(ValidationError):
            ShellDependency(
                name="acme/shell",
                version="=1.0.0",
                sha256="not-a-hex-digest",
            )

    def test_rejects_uppercase_sha256(self):
        from fabricgate.models.platform_manifest import ShellDependency

        with pytest.raises(ValidationError):
            ShellDependency(
                name="acme/shell",
                version="=1.0.0",
                sha256="AA" * 32,
            )


# ---------------------------------------------------------------------------
# ToolRequirement / Attestation (MODEL-PR-001)
# ---------------------------------------------------------------------------


class TestToolRequirement:
    """MODEL-PR-001: ToolRequirement model validation."""

    def test_valid_minimal(self):
        from fabricgate.models.platform_manifest import ToolRequirement

        t = ToolRequirement(tool="vivado")
        assert t.tool == "vivado"
        assert t.required is True
        assert t.min_version is None
        assert t.edition is None
        assert t.note is None

    def test_valid_full(self):
        from fabricgate.models.platform_manifest import ToolRequirement

        t = ToolRequirement(
            tool="vivado",
            min_version="2024.1",
            edition="enterprise",
            required=False,
            note="Used for synthesis only",
        )
        assert t.edition == "enterprise"
        assert t.required is False

    @pytest.mark.parametrize("tool", ["Vivado", "123abc", "a b", ""])
    def test_invalid_tool_name(self, tool: str):
        from fabricgate.models.platform_manifest import ToolRequirement

        with pytest.raises(ValidationError):
            ToolRequirement(tool=tool)

    @pytest.mark.parametrize("tool", ["vivado", "f4pga", "quartus", "vitis", "a0-b"])
    def test_valid_tool_names(self, tool: str):
        from fabricgate.models.platform_manifest import ToolRequirement

        assert ToolRequirement(tool=tool).tool == tool

    def test_note_max_length(self):
        from fabricgate.models.platform_manifest import ToolRequirement

        t = ToolRequirement(tool="vivado", note="x" * 256)
        assert len(t.note) == 256

        with pytest.raises(ValidationError):
            ToolRequirement(tool="vivado", note="x" * 257)


class TestAttestation:
    """MODEL-PR-001: Attestation model validation."""

    def test_valid(self):
        from fabricgate.models.platform_manifest import Attestation

        a = Attestation(
            bundle="cosign.bundle",
            transparency_log_url="https://rekor.sigstore.dev",
        )
        assert a.bundle == "cosign.bundle"

    def test_invalid_bundle_chars(self):
        from fabricgate.models.platform_manifest import Attestation

        with pytest.raises(ValidationError):
            Attestation(
                bundle="path/to/file",
                transparency_log_url="https://rekor.sigstore.dev",
            )

    def test_invalid_url_not_https(self):
        from fabricgate.models.platform_manifest import Attestation

        with pytest.raises(ValidationError):
            Attestation(
                bundle="cosign.bundle",
                transparency_log_url="http://rekor.sigstore.dev",
            )

    def test_url_max_length(self):
        from fabricgate.models.platform_manifest import Attestation

        with pytest.raises(ValidationError):
            Attestation(
                bundle="cosign.bundle",
                transparency_log_url="https://" + "x" * 505,
            )


# ---------------------------------------------------------------------------
# PR fields on manifests (MODEL-PR-001)
# ---------------------------------------------------------------------------


class TestManifestPRFields:
    """MODEL-PR-001: PR fields and shell_dependency consistency validator."""

    def test_pynq_standalone_default(self):
        m = PynqManifest.model_validate(_pynq_manifest_data())
        assert m.bitstream_type is None
        assert m.shell_dependency is None
        assert m.tool_requirements == []
        assert m.attestation is None
        assert m.dependencies == []

    def test_pynq_shell_type(self):
        data = _pynq_manifest_data()
        data["bitstream_type"] = "shell"
        m = PynqManifest.model_validate(data)
        assert m.bitstream_type == "shell"

    def test_pynq_partial_with_shell_dep(self):
        data = _pynq_manifest_data()
        data["bitstream_type"] = "partial"
        data["shell_dependency"] = {
            "name": "acme/shell",
            "version": "=1.0.0",
            "sha256": "ab" * 32,
        }
        m = PynqManifest.model_validate(data)
        assert m.bitstream_type == "partial"
        assert m.shell_dependency is not None

    def test_pynq_partial_without_shell_dep_rejected(self):
        data = _pynq_manifest_data()
        data["bitstream_type"] = "partial"
        with pytest.raises(ValidationError, match="shell_dependency is required"):
            PynqManifest.model_validate(data)

    def test_pynq_non_partial_with_shell_dep_rejected(self):
        data = _pynq_manifest_data()
        data["shell_dependency"] = {
            "name": "acme/shell",
            "version": "=1.0.0",
            "sha256": "ab" * 32,
        }
        with pytest.raises(ValidationError, match="must not be set"):
            PynqManifest.model_validate(data)

    def test_pynq_shell_type_with_shell_dep_rejected(self):
        data = _pynq_manifest_data()
        data["bitstream_type"] = "shell"
        data["shell_dependency"] = {
            "name": "acme/shell",
            "version": "=1.0.0",
            "sha256": "ab" * 32,
        }
        with pytest.raises(ValidationError, match="must not be set"):
            PynqManifest.model_validate(data)

    def test_pynq_with_tool_requirements(self):
        data = _pynq_manifest_data()
        data["tool_requirements"] = [
            {"tool": "vivado", "min_version": "2024.1"},
        ]
        m = PynqManifest.model_validate(data)
        assert len(m.tool_requirements) == 1
        assert m.tool_requirements[0].tool == "vivado"

    def test_pynq_with_attestation(self):
        data = _pynq_manifest_data()
        data["attestation"] = {
            "bundle": "cosign.bundle",
            "transparency_log_url": "https://rekor.sigstore.dev",
        }
        m = PynqManifest.model_validate(data)
        assert m.attestation is not None

    def test_pynq_with_dependencies(self):
        data = _pynq_manifest_data()
        data["dependencies"] = [
            {"name": "acme/core", "version": "^1.0.0"},
        ]
        m = PynqManifest.model_validate(data)
        assert len(m.dependencies) == 1

    def test_pynq_dependencies_max_20_accepted(self):
        """Exactly 20 dependencies are accepted."""
        data = _pynq_manifest_data()
        data["dependencies"] = [{"name": f"acme/dep-{i}", "version": "^1.0.0"} for i in range(20)]
        m = PynqManifest.model_validate(data)
        assert len(m.dependencies) == 20

    def test_pynq_dependencies_over_20_rejected(self):
        """More than 20 dependencies are rejected."""
        data = _pynq_manifest_data()
        data["dependencies"] = [{"name": f"acme/dep-{i}", "version": "^1.0.0"} for i in range(21)]
        with pytest.raises(ValidationError):
            PynqManifest.model_validate(data)

    def test_linux_dependencies_max_20_accepted(self):
        """LinuxFpgamgrManifest also enforces max 20 dependencies."""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bit", "sha256": "ee" * 32}},
            "dependencies": [{"name": f"acme/dep-{i}", "version": "*"} for i in range(20)],
        }
        m = LinuxFpgamgrManifest.model_validate(data)
        assert len(m.dependencies) == 20

    def test_linux_dependencies_over_20_rejected(self):
        """LinuxFpgamgrManifest rejects > 20 dependencies."""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bit", "sha256": "ee" * 32}},
            "dependencies": [{"name": f"acme/dep-{i}", "version": "*"} for i in range(21)],
        }
        with pytest.raises(ValidationError):
            LinuxFpgamgrManifest.model_validate(data)

    def test_nanopynq_dependencies_max_20_accepted(self):
        """NanopynqManifest accepts exactly 20 dependencies."""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bin", "sha256": "ff" * 32}, "metadata": _NPQ_REF},
            "dependencies": [{"name": f"acme/dep-{i}", "version": "*"} for i in range(20)],
        }
        m = NanopynqManifest.model_validate(data)
        assert len(m.dependencies) == 20

    def test_nanopynq_dependencies_over_20_rejected(self):
        """NanopynqManifest rejects > 20 dependencies."""
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bin", "sha256": "ff" * 32}, "metadata": _NPQ_REF},
            "dependencies": [{"name": f"acme/dep-{i}", "version": "*"} for i in range(21)],
        }
        with pytest.raises(ValidationError):
            NanopynqManifest.model_validate(data)

    def test_pynq_dependencies_with_optional_and_platform(self):
        """Dependencies with all fields (platform, optional) are accepted."""
        data = _pynq_manifest_data()
        data["dependencies"] = [
            {
                "name": "xilinx/axi-dma",
                "version": "^1.2.0",
                "platform": "xczu7ev/pynq",
                "optional": True,
            },
            {"name": "acme/core", "version": "^1.0.0"},
        ]
        m = PynqManifest.model_validate(data)
        assert len(m.dependencies) == 2
        assert m.dependencies[0].platform == "xczu7ev/pynq"
        assert m.dependencies[0].optional is True
        assert m.dependencies[1].optional is False

    def test_linux_partial_consistency(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {
                    "file": "blink.bit",
                    "sha256": "ee" * 32,
                },
            },
            "bitstream_type": "partial",
            "shell_dependency": {"name": "acme/shell", "version": "=1.0.0", "sha256": "ab" * 32},
        }
        m = LinuxFpgamgrManifest.model_validate(data)
        assert m.bitstream_type == "partial"

    def test_linux_partial_without_shell_dep_rejected(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "linux-fpgamgr",
            "board": "zcu104",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {
                "bitstream": {"file": "blink.bit", "sha256": "ee" * 32},
            },
            "bitstream_type": "partial",
        }
        with pytest.raises(ValidationError, match="shell_dependency is required"):
            LinuxFpgamgrManifest.model_validate(data)

    def test_nanopynq_partial_consistency(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bin", "sha256": "22" * 32}, "metadata": _NPQ_REF},
            "bitstream_type": "partial",
            "shell_dependency": {"name": "acme/shell", "version": "=2.0.0", "sha256": "ab" * 32},
        }
        m = NanopynqManifest.model_validate(data)
        assert m.bitstream_type == "partial"

    def test_nanopynq_partial_without_shell_dep_rejected(self):
        data = {
            "schema": "fabricgate-platform/v1",
            "runtime": "nanopynq",
            "board": "pico-ice",
            "design_ref": "fabricgate/blink:1.0.0",
            "artifacts": {"bitstream": {"file": "blink.bin", "sha256": "22" * 32}, "metadata": _NPQ_REF},
            "bitstream_type": "partial",
        }
        with pytest.raises(ValidationError, match="shell_dependency is required"):
            NanopynqManifest.model_validate(data)

    def test_invalid_bitstream_type_rejected(self):
        data = _pynq_manifest_data()
        data["bitstream_type"] = "invalid"
        with pytest.raises(ValidationError):
            PynqManifest.model_validate(data)


# ---------------------------------------------------------------------------
# SearchParams / DesignSummary bitstream_type (MODEL-PR-001)
# ---------------------------------------------------------------------------


class TestSearchParamsBitstreamType:
    """MODEL-PR-001: bitstream_type filter on SearchParams."""

    def test_default_none(self):
        from fabricgate.models.api.requests import SearchParams

        sp = SearchParams()
        assert sp.bitstream_type is None

    @pytest.mark.parametrize("bt", ["shell", "partial", "standalone"])
    def test_valid_values(self, bt: str):
        from fabricgate.models.api.requests import SearchParams

        sp = SearchParams(bitstream_type=bt)
        assert sp.bitstream_type == bt

    @pytest.mark.parametrize("bt", ["invalid", "SHELL", "Partial"])
    def test_invalid_value_rejected(self, bt: str):
        from fabricgate.models.api.requests import SearchParams

        with pytest.raises(ValidationError):
            SearchParams(bitstream_type=bt)


class TestDesignSummaryBitstreamType:
    """MODEL-PR-001: bitstream_type field on DesignSummary."""

    def test_default_none(self):
        from fabricgate.models.api.responses import DesignSummary

        ds = DesignSummary(
            name="acme/blink",
            latest_version="1.0.0",
            platforms=["xczu7ev/pynq"],
            tags=[],
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert ds.bitstream_type is None

    def test_with_bitstream_type(self):
        from fabricgate.models.api.responses import DesignSummary

        ds = DesignSummary(
            name="acme/blink",
            latest_version="1.0.0",
            platforms=["xczu7ev/pynq"],
            tags=[],
            bitstream_type="partial",
            updated_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert ds.bitstream_type == "partial"


# ---------------------------------------------------------------------------
# MODEL-DEPRECATE-001: deprecated / deprecation_message / successor fields
# ---------------------------------------------------------------------------


class TestVersionSummaryDeprecated:
    """MODEL-DEPRECATE-001: deprecated fields on VersionSummary."""

    def test_defaults(self):
        from fabricgate.models.api.responses import VersionSummary

        vs = VersionSummary(
            version="1.0.0",
            platforms=["xczu7ev/pynq"],
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert vs.deprecated is False
        assert vs.deprecation_message is None
        assert vs.successor is None

    def test_deprecated_with_message_and_successor(self):
        from fabricgate.models.api.responses import VersionSummary

        vs = VersionSummary(
            version="1.0.0",
            platforms=["xczu7ev/pynq"],
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
            deprecated=True,
            deprecation_message="Use v2 instead",
            successor="acme/blink:2.0.0",
        )
        assert vs.deprecated is True
        assert vs.deprecation_message == "Use v2 instead"
        assert vs.successor == "acme/blink:2.0.0"


class TestVersionDetailResponseDeprecated:
    """MODEL-DEPRECATE-001: deprecated fields on VersionDetailResponse."""

    def test_defaults(self):
        from fabricgate.models.api.responses import VersionDetailResponse

        vdr = VersionDetailResponse(
            name="acme/blink",
            version="1.0.0",
            platforms=[],
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
        )
        assert vdr.deprecated is False
        assert vdr.deprecation_message is None
        assert vdr.successor is None

    def test_deprecated_with_all_fields(self):
        from fabricgate.models.api.responses import VersionDetailResponse

        vdr = VersionDetailResponse(
            name="acme/blink",
            version="1.0.0",
            platforms=[],
            published_at=datetime(2026, 1, 1, tzinfo=UTC),
            deprecated=True,
            deprecation_message="Replaced by improved design",
            successor="acme/blink-v2:1.0.0",
            yanked=False,
        )
        assert vdr.deprecated is True
        assert vdr.deprecation_message == "Replaced by improved design"
        assert vdr.successor == "acme/blink-v2:1.0.0"


class TestDeprecateResponse:
    """MODEL-DEPRECATE-001: DeprecateResponse model."""

    def test_minimal(self):
        from fabricgate.models.api.responses import DeprecateResponse

        dr = DeprecateResponse(
            name="acme/blink",
            version="1.0.0",
            deprecated=True,
        )
        assert dr.deprecated is True
        assert dr.deprecation_message is None
        assert dr.successor is None

    def test_with_message_and_successor(self):
        from fabricgate.models.api.responses import DeprecateResponse

        dr = DeprecateResponse(
            name="acme/blink",
            version="1.0.0",
            deprecated=True,
            deprecation_message="Migrated to v2",
            successor="acme/blink:2.0.0",
        )
        assert dr.deprecation_message == "Migrated to v2"
        assert dr.successor == "acme/blink:2.0.0"

    def test_undeprecate(self):
        from fabricgate.models.api.responses import DeprecateResponse

        dr = DeprecateResponse(
            name="acme/blink",
            version="1.0.0",
            deprecated=False,
        )
        assert dr.deprecated is False


# ---------------------------------------------------------------------------
# board_db.py (MODEL-BOARD-001)
# ---------------------------------------------------------------------------


class TestBoardInterface:
    def test_defaults(self):
        from fabricgate.models.board_db import BoardInterface

        iface = BoardInterface(type="pmod")
        assert iface.type == "pmod"
        assert iface.direction is None
        assert iface.count == 1
        assert iface.source == "manual"

    def test_full_fields(self):
        from fabricgate.models.board_db import BoardInterface

        iface = BoardInterface(type="hdmi", direction="tx", count=2, source="vivado-boardstore")
        assert iface.direction == "tx"
        assert iface.count == 2

    def test_extra_fields_ignored(self):
        from fabricgate.models.board_db import BoardInterface

        iface = BoardInterface(type="uart", unknown_field="x")
        assert iface.type == "uart"

    @pytest.mark.parametrize(
        "fields", [{"direction": "out"}, {"source": "vendor"}, {"count": -1}], ids=["direction", "source", "count"]
    )
    def test_rejects_values_outside_the_schema(self, fields):
        """#166: board-db-schema lists direction tx/rx/inout, source vivado-boardstore/manual/community."""
        from fabricgate.models.board_db import BoardInterface

        with pytest.raises(ValidationError):
            BoardInterface(type="pmod", **fields)

    def test_bundled_official_db_still_loads(self):
        from fabricgate.models.board_db import _bundled_official, _parse_db_file

        assert _parse_db_file(_bundled_official())


class TestBoardEntry:
    def _zcu104(self, **kwargs):
        from fabricgate.models.board_db import BoardEntry

        base = dict(
            board_id="zcu104",
            display_name="Xilinx ZCU104",
            device_family="xczu7ev",
        )
        base.update(kwargs)
        return BoardEntry(**base)

    def test_minimal(self):
        entry = self._zcu104()
        assert entry.board_id == "zcu104"
        assert entry.pynq_supported is False
        assert entry.virtual is False
        assert entry.category is None
        assert entry.interfaces == []

    def test_full_fields(self):
        entry = self._zcu104(
            vendor="xilinx",
            boardpart="xilinx.com:zcu104:part0:1.1",
            device="xczu7ev-ffvc1156-2-e",
            pynq_supported=True,
        )
        assert entry.vendor == "xilinx"
        assert entry.boardpart == "xilinx.com:zcu104:part0:1.1"
        assert entry.pynq_supported is True

    def test_virtual_generic(self):
        from fabricgate.models.board_db import BoardEntry

        entry = BoardEntry(
            board_id="generic-xczu7ev",
            display_name="Generic xczu7ev",
            device_family="xczu7ev",
            virtual=True,
            category="generic",
        )
        assert entry.virtual is True
        assert entry.category == "generic"

    def test_virtual_custom(self):
        from fabricgate.models.board_db import BoardEntry

        entry = BoardEntry(
            board_id="custom-xczu7ev-ffvc1156",
            display_name="Custom xczu7ev-ffvc1156",
            device_family="xczu7ev",
            virtual=True,
            category="custom",
        )
        assert entry.category == "custom"

    def test_invalid_board_id_uppercase(self):
        from fabricgate.models.board_db import BoardEntry

        with pytest.raises(ValidationError):
            BoardEntry(board_id="ZCU104", display_name="x", device_family="xczu7ev")

    def test_invalid_board_id_leading_hyphen(self):
        from fabricgate.models.board_db import BoardEntry

        with pytest.raises(ValidationError):
            BoardEntry(board_id="-zcu104", display_name="x", device_family="xczu7ev")

    def test_invalid_category(self):
        from fabricgate.models.board_db import BoardEntry

        with pytest.raises(ValidationError):
            BoardEntry(
                board_id="generic-xczu7ev",
                display_name="x",
                device_family="xczu7ev",
                virtual=True,
                category="official",  # invalid
            )

    def test_virtual_requires_category(self):
        """VIRTUAL_CATEGORY_REQUIRED: virtual=True かつ category=None は不正."""
        from fabricgate.models.board_db import BoardEntry

        with pytest.raises(ValidationError, match="category"):
            BoardEntry(
                board_id="generic-xczu7ev",
                display_name="x",
                device_family="xczu7ev",
                virtual=True,
                # category omitted → None
            )

    def test_generic_no_boardpart(self):
        """GENERIC_NO_BOARDPART: category=generic のエントリに boardpart は不可."""
        from fabricgate.models.board_db import BoardEntry

        with pytest.raises(ValidationError, match="boardpart"):
            BoardEntry(
                board_id="generic-xczu7ev",
                display_name="x",
                device_family="xczu7ev",
                virtual=True,
                category="generic",
                boardpart="xilinx.com:bad:part0:1.0",  # forbidden
            )


class TestBoardDb:
    """Tests for BoardDb.load(), lookup(), and lookup_by_boardpart()."""

    _OFFICIAL_YAML = """\
version: fabricgate-boarddb/v1
boards:
  - board_id: zcu104
    display_name: Xilinx ZCU104
    vendor: xilinx
    boardpart: "xilinx.com:zcu104:part0:1.1"
    device: xczu7ev-ffvc1156-2-e
    device_family: xczu7ev
    pynq_supported: true
  - board_id: pynq-z2
    display_name: TUL PYNQ-Z2
    vendor: tul
    boardpart: "tul.com.tw:pynq-z2:part0:1.0"
    device: xc7z020clg400-1
    device_family: xc7z020
    pynq_supported: true
"""

    _CUSTOM_YAML = """\
version: fabricgate-boarddb/v1
boards:
  - board_id: my-custom-board
    display_name: My Custom Board
    device_family: xczu7ev
  - board_id: zcu104
    display_name: ZCU104 (User Override)
    device_family: xczu7ev
"""

    @pytest.fixture()
    def official_yaml(self, tmp_path):
        p = tmp_path / "official.yaml"
        p.write_text(self._OFFICIAL_YAML)
        return p

    @pytest.fixture()
    def custom_yaml(self, tmp_path):
        p = tmp_path / "custom.yaml"
        p.write_text(self._CUSTOM_YAML)
        return p

    def test_load_official_only(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nonexistent.yaml")
        assert len(db.boards) == 2
        assert db.lookup("zcu104") is not None
        assert db.lookup("pynq-z2") is not None

    def test_load_custom_only(self, tmp_path, custom_yaml):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=tmp_path / "nonexistent.yaml", custom_path=custom_yaml)
        assert len(db.boards) == 2
        assert db.lookup("my-custom-board") is not None

    def test_load_both_custom_overrides(self, official_yaml, custom_yaml):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=custom_yaml)
        # official has 2 entries; custom has 2 entries, one overrides zcu104
        assert len(db.boards) == 3  # pynq-z2 + zcu104(custom) + my-custom-board

        zcu = db.lookup("zcu104")
        assert zcu is not None
        assert zcu.display_name == "ZCU104 (User Override)"  # custom wins

    def test_load_missing_both(self, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(
            official_path=tmp_path / "nope1.yaml",
            custom_path=tmp_path / "nope2.yaml",
        )
        assert db.boards == []

    def test_lookup_found(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        entry = db.lookup("pynq-z2")
        assert entry is not None
        assert entry.vendor == "tul"

    def test_lookup_not_found(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        assert db.lookup("unknown-board") is None

    def test_lookup_by_boardpart_found(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        entry = db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.1")
        assert entry is not None
        assert entry.board_id == "zcu104"

    def test_lookup_by_boardpart_not_found(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        assert db.lookup_by_boardpart("unknown:boardpart:99") is None

    def test_lookup_by_boardpart_other_board_file_version(self, official_yaml, tmp_path):
        """A different board file version resolves to the same board (exact match first)."""
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        entry = db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.2")
        assert entry is not None
        assert entry.board_id == "zcu104"

    def test_lookup_by_boardpart_ambiguous_version_returns_none(self, official_yaml, tmp_path):
        """Two entries differing only by version: exact match wins, other versions are ambiguous."""
        from fabricgate.models.board_db import BoardDb

        custom = tmp_path / "custom.yaml"
        custom.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: zcu104-rev-a\n"
            "    display_name: ZCU104 old board file\n"
            "    boardpart: 'xilinx.com:zcu104:part0:1.0'\n"
            "    device_family: xczu7ev\n"
        )
        db = BoardDb.load(official_path=official_yaml, custom_path=custom)
        assert db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.0").board_id == "zcu104-rev-a"
        assert db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.1").board_id == "zcu104"
        assert db.lookup_by_boardpart("xilinx.com:zcu104:part0:1.2") is None

    def test_boards_property_returns_copy(self, official_yaml, tmp_path):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(official_path=official_yaml, custom_path=tmp_path / "nope.yaml")
        boards = db.boards
        boards.clear()
        assert len(db.boards) == 2  # original unaffected


# #257 refuses this custom.yaml as a whole: its family is not in board ID form.
_REFUSED_CUSTOM_YAML = (
    "version: fabricgate-boarddb/v1\nboards:\n  - {board_id: my-board, display_name: Mine, device_family: XC7Z020}\n"
)


class TestBoardDbSchema:
    """SCH-BOARD-001: YAML schema validation and bundled official.yaml."""

    def test_bundled_official_yaml_loads(self):
        """BoardDb.load() with no args loads bundled official.yaml."""
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(custom_path=Path("/nonexistent/custom.yaml"))
        ids = [b.board_id for b in db.boards]
        assert "zcu104" in ids
        assert "pynq-z2" in ids
        assert "pico-ice" in ids

    def test_bundled_official_has_virtual_boards(self):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(custom_path=Path("/nonexistent/custom.yaml"))
        generic = db.lookup("generic-xczu7ev")
        assert generic is not None
        assert generic.virtual is True
        assert generic.category == "generic"

    def test_bundled_official_zcu104_fields(self):
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(custom_path=Path("/nonexistent/custom.yaml"))
        zcu = db.lookup("zcu104")
        assert zcu is not None
        assert zcu.vendor == "xilinx"
        assert zcu.boardpart == "xilinx.com:zcu104:part0:1.1"
        assert zcu.pynq_supported is True
        assert len(zcu.interfaces) == 3

    def test_schema_header_validated(self, tmp_path):
        """Invalid schema version is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text("version: fabricgate-boarddb/v99\nboards: []\n")
        with pytest.raises(ValueError, match=f"^{re.escape(str(bad_yaml))}: "):
            BoardDb.load(official_path=bad_yaml, custom_path=tmp_path / "nope.yaml")

    def test_missing_device_family_raises(self, tmp_path):
        """device_family is required — missing it is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: myboard\n"
            "    display_name: My Board\n"
            "    # device_family intentionally omitted\n"
        )
        with pytest.raises(ValueError, match=f"^{re.escape(str(bad_yaml))}: "):
            BoardDb.load(official_path=bad_yaml, custom_path=tmp_path / "nope.yaml")

    def test_invalid_board_id_format_raises(self, tmp_path):
        """board_id with uppercase is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: MyBoard\n"
            "    display_name: Bad\n"
            "    device_family: xczu7ev\n"
        )
        with pytest.raises(ValueError, match=f"^{re.escape(str(bad_yaml))}: "):
            BoardDb.load(official_path=bad_yaml, custom_path=tmp_path / "nope.yaml")

    @pytest.mark.parametrize("family", ["Zynq-7000", "XCZU7EV", "xczu_7ev", "-xczu7ev", "xczu7ev-", "xc zu7ev", ""])
    def test_custom_yaml_with_a_family_not_in_board_id_form_is_refused(self, tmp_path, family):
        """#257: build copies the family into manifests, so it has the form #243 requires there."""
        from fabricgate.models.board_db import BoardDb

        custom = tmp_path / "custom.yaml"
        custom.write_text(
            f"version: fabricgate-boarddb/v1\nboards:\n"
            f"  - {{board_id: my-board, display_name: Mine, device_family: '{family}'}}\n"
        )
        refused = rf"^{re.escape(str(custom))}: (?s:.*)boards\.0\.device_family\n  String should match pattern"
        with pytest.raises(ValueError, match=refused):
            BoardDb.load(official_path=tmp_path / "nope.yaml", custom_path=custom)

    @pytest.mark.parametrize("family", ["xczu7ev", "gw1n-9c", "ice40up5k", "x"])
    def test_custom_yaml_with_a_family_in_board_id_form_loads(self, tmp_path, family):
        from fabricgate.models.board_db import BoardDb

        custom = tmp_path / "custom.yaml"
        custom.write_text(
            f"version: fabricgate-boarddb/v1\nboards:\n"
            f"  - {{board_id: my-board, display_name: Mine, device_family: '{family}'}}\n"
        )
        board = BoardDb.load(official_path=tmp_path / "nope.yaml", custom_path=custom).lookup("my-board")
        assert board is not None
        assert board.device_family == family

    def test_virtual_without_category_raises(self, tmp_path):
        """virtual=true without category is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: generic-xczu7ev\n"
            "    display_name: Bad\n"
            "    device_family: xczu7ev\n"
            "    virtual: true\n"
            "    # category intentionally omitted\n"
        )
        with pytest.raises(
            ValueError,
            match=f"^{re.escape(str(bad_yaml))}: (?s:.*)Boards with virtual=True must specify category",
        ):
            BoardDb.load(official_path=bad_yaml, custom_path=tmp_path / "nope.yaml")

    def test_generic_with_boardpart_raises(self, tmp_path):
        """generic category with boardpart is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        bad_yaml = tmp_path / "bad.yaml"
        bad_yaml.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: generic-xczu7ev\n"
            "    display_name: Bad\n"
            "    device_family: xczu7ev\n"
            "    virtual: true\n"
            "    category: generic\n"
            "    boardpart: 'xilinx.com:zcu104:part0:1.1'\n"
        )
        with pytest.raises(
            ValueError,
            match=f"^{re.escape(str(bad_yaml))}: (?s:.*)Boards with category='generic' cannot set boardpart",
        ):
            BoardDb.load(official_path=bad_yaml, custom_path=tmp_path / "nope.yaml")

    def test_pico_ice_no_boardpart(self):
        """pico-ice has no boardpart (non-Vivado board)."""
        from fabricgate.models.board_db import BoardDb

        db = BoardDb.load(custom_path=Path("/nonexistent/custom.yaml"))
        pico = db.lookup("pico-ice")
        assert pico is not None
        assert pico.boardpart is None
        assert pico.device_family == "ice40up5k"

    def test_duplicate_board_id_in_file_raises(self, tmp_path):
        """DUPLICATE_BOARD_ID: same board_id in one file is refused with an error that names the file."""
        from fabricgate.models.board_db import BoardDb

        dup_yaml = tmp_path / "dup.yaml"
        dup_yaml.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: zcu104\n"
            "    display_name: ZCU104 A\n"
            "    device_family: xczu7ev\n"
            "  - board_id: zcu104\n"
            "    display_name: ZCU104 B\n"
            "    device_family: xczu7ev\n"
        )
        with pytest.raises(
            ValueError,
            match=f"^{re.escape(str(dup_yaml))}: (?s:.*)Duplicate board_id 'zcu104' in the same file",
        ):
            BoardDb.load(official_path=dup_yaml, custom_path=tmp_path / "nope.yaml")

    def test_duplicate_boardpart_in_init_raises_english_error(self):
        """BOARDPART_UNIQUE in BoardDb.__init__ raises an English ValueError."""
        from fabricgate.models.board_db import BoardDb, BoardEntry

        b1 = BoardEntry(
            board_id="board-a",
            display_name="A",
            device_family="xczu7ev",
            boardpart="xilinx.com:zcu104:part0:1.1",
        )
        b2 = BoardEntry(
            board_id="board-b",
            display_name="B",
            device_family="xczu7ev",
            boardpart="xilinx.com:zcu104:part0:1.1",
        )
        with pytest.raises(
            ValueError,
            match=re.escape("Duplicate boardpart 'xilinx.com:zcu104:part0:1.1' in Board DB"),
        ):
            BoardDb(boards=[b1, b2])

    @pytest.mark.parametrize("where", ["across-files", "in-custom"])
    def test_boardpart_unique_error_names_the_files(self, tmp_path, where: str):
        """BOARDPART_UNIQUE: the error names the boardpart and the file of each board that has it (#263)."""
        from fabricgate.models.board_db import BoardDb

        board = (
            "  - {{board_id: {}, display_name: X, device_family: xczu7ev, boardpart: 'xilinx.com:zcu104:part0:1.1'}}\n"
        )
        official = tmp_path / "official.yaml"
        official.write_text("version: fabricgate-boarddb/v1\nboards:\n" + board.format("zcu104"))
        custom = tmp_path / "custom.yaml"
        custom.write_text(
            "version: fabricgate-boarddb/v1\nboards:\n"
            + board.format("zcu104-alt")
            + (board.format("zcu104-alt2") if where == "in-custom" else "")
        )
        with pytest.raises(ValueError) as caught:
            BoardDb.load(
                official_path=official if where == "across-files" else tmp_path / "nope.yaml", custom_path=custom
            )
        first, other = ("zcu104-alt", "zcu104-alt2") if where == "in-custom" else ("zcu104", "zcu104-alt")
        first_file = custom if where == "in-custom" else official
        assert str(caught.value) == (
            f"{custom}: board '{other}' has duplicate boardpart 'xilinx.com:zcu104:part0:1.1'"
            f" (already defined by board '{first}' in {first_file})"
        )

    def test_custom_board_overriding_an_official_one_may_keep_its_boardpart(self, tmp_path):
        """A custom board with an official board's board_id replaces it, so their shared boardpart is no duplicate."""
        from fabricgate.models.board_db import BoardDb

        board = "  - {board_id: zcu104, display_name: X, device_family: xczu7ev, boardpart: 'x.com:zcu104:p:1'}\n"
        official = tmp_path / "official.yaml"
        official.write_text("version: fabricgate-boarddb/v1\nboards:\n" + board)
        custom = tmp_path / "custom.yaml"
        custom.write_text(
            "version: fabricgate-boarddb/v1\nboards:\n" + board.replace("display_name: X", "display_name: Mine")
        )
        db = BoardDb.load(official_path=official, custom_path=custom)
        entry = db.lookup_by_boardpart("x.com:zcu104:p:1")
        assert entry is not None
        assert entry.display_name == "Mine"

    def test_bundled_fallback_used_when_no_user_file(self, tmp_path, monkeypatch):
        """BoardDb.load() uses bundled official.yaml when user file absent."""
        from fabricgate.models.board_db import BoardDb

        # Ensure user official path does not exist
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "nope.yaml")
        db = BoardDb.load(custom_path=tmp_path / "nope_custom.yaml")
        # Bundled file has at least these boards
        assert db.lookup("zcu104") is not None
        assert db.lookup("pynq-z2") is not None

    def test_default_official_exists_path(self, tmp_path, monkeypatch):
        """_DEFAULT_OFFICIAL が存在するとき _parse_db_file が使われる (line 179)。"""
        from fabricgate.models.board_db import BoardDb

        official = tmp_path / "official.yaml"
        official.write_text(
            "version: fabricgate-boarddb/v1\n"
            "boards:\n"
            "  - board_id: test-board\n"
            "    display_name: Test Board\n"
            "    device_family: xczu7ev\n"
        )
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", official)
        db = BoardDb.load(custom_path=tmp_path / "nope_custom.yaml")
        assert db.lookup("test-board") is not None

    @pytest.mark.parametrize(
        "content",
        [
            pytest.param(b"boards: [\n", id="yaml"),
            pytest.param(b"\xff\xfe", id="utf-8"),
            pytest.param(b"x: " + b"[" * 100_000 + b"]" * 100_000, id="nested-too-deeply"),
            pytest.param(_REFUSED_CUSTOM_YAML.encode(), id="family"),  # #257
        ],
    )
    @pytest.mark.parametrize("which", ["custom", "user-official", "bundled"])
    def test_load_error_names_the_file(self, tmp_path, monkeypatch, content: bytes, which: str):
        """#263: the error says which file is at fault, and chains nothing (it is raised outside the except)."""
        import importlib.resources

        from fabricgate.models.board_db import BoardDb

        bad = tmp_path / "board-db" / ("custom.yaml" if which == "custom" else "official.yaml")
        bad.parent.mkdir()
        bad.write_bytes(content)
        nope = tmp_path / "nope.yaml"
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", bad if which == "user-official" else nope)
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", bad if which == "custom" else nope)
        if which == "bundled":
            monkeypatch.setattr(importlib.resources, "files", lambda _package: tmp_path)
        with pytest.raises(ValueError) as caught:
            BoardDb.load()
        assert type(caught.value) is ValueError
        assert str(caught.value).startswith(f"{bad}: ")
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None

    @pytest.mark.parametrize("problem", ["family", "directory", "boardpart", "boardpart-in-custom"])
    def test_load_or_warn_warns_once_and_goes_on_without_the_board_db(
        self, tmp_path, monkeypatch, caplog, problem: str
    ):
        """#263: callers that can do without the Board DB say why it is not used, naming the file at fault."""
        import logging

        from fabricgate.models.board_db import _load_or_warn

        custom = tmp_path / "custom.yaml"
        if problem == "family":
            custom.write_text(_REFUSED_CUSTOM_YAML)
            reason = f"{custom}: 1 validation error for BoardDbFile\nboards.0.device_family\n"
        elif problem == "directory":
            custom.mkdir()
            # Windows refuses to open a directory with another error; both show the path's repr.
            reason = f"{'Permission denied' if sys.platform == 'win32' else 'Is a directory'}: {str(custom)!r}"
        elif (
            problem == "boardpart"
        ):  # BOARDPART_UNIQUE across files: zcu104's boardpart is in the bundled official.yaml
            import importlib.resources

            custom.write_text(
                "version: fabricgate-boarddb/v1\nboards:\n"
                "  - {board_id: my-board, display_name: Mine, device_family: xczu7ev,"
                " boardpart: 'xilinx.com:zcu104:part0:1.1'}\n"
            )
            bundled = importlib.resources.files("fabricgate.data") / "board-db" / "official.yaml"
            reason = (
                f"{custom}: board 'my-board' has duplicate boardpart 'xilinx.com:zcu104:part0:1.1'"
                f" (already defined by board 'zcu104' in {bundled})"
            )
        else:  # BOARDPART_UNIQUE within custom.yaml
            custom.write_text(
                "version: fabricgate-boarddb/v1\nboards:\n"
                "  - {board_id: mine-a, display_name: A, device_family: xczu7ev, boardpart: 'x.com:b:p:1'}\n"
                "  - {board_id: mine-b, display_name: B, device_family: xczu7ev, boardpart: 'x.com:b:p:1'}\n"
            )
            reason = (
                f"{custom}: board 'mine-b' has duplicate boardpart 'x.com:b:p:1'"
                f" (already defined by board 'mine-a' in {custom})"
            )
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "nope.yaml")
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", custom)
        with caplog.at_level(logging.WARNING):
            assert _load_or_warn() is None
        assert [(r.name, r.levelno) for r in caplog.records] == [("fabricgate.models.board_db", logging.WARNING)]
        message = caplog.records[0].getMessage()
        assert message.startswith("The Board DB cannot be loaded, so none of its boards are used: ")
        assert reason in message

    def test_load_or_warn_is_quiet_with_a_board_db_it_can_load(self, tmp_path, monkeypatch, caplog):
        import logging

        from fabricgate.models.board_db import _load_or_warn

        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_OFFICIAL", tmp_path / "nope.yaml")
        monkeypatch.setattr("fabricgate.models.board_db._DEFAULT_CUSTOM", tmp_path / "nope.yaml")
        with caplog.at_level(logging.WARNING):
            db = _load_or_warn()
        assert db is not None
        assert db.lookup("zcu104") is not None
        assert caplog.records == []

    def test_default_load_is_isolated_from_home_board_db(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """#275: tests must not read ~/.fabricgate/board-db/ even when HOME has broken YAML."""
        from fabricgate.models import board_db

        # Verify the autouse fixture points defaults away from the real user board-db dir.
        real_user_dir = Path.home() / ".fabricgate" / "board-db"
        assert board_db._DEFAULT_OFFICIAL.parent != real_user_dir
        assert board_db._DEFAULT_CUSTOM.parent != real_user_dir

        # Even if HOME points to a directory with corrupt custom.yaml and official.yaml,
        # BoardDb.load() must remain unaffected and load the bundled official.yaml.
        user_dir = tmp_path / ".fabricgate" / "board-db"
        user_dir.mkdir(parents=True)
        (user_dir / "custom.yaml").write_text("boards: [unclosed\n", encoding="utf-8")
        (user_dir / "official.yaml").write_text("boards: [unclosed\n", encoding="utf-8")
        monkeypatch.setenv("HOME", str(tmp_path))

        db = board_db.BoardDb.load()
        assert db.lookup("zcu104") is not None
        assert db.lookup("pynq-z2") is not None


def test_board_db_file_is_public() -> None:
    from fabricgate.models.board_db import BoardDbFile

    schema = BoardDbFile.model_json_schema(by_alias=True)
    assert schema["properties"]["boards"]["type"] == "array"


# ---------------------------------------------------------------------------
# fabricgate/hello seed manifest contract
# ---------------------------------------------------------------------------


class TestHelloSeedFixtures:
    """Freeze the fabricgate/hello seed content contract as fixtures.

    The external ``fabricgate-hello`` repo (owner-built, spec §2-3) must
    publish manifests matching these fixtures; these tests act as the
    spec-freeze regression for the seed content.
    """

    def test_hello_design_index_validates(self):
        content = (FIXTURES / "hello_design_index.yaml").read_text()
        idx = DesignIndex.from_yaml(content)
        assert idx.name == "fabricgate/hello"
        assert idx.version == "1.0.0"

    def test_hello_design_index_metadata_contract(self):
        idx = DesignIndex.from_yaml((FIXTURES / "hello_design_index.yaml").read_text())
        # Trust/provenance layer: license, repository must be set (spec §1)
        assert idx.license == "MIT"
        assert idx.repository is not None
        assert idx.repository.startswith("https://")
        # 1.0.0 ships generic-xc7z020/pynq only (spec 決定事項)
        assert [e.platform for e in idx.platforms] == ["generic-xc7z020/pynq"]

    def test_hello_platform_manifest_validates(self):
        content = (FIXTURES / "hello_platform_manifest.yaml").read_text()
        m = parse_platform_manifest(content)
        assert isinstance(m, PynqManifest)
        assert m.board == "generic-xc7z020"
        assert m.device_family == "xc7z020"
        assert str(m.design_ref) == "fabricgate/hello:1.0.0"

    def test_hello_platform_manifest_artifact_contract(self):
        m = parse_platform_manifest((FIXTURES / "hello_platform_manifest.yaml").read_text())
        assert isinstance(m, PynqManifest)
        # PynqArtifacts = bitstream + hwh required pair, no dtbo (spec §1)
        assert m.artifacts.bitstream is not None
        assert m.artifacts.hwh is not None
        assert m.artifacts.dtbo is None
        # AXI-only design, Vivado tool requirement recorded (spec §1)
        assert m.design_portability == "axi-only"
        assert any(t.tool == "vivado" and t.min_version for t in m.tool_requirements)


# ---------------------------------------------------------------------------
# reference shell pair (fabricgate/pynq-z2-shell + fabricgate/demo-adder)
# ---------------------------------------------------------------------------


SHA256_HEX_RE = r"^[0-9a-f]{64}$"


class TestReferenceShellFixtures:
    """Freeze the reference shell pair manifest contract as fixtures.

    The external ``fabricgate-shells`` repo (owner-built, spec §6-7) must
    publish manifests matching these fixtures. This is the first real-data
    exercise of the existing shell/partial contract (schema spec §2.5-2.7,
    ADR-009 sha256 pin) — no registry-side contract change.
    """

    def test_shell_design_index_validates(self):
        content = (FIXTURES / "pynq_z2_shell_design_index.yaml").read_text()
        idx = DesignIndex.from_yaml(content)
        assert idx.name == "fabricgate/pynq-z2-shell"
        assert idx.version == "1.0.0"
        # Trust/provenance layer: MIT license + fabricgate-shells repo (spec §1/§6)
        assert idx.license == "MIT"
        assert idx.repository == "https://github.com/harurun78/fabricgate-shells"
        # 1.0.0 ships pynq-z2/pynq only (spec 決定事項: PYNQ-Z2 単独先行)
        assert [e.platform for e in idx.platforms] == ["pynq-z2/pynq"]
        # A shell is not a partial: index entries carry no shell_dependency
        assert all(e.shell_dependency is None for e in idx.platforms)

    def test_shell_platform_manifest_validates(self):
        content = (FIXTURES / "pynq_z2_shell_platform_manifest.yaml").read_text()
        m = parse_platform_manifest(content)
        assert isinstance(m, PynqManifest)
        assert m.board == "pynq-z2"
        assert m.device_family == "xc7z020"
        assert str(m.design_ref) == "fabricgate/pynq-z2-shell:1.0.0"
        # Schema §2.6 positive example: shell carries no shell_dependency
        assert m.bitstream_type == "shell"
        assert m.shell_dependency is None
        # PynqArtifacts full bitstream + hwh (spec §1)
        assert m.artifacts.bitstream is not None
        assert m.artifacts.hwh is not None
        # Vivado build version recorded (spec §1: stricter than hello)
        assert any(t.tool == "vivado" and t.min_version for t in m.tool_requirements)

    def test_demo_adder_design_index_pins_shell(self):
        import re

        idx = DesignIndex.from_yaml((FIXTURES / "demo_adder_design_index.yaml").read_text())
        assert idx.name == "fabricgate/demo-adder"
        assert idx.version == "1.0.0"
        assert idx.license == "MIT"
        assert idx.repository == "https://github.com/harurun78/fabricgate-shells"
        assert [e.platform for e in idx.platforms] == ["pynq-z2/pynq"]
        # ADR-009 pin on the index platform entry
        sd = idx.platforms[0].shell_dependency
        assert sd is not None
        assert sd.name == "fabricgate/pynq-z2-shell"
        assert sd.version == "=1.0.0"
        assert sd.sha256 is not None
        assert re.fullmatch(SHA256_HEX_RE, sd.sha256)

    def test_demo_adder_platform_manifest_validates(self):
        import re

        content = (FIXTURES / "demo_adder_platform_manifest.yaml").read_text()
        m = parse_platform_manifest(content)
        assert isinstance(m, PynqManifest)
        assert str(m.design_ref) == "fabricgate/demo-adder:1.0.0"
        # Schema §2.6: partial requires shell_dependency with exact-match pin
        assert m.bitstream_type == "partial"
        assert m.shell_dependency is not None
        assert m.shell_dependency.name == "fabricgate/pynq-z2-shell"
        assert m.shell_dependency.version == "=1.0.0"
        assert m.shell_dependency.sha256 is not None
        assert re.fullmatch(SHA256_HEX_RE, m.shell_dependency.sha256)
        # spec §1: tool_requirements mandatory for the reference partial
        assert len(m.tool_requirements) >= 1
        assert any(t.tool == "vivado" and t.min_version for t in m.tool_requirements)

    def test_demo_adder_pin_matches_shell_bitstream_digest(self):
        """ADR-009: the pin sha256 is the shell's distributed bitstream digest."""
        shell = parse_platform_manifest((FIXTURES / "pynq_z2_shell_platform_manifest.yaml").read_text())
        partial = parse_platform_manifest((FIXTURES / "demo_adder_platform_manifest.yaml").read_text())
        idx = DesignIndex.from_yaml((FIXTURES / "demo_adder_design_index.yaml").read_text())
        assert isinstance(shell, PynqManifest)
        assert isinstance(partial, PynqManifest)
        assert partial.shell_dependency is not None
        assert partial.shell_dependency.sha256 == shell.artifacts.bitstream.sha256
        idx_sd = idx.platforms[0].shell_dependency
        assert idx_sd is not None
        assert idx_sd.sha256 == shell.artifacts.bitstream.sha256

    def test_demo_adder_bitstream_digest_differs_from_shell(self):
        """Negative control against fixture digest copy-paste mistakes.

        The pin sha256 must equal the shell's distributed bitstream digest
        (ADR-009, asserted above), but the partial's *own* bitstream digest is
        a different artifact and must not collide with it in the fixtures.
        """
        shell = parse_platform_manifest((FIXTURES / "pynq_z2_shell_platform_manifest.yaml").read_text())
        partial = parse_platform_manifest((FIXTURES / "demo_adder_platform_manifest.yaml").read_text())
        assert isinstance(shell, PynqManifest)
        assert isinstance(partial, PynqManifest)
        assert partial.artifacts.bitstream.sha256 != shell.artifacts.bitstream.sha256

    def test_demo_adder_without_shell_dependency_rejected(self):
        """Dropping shell_dependency from the partial fixture must fail validation.

        Model-level counterpart of the SHELL_DEPENDENCY_REQUIRED publish error
        (validate_shell_dependency_consistency).
        """
        import yaml

        data = yaml.safe_load((FIXTURES / "demo_adder_platform_manifest.yaml").read_text())
        del data["shell_dependency"]
        with pytest.raises(ValidationError, match="shell_dependency is required"):
            PynqManifest.model_validate(data)


class TestArtifactInfoSource:
    def test_source_is_optional_and_defaults_to_none(self) -> None:
        from fabricgate.models.api.responses import ArtifactInfo

        info = ArtifactInfo.model_validate({"filename": "d.bit", "sha256": "b" * 64, "size": 1})
        assert info.source is None

    def test_source_accepts_registry_and_external_only(self) -> None:
        from fabricgate.models.api.responses import ArtifactInfo

        base = {"filename": "d.bit", "sha256": "b" * 64, "size": 1}
        assert ArtifactInfo.model_validate({**base, "source": "external"}).source == "external"
        assert ArtifactInfo.model_validate({**base, "source": "registry"}).source == "registry"
        with pytest.raises(ValidationError):
            ArtifactInfo.model_validate({**base, "source": "mirror"})


class TestVersionPatternsAsciiDigitsOnly:
    """Version patterns accept ASCII 0-9 only (``\\d`` would also match other Unicode digits)."""

    # Arabic-Indic zero / one, full-width one, superscript two
    NON_ASCII = ("1\u0660.0.0", "\u0661.0.0", "1.\uff11.0", "1.0.\u00b2")

    @pytest.mark.parametrize("value", ["0.0.0", "1.2.3", "10.20.30"])
    def test_semver_and_design_ref_accept_ascii(self, value: str) -> None:
        from pydantic import TypeAdapter

        from fabricgate.models.common import DesignRef, SemVer

        assert TypeAdapter(SemVer).validate_python(value) == value
        assert TypeAdapter(DesignRef).validate_python(f"ns/d:{value}") == f"ns/d:{value}"

    @pytest.mark.parametrize("value", NON_ASCII)
    def test_semver_and_design_ref_reject_non_ascii_digits(self, value: str) -> None:
        from pydantic import TypeAdapter

        from fabricgate.models.common import DesignRef, SemVer

        with pytest.raises(ValidationError):
            TypeAdapter(SemVer).validate_python(value)
        with pytest.raises(ValidationError):
            TypeAdapter(DesignRef).validate_python(f"ns/d:{value}")

    @pytest.mark.parametrize("version", ["*", "1.2.3", "^1.2.3", "~0.1.0", "1.0.0 <2.0.0"])
    def test_dependency_accepts(self, version: str) -> None:
        from fabricgate.models.platform_manifest import Dependency

        assert Dependency(name="ns/d", version=version).version == version

    @pytest.mark.parametrize("version", [*NON_ASCII, "^1\u0660.0.0", "1.0.0\n<2.0.0", "1.0.0\t<2.0.0"])
    def test_dependency_rejects_non_ascii_digits_and_non_space_separators(self, version: str) -> None:
        from fabricgate.models.platform_manifest import Dependency

        with pytest.raises(ValidationError):
            Dependency(name="ns/d", version=version)

    def test_shell_dependency(self) -> None:
        from fabricgate.models.platform_manifest import ShellDependency

        assert ShellDependency(name="ns/shell", version="=1.2.3", sha256="a" * 64).version == "=1.2.3"
        for value in self.NON_ASCII:
            with pytest.raises(ValidationError):
                ShellDependency(name="ns/shell", version=f"={value}", sha256="a" * 64)


class TestNamespaceUpdateRequest:
    """NamespaceUpdateRequest: partial update of the display name and description."""

    def test_one_field_is_enough(self) -> None:
        from fabricgate.models.api.requests import NamespaceUpdateRequest

        req = NamespaceUpdateRequest.model_validate({"description": ""})
        assert (req.display_name, req.description) == (None, "")
        assert NamespaceUpdateRequest.model_validate({"display_name": "Org"}).description is None

    @pytest.mark.parametrize("body", [{}, {"display_name": None, "description": None}])
    def test_rejects_no_field(self, body: dict[str, object]) -> None:
        from fabricgate.models.api.requests import NamespaceUpdateRequest

        with pytest.raises(ValidationError, match="display_name, description or both"):
            NamespaceUpdateRequest.model_validate(body)

    @pytest.mark.parametrize(
        "body",
        [
            {"description": "<script>alert(1)</script>"},
            {"description": "x" * 501},
            {"display_name": "x" * 129},
            {"name": "other", "description": "ok"},
        ],
    )
    def test_rejects_invalid(self, body: dict[str, object]) -> None:
        from fabricgate.models.api.requests import NamespaceUpdateRequest

        with pytest.raises(ValidationError):
            NamespaceUpdateRequest.model_validate(body)


@pytest.mark.parametrize("parse", [parse_platform_manifest, DesignIndex.from_yaml])
def test_yaml_nested_too_deeply_is_a_yaml_error(parse) -> None:
    """#248: reported like any YAML the client cannot read, with no RecursionError (its frames hold the input)."""
    deep = 100_000  # far deeper than PyYAML recurses (about 500 levels)
    with pytest.raises(yaml.YAMLError, match="nested too deeply") as exc_info:
        parse("x: " + "[" * deep + "]" * deep)
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None


class TestMemberModels:
    """Member API models align with FabricGateModel / ApiResponseModel and are re-exported."""

    def test_exported_from_fabricgate_models(self) -> None:
        import fabricgate.models as models
        from fabricgate.models.api.members import (
            AddMemberRequest,
            MemberRole,
            NamespaceMemberResponse,
            NamespaceMembersListResponse,
            NamespaceMyRoleResponse,
            UpdateMemberRoleRequest,
        )

        assert models.MemberRole is MemberRole
        assert models.AddMemberRequest is AddMemberRequest
        assert models.UpdateMemberRoleRequest is UpdateMemberRoleRequest
        assert models.NamespaceMemberResponse is NamespaceMemberResponse
        assert models.NamespaceMembersListResponse is NamespaceMembersListResponse
        assert models.NamespaceMyRoleResponse is NamespaceMyRoleResponse

    def test_request_models_forbid_extra_and_enforce_strict(self) -> None:
        from fabricgate.models import AddMemberRequest, MemberRole, UpdateMemberRoleRequest

        req = AddMemberRequest(username="alice", role=MemberRole.WRITE)
        assert req.username == "alice"
        assert req.role is MemberRole.WRITE

        req_from_json = AddMemberRequest.model_validate_json('{"username": "alice", "role": "admin"}')
        assert req_from_json.role is MemberRole.ADMIN

        upd = UpdateMemberRoleRequest(role=MemberRole.READ)
        assert upd.role is MemberRole.READ

        # extra="forbid"
        with pytest.raises(ValidationError):
            AddMemberRequest.model_validate({"username": "alice", "role": MemberRole.WRITE, "extra": 1})
        with pytest.raises(ValidationError):
            UpdateMemberRoleRequest.model_validate({"role": MemberRole.READ, "extra": 1})

        # strict=True on non-enum fields; role accepts string values as FastAPI passes dicts from JSON
        with pytest.raises(ValidationError):
            AddMemberRequest.model_validate({"username": 123, "role": MemberRole.WRITE})
        assert AddMemberRequest.model_validate({"username": "alice", "role": "write"}).role is MemberRole.WRITE
        assert UpdateMemberRoleRequest.model_validate({"role": "read"}).role is MemberRole.READ
        with pytest.raises(ValidationError):
            UpdateMemberRoleRequest.model_validate({"role": "superadmin"})
        with pytest.raises(ValidationError):
            UpdateMemberRoleRequest.model_validate({"role": 123})

    def test_response_models_ignore_extra_and_enforce_strict(self) -> None:
        from types import SimpleNamespace

        from fabricgate.models import MemberRole, NamespaceMemberResponse, NamespaceMembersListResponse

        now = datetime(2026, 1, 1, tzinfo=UTC)

        # extra="ignore" on both response models
        member = NamespaceMemberResponse.model_validate(
            {
                "user_id": 1,
                "username": "alice",
                "github_login": "alice-gh",
                "role": MemberRole.OWNER,
                "joined_at": now,
                "x_future_field": "ignored",
            }
        )
        assert member.user_id == 1
        assert member.role is MemberRole.OWNER
        assert not hasattr(member, "x_future_field")

        listing = NamespaceMembersListResponse.model_validate(
            {
                "members": [member.model_dump()],
                "total": 1,
                "x_future_top": True,
            }
        )
        assert listing.total == 1
        assert len(listing.members) == 1
        assert not hasattr(listing, "x_future_top")

        # from_attributes=True preserved on NamespaceMemberResponse
        orm_obj = SimpleNamespace(
            user_id=2,
            username="bob",
            github_login=None,
            role=MemberRole.READ,
            joined_at=now,
        )
        from_orm = NamespaceMemberResponse.model_validate(orm_obj)
        assert from_orm.username == "bob"
        assert from_orm.role is MemberRole.READ

        # JSON wire parsing works with strict=True
        from_json = NamespaceMembersListResponse.model_validate_json(
            '{"members": [{"user_id": 1, "username": "alice", "role": "owner",'
            ' "joined_at": "2026-01-01T00:00:00Z", "extra": 1}], "total": 1, "extra_top": 2}'
        )
        assert from_json.members[0].role is MemberRole.OWNER

        # strict=True disallows coercion
        with pytest.raises(ValidationError):
            NamespaceMemberResponse.model_validate(
                {
                    "user_id": "1",
                    "username": "alice",
                    "role": MemberRole.OWNER,
                    "joined_at": now,
                }
            )
        with pytest.raises(ValidationError):
            NamespaceMembersListResponse.model_validate({"members": [], "total": "0"})

    def test_my_role_response_accepts_roles_null_and_ignores_extra(self) -> None:
        from fabricgate.models import MemberRole, NamespaceMyRoleResponse

        assert NamespaceMyRoleResponse().role is None
        assert NamespaceMyRoleResponse(role=None).role is None
        assert NamespaceMyRoleResponse.model_validate({"role": None}).role is None

        for role in MemberRole:
            assert NamespaceMyRoleResponse(role=role).role is role
            assert NamespaceMyRoleResponse.model_validate({"role": role.value}).role is role

        from_json = NamespaceMyRoleResponse.model_validate_json('{"role": "write", "x_future": true}')
        assert from_json.role is MemberRole.WRITE
        assert not hasattr(from_json, "x_future")

        from_null_json = NamespaceMyRoleResponse.model_validate_json('{"role": null}')
        assert from_null_json.role is None

        with pytest.raises(ValidationError):
            NamespaceMyRoleResponse.model_validate({"role": "superadmin"})
        with pytest.raises(ValidationError):
            NamespaceMyRoleResponse.model_validate({"role": 123})
