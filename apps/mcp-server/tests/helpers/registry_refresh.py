"""Source fixtures for registry refresh and study provenance checks."""

import json
import shutil

from src.instruments import source_library
from tests.helpers.conical_fixtures import load_shared_config
from tests.helpers.mcp import call_json_tool


FIXTURE_DOCUMENT_REVISION = (
    "TAT-C 3.6.0 validation notebook; analysis day 2026-09-26 with a "
    "2026-10-04 CelesTrak TLE"
)


FIXTURE_SOURCE_DOCUMENTS = {
    "fixture-geometry-refresh.json": {
        "schema_version": source_library.SCHEMA_VERSION,
        "document_id": "fixture-geometry-refresh",
        "revision": "rev-1",
        "authority": "Test fixture",
        "title": "Synthetic AMSR2 geometry refresh",
        "url": "https://example.invalid/amsr2-geometry-refresh",
        "document_revision": FIXTURE_DOCUMENT_REVISION,
        "retrieved_at_utc": "2026-10-28T00:00:00Z",
        "excerpts": [
            {
                "excerpt_id": "ex-01",
                "locator": "scan sector",
                "text": (
                    "The test fixture sets the product-sector half width to 72 degrees."
                ),
            }
        ],
    },
    "fixture-applicability-refresh.json": {
        "schema_version": source_library.SCHEMA_VERSION,
        "document_id": "fixture-applicability-refresh",
        "revision": "rev-1",
        "authority": "Test fixture",
        "title": "Synthetic AMSR2 applicability refresh",
        "url": "https://example.invalid/amsr2-applicability-refresh",
        "document_revision": "fixture-2",
        "retrieved_at_utc": "2026-10-29T00:00:00Z",
        "excerpts": [
            {
                "excerpt_id": "ex-01",
                "locator": "applicability interval",
                "text": (
                    "The test fixture extends the established applicability "
                    "to 2026-11-15."
                ),
            }
        ],
    },
}


def _claim(evidence_id, source, interpretation, supports):
    return {
        "evidence_id": evidence_id,
        "source": source,
        "interpretation": interpretation,
        "supports": supports,
    }


def resolve_evidence(configuration, evidence_id):
    from src.instruments.conical_config import SourceEvidence
    from src.instruments.source_library import SourceClaim, load_source_library

    claim = next(
        SourceClaim.model_validate(item)
        for item in configuration["source_claims"]
        if item["evidence_id"] == evidence_id
    )
    return SourceEvidence.model_validate(
        load_source_library().resolve(claim)
    ).model_dump(mode="json")


def geometry_refresh_configuration():
    configuration = load_shared_config()
    configuration["revision"] = "2026-10-28-fixture-2"
    configuration["source_revision"] = {
        **configuration["source_revision"],
        "revision_id": "amsr2-refresh-fixture-2",
        "checked_at_utc": "2026-10-28T00:00:00Z",
        "summary": "Synthetic source fixture for the registry refresh test.",
    }
    configuration["geometry"]["scan_half_width"]["value"] = 72.0
    configuration["source_claims"].append(
        _claim(
            "fixture-geometry-refresh",
            "fixture-geometry-refresh@rev-1#ex-01",
            "Test-only evidence for exercising changed-geometry selection.",
            ["geometry.scan_half_width"],
        )
    )
    configuration["source_revision"]["evidence_ids"].append("fixture-geometry-refresh")
    selected_sector = configuration["source_conflicts"][0]["options"][1]
    selected_sector["summary"] = (
        "Test fixture product sector with 72 degree half width."
    )
    selected_sector["scan_half_width_deg"] = 72.0
    selected_sector["evidence_ids"] = ["fixture-geometry-refresh"]
    configuration["geometry_checks"] = [
        check
        for check in configuration["geometry_checks"]
        if check["check_id"] != "scan-sector-consistency"
    ]
    configuration["geometry_checks"].append(
        {
            "check_id": "scan-sector-refresh-fixture",
            "description": "Test fixture scan-sector geometry check.",
            "method": "Fixed source refresh test fixture.",
            "reported_value": 72.0,
            "unit": "degree",
            "tolerance": 0.1,
            "geometry_parameter": "geometry.scan_half_width",
            "status": "passed",
            "evidence_ids": ["fixture-geometry-refresh"],
        }
    )
    return configuration


def applicability_refresh_configuration():
    configuration = load_shared_config()
    configuration["revision"] = "2026-10-29-fixture-2"
    configuration["applicability"]["end_utc_exclusive"] = "2026-11-15T00:00:00Z"
    configuration["applicability"]["basis"] = (
        "The test fixture extends the evidence cutoff to 2026-11-15."
    )
    configuration["source_claims"].append(
        _claim(
            "fixture-applicability-refresh",
            "fixture-applicability-refresh@rev-1#ex-01",
            "Test-only evidence for exercising changed applicability.",
            ["applicability.end"],
        )
    )
    configuration["applicability"]["evidence_ids"].append(
        "fixture-applicability-refresh"
    )
    configuration["source_revision"] = {
        **configuration["source_revision"],
        "revision_id": "amsr2-applicability-refresh-fixture",
        "checked_at_utc": "2026-10-29T00:00:00Z",
        "summary": "Synthetic source fixture for the applicability refresh test.",
        "evidence_ids": [
            *configuration["source_revision"]["evidence_ids"],
            "fixture-applicability-refresh",
        ],
    }
    configuration["interpretation"]["limitations"] = [
        limitation.replace("2026-10-27", "2026-11-15")
        for limitation in configuration["interpretation"]["limitations"]
    ]
    return configuration


def record_refresh(status, *, configuration=None, **overrides):
    configuration = configuration or load_shared_config()
    arguments = {
        "configuration_id": configuration["configuration_id"],
        "base_revision": configuration["revision"],
        "status": status,
        "checked_at_utc": "2026-10-29T00:00:00Z",
        "checked_source_revision_id": f"fixture-{status}-source",
        "reported_by": "assistant",
        "summary": f"Fixture source check: {status}.",
    }
    arguments.update(overrides)
    return call_json_tool("record_instrument_configuration_refresh", arguments)


def record_failed_refresh(
    source_revision_id, checked_at="2026-10-28T00:00:00Z", summary=None
):
    return record_refresh(
        "failed",
        checked_at_utc=checked_at,
        checked_source_revision_id=source_revision_id,
        summary=summary or f"Failed check {source_revision_id}.",
        failure_reason="The source page was unavailable.",
    )


def build_refresh_sources(root_dir):
    library = root_dir / "sources"
    shutil.copytree(source_library.SOURCES_DIR, library)
    for name, document in FIXTURE_SOURCE_DOCUMENTS.items():
        (library / name).write_text(json.dumps(document), encoding="utf-8")
    return library
