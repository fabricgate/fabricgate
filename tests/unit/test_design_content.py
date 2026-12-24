"""A design's editable content: its README and its playground cells (#344).

The request and response models, their agreement with ``docs/contracts/openapi.json``,
and the ``RegistryClient`` methods that send them.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, ClassVar

import httpx2
import pytest
from pydantic import BaseModel, ValidationError

from fabricgate.client.registry_client import IncompatibleResponseError, RegistryClient, RegistryError
from fabricgate.models.api.requests import (
    MAX_PLAYGROUND_CELLS,
    MAX_PLAYGROUND_CELLS_BYTES,
    PLAYGROUND_RUNTIMES,
    PLAYGROUND_SCHEMA,
    DesignReadmeUpdateRequest,
    PlaygroundCell,
    PlaygroundCellsRequest,
)
from fabricgate.models.api.responses import (
    ApiPlaygroundCell,
    DesignDetailResponse,
    DesignReadmeResponse,
    PlaygroundCellsResponse,
)

_OPENAPI = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "openapi.json"
_NOW = "2026-12-25T01:02:03Z"
_CELL = {"kind": "code", "source": "print('hi')"}


def _cells_request(**overrides: Any) -> dict[str, Any]:
    return {"schema": PLAYGROUND_SCHEMA, "runtime": "nanopynq", "cells": [dict(_CELL)], **overrides}


def _cells_response(**overrides: Any) -> dict[str, Any]:
    return {**_cells_request(), "updated_at": _NOW, **overrides}


def _error_types(exc: pytest.ExceptionInfo[ValidationError]) -> list[tuple[tuple[int | str, ...], str]]:
    return [(error["loc"], error["type"]) for error in exc.value.errors()]


# ---------------------------------------------------------------------------
# Request models
# ---------------------------------------------------------------------------


class TestDesignReadmeUpdateRequest:
    def test_accepts_markdown(self) -> None:
        readme = "# Title\n\nテキスト"

        assert DesignReadmeUpdateRequest.model_validate({"readme": readme}).readme == readme

    def test_an_empty_readme_is_kept(self) -> None:
        assert DesignReadmeUpdateRequest.model_validate({"readme": ""}).readme == ""

    @pytest.mark.parametrize("size", [1024 * 1024, 1024 * 1024 + 1])
    def test_the_size_limit_is_the_registrys_to_answer(self, size: int) -> None:
        """The 1 MB limit is a ``413`` from the registry, so the model accepts a README at and past it."""
        assert len(DesignReadmeUpdateRequest.model_validate({"readme": "a" * size}).readme) == size
        assert "maxLength" not in DesignReadmeUpdateRequest.model_json_schema()["properties"]["readme"]

    def test_refuses_a_nul_character(self) -> None:
        with pytest.raises(ValidationError, match="must not contain NUL characters"):
            DesignReadmeUpdateRequest.model_validate({"readme": "a\x00b"})

    def test_refuses_a_nul_character_in_json(self) -> None:
        with pytest.raises(ValidationError, match="must not contain NUL characters"):
            DesignReadmeUpdateRequest.model_validate_json('{"readme": "a\\u0000b"}')

    def test_refuses_an_unpaired_surrogate(self) -> None:
        with pytest.raises(ValidationError):
            DesignReadmeUpdateRequest.model_validate({"readme": "a\ud800b"})

    @pytest.mark.parametrize("body", [{}, {"readme": None}, {"readme": 1}, {"readme": ["a"]}])
    def test_readme_must_be_a_string(self, body: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            DesignReadmeUpdateRequest.model_validate(body)

    def test_refuses_an_unknown_field(self) -> None:
        with pytest.raises(ValidationError) as exc:
            DesignReadmeUpdateRequest.model_validate({"readme": "x", "readme_edited_at": _NOW})
        assert _error_types(exc) == [(("readme_edited_at",), "extra_forbidden")]


class TestPlaygroundCell:
    @pytest.mark.parametrize("kind", ["markdown", "code"])
    def test_accepts_both_kinds(self, kind: str) -> None:
        assert PlaygroundCell.model_validate({"kind": kind, "source": "x"}).kind == kind

    def test_an_empty_source_is_accepted(self) -> None:
        assert PlaygroundCell.model_validate({"kind": "code", "source": ""}).source == ""

    @pytest.mark.parametrize("kind", ["raw", "Code", "", None, 1])
    def test_refuses_another_kind(self, kind: object) -> None:
        with pytest.raises(ValidationError):
            PlaygroundCell.model_validate({"kind": kind, "source": "x"})

    def test_refuses_a_nul_character_in_the_source(self) -> None:
        with pytest.raises(ValidationError, match="must not contain NUL characters"):
            PlaygroundCell.model_validate({"kind": "code", "source": "\x00"})

    def test_refuses_an_unpaired_surrogate_in_the_source(self) -> None:
        with pytest.raises(ValidationError):
            PlaygroundCell.model_validate({"kind": "markdown", "source": "\udfff"})

    @pytest.mark.parametrize("body", [{"kind": "code"}, {"source": "x"}, {"kind": "code", "source": None}])
    def test_kind_and_source_are_required(self, body: dict[str, Any]) -> None:
        with pytest.raises(ValidationError):
            PlaygroundCell.model_validate(body)

    def test_refuses_an_unknown_field(self) -> None:
        with pytest.raises(ValidationError) as exc:
            PlaygroundCell.model_validate({**_CELL, "outputs": []})
        assert _error_types(exc) == [(("outputs",), "extra_forbidden")]


class TestPlaygroundCellsRequest:
    def test_accepts_a_document(self) -> None:
        request = PlaygroundCellsRequest.model_validate(_cells_request())

        assert request.schema_ == "fabricgate-playground/v1"
        assert request.runtime == "nanopynq"
        assert request.cells == [PlaygroundCell(kind="code", source="print('hi')")]

    def test_serializes_schema_under_its_wire_name(self) -> None:
        request = PlaygroundCellsRequest.model_validate(_cells_request())

        assert request.model_dump(by_alias=True) == _cells_request()

    def test_schema_underscore_is_an_unknown_field(self) -> None:
        """``schema_`` is the attribute's name, not the field's: it is refused, with or without ``schema``."""
        body = _cells_request()
        body["schema_"] = body.pop("schema")
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(body)
        assert sorted(_error_types(exc)) == [(("schema",), "missing"), (("schema_",), "extra_forbidden")]

        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(schema_=PLAYGROUND_SCHEMA))
        assert _error_types(exc) == [(("schema_",), "extra_forbidden")]

    def test_schema_underscore_is_not_a_keyword_either(self) -> None:
        with pytest.raises(ValidationError):
            PlaygroundCellsRequest(schema_=PLAYGROUND_SCHEMA, runtime="pynq", cells=[PlaygroundCell(**_CELL)])  # type: ignore[call-arg]

    @pytest.mark.parametrize("schema", ["fabricgate-playground/v2", "fabricgate-index/v1", "", None])
    def test_refuses_another_schema(self, schema: object) -> None:
        with pytest.raises(ValidationError):
            PlaygroundCellsRequest.model_validate(_cells_request(schema=schema))

    def test_schema_is_required(self) -> None:
        body = _cells_request()
        del body["schema"]
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(body)
        assert _error_types(exc) == [(("schema",), "missing")]

    @pytest.mark.parametrize("runtime", PLAYGROUND_RUNTIMES)
    def test_accepts_each_playground_runtime(self, runtime: str) -> None:
        assert PlaygroundCellsRequest.model_validate(_cells_request(runtime=runtime)).runtime == runtime

    def test_the_runtimes_are_nanopynq_and_pynq(self) -> None:
        assert PLAYGROUND_RUNTIMES == ("nanopynq", "pynq")

    @pytest.mark.parametrize("runtime", ["linux-fpgamgr", "programmer", "PYNQ", "nanopynq ", "", None])
    def test_refuses_another_runtime(self, runtime: object) -> None:
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(runtime=runtime))
        assert [loc for loc, _ in _error_types(exc)] == [("runtime",)]

    @pytest.mark.parametrize("count", [1, MAX_PLAYGROUND_CELLS])
    def test_accepts_one_to_twenty_cells(self, count: int) -> None:
        request = PlaygroundCellsRequest.model_validate(_cells_request(cells=[dict(_CELL)] * count))

        assert len(request.cells) == count

    def test_the_cell_limit_is_twenty(self) -> None:
        assert MAX_PLAYGROUND_CELLS == 20

    def test_refuses_no_cells(self) -> None:
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(cells=[]))
        assert _error_types(exc) == [(("cells",), "too_short")]

    def test_refuses_twenty_one_cells(self) -> None:
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(cells=[dict(_CELL)] * (MAX_PLAYGROUND_CELLS + 1)))
        assert _error_types(exc) == [(("cells",), "too_long")]

    def test_cells_are_required(self) -> None:
        body = _cells_request()
        del body["cells"]
        with pytest.raises(ValidationError):
            PlaygroundCellsRequest.model_validate(body)

    def test_a_bad_cell_is_reported_by_its_index(self) -> None:
        cells = [dict(_CELL), {"kind": "code", "source": "a\x00"}]
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(cells=cells))
        assert [loc for loc, _ in _error_types(exc)] == [("cells", 1, "source")]

    def test_the_byte_limit_is_the_registrys_to_answer(self) -> None:
        """The 64 KiB limit on the document is a ``413`` from the registry, so the model accepts one past it."""
        assert MAX_PLAYGROUND_CELLS_BYTES == 64 * 1024
        body = _cells_request(cells=[{"kind": "markdown", "source": "a" * (MAX_PLAYGROUND_CELLS_BYTES + 1)}])

        request = PlaygroundCellsRequest.model_validate(body)

        assert len(json.dumps(request.model_dump(by_alias=True), separators=(",", ":"))) > MAX_PLAYGROUND_CELLS_BYTES

    def test_refuses_an_unknown_field(self) -> None:
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsRequest.model_validate(_cells_request(updated_at=_NOW))
        assert _error_types(exc) == [(("updated_at",), "extra_forbidden")]


# ---------------------------------------------------------------------------
# Response models
# ---------------------------------------------------------------------------


class TestDesignDetailReadmeEditedAt:
    _BODY: ClassVar[dict[str, Any]] = {"name": "demo/blink", "versions": [], "created_at": _NOW}

    def test_absent_from_an_older_registry_is_none(self) -> None:
        assert DesignDetailResponse.model_validate_json(json.dumps(self._BODY)).readme_edited_at is None

    def test_null_is_none(self) -> None:
        body = {**self._BODY, "readme_edited_at": None}

        assert DesignDetailResponse.model_validate_json(json.dumps(body)).readme_edited_at is None

    def test_reads_the_time_the_readme_was_set(self) -> None:
        body = {**self._BODY, "readme": "# by hand", "readme_edited_at": _NOW}

        detail = DesignDetailResponse.model_validate_json(json.dumps(body))

        assert detail.readme_edited_at == datetime(2026, 12, 25, 1, 2, 3, tzinfo=UTC)

    def test_refuses_a_value_that_is_not_a_time(self) -> None:
        with pytest.raises(ValidationError):
            DesignDetailResponse.model_validate_json(json.dumps({**self._BODY, "readme_edited_at": "yesterday"}))


class TestDesignReadmeResponse:
    def test_reads_a_readme_set_by_hand(self) -> None:
        response = DesignReadmeResponse.model_validate_json(json.dumps({"readme": "# hi", "readme_edited_at": _NOW}))

        assert response.readme == "# hi"
        assert response.readme_edited_at == datetime(2026, 12, 25, 1, 2, 3, tzinfo=UTC)

    def test_both_fields_may_be_null_or_absent(self) -> None:
        for body in ('{"readme": null, "readme_edited_at": null}', "{}"):
            response = DesignReadmeResponse.model_validate_json(body)
            assert response.readme is None
            assert response.readme_edited_at is None

    def test_ignores_an_unknown_field(self) -> None:
        response = DesignReadmeResponse.model_validate_json('{"readme": "x", "edited_by": "alice"}')

        assert response.readme == "x"
        assert not hasattr(response, "edited_by")


class TestPlaygroundCellsResponse:
    def test_reads_a_document(self) -> None:
        response = PlaygroundCellsResponse.model_validate_json(json.dumps(_cells_response()))

        assert response.schema_ == PLAYGROUND_SCHEMA
        assert response.runtime == "nanopynq"
        assert response.cells == [ApiPlaygroundCell(kind="code", source="print('hi')")]
        assert response.updated_at == datetime(2026, 12, 25, 1, 2, 3, tzinfo=UTC)

    def test_ignores_unknown_fields_of_the_document_and_of_a_cell(self) -> None:
        body = _cells_response(cells=[{**_CELL, "collapsed": True}], updated_by="alice")

        response = PlaygroundCellsResponse.model_validate_json(json.dumps(body))

        assert response.cells == [ApiPlaygroundCell(kind="code", source="print('hi')")]
        assert not hasattr(response, "updated_by")

    def test_reads_a_kind_a_schema_and_a_runtime_added_later(self) -> None:
        body = _cells_response(
            schema="fabricgate-playground/v2", runtime="linux-fpgamgr", cells=[{"kind": "widget", "source": "{}"}]
        )

        response = PlaygroundCellsResponse.model_validate_json(json.dumps(body))

        assert (response.schema_, response.runtime, response.cells[0].kind) == (
            "fabricgate-playground/v2",
            "linux-fpgamgr",
            "widget",
        )

    def test_reads_more_cells_than_a_request_may_send(self) -> None:
        body = _cells_response(cells=[dict(_CELL)] * (MAX_PLAYGROUND_CELLS + 1))

        assert len(PlaygroundCellsResponse.model_validate_json(json.dumps(body)).cells) == MAX_PLAYGROUND_CELLS + 1

    @pytest.mark.parametrize("missing", ["schema", "runtime", "cells", "updated_at"])
    def test_each_field_is_required(self, missing: str) -> None:
        body = _cells_response()
        del body[missing]
        with pytest.raises(ValidationError) as exc:
            PlaygroundCellsResponse.model_validate_json(json.dumps(body))
        assert _error_types(exc) == [((missing,), "missing")]

    def test_can_be_built_by_attribute_name(self) -> None:
        response = PlaygroundCellsResponse(
            schema_=PLAYGROUND_SCHEMA, runtime="pynq", cells=[], updated_at=datetime(2026, 12, 25, tzinfo=UTC)
        )

        assert response.model_dump(by_alias=True)["schema"] == PLAYGROUND_SCHEMA


# ---------------------------------------------------------------------------
# The models and docs/contracts/openapi.json describe the same schemas
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "model",
    [
        DesignReadmeUpdateRequest,
        PlaygroundCell,
        PlaygroundCellsRequest,
        DesignReadmeResponse,
        ApiPlaygroundCell,
        PlaygroundCellsResponse,
        DesignDetailResponse,
    ],
)
def test_model_schema_is_the_one_in_openapi(model: type[BaseModel]) -> None:
    components = json.loads(_OPENAPI.read_text(encoding="utf-8"))["components"]["schemas"]
    schema = model.model_json_schema(by_alias=True, ref_template="#/components/schemas/{model}")
    schema.pop("$defs", None)
    for prop in schema["properties"].values():
        if "default" in prop and prop["default"] is None:
            del prop["default"]  # the registry's OpenAPI document leaves a null default out

    assert schema == components[model.__name__]


@pytest.mark.parametrize(
    ("path", "methods"),
    [
        ("/api/v1/namespaces/{namespace}/designs/{design}/readme", {"put", "delete"}),
        ("/api/v1/namespaces/{namespace}/designs/{design}/playground-cells/{runtime}", {"get", "put", "delete"}),
    ],
)
def test_openapi_documents_the_endpoints(path: str, methods: set[str]) -> None:
    document = json.loads(_OPENAPI.read_text(encoding="utf-8"))

    assert set(document["paths"][path]) == methods


# ---------------------------------------------------------------------------
# RegistryClient
# ---------------------------------------------------------------------------


def _client(
    status: int, body: dict[str, Any] | None = None, token: str | None = "tok"
) -> tuple[RegistryClient, list[httpx2.Request]]:
    """A client whose requests are recorded and answered with *status* and *body* (no body when ``None``)."""
    requests: list[httpx2.Request] = []

    def _handler(request: httpx2.Request) -> httpx2.Response:
        requests.append(request)
        if body is None:
            return httpx2.Response(status, request=request)
        return httpx2.Response(status, json=body, request=request)

    client = RegistryClient(base_url="http://test/api/v1")
    client._client = httpx2.Client(
        base_url="http://test/api/v1",
        transport=httpx2.MockTransport(_handler),
        headers={"Authorization": f"Bearer {token}"} if token else {},
    )
    return client, requests


def _error(code: str, message: str = "refused") -> dict[str, Any]:
    return {"error": {"code": code, "message": message}}


class TestUpdateDesignReadme:
    def test_puts_the_readme_and_returns_the_response(self) -> None:
        client, requests = _client(200, {"readme": "# New", "readme_edited_at": _NOW})

        result = client.update_design_readme("demo", "blink", "# New")

        assert isinstance(result, DesignReadmeResponse)
        assert result.readme == "# New"
        assert result.readme_edited_at == datetime(2026, 12, 25, 1, 2, 3, tzinfo=UTC)
        (request,) = requests
        assert request.method == "PUT"
        assert request.url.raw_path == b"/api/v1/namespaces/demo/designs/blink/readme"
        assert request.headers["authorization"] == "Bearer tok"
        assert DesignReadmeUpdateRequest.model_validate_json(request.content) == DesignReadmeUpdateRequest(
            readme="# New"
        )

    def test_sends_an_empty_readme(self) -> None:
        client, requests = _client(200, {"readme": "", "readme_edited_at": _NOW})

        assert client.update_design_readme("demo", "blink", "").readme == ""
        assert json.loads(requests[0].content) == {"readme": ""}

    def test_ignores_an_unknown_response_field(self) -> None:
        client, _ = _client(200, {"readme": "x", "readme_edited_at": _NOW, "edited_by": "alice"})

        assert client.update_design_readme("demo", "blink", "x").readme == "x"

    def test_a_readme_past_the_limit_is_the_registrys_413(self) -> None:
        client, requests = _client(413, _error("PAYLOAD_TOO_LARGE"))

        with pytest.raises(RegistryError) as exc:
            client.update_design_readme("demo", "blink", "a" * (1024 * 1024 + 1))

        assert exc.value.status_code == 413
        assert len(requests) == 1  # sent: the client does not check the size itself

    def test_a_response_of_another_shape_is_incompatible(self) -> None:
        client, _ = _client(200, {"readme": 1})

        with pytest.raises(IncompatibleResponseError):
            client.update_design_readme("demo", "blink", "x")


class TestResetDesignReadme:
    def test_deletes_and_returns_the_versions_readme(self) -> None:
        client, requests = _client(200, {"readme": "# From 1.2.0", "readme_edited_at": None})

        result = client.reset_design_readme("demo", "blink")

        assert result == DesignReadmeResponse(readme="# From 1.2.0", readme_edited_at=None)
        (request,) = requests
        assert request.method == "DELETE"
        assert request.url.raw_path == b"/api/v1/namespaces/demo/designs/blink/readme"
        assert request.headers["authorization"] == "Bearer tok"
        assert request.content == b""

    def test_no_version_has_a_readme(self) -> None:
        client, _ = _client(200, {"readme": None, "readme_edited_at": None})

        assert client.reset_design_readme("demo", "blink").readme is None

    def test_an_error_response_raises_registry_error(self) -> None:
        client, _ = _client(403, _error("FORBIDDEN"))

        with pytest.raises(RegistryError) as exc:
            client.reset_design_readme("demo", "blink")

        assert exc.value.status_code == 403
        assert exc.value.error is not None
        assert exc.value.error.error.code == "FORBIDDEN"


class TestGetPlaygroundCells:
    def test_gets_the_cells_of_the_runtime(self) -> None:
        client, requests = _client(200, _cells_response(), token=None)

        result = client.get_playground_cells("demo", "blink", "nanopynq")

        assert isinstance(result, PlaygroundCellsResponse)
        assert result.schema_ == PLAYGROUND_SCHEMA
        assert result.cells == [ApiPlaygroundCell(kind="code", source="print('hi')")]
        (request,) = requests
        assert request.method == "GET"
        assert request.url.raw_path == b"/api/v1/namespaces/demo/designs/blink/playground-cells/nanopynq"
        assert "authorization" not in request.headers  # public: works without a token

    def test_reads_a_kind_and_fields_added_later(self) -> None:
        body = _cells_response(cells=[{"kind": "widget", "source": "{}", "collapsed": True}], updated_by="alice")
        client, _ = _client(200, body)

        assert client.get_playground_cells("demo", "blink", "pynq").cells[0].kind == "widget"

    def test_no_cells_is_a_404(self) -> None:
        client, _ = _client(404, _error("NOT_FOUND"))

        with pytest.raises(RegistryError) as exc:
            client.get_playground_cells("demo", "blink", "pynq")

        assert exc.value.status_code == 404

    def test_a_response_without_cells_is_incompatible(self) -> None:
        body = _cells_response()
        del body["cells"]
        client, _ = _client(200, body)

        with pytest.raises(IncompatibleResponseError):
            client.get_playground_cells("demo", "blink", "pynq")


class TestUpdatePlaygroundCells:
    def test_puts_the_document_with_the_default_schema(self) -> None:
        client, requests = _client(200, _cells_response(runtime="pynq"))
        cells = [PlaygroundCell(kind="markdown", source="# Hi"), {"kind": "code", "source": "run()"}]

        result = client.update_playground_cells("demo", "blink", "pynq", cells)

        assert isinstance(result, PlaygroundCellsResponse)
        assert result.runtime == "pynq"
        (request,) = requests
        assert request.method == "PUT"
        assert request.url.raw_path == b"/api/v1/namespaces/demo/designs/blink/playground-cells/pynq"
        assert request.headers["authorization"] == "Bearer tok"
        assert json.loads(request.content) == {
            "schema": "fabricgate-playground/v1",
            "runtime": "pynq",
            "cells": [{"kind": "markdown", "source": "# Hi"}, {"kind": "code", "source": "run()"}],
        }
        # What it sends is a request the contract accepts: "schema", not "schema_".
        PlaygroundCellsRequest.model_validate_json(request.content)

    def test_the_body_runtime_is_the_one_in_the_path(self) -> None:
        client, requests = _client(200, _cells_response())

        client.update_playground_cells("demo", "blink", "nanopynq", [_CELL])

        assert requests[0].url.raw_path.endswith(b"/playground-cells/nanopynq")
        assert json.loads(requests[0].content)["runtime"] == "nanopynq"

    def test_sends_the_schema_given(self) -> None:
        client, requests = _client(200, _cells_response())

        client.update_playground_cells("demo", "blink", "nanopynq", [_CELL], schema="fabricgate-playground/v2")

        assert json.loads(requests[0].content)["schema"] == "fabricgate-playground/v2"

    def test_does_not_change_the_cells_it_was_given(self) -> None:
        client, _ = _client(200, _cells_response())
        cell = dict(_CELL)

        client.update_playground_cells("demo", "blink", "nanopynq", (cell,))

        assert cell == _CELL

    @pytest.mark.parametrize(
        ("status", "code"), [(400, "INVALID_REQUEST"), (413, "PAYLOAD_TOO_LARGE"), (422, "VALIDATION_ERROR")]
    )
    def test_what_the_registry_refuses_raises_registry_error(self, status: int, code: str) -> None:
        client, requests = _client(status, _error(code))

        with pytest.raises(RegistryError) as exc:
            client.update_playground_cells("demo", "blink", "nanopynq", [dict(_CELL)] * 21)

        assert exc.value.status_code == status
        assert len(requests) == 1  # sent: the registry validates, the client does not


class TestDeletePlaygroundCells:
    def test_deletes_the_cells_of_the_runtime(self) -> None:
        client, requests = _client(204)

        client.delete_playground_cells("demo", "blink", "nanopynq")

        (request,) = requests
        assert request.method == "DELETE"
        assert request.url.raw_path == b"/api/v1/namespaces/demo/designs/blink/playground-cells/nanopynq"
        assert request.headers["authorization"] == "Bearer tok"

    def test_an_error_response_raises_registry_error(self) -> None:
        client, _ = _client(401, _error("UNAUTHORIZED"))

        with pytest.raises(RegistryError) as exc:
            client.delete_playground_cells("demo", "blink", "nanopynq")

        assert exc.value.status_code == 401


_EVIL = "x/../../users/me?"
_EVIL_SEG = "x%2F..%2F..%2Fusers%2Fme%3F"


class TestPathSegments:
    """Namespace, design and runtime are percent-encoded, each kept to its own path segment."""

    def test_each_parameter_is_encoded(self) -> None:
        client, requests = _client(200, _cells_response())
        readme_client, readme_requests = _client(200, {"readme": None, "readme_edited_at": None})

        client.get_playground_cells(_EVIL, _EVIL, _EVIL)
        client.update_playground_cells(_EVIL, _EVIL, _EVIL, [_CELL])
        readme_client.update_design_readme(_EVIL, _EVIL, "x")
        readme_client.reset_design_readme(_EVIL, _EVIL)

        cells_path = f"/api/v1/namespaces/{_EVIL_SEG}/designs/{_EVIL_SEG}/playground-cells/{_EVIL_SEG}"
        readme_path = f"/api/v1/namespaces/{_EVIL_SEG}/designs/{_EVIL_SEG}/readme"
        assert [r.url.raw_path.decode() for r in requests] == [cells_path, cells_path]
        assert [r.url.raw_path.decode() for r in readme_requests] == [readme_path, readme_path]

    def test_delete_encodes_each_parameter(self) -> None:
        client, requests = _client(204)

        client.delete_playground_cells(_EVIL, _EVIL, _EVIL)

        assert requests[0].url.raw_path.decode() == (
            f"/api/v1/namespaces/{_EVIL_SEG}/designs/{_EVIL_SEG}/playground-cells/{_EVIL_SEG}"
        )

    @pytest.mark.parametrize("segment", ["..", ".", ""])
    def test_dot_and_empty_segments_are_rejected(self, segment: str) -> None:
        client, requests = _client(200, _cells_response())

        with pytest.raises(ValueError, match="Invalid URL path segment"):
            client.update_design_readme(segment, "blink", "x")
        with pytest.raises(ValueError, match="Invalid URL path segment"):
            client.reset_design_readme("demo", segment)
        with pytest.raises(ValueError, match="Invalid URL path segment"):
            client.get_playground_cells("demo", "blink", segment)
        with pytest.raises(ValueError, match="Invalid URL path segment"):
            client.update_playground_cells("demo", segment, "pynq", [_CELL])
        with pytest.raises(ValueError, match="Invalid URL path segment"):
            client.delete_playground_cells("demo", "blink", segment)

        assert requests == []
