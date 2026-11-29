"""Staged conical study through MCP: acceptance, events, and provenance."""

import asyncio
import copy
import json
import shutil
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import urlsplit

import pytest
from fastmcp import Client
from starlette.testclient import TestClient

from src import configuration_registry, conical_study, generic_coverage, result_store
from src import server as server_module
from src import coverage_core, source_library
from tests.conical_fixtures import load_shared_config, load_study_config

REFERENCE_PATH = Path(__file__).resolve().parent / "fixtures" / "amsr2_conical_reference.json"
NOW = datetime(2026, 10, 5, 0, 0, tzinfo=timezone.utc)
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
                    "The test fixture sets the product-sector half width to "
                    "72 degrees."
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


def _config():
    return load_study_config()


def _registry_config():
    return load_shared_config()


def _claim(evidence_id, source, interpretation, supports):
    return {
        "evidence_id": evidence_id,
        "source": source,
        "interpretation": interpretation,
        "supports": supports,
    }


def _evidence(configuration, evidence_id):
    from src.conical_config import SourceEvidence
    from src.source_library import SourceClaim, load_source_library

    claim = next(
        SourceClaim.model_validate(item)
        for item in configuration["source_claims"]
        if item["evidence_id"] == evidence_id
    )
    return SourceEvidence.model_validate(
        load_source_library().resolve(claim)
    ).model_dump(mode="json")


def _refresh_fixture_configuration():
    configuration = _registry_config()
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
    configuration["source_revision"]["evidence_ids"].append(
        "fixture-geometry-refresh"
    )
    selected_sector = configuration["source_conflicts"][0]["options"][1]
    selected_sector["summary"] = "Test fixture product sector with 72 degree half width."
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


def _applicability_refresh_fixture_configuration():
    configuration = _registry_config()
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


def _reference():
    return json.loads(REFERENCE_PATH.read_text())


def _omm():
    return [_reference()["orbit"]["omm"]]


def _sat_info(_identifier):
    return {
        "norad_id": 38337,
        "name": "GCOM-W1 (SHIZUKU)",
        "omm": _omm(),
    }


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch, tmp_path):
    result_store.clear()
    configuration_registry.clear_refresh_state()
    library = tmp_path / "sources"
    shutil.copytree(source_library.SOURCES_DIR, library)
    for name, document in FIXTURE_SOURCE_DOCUMENTS.items():
        (library / name).write_text(json.dumps(document), encoding="utf-8")
    monkeypatch.setattr(source_library, "SOURCES_DIR", library)
    monkeypatch.setattr(
        generic_coverage.celestrak_client, "get_satellite_info", _sat_info
    )
    monkeypatch.setattr(coverage_core, "datetime", FixtureClock)
    yield
    result_store.clear()
    configuration_registry.clear_refresh_state()


def _call(name, arguments):
    async def run():
        async with Client(server_module.mcp) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    result = asyncio.run(run())
    text = "\n".join(getattr(part, "text", "") for part in result.content)
    payload = None
    if not result.is_error:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return result.is_error, text, payload


def _begin(start="2026-10-05T00:00:00Z", end="2026-10-05T01:00:00Z"):
    error, text, payload = _call(
        "begin_access_run",
        {"satellite_identifier": "GCOM-W1", "start_time": start, "end_time": end},
    )
    assert not error, text
    return payload


def _set_region(draft_id, bbox):
    error, text, payload = _call(
        "set_access_region",
        {
            "draft_id": draft_id,
            "west_lon": bbox[0],
            "south_lat": bbox[1],
            "east_lon": bbox[2],
            "north_lat": bbox[3],
        },
    )
    assert not error, text
    return payload


def _prepare(draft_id, rows=2, columns=2, configuration=None):
    error, text, payload = _call(
        "prepare_conical_study",
        {
            "draft_id": draft_id,
            "grid_rows": rows,
            "grid_columns": columns,
            "configuration": configuration or _config(),
        },
    )
    assert not error, text
    return payload


def test_configuration_lookup_returns_reviewed_amsr2_without_selecting_it():
    error, text, lookup = _call(
        "lookup_instrument_configurations", {"instrument": "AMSR2"}
    )
    assert not error, text
    assert lookup["selection_required"] is True
    assert lookup["ambiguous"] is False
    assert lookup["candidate_count"] == 1

    candidate = lookup["candidates"][0]
    assert candidate["registry_status"] == "reviewed_shared"
    assert candidate["configuration_id"] == "amsr2-gcom-w1-conical-product-sector"
    assert candidate["revision"] == "2026-10-27.1"
    assert candidate["geometry"]["cone_angle"] == {
        "value": 47.564,
        "unit": "degree",
    }
    assert candidate["geometry"]["scan_half_width"] == {
        "value": 75.332,
        "unit": "degree",
    }
    assert "tatc-amsr2-validation" in {
        evidence["evidence_id"] for evidence in candidate["evidence"]
    }
    assert any(
        check["check_id"] == "observation-timing"
        and check["reported_value"] == 0.27
        and check["tolerance"] == 1.0
        for check in candidate["geometry_checks"]
    )
    assert candidate["channel"]["name"] == "S1"
    assert candidate["source_revision"]["revision_id"]
    assert candidate["interpretation"]["limitations"]
    assert candidate["approximations"]
    assert candidate["source_conflicts"]
    assert "configuration" not in candidate
    assert candidate["source_change_checks"][0]["kind"] == "initial_inclusion"
    assert candidate["source_change_checks"][0]["status"] == "checked"


def test_revision_filter_uses_exact_equality():
    error, text, exact = _call(
        "lookup_instrument_configurations",
        {"configuration_id": _registry_config()["configuration_id"], "revision": "2026-10-27.1"},
    )
    assert not error, text
    assert exact["candidate_count"] == 1

    error, text, prefix = _call(
        "lookup_instrument_configurations",
        {"configuration_id": _registry_config()["configuration_id"], "revision": "2026-10-27"},
    )
    assert not error, text
    assert prefix["status"] == "no_match"
    assert prefix["candidate_count"] == 0
    assert prefix["selection"] is None


def test_lookup_exposes_mode_ambiguity_and_prepare_requires_exact_revision(monkeypatch):
    from src.conical_config import ConicalConfiguration

    configurations = []
    for suffix, mode in (
        ("product", "conical_scan_product_sector"),
        ("nominal", "conical_scan_nominal_sector"),
    ):
        raw = _registry_config()
        raw["configuration_id"] += f"-{suffix}-fixture"
        raw["revision"] = "fixture-1"
        raw["operating_mode"] = mode
        raw["interpretation"]["selected_mode"] = mode
        configuration = ConicalConfiguration.model_validate(raw)
        configurations.append(
            (configuration, {"registry_status": "reviewed_shared", "source_change_checks": []})
        )
    monkeypatch.setattr(configuration_registry, "_load_entries", lambda: configurations)

    error, text, ambiguous = _call(
        "lookup_instrument_configurations", {"instrument": "AMSR2"}
    )
    assert not error, text
    assert ambiguous["candidate_count"] == 2
    assert ambiguous["ambiguous"] is True
    assert ambiguous["selection_required"] is True
    assert ambiguous["selection"] is None

    error, text, narrowed = _call(
        "lookup_instrument_configurations",
        {"instrument": "AMSR2", "operating_mode": "nominal_sector"},
    )
    assert not error, text
    assert narrowed["candidate_count"] == 1
    assert narrowed["selection_required"] is True
    assert narrowed["selection"] is None
    assert narrowed["candidates"][0]["operating_mode"] == "conical_scan_nominal_sector"

    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": "unused-mode-ambiguity-fixture",
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration_id": narrowed["candidates"][0]["configuration_id"],
        },
    )
    assert error
    assert "configuration_revision is required" in text


def _record_refresh(status, *, configuration=None, **overrides):
    configuration = configuration or _registry_config()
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
    return _call("record_instrument_configuration_refresh", arguments)


def _record_failed_refresh(source_revision_id, checked_at="2026-10-28T00:00:00Z", summary=None):
    return _record_refresh(
        "failed",
        checked_at_utc=checked_at,
        checked_source_revision_id=source_revision_id,
        summary=summary or f"Failed check {source_revision_id}.",
        failure_reason="The source page was unavailable.",
    )


def test_equivalent_refresh_timestamps_are_idempotent_after_utc_normalization():
    error, text, first = _record_failed_refresh("same-source-attempt")
    assert not error, text
    error, text, duplicate = _record_failed_refresh(
        "same-source-attempt", checked_at="2026-10-28T03:00:00+03:00"
    )
    assert not error, text
    assert duplicate["source_change_check"]["check_id"] == first["source_change_check"]["check_id"]
    assert duplicate["idempotent_replay"] is True
    assert duplicate["source_change_check"]["checked_at_utc"] == "2026-10-28T00:00:00Z"

    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": _registry_config()["configuration_id"]}
    )
    assert not error, text
    uncertainty = lookup["candidates"][0]["refresh_uncertainty"]
    assert len(uncertainty) == 1
    assert uncertainty[0]["checked_at_utc"] == "2026-10-28T00:00:00Z"


def test_refresh_record_capacity_rejects_without_mutation_and_keeps_duplicates_idempotent(monkeypatch):
    monkeypatch.setattr(configuration_registry, "MAX_REFRESH_RECORDS", 1)
    error, text, first = _record_failed_refresh("capacity-source-1")
    assert not error, text
    error, text, duplicate = _record_failed_refresh("capacity-source-1")
    assert not error, text
    assert duplicate["idempotent_replay"] is True

    error, text, _ = _record_failed_refresh("capacity-source-2")
    assert error
    assert "capacity" in text.lower()
    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": _registry_config()["configuration_id"]}
    )
    assert not error, text
    uncertainty = lookup["candidates"][0]["refresh_uncertainty"]
    assert [item["checked_source_revision_id"] for item in uncertainty] == [
        "capacity-source-1"
    ]
    assert uncertainty[0]["check_id"] == first["source_change_check"]["check_id"]


@pytest.mark.parametrize("successful_at", [
    "2026-10-28T01:00:00Z", "2026-10-28T00:00:00.500000Z"
])
def test_later_successful_check_supersedes_failed_refresh_uncertainty(successful_at):
    error, text, failed = _record_failed_refresh(
        "resolved-source-check", checked_at="2026-10-28T00:00:00Z"
    )
    assert not error, text

    error, text, unchanged = _record_refresh(
        "unchanged",
        checked_at_utc=successful_at,
        checked_source_revision_id="resolved-source-check",
        summary="A later check found the same source content.",
        evidence_ids=["jaxa-gcom-w-status"],
    )
    assert not error, text
    assert unchanged["status"] == "unchanged"

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"configuration_id": _registry_config()["configuration_id"]},
    )
    assert not error, text
    candidate = lookup["candidates"][0]
    assert candidate["current_source_status"] == "unchanged"
    assert candidate["refresh_uncertainty"] == []
    assert [check["check_id"] for check in candidate["superseded_refresh_failures"]] == [
        failed["source_change_check"]["check_id"]
    ]
    assert any(
        check["status"] == "failed"
        for check in candidate["source_change_checks"]
    )


def test_candidate_does_not_report_a_superseded_failure_as_current_uncertainty():
    error, text, failed = _record_failed_refresh(
        "candidate-source-check", checked_at="2026-10-28T00:00:00Z"
    )
    assert not error, text

    updated = _refresh_fixture_configuration()
    error, text, refresh = _record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T01:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="A later check found and documented changed geometry.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {
            "configuration_id": _registry_config()["configuration_id"],
            "revision": updated["revision"],
        },
    )
    assert not error, text
    candidate = lookup["candidates"][0]
    assert candidate["current_source_status"] == "geometry_changed"
    assert candidate["refresh_uncertainty"] == []
    assert any(
        check["check_id"] == failed["source_change_check"]["check_id"]
        for check in candidate["superseded_refresh_failures"]
    )

    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _prepare_registry(
        draft["draft_id"], _registry_config()["configuration_id"], updated["revision"]
    )
    assert not error, text
    assert not any(
        "current source state is unknown" in warning
        for warning in proposal["warnings"]
    )


def test_candidate_capacity_rejects_geometry_refresh_without_mutation(monkeypatch):
    monkeypatch.setattr(configuration_registry, "MAX_REFRESH_CANDIDATES", 0)
    updated = _refresh_fixture_configuration()
    error, text, _ = _record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed sector.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "candidate capacity" in text.lower()

    error, text, lookup = _call(
        "lookup_instrument_configurations", {"instrument": "AMSR2"}
    )
    assert not error, text
    assert lookup["candidate_count"] == 1
    assert lookup["candidates"][0]["source_change_notices"] == []


def test_refresh_payload_capacity_rejects_before_mutation(monkeypatch):
    monkeypatch.setattr(configuration_registry, "MAX_REFRESH_STATE_BYTES", 256)
    error, text, _ = _record_failed_refresh(
        "oversized-source-check", summary="x" * 1024
    )
    assert error
    assert "serialized refresh state" in text.lower()

    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": _registry_config()["configuration_id"]}
    )
    assert not error, text
    assert lookup["candidates"][0]["refresh_uncertainty"] == []


def test_changed_geometry_source_evidence_must_match_retained_content():
    updated = _refresh_fixture_configuration()
    mismatched_evidence = copy.deepcopy(_evidence(updated, "fixture-geometry-refresh"))
    mismatched_evidence["excerpt"] += " Altered content with the same evidence ID."
    error, text, _ = _record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed sector.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[mismatched_evidence],
        updated_configuration=updated,
    )
    assert error
    assert "exact source evidence" in text.lower()
    error, text, lookup = _call(
        "lookup_instrument_configurations", {"instrument": "AMSR2"}
    )
    assert not error, text
    assert lookup["candidate_count"] == 1
    assert lookup["candidates"][0]["source_change_notices"] == []


def test_concurrent_mcp_conversations_have_isolated_refresh_state():
    barrier = threading.Barrier(2)
    from eval.run_eval import _converse_with_case_state

    def conversation(source_revision_id):
        class Harness:
            def converse(self, _model, _prompt, **_kwargs):
                error, text, _ = _record_failed_refresh(source_revision_id)
                assert not error, text
                barrier.wait(timeout=10)
                error, text, lookup = _call(
                    "lookup_instrument_configurations",
                    {"configuration_id": _registry_config()["configuration_id"]},
                )
                assert not error, text
                checks = lookup["candidates"][0]["refresh_uncertainty"]
                return {item["checked_source_revision_id"] for item in checks}

        case = SimpleNamespace(tags=("conical", "registry", "refresh"), prompt="")
        return _converse_with_case_state(Harness(), "offline-model", case)

    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(
            executor.map(conversation, ("conversation-source-a", "conversation-source-b"))
        )
    assert first == {"conversation-source-a"}
    assert second == {"conversation-source-b"}


def test_explicit_geometry_refresh_adds_a_revision_and_leaves_both_candidates():
    updated = _refresh_fixture_configuration()
    error, text, refresh = _record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed product-sector half width.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["status"] == "geometry_changed"
    assert refresh["geometry_changes"] == [
        {
            "parameter": "geometry.scan_half_width",
            "previous_value": {"value": 75.332, "unit": "degree"},
            "new_value": {"value": 72.0, "unit": "degree"},
        }
    ]
    assert refresh["new_revision_candidate"]["revision"] == "2026-10-28-fixture-2"

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"instrument": "AMSR2", "operating_mode": "40_rpm"},
    )
    assert not error, text
    assert lookup["candidate_count"] == 2
    assert lookup["ambiguous"] is True
    assert lookup["selection_required"] is True
    assert lookup["selection"] is None
    old = next(
        item
        for item in lookup["candidates"]
        if item["revision"] == _registry_config()["revision"]
    )
    new = next(
        item
        for item in lookup["candidates"]
        if item["revision"] == "2026-10-28-fixture-2"
    )
    assert old["source_change_notices"][0]["new_revision"] == "2026-10-28-fixture-2"
    assert new["registry_status"] == "source_refresh_candidate"
    assert new["geometry"]["scan_half_width"]["value"] == 72.0


def _finish(draft_id, revision, accept=True):
    return _call(
        "finish_conical_study",
        {
            "draft_id": draft_id,
            "accepted_setup_revision": revision,
            "accept_setup": accept,
        },
    )


def _prepare_registry(draft_id, configuration_id, configuration_revision=None):
    arguments = {
        "draft_id": draft_id,
        "grid_rows": 2,
        "grid_columns": 2,
        "configuration_id": configuration_id,
    }
    if configuration_revision is not None:
        arguments["configuration_revision"] = configuration_revision
    return _call("prepare_conical_study", arguments)


def test_explicit_registry_revisions_run_with_tatc_and_keep_saved_snapshots():
    base = _registry_config()
    base_id = base["configuration_id"]
    base_revision = base["revision"]

    old_draft = _begin()
    _set_region(old_draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, old_proposal = _prepare_registry(
        old_draft["draft_id"], base_id, base_revision
    )
    assert not error, text
    assert old_proposal["configuration_revision"] == base_revision
    assert old_proposal["registry_selection"]["selection"] == "explicit_exact_revision"
    assert old_proposal["registry_selection"]["source"] == "reviewed_shared"

    error, text, old_summary = _finish(
        old_draft["draft_id"], old_proposal["setup_revision"]
    )
    assert not error, text
    old_result_id = old_summary["result_id"]
    error, text, old_setup_before = _call(
        "get_study_setup", {"result_id": old_result_id}
    )
    assert not error, text

    refreshed = _refresh_fixture_configuration()
    error, text, _ = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=refreshed["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed product-sector half width.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(refreshed, "fixture-geometry-refresh")],
        updated_configuration=refreshed,
    )
    assert not error, text

    error, text, old_events = _call(
        "get_access_events", {"result_id": old_result_id, "offset": 0, "limit": 1}
    )
    assert not error, text
    error, text, old_setup = _call(
        "get_study_setup", {"result_id": old_result_id}
    )
    assert not error, text
    assert old_setup == old_setup_before
    old_selection = old_setup["setup_snapshot"]["registry_selection"]
    assert old_events["configuration_revision"] == base_revision
    assert old_events["snapshot"]["result_id"] == old_result_id
    assert old_events["configuration_digest"] == old_setup["configuration_digest"]
    assert old_selection["source_change_notices"] == []
    assert (
        old_setup["setup_snapshot"]["configuration"]["geometry"]
        ["scan_half_width"]["value"]
        == 75.332
    )

    error, text, ambiguous = _call(
        "lookup_instrument_configurations",
        {"instrument": "AMSR2", "operating_mode": "40_rpm"},
    )
    assert not error, text
    assert ambiguous["ambiguous"] is True
    assert ambiguous["selection"] is None

    new_draft = _begin()
    _set_region(new_draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, prior_proposal = _prepare_registry(
        new_draft["draft_id"], base_id, base_revision
    )
    assert not error, text
    assert prior_proposal["registry_selection"]["source_change_notices"][0][
        "new_revision"
    ] == refreshed["revision"]
    assert any("geometry.scan_half_width" in warning for warning in prior_proposal["warnings"])

    error, text, _ = _prepare_registry(new_draft["draft_id"], base_id)
    assert error
    assert "configuration_revision is required" in text

    new_revision = refreshed["revision"]
    error, text, new_proposal = _prepare_registry(
        new_draft["draft_id"], base_id, new_revision
    )
    assert not error, text
    assert new_proposal["registry_selection"]["source"] == "source_refresh_candidate"
    assert new_proposal["configuration"]["geometry"]["scan_half_width"]["value"] == 72.0
    assert any("geometry.scan_half_width" in warning for warning in new_proposal["warnings"])

    error, text, new_summary = _finish(
        new_draft["draft_id"], new_proposal["setup_revision"]
    )
    assert not error, text
    assert new_summary["configuration_revision"] == new_revision
    error, text, new_events = _call(
        "get_access_events", {"result_id": new_summary["result_id"], "limit": 1}
    )
    assert not error, text
    error, text, new_setup = _call(
        "get_study_setup", {"result_id": new_summary["result_id"]}
    )
    assert not error, text
    assert new_events["registry_selection"]["revision"] == new_revision
    assert new_events["configuration_digest"] == new_setup["configuration_digest"]
    assert (
        new_setup["setup_snapshot"]["configuration"]["geometry"]
        ["scan_half_width"]["value"]
        == 72.0
    )
    for tool_name, arguments in (
        ("get_access_daily", {"result_id": new_summary["result_id"]}),
        ("get_access_cells", {"result_id": new_summary["result_id"]}),
        ("get_access_revisit", {"result_id": new_summary["result_id"]}),
        (
            "get_access_event_spacing",
            {"result_id": new_summary["result_id"], "offset": 0, "limit": 1},
        ),
    ):
        error, text, page = _call(tool_name, arguments)
        assert not error, text
        assert page["registry_selection"]["revision"] == new_revision
        assert page["setup_revision"] == new_summary["setup_revision"]
        assert page["configuration_digest"] == new_setup["configuration_digest"]
        assert page["snapshot"]["result_id"] == new_summary["result_id"]


def test_geometry_refresh_can_remove_optional_beam_width():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["geometry"]["beam_width"] = None
    updated["source_claims"][-1]["supports"].append("geometry.beam_width")
    error, text, refresh = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="A sourced revision removes optional beam metadata.",
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert any(
        change["parameter"] == "geometry.beam_width"
        and change["new_value"] is None
        for change in refresh["geometry_changes"]
    )


def test_geometry_refresh_rejects_a_stale_passing_geometry_check():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    stale_check = next(
        check
        for check in base["geometry_checks"]
        if check["check_id"] == "scan-sector-consistency"
    )
    updated["geometry_checks"].append(copy.deepcopy(stale_check))

    error, text, _ = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes geometry but keeps the prior check.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "scan-sector-consistency" in text
    assert "geometry.scan_half_width" in text


def test_geometry_refresh_allows_an_unbound_unrelated_coincident_angle_check():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["geometry_checks"].append(
        {
            "check_id": "independent-reference-angle",
            "description": "An independent reference angle, not bound to a geometry parameter.",
            "method": "Test fixture reference measurement.",
            "reported_value": 75.332,
            "unit": "degree",
            "tolerance": 0.1,
            "status": "passed",
            "evidence_ids": ["tatc-amsr2-geometry-check"],
        }
    )

    error, text, refresh = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes the sector and keeps an unrelated reference angle.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["new_revision_candidate"]["revision"] == updated["revision"]


def test_geometry_refresh_rejects_a_bound_check_for_removed_optional_parameter():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["geometry"]["beam_width"] = None
    updated["geometry_checks"].append(
        {
            "check_id": "beam-width-check",
            "description": "A check bound to the removed optional beam width.",
            "method": "Test fixture.",
            "reported_value": 1.2,
            "unit": "degree",
            "tolerance": 0.1,
            "geometry_parameter": "geometry.beam_width",
            "status": "passed",
            "evidence_ids": ["jaxa-amsr2-specs"],
        }
    )

    error, text, _ = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture removes an optional parameter but keeps its bound check.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "beam-width-check" in text
    assert "not present" in text


def test_geometry_refresh_rejects_silently_cleared_approximations():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["approximations"] = []
    updated["approximation_status"] = "supported"

    error, text, _ = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes geometry and clears its limitations.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "removes declared approximations" in text


def test_applicability_refresh_creates_a_sourced_revision_without_mutating_base():
    base = _registry_config()
    updated = _applicability_refresh_fixture_configuration()
    error, text, refresh = _record_refresh(
        "applicability_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh extends the established applicability.",
        evidence_ids=["fixture-applicability-refresh"],
        source_evidence=[_evidence(updated, "fixture-applicability-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["geometry_changes"] == []
    assert refresh["applicability_changes"] == [
        {
            "parameter": "applicability.end_utc_exclusive",
            "previous_value": "2026-10-27T00:00:00Z",
            "new_value": "2026-11-15T00:00:00Z",
        },
        {
            "parameter": "applicability.evidence_ids",
            "previous_value": base["applicability"]["evidence_ids"],
            "new_value": updated["applicability"]["evidence_ids"],
        },
        {
            "parameter": "applicability.basis",
            "previous_value": base["applicability"]["basis"],
            "new_value": updated["applicability"]["basis"],
        },
    ]

    error, text, base_lookup = _call(
        "lookup_instrument_configurations",
        {
            "configuration_id": base["configuration_id"],
            "revision": base["revision"],
        },
    )
    assert not error, text
    base_candidate = base_lookup["candidates"][0]
    assert base_candidate["applicability"]["end_utc_exclusive"] == (
        "2026-10-27T00:00:00Z"
    )
    assert base_candidate["source_change_notices"][0]["status"] == (
        "applicability_changed"
    )

    error, text, updated_lookup = _call(
        "lookup_instrument_configurations",
        {
            "configuration_id": base["configuration_id"],
            "revision": updated["revision"],
        },
    )
    assert not error, text
    candidate = updated_lookup["candidates"][0]
    assert candidate["registry_status"] == "source_refresh_candidate"
    assert candidate["applicability"]["end_utc_exclusive"] == (
        "2026-11-15T00:00:00Z"
    )

    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _prepare_registry(
        draft["draft_id"], base["configuration_id"], updated["revision"]
    )
    assert not error, text
    assert proposal["configuration"]["applicability"]["end_utc_exclusive"] == (
        "2026-11-15T00:00:00Z"
    )


def test_applicability_refresh_requires_changed_dates_and_supporting_evidence():
    base = _registry_config()
    unchanged = copy.deepcopy(base)
    unchanged["revision"] = "2026-10-29-fixture-unchanged"
    unchanged["source_revision"] = {
        **unchanged["source_revision"],
        "revision_id": "amsr2-applicability-unchanged-fixture",
    }
    error, text, _ = _record_refresh(
        "applicability_changed",
        configuration=base,
        checked_source_revision_id=unchanged["source_revision"]["revision_id"],
        summary="Fixture reports no applicability change.",
        evidence_ids=["jaxa-gcom-w-status"],
        updated_configuration=unchanged,
    )
    assert error
    assert "no applicability parameter changed" in text

    unsupported = _applicability_refresh_fixture_configuration()
    unsupported["revision"] = "2026-10-29-fixture-unsupported"
    unsupported["source_revision"]["revision_id"] = (
        "amsr2-applicability-unsupported-fixture"
    )
    unsupported["source_claims"][-1]["supports"] = ["geometry.scan_half_width"]
    error, text, _ = _record_refresh(
        "applicability_changed",
        configuration=base,
        checked_source_revision_id=unsupported["source_revision"]["revision_id"],
        summary="Fixture changes dates without applicability evidence.",
        evidence_ids=["fixture-applicability-refresh"],
        source_evidence=[_evidence(unsupported, "fixture-applicability-refresh")],
        updated_configuration=unsupported,
    )
    assert error
    assert "support changed applicability" in text


@pytest.mark.parametrize(
    "case,status,message",
    [
        ("missing", "geometry_changed", "geometry-changing refresh must include"),
        ("missing", "applicability_changed", "applicability-changing refresh must include"),
        ("unchanged_geometry", "geometry_changed", "no geometry parameter changed"),
        ("wrong_status", "applicability_changed", "geometry also changed"),
        ("missing_support", "geometry_changed", "support every changed parameter"),
    ],
)
def test_refresh_rejects_invalid_change_claim_without_recording_it(case, status, message):
    updated = None
    if case == "unchanged_geometry":
        updated = _registry_config()
        updated["revision"] = "fixture-no-geometry-change"
    elif case != "missing":
        updated = _refresh_fixture_configuration()

    arguments = {"updated_configuration": updated}
    if updated is not None:
        arguments["checked_source_revision_id"] = updated["source_revision"]["revision_id"]
    error, text, _ = _record_refresh(status, **arguments)
    assert error
    assert message in text

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"configuration_id": _registry_config()["configuration_id"]},
    )
    assert not error, text
    assert lookup["candidate_count"] == 1
    assert lookup["candidates"][0]["source_change_notices"] == []


def test_geometry_refresh_may_recheck_the_same_source_document_revision():
    base = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["revision"] = "2026-10-29-same-document"
    updated["source_revision"] = {
        **base["source_revision"],
        "evidence_ids": [
            *base["source_revision"]["evidence_ids"],
            "fixture-geometry-refresh",
        ],
    }

    error, text, refresh = _record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=base["source_revision"]["revision_id"],
        summary="A recheck of the same document found a revised sector width.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["status"] == "geometry_changed"
    assert refresh["new_revision_candidate"]["revision"] == "2026-10-29-same-document"


def test_source_refresh_cannot_reuse_an_immutable_registry_revision():
    configuration = _registry_config()
    updated = _refresh_fixture_configuration()
    updated["revision"] = configuration["revision"]
    error, text, _ = _record_refresh(
        "geometry_changed",
        configuration=configuration,
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh attempts to reuse an existing revision.",
        source_evidence=[_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "new immutable revision" in text
    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"configuration_id": configuration["configuration_id"]},
    )
    assert not error, text
    assert lookup["candidate_count"] == 1


def test_failed_source_refresh_is_disclosed_and_stales_an_older_proposal():
    configuration = _registry_config()
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _prepare_registry(
        draft["draft_id"], configuration["configuration_id"], configuration["revision"]
    )
    assert not error, text

    error, text, refresh = _record_refresh(
        "failed",
        configuration=configuration,
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id="failed-source-check-2026-10-28",
        summary="The requested source refresh could not be completed.",
        failure_reason="The source page was unavailable during this check.",
    )
    assert not error, text
    assert refresh["status"] == "failed"

    error, text, _ = _finish(draft["draft_id"], proposal["setup_revision"])
    assert error
    assert "new source-change information" in text
    assert "No calculation was run" in text

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"configuration_id": configuration["configuration_id"]},
    )
    assert not error, text
    candidate = lookup["candidates"][0]
    assert candidate["refresh_uncertainty"][0]["failure_reason"] == (
        "The source page was unavailable during this check."
    )
    assert candidate["source_change_checks"][-1]["status"] == "failed"

    error, text, proposal = _prepare_registry(
        draft["draft_id"], configuration["configuration_id"], configuration["revision"]
    )
    assert not error, text
    assert any("current source state is unknown" in warning for warning in proposal["warnings"])
    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["registry_selection"]["refresh_uncertainty"][0]["failure_reason"]
    assert any("current source state is unknown" in warning for warning in summary["warnings"])


def test_unchanged_refresh_does_not_stale_a_prepared_registry_setup():
    configuration = _registry_config()
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _prepare_registry(
        draft["draft_id"], configuration["configuration_id"], configuration["revision"]
    )
    assert not error, text

    error, text, refresh = _record_refresh(
        "unchanged",
        configuration=configuration,
        checked_at_utc="2026-10-28T01:00:00Z",
        checked_source_revision_id="amsr2-unchanged-check-2026-10-28",
        summary="A later check found the same source content.",
        evidence_ids=["jaxa-gcom-w-status"],
    )
    assert not error, text
    assert refresh["status"] == "unchanged"

    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["configuration_revision"] == configuration["revision"]
    error, text, events = _call(
        "get_access_events", {"result_id": summary["result_id"], "limit": 1}
    )
    assert not error, text
    assert events["registry_selection"]["refresh_uncertainty"] == []


def test_full_mcp_workflow_preserves_provenance_and_pages_events():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    proposal = _prepare(draft["draft_id"])
    assert proposal["status"] == "awaiting_acceptance"
    assert "result_id" not in proposal
    assert proposal["configuration_id"] == _config()["configuration_id"]
    assert proposal["setup_revision"].startswith("sha256:")
    assert proposal["acceptance"]["required"] is True
    assert proposal["grid"]["cell_count"] == 4
    assert proposal["configuration"]["tatc_mapping"]["tatc_version"] == "3.6.0"
    assert proposal["source_conflicts"][0]["chosen_option_id"] == "product-75deg"
    assert any(
        "product-75deg" in warning for warning in proposal["warnings"]
    )
    assert any("24 hours" in limit for limit in proposal["limits"])

    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["result_kind"] == "conical_study"
    assert summary["accounting_method"] == "conical_events_v1"
    assert summary["summary_counts"]["event_count"] == 4
    assert summary["summary_counts"]["envelope_period_count"] == 4
    assert summary["completeness_status"] == "complete"
    assert summary["omitted_configurations"] == []
    assert summary["unresolved_dates"] == []
    assert summary["modeled_configurations"][0]["status"] == "modeled"
    assert summary["approximation_status"] == "approximate"
    assert summary["approximations"]
    assert any(
        conflict["chosen_option_id"] == "product-75deg"
        for conflict in summary["source_conflicts"]
    )
    assert summary["geometry_checks"]
    assert summary["metrics"]["continuous_viewing_duration_available"] is False
    assert summary["metrics"]["continuous_uncovered_duration_available"] is False
    assert "envelope" in summary["definitions"]
    assert "daily_cell" in summary["definitions"]
    assert summary["provenance"]["setup_revision"] == proposal["setup_revision"]
    assert summary["accepted_choices"][0]["chosen_option_id"] == "product-75deg"
    assert summary["storage"]["retention_hours"] == 24
    assert summary["snapshot"]["retrieve_with"] == "get_study_setup"
    result_id = summary["result_id"]

    error, text, setup = _call(
        "get_study_setup",
        {"result_id": result_id, "setup_revision": proposal["setup_revision"]},
    )
    assert not error, text
    assert setup["configuration_digest"] == summary["configuration_digest"]
    assert setup["setup_snapshot"]["configuration"]["evidence"]
    assert (
        setup["setup_snapshot"]["configuration"]["configuration_id"]
        == _config()["configuration_id"]
    )
    assert setup["setup_snapshot"]["region"] == summary["roi_bbox"]
    assert setup["warnings"] == summary["warnings"]

    error, text, events = _call(
        "get_access_events", {"result_id": result_id, "offset": 0, "limit": 2}
    )
    assert not error, text
    assert events["total_events"] == 4
    assert len(events["events"]) == 2
    assert events["events"][0]["envelope_start_utc"]
    assert events["events"][0]["configuration_id"] == _config()["configuration_id"]
    assert events["provenance"]["setup_revision"] == proposal["setup_revision"]
    assert events["snapshot"]["result_id"] == result_id
    assert events["snapshot"]["setup_revision"] == proposal["setup_revision"]
    error, text, second = _call(
        "get_access_events", {"result_id": result_id, "offset": 2, "limit": 2}
    )
    assert not error, text
    assert len(second["events"]) == 2
    assert {event["event_id"] for event in events["events"]}.isdisjoint(
        {event["event_id"] for event in second["events"]}
    )

    error, text, daily = _call("get_access_daily", {"result_id": result_id})
    assert not error, text
    assert daily["total_days"] == 1
    assert daily["daily"][0]["event_count"] == 4
    assert daily["daily"][0]["observed_cell_ids"] == [0, 1, 2, 3]
    assert daily["configuration_digest"] == summary["configuration_digest"]
    assert daily["snapshot"]["result_id"] == result_id

    error, text, cells = _call("get_access_cells", {"result_id": result_id})
    assert not error, text
    assert cells["cell_count"] == 4
    assert all(
        feature["properties"]["event_count"] == 1
        for feature in cells["geojson"]["features"]
    )
    assert cells["geojson"]["metadata"]["accounting_method"] == "conical_events_v1"

    error, text, cell_page = _call(
        "get_access_cells",
        {"result_id": result_id, "offset": 0, "limit": 2},
    )
    assert not error, text
    assert cell_page["cell_count"] == 2
    assert cell_page["matched_cells"] == 4
    assert cell_page["total_cells"] == 4
    error, text, cell_page_two = _call(
        "get_access_cells",
        {"result_id": result_id, "offset": 2, "limit": 2},
    )
    assert not error, text
    assert cell_page_two["cell_count"] == 2
    assert {f["properties"]["id"] for f in cell_page["geojson"]["features"]}.isdisjoint(
        {f["properties"]["id"] for f in cell_page_two["geojson"]["features"]}
    )

    error, text, spacing = _call(
        "get_access_event_spacing", {"result_id": result_id, "offset": 0, "limit": 2}
    )
    assert not error, text
    assert spacing["total_cells"] == 4
    assert len(spacing["event_spacing"]) == 2
    assert spacing["event_spacing"][0]["mean_event_spacing_hours"] is None

    error, text, revisit = _call("get_access_revisit", {"result_id": result_id})
    assert not error, text
    assert revisit["event_spacing"]["event_count"] == 4
    assert revisit["provenance"]["setup_revision"] == proposal["setup_revision"]
    assert "continuous_viewing_duration" in revisit["unavailable_metrics"]
    assert "revisit" not in revisit


def test_stale_region_and_unaccepted_setup_fail_before_calculation(monkeypatch):
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    proposal = _prepare(draft["draft_id"])

    with mock.patch.object(
        conical_study, "collect_cell_events", side_effect=AssertionError("calculated")
    ):
        error, text, _ = _finish(draft["draft_id"], proposal["setup_revision"], accept=False)
        assert error
        assert "explicitly accepted" in text

        error, text, _ = _finish(draft["draft_id"], "sha256:stale")
        assert error
        assert "does not match" in text

        _set_region(draft["draft_id"], [20.0, -10.0, 22.0, -8.0])
        error, text, _ = _finish(draft["draft_id"], proposal["setup_revision"])
        assert error
        assert "stale" in text


def test_changed_grid_requires_a_new_acceptance():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    first = _prepare(draft["draft_id"], 2, 2)
    second = _prepare(draft["draft_id"], 1, 1)
    assert first["setup_revision"] != second["setup_revision"]
    with mock.patch.object(
        conical_study, "collect_cell_events", side_effect=AssertionError("calculated")
    ):
        error, text, _ = _finish(draft["draft_id"], first["setup_revision"])
    assert error
    assert "does not match" in text or "stale" in text


def test_finish_freezes_accepted_stage_before_concurrent_edit(monkeypatch):
    draft = _begin()
    accepted_bbox = [0.0, -65.0, 10.0, -55.0]
    _set_region(draft["draft_id"], accepted_bbox)
    proposal = _prepare(draft["draft_id"])
    real_collect = conical_study._collect_tasks

    def edit_draft_then_collect(tasks, max_workers, work):
        result_store.set_draft_region(draft["draft_id"], [20.0, -10.0, 22.0, -8.0])
        return real_collect(tasks, max_workers, work)

    monkeypatch.setattr(conical_study, "_collect_tasks", edit_draft_then_collect)
    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["roi_bbox"] == accepted_bbox
    error, text, setup = _call(
        "get_study_setup", {"result_id": summary["result_id"]}
    )
    assert not error, text
    assert setup["setup_snapshot"]["region"] == accepted_bbox
    assert summary["summary_counts"]["observed_cell_count"] == 4
    assert result_store.get_draft(draft["draft_id"])["roi_bbox"] == [
        20.0,
        -10.0,
        22.0,
        -8.0,
    ]



def test_partial_applicability_is_proposed_without_calculation():
    configuration = copy.deepcopy(_config())
    configuration["applicability"]["end_utc_exclusive"] = "2026-10-05T00:30:00Z"
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    with mock.patch.object(
        conical_study, "collect_cell_events", side_effect=AssertionError("calculated")
    ):
        error, text, proposal = _call(
            "prepare_conical_study",
            {
                "draft_id": draft["draft_id"],
                "grid_rows": 2,
                "grid_columns": 2,
                "configuration": configuration,
            },
        )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["applicability_status"] == "partial"
    assert proposal["unresolved_dates"] == [
        {
            "start_utc": "2026-10-05T00:30:00Z",
            "end_utc_exclusive": "2026-10-05T01:00:00Z",
            "reason": "no_modeled_interval",
        }
    ]
    assert proposal["applicability"]["modeled_intervals"][0][
        "start_utc"
    ] == "2026-10-05T00:00:00Z"

    early = copy.deepcopy(_config())
    early["applicability"]["start_utc"] = "2026-10-05T02:00:00Z"
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": early,
        },
    )
    assert error
    assert "no calculable overlap" in text


def test_configuration_mismatch_and_missing_region_fail_before_calculation():
    draft = _begin()
    # No region yet.
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
        },
    )
    assert error
    assert "no region" in text

    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    other = copy.deepcopy(_config())
    other["spacecraft"]["norad_id"] = 99999
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": other,
        },
    )
    assert error
    assert "does not match" in text

    named = copy.deepcopy(_config())
    named["spacecraft"]["name"] = "NOT-GCOM"
    named["spacecraft"]["aliases"] = []
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": named,
        },
    )
    assert error
    assert "orbit-provider name" in text


def test_long_window_grid_limit_and_single_configuration_limit():
    draft = _begin("2026-10-05T00:00:00Z", "2026-10-09T00:00:00Z")
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 7,
            "grid_columns": 7,
            "configuration": _config(),
        },
    )
    assert error
    assert "36 cells" in text

    with pytest.raises(ValueError, match="multi-configuration"):
        conical_study.prepare_conical_study(
            draft["draft_id"], 2, 2, [_config(), _config()]
        )


def test_two_crossings_are_preserved_through_workflow():
    configuration = copy.deepcopy(_config())
    configuration["configuration_id"] = "synthetic-full-rotation-test"
    configuration["revision"] = "test"
    configuration["instrument"] = "Synthetic full rotation"
    configuration["geometry"]["scan_half_width"] = {"value": 180.0, "unit": "degree"}
    configuration["source_conflicts"] = []
    draft = _begin()
    _set_region(draft["draft_id"], [4.5, -60.5, 5.5, -59.5])
    proposal = _prepare(draft["draft_id"], 1, 1, configuration)
    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["summary_counts"]["event_count"] == 2
    assert summary["summary_counts"]["envelope_period_count"] == 1
    assert summary["summary_counts"]["observed_cell_count"] == 1
    assert summary["metrics"]["daily_cell_visit_count"] == 1
    assert summary["metrics"]["event_spacing_sample_count"] == 1
    assert summary["metrics"]["mean_event_spacing_hours"] == pytest.approx(
        0.070, abs=0.005
    )
    result_id = summary["result_id"]
    error, text, events = _call("get_access_events", {"result_id": result_id})
    assert not error, text
    assert len(events["events"]) == 2
    assert events["events"][0]["envelope_start_utc"] == events["events"][1]["envelope_start_utc"]
    assert events["events"][0]["epoch_utc"] != events["events"][1]["epoch_utc"]
    error, text, daily = _call("get_access_daily", {"result_id": result_id})
    assert not error, text
    assert daily["daily"][0]["event_count"] == 2
    assert daily["daily"][0]["observed_cell_ids"] == [0]
    error, text, spacing = _call(
        "get_access_event_spacing", {"result_id": result_id}
    )
    assert not error, text
    assert spacing["event_spacing"][0]["event_spacing_sample_count"] == 1


def test_midnight_envelope_workflow_does_not_count_next_day():
    draft = _begin("2026-10-05T23:50:00Z", "2026-10-06T00:10:00Z")
    _set_region(draft["draft_id"], [-170.0, 38.0, -160.0, 42.0])
    proposal = _prepare(draft["draft_id"])
    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    result_id = summary["result_id"]
    error, text, daily = _call("get_access_daily", {"result_id": result_id})
    assert not error, text
    assert daily["total_days"] == 2
    first, second = daily["daily"]
    assert first["utc_date"] == "2026-10-05"
    assert second["utc_date"] == "2026-10-06"
    # Cells 2 and 3 have envelopes crossing midnight, but their epochs are
    # before midnight. They must not be observed on 2026-10-06.
    assert {2, 3}.issubset(first["observed_cell_ids"])
    assert {2, 3}.isdisjoint(second["observed_cell_ids"])
    assert second["event_count"] == 0


def test_empty_modeled_result_is_distinct_from_unknown_access():
    draft = _begin("2026-10-05T00:00:00Z", "2026-10-05T00:05:00Z")
    _set_region(draft["draft_id"], [0.0, 0.0, 1.0, 1.0])
    proposal = _prepare(draft["draft_id"], 1, 1)
    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    assert summary["summary_counts"]["event_count"] == 0
    assert summary["summary_counts"]["observed_cell_count"] == 0
    assert summary["summary_counts"]["never_observed_cell_count"] == 1
    assert summary["metrics"]["mean_event_spacing_hours"] is None
    assert summary["metrics"]["continuous_viewing_duration_available"] is False
    error, text, daily = _call("get_access_daily", {"result_id": summary["result_id"]})
    assert not error, text
    assert daily["daily"][0]["observed_cell_ids"] == []
    assert daily["daily"][0]["observed_area_km2"] == 0.0
    assert daily["daily"][0]["gap_area_km2"] == pytest.approx(
        summary["total_roi_area_km2"], abs=0.001
    )


def test_compact_setup_reference_and_full_setup_getter():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    proposal = _prepare(draft["draft_id"])
    assert proposal["snapshot"]["draft_id"] == draft["draft_id"]
    assert proposal["snapshot"]["retrieve_with"] == "get_study_setup"
    assert proposal["configuration_digest"] == proposal["snapshot"][
        "configuration_digest"
    ]
    assert "excerpt" not in proposal["configuration"]["evidence"][0]

    error, text, setup = _call(
        "get_study_setup",
        {
            "draft_id": draft["draft_id"],
            "setup_revision": proposal["setup_revision"],
        },
    )
    assert not error, text
    assert setup["status"] == "awaiting_acceptance"
    assert setup["configuration_digest"] == proposal["configuration_digest"]
    assert setup["setup_snapshot"]["configuration"]["evidence"][0]["excerpt"]
    assert setup["warnings"] == proposal["warnings"]

    error, text, _ = _call(
        "get_study_setup",
        {"draft_id": draft["draft_id"], "setup_revision": "sha256:stale"},
    )
    assert error
    assert "does not match" in text
    error, text, _ = _call("get_study_setup", {"draft_id": "missing"})
    assert error
    assert "Unknown draft_id" in text

    legacy_id = result_store.save_result({"result_kind": "legacy_intervals_v1"})
    error, text, _ = _call("get_study_setup", {"result_id": legacy_id})
    assert error
    assert "not a conical, pointed, or mixed study" in text
    error, text, _ = _call("export_study", {"result_id": legacy_id})
    assert error
    assert "supports conical, pointed, or mixed studies" in text

    error, text, summary = _finish(draft["draft_id"], proposal["setup_revision"])
    assert not error, text
    error, text, _ = _call(
        "get_study_setup",
        {"result_id": summary["result_id"], "study_kind": "pointed"},
    )
    assert error
    assert "not pointed" in text
    error, text, _ = _call(
        "get_study_setup",
        {"result_id": summary["result_id"], "setup_revision": "sha256:stale"},
    )
    assert error
    assert "does not match" in text

    for tool_name, arguments in (
        ("get_access_events", {"result_id": summary["result_id"]}),
        ("get_access_daily", {"result_id": summary["result_id"]}),
        ("get_access_cells", {"result_id": summary["result_id"]}),
        ("get_access_revisit", {"result_id": summary["result_id"]}),
        (
            "get_access_event_spacing",
            {"result_id": summary["result_id"], "limit": 1},
        ),
    ):
        error, text, page = _call(tool_name, arguments)
        assert not error, text
        assert page["setup_revision"] == summary["setup_revision"]
        assert page["configuration_digest"] == summary["configuration_digest"]
        assert page["snapshot"]["result_id"] == summary["result_id"]
        assert page["snapshot"]["setup_revision"] == summary["setup_revision"]

    result_store._results[summary["result_id"]]["saved_at"] -= (
        result_store.TTL_SECONDS + 1
    )
    error, text, _ = _call(
        "get_study_setup", {"result_id": summary["result_id"]}
    )
    assert error
    assert "expired" in text.lower()


def test_saved_snapshot_is_immutable_after_a_new_preparation():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    first = _prepare(draft["draft_id"])
    error, text, summary = _finish(draft["draft_id"], first["setup_revision"])
    assert not error, text
    result_id = summary["result_id"]
    saved_before = _call("get_study_setup", {"result_id": result_id})[2]
    page_before = _call("get_access_daily", {"result_id": result_id})[2]

    changed = copy.deepcopy(_config())
    changed["revision"] = "2026-10-27.2"
    changed["configuration_id"] = "amsr2-gcom-w1-conical-product-sector-v2"
    second = _prepare(draft["draft_id"], 1, 1, changed)
    assert second["setup_revision"] != first["setup_revision"]

    saved_after = _call("get_study_setup", {"result_id": result_id})[2]
    page_after = _call("get_access_daily", {"result_id": result_id})[2]
    assert saved_after == saved_before
    assert page_after["setup_revision"] == page_before["setup_revision"]
    assert page_after["configuration_digest"] == page_before["configuration_digest"]
    assert (
        saved_after["setup_snapshot"]["configuration"]["configuration_id"]
        == _config()["configuration_id"]
    )
    assert saved_after["setup_revision"] == first["setup_revision"]



def test_conical_event_fetch_rejects_legacy_result():
    legacy_id = result_store.save_result(
        {"result_kind": "legacy_intervals", "accounting_method": "legacy_intervals_v1"}
    )
    with pytest.raises(ValueError, match="legacy interval-based"):
        conical_study.get_conical_events(legacy_id)
    with pytest.raises(ValueError, match="legacy interval-based"):
        conical_study.get_conical_event_spacing(legacy_id)
    with pytest.raises(ValueError, match="Unknown result_id"):
        conical_study.get_conical_events("missing")


def test_single_configuration_assumption_is_accepted_and_reported(monkeypatch):
    configuration = copy.deepcopy(_config())
    configuration["applicability"]["end_utc_exclusive"] = "2026-10-05T00:30:00Z"
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": configuration,
            "applicability_assumptions": [
                {
                    "configuration_id": configuration["configuration_id"],
                    "start_utc": "2026-10-05T00:30:00Z",
                    "end_utc_exclusive": "2026-10-05T01:00:00Z",
                    "rationale": "Fixture study assumption for the second half hour.",
                }
            ],
        },
    )
    assert not error, text
    assert proposal["applicability_status"] == "complete_under_assumptions"
    monkeypatch.setattr(conical_study, "_collect_tasks", lambda *args, **kwargs: [])
    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "complete_under_assumptions"
    assert summary["applicability_assumptions"][0]["rationale"].startswith("Fixture")


def test_single_configuration_partial_study_finishes_with_unresolved_dates(monkeypatch):
    configuration = copy.deepcopy(_config())
    configuration["applicability"]["end_utc_exclusive"] = "2026-10-05T00:30:00Z"
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": configuration,
        },
    )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    monkeypatch.setattr(conical_study, "_collect_tasks", lambda *args, **kwargs: [])
    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert summary["unresolved_dates"]
    assert summary["applicable_dates"]["start_utc"] == "2026-10-05T00:00:00Z"


def test_single_conical_pass_direction_filter_is_recorded_and_applied():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
            "orbit_direction": "descending",
        },
    )
    assert not error, text
    assert proposal["orbit_direction_filter"] == "descending"
    assert proposal["consequential_settings"]
    assert any(
        item["setting"] == "orbit_direction_filter"
        and item["value"] == "descending"
        for item in proposal["consequential_settings"]
    )
    assert any("Only descending passes" in warning for warning in proposal["warnings"])
    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": draft["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["event_filter"]["orbit_direction"] == "descending"
    assert summary["summary_counts"]["event_count"] == 4
    error, text, page = _call(
        "get_access_events", {"result_id": summary["result_id"], "limit": 20}
    )
    assert not error, text
    assert page["event_filter"]["orbit_direction"] == "descending"
    assert all(
        event["orbit_direction"] == "descending" for event in page["events"]
    )
    error, text, link = _call("export_study", {"result_id": summary["result_id"]})
    assert not error, text
    parts = urlsplit(link["download_url"])
    with TestClient(server_module.mcp.http_app()) as client:
        response = client.get(parts.path)
    assert response.status_code == 200
    document = response.json()
    assert len(document["configurations"]) == 1
    assert len(document["orbits"]) == 1
    assert document["configurations"][0]["orbit_direction_filter"] == "descending"
    assert document["replay"]["prepare"]["orbit_direction"] == "descending"


def test_study_specific_replay_block_recreates_the_same_setup():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
            "orbit_direction": "descending",
        },
    )
    assert not error, text
    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": draft["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    error, text, link = _call("export_study", {"result_id": summary["result_id"]})
    assert not error, text
    with TestClient(server_module.mcp.http_app()) as client:
        document = client.get(urlsplit(link["download_url"]).path).json()
    replay = document["replay"]
    replay_configuration = replay["prepare"]["configuration"]
    assert replay_configuration["configuration_id"] == _config()[
        "configuration_id"
    ]
    assert replay["prepare"]["orbit_direction"] == "descending"
    assert "tatc_mapping" not in replay_configuration
    assert "software" not in replay_configuration

    error, text, replay_draft = _call(
        "begin_access_run",
        {
            "satellite_identifier": replay["begin"]["satellite_identifier"],
            "start_time": replay["begin"]["start_time"],
            "end_time": replay["begin"]["end_time"],
        },
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": replay_draft["draft_id"],
            "west_lon": replay["region"]["west"],
            "south_lat": replay["region"]["south"],
            "east_lon": replay["region"]["east"],
            "north_lat": replay["region"]["north"],
        },
    )
    assert not error, text
    error, text, replayed = _call(
        "prepare_conical_study",
        {"draft_id": replay_draft["draft_id"], **replay["prepare"]},
    )
    assert not error, text
    assert replayed["setup_revision"] == proposal["setup_revision"]


def test_export_rejects_a_result_without_claim_form_replay():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
        },
    )
    assert not error, text
    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": draft["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    stored = result_store.get_result(summary["result_id"])
    stored["provenance"].pop("replay_configuration")

    error, text, payload = _call(
        "export_study", {"result_id": summary["result_id"]}
    )

    assert error
    assert summary["result_id"] in text
    assert "Re-prepare" in text
    assert "download_url" not in text
    assert payload is None


def test_direction_only_change_invalidates_the_setup_revision():
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    first = _prepare(draft["draft_id"])
    error, text, second = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
            "orbit_direction": "descending",
        },
    )
    assert not error, text
    assert first["setup_revision"] != second["setup_revision"]


def test_build_identity_does_not_change_the_setup_revision(monkeypatch):
    draft = _begin()
    _set_region(draft["draft_id"], [0.0, -65.0, 10.0, -55.0])
    monkeypatch.setenv("TATC_AI_SERVER_VERSION", "build-a")
    first = _prepare(draft["draft_id"])
    monkeypatch.setenv("TATC_AI_SERVER_VERSION", "build-b")
    error, text, second = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": _config(),
        },
    )
    assert not error, text
    assert first["setup_revision"] == second["setup_revision"]
    assert first["configuration_digest"] == second["configuration_digest"]

    error, text, summary = _call(
        "finish_conical_study",
        {
            "draft_id": draft["draft_id"],
            "accepted_setup_revision": second["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    payload = result_store.get_result(summary["result_id"])
    assert payload["provenance"]["software"]["server_build"] == "build-b"
    assert "server_build" not in payload["provenance"]["setup_snapshot"][
        "configuration"
    ]["software"]
