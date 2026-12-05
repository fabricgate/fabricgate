"""Unit tests for read-only admin inspection response models (#312)."""

from __future__ import annotations

from fabricgate.models.api.responses import (
    AdminExternalHostEntry,
    AdminExternalHostsResponse,
    AdminPlatformSummaryResponse,
    AdminRuntimeSummaryEntry,
)


def test_admin_external_hosts_response_roundtrip() -> None:
    payload = {
        "total_external_artifacts": 3,
        "entries": [
            {
                "host": "raw.githubusercontent.com",
                "runtime": "pynq",
                "artifact_count": 3,
                "active_count": 2,
                "yanked_count": 1,
                "extensions": {".bit": 1, ".hwh": 2},
            }
        ],
    }
    model = AdminExternalHostsResponse.model_validate(payload)
    assert model.total_external_artifacts == 3
    assert model.entries == [
        AdminExternalHostEntry(
            host="raw.githubusercontent.com",
            runtime="pynq",
            artifact_count=3,
            active_count=2,
            yanked_count=1,
            extensions={".bit": 1, ".hwh": 2},
        )
    ]
    # ApiResponseModel tolerates unknown fields (ADR-014).
    tolerant = AdminExternalHostsResponse.model_validate({**payload, "future_field": True})
    assert tolerant.total_external_artifacts == 3


def test_admin_platform_summary_response_roundtrip() -> None:
    payload = {
        "total_platforms": 4,
        "runtimes": [
            {
                "runtime": "nanopynq",
                "platform_count": 4,
                "active_count": 2,
                "yanked_count": 1,
                "suspended_namespace_count": 1,
                "external_artifact_count": 0,
                "registry_artifact_count": 9,
                "artifact_extensions": {".fs": 4, ".npq": 4, ".wasm": 1},
            }
        ],
    }
    model = AdminPlatformSummaryResponse.model_validate(payload)
    assert model.total_platforms == 4
    assert model.runtimes == [
        AdminRuntimeSummaryEntry(
            runtime="nanopynq",
            platform_count=4,
            active_count=2,
            yanked_count=1,
            suspended_namespace_count=1,
            external_artifact_count=0,
            registry_artifact_count=9,
            artifact_extensions={".fs": 4, ".npq": 4, ".wasm": 1},
        )
    ]
