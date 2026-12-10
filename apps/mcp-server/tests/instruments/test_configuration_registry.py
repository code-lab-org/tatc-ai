"""The unified instrument registry loads and resolves both configuration families."""

import json
import copy
import threading
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from datetime import datetime, timezone
from pathlib import Path

import pytest

from src.instruments import configuration_registry, source_library
from src.instruments.conical_config import ConicalConfiguration
from src.instruments.pointed_config import PointedConfiguration
from tests.helpers.mcp import call_json_tool as _call
from tests.helpers.registry_refresh import (
    applicability_refresh_configuration,
    build_refresh_sources,
    geometry_refresh_configuration,
    record_failed_refresh,
    record_refresh,
    resolve_evidence,
)
from tests.helpers.conical_fixtures import load_shared_config

DATA = Path(__file__).resolve().parents[2] / "data"
CONFIGURATIONS = DATA / "configurations"
MANIFEST = DATA / "instrument_configuration_registry.json"
AMSR2 = CONFIGURATIONS / "amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json"
SENTINEL = CONFIGURATIONS / "sentinel-1c-c-sar-iw-fixed-view-2026-10-30.1.json"
CONICAL_ID = "amsr2-gcom-w1-conical-product-sector"
CONICAL_REVISION = "2026-10-27.1"
POINTED_ID = "sentinel-1c-c-sar-iw-fixed-view"
POINTED_REVISION = "2026-10-30.1"


def _entries() -> list[dict]:
    return json.loads(MANIFEST.read_text(encoding="utf-8"))["entries"]


def _write_manifest(tmp_path: Path, entries: list[dict]) -> Path:
    path = tmp_path / "instrument_configuration_registry.json"
    path.write_text(
        json.dumps(
            {
                "schema_version": "instrument-configuration-registry-v2",
                "entries": entries,
            }
        ),
        encoding="utf-8",
    )
    return path


def _use_manifest(monkeypatch, manifest: Path, data_dir: Path = DATA) -> None:
    monkeypatch.setattr(configuration_registry, "REGISTRY_PATH", manifest)
    monkeypatch.setattr(configuration_registry, "DATA_DIR", data_dir)
    configuration_registry.clear_refresh_state()


def test_unified_registry_loads_both_types_in_registry_order():
    entries = configuration_registry._load_registry_entries()

    assert [type(configuration) for configuration, _ in entries] == [
        ConicalConfiguration,
        PointedConfiguration,
    ]


def test_lookup_returns_the_existing_conical_entry():
    result = configuration_registry.lookup_instrument_configurations(
        instrument="AMSR2", spacecraft="GCOM-W1"
    )

    assert result["candidate_count"] == 1
    candidate = result["candidates"][0]
    assert candidate["configuration_id"] == CONICAL_ID
    assert candidate["revision"] == CONICAL_REVISION
    assert "reference_cases" not in candidate
    assert "instrument_type" not in candidate
    assert candidate["registry_status"] == "reviewed_shared"


def test_lookup_returns_the_existing_pointed_entry():
    result = configuration_registry.lookup_instrument_configurations(
        instrument="C-SAR", spacecraft="Sentinel-1C", operating_mode="IW"
    )

    assert result["candidate_count"] == 1
    candidate = result["candidates"][0]
    assert candidate["configuration_id"] == POINTED_ID
    assert candidate["revision"] == POINTED_REVISION
    assert candidate["reference_cases"]
    assert "instrument_type" not in candidate
    assert candidate["registry_status"] == "reviewed_shared"


@pytest.mark.parametrize(
    ("configuration_id", "revision", "model"),
    [
        (CONICAL_ID, CONICAL_REVISION, ConicalConfiguration),
        (POINTED_ID, POINTED_REVISION, PointedConfiguration),
    ],
)
def test_resolve_returns_each_exact_existing_revision(configuration_id, revision, model):
    configuration, selection = configuration_registry.resolve_instrument_configuration(
        configuration_id, revision
    )

    assert isinstance(configuration, model)
    assert selection["selection"] == "explicit_exact_revision"
    assert selection["source"] == "reviewed_shared"
    assert "instrument_type" not in selection
    assert selection["base_revision"] is None
    assert selection["source_change_checks"]


def test_registry_rejects_cross_type_duplicate_identity(tmp_path, monkeypatch):
    configurations = tmp_path / "configurations"
    configurations.mkdir()
    conical = json.loads(AMSR2.read_text(encoding="utf-8"))
    pointed = json.loads(SENTINEL.read_text(encoding="utf-8"))
    for raw, name in ((conical, "conical.json"), (pointed, "pointed.json")):
        raw["configuration_id"] = "duplicate-identity"
        raw["revision"] = "duplicate-1"
        (configurations / name).write_text(json.dumps(raw), encoding="utf-8")

    entries = _entries()
    entries[0]["configuration_path"] = "configurations/conical.json"
    entries[1]["configuration_path"] = "configurations/pointed.json"
    _use_manifest(monkeypatch, _write_manifest(tmp_path, entries), tmp_path)

    with pytest.raises(ValueError, match="unique.*duplicate"):
        configuration_registry._load_registry_entries()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda entry: entry.pop("instrument_type"),
        lambda entry: entry.update(instrument_type="scanning"),
    ],
)
def test_registry_rejects_missing_or_unsupported_type(
    tmp_path, monkeypatch, mutate
):
    entries = _entries()
    mutate(entries[0])
    _use_manifest(monkeypatch, _write_manifest(tmp_path, entries))

    with pytest.raises(ValueError, match="Invalid registry entry"):
        configuration_registry._load_registry_entries()


@pytest.mark.parametrize(
    ("index", "wrong_type"),
    [(0, "pointed"), (1, "conical")],
)
def test_registry_rejects_type_configuration_mismatch(
    tmp_path, monkeypatch, index, wrong_type
):
    entries = _entries()
    entries[index]["instrument_type"] = wrong_type
    _use_manifest(monkeypatch, _write_manifest(tmp_path, entries))

    with pytest.raises(ValueError, match="instrument_type.*schema_version"):
        configuration_registry._load_registry_entries()


def test_registry_rejects_the_old_schema_version(tmp_path, monkeypatch):
    manifest = _write_manifest(tmp_path, _entries())
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "instrument-configuration-registry-v2",
            "instrument-configuration-registry-v1",
        ),
        encoding="utf-8",
    )
    _use_manifest(monkeypatch, manifest)

    with pytest.raises(ValueError, match="Unsupported .*schema_version"):
        configuration_registry._load_registry_entries()


def test_refresh_still_accepts_only_conical_base_entries():
    with pytest.raises(ValueError, match="No registry revision"):
        configuration_registry.record_instrument_configuration_refresh(
            POINTED_ID,
            POINTED_REVISION,
            "unchanged",
            datetime(2026, 10, 31, tzinfo=timezone.utc),
            "s1c-iw-evidence-2026-10-30",
            "assistant",
            "Pointed refresh remains unsupported.",
            evidence_ids=["tatc-s1c-iw-validation"],
        )


@pytest.fixture(scope="module")
def _refresh_sources_dir(tmp_path_factory):
    return build_refresh_sources(tmp_path_factory.mktemp("refresh-sources"))


@pytest.fixture(autouse=True)
def _isolated_refresh_state(monkeypatch, _refresh_sources_dir):
    configuration_registry.clear_refresh_state()
    monkeypatch.setattr(source_library, "SOURCES_DIR", _refresh_sources_dir)
    yield
    configuration_registry.clear_refresh_state()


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
        {"configuration_id": load_shared_config()["configuration_id"], "revision": "2026-10-27.1"},
    )
    assert not error, text
    assert exact["candidate_count"] == 1

    error, text, prefix = _call(
        "lookup_instrument_configurations",
        {"configuration_id": load_shared_config()["configuration_id"], "revision": "2026-10-27"},
    )
    assert not error, text
    assert prefix["status"] == "no_match"
    assert prefix["candidate_count"] == 0
    assert prefix["selection"] is None

def test_equivalent_refresh_timestamps_are_idempotent_after_utc_normalization():
    error, text, first = record_failed_refresh("same-source-attempt")
    assert not error, text
    error, text, duplicate = record_failed_refresh(
        "same-source-attempt", checked_at="2026-10-28T03:00:00+03:00"
    )
    assert not error, text
    assert duplicate["source_change_check"]["check_id"] == first["source_change_check"]["check_id"]
    assert duplicate["idempotent_replay"] is True
    assert duplicate["source_change_check"]["checked_at_utc"] == "2026-10-28T00:00:00Z"

    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": load_shared_config()["configuration_id"]}
    )
    assert not error, text
    uncertainty = lookup["candidates"][0]["refresh_uncertainty"]
    assert len(uncertainty) == 1
    assert uncertainty[0]["checked_at_utc"] == "2026-10-28T00:00:00Z"

def test_refresh_record_capacity_rejects_without_mutation_and_keeps_duplicates_idempotent(monkeypatch):
    monkeypatch.setattr(configuration_registry, "MAX_REFRESH_RECORDS", 1)
    error, text, first = record_failed_refresh("capacity-source-1")
    assert not error, text
    error, text, duplicate = record_failed_refresh("capacity-source-1")
    assert not error, text
    assert duplicate["idempotent_replay"] is True

    error, text, _ = record_failed_refresh("capacity-source-2")
    assert error
    assert "capacity" in text.lower()
    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": load_shared_config()["configuration_id"]}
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
    error, text, failed = record_failed_refresh(
        "resolved-source-check", checked_at="2026-10-28T00:00:00Z"
    )
    assert not error, text

    error, text, unchanged = record_refresh(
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
        {"configuration_id": load_shared_config()["configuration_id"]},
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

def test_candidate_capacity_rejects_geometry_refresh_without_mutation(monkeypatch):
    monkeypatch.setattr(configuration_registry, "MAX_REFRESH_CANDIDATES", 0)
    updated = geometry_refresh_configuration()
    error, text, _ = record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed sector.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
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
    error, text, _ = record_failed_refresh(
        "oversized-source-check", summary="x" * 1024
    )
    assert error
    assert "serialized refresh state" in text.lower()

    error, text, lookup = _call(
        "lookup_instrument_configurations", {"configuration_id": load_shared_config()["configuration_id"]}
    )
    assert not error, text
    assert lookup["candidates"][0]["refresh_uncertainty"] == []

def test_changed_geometry_source_evidence_must_match_retained_content():
    updated = geometry_refresh_configuration()
    mismatched_evidence = copy.deepcopy(resolve_evidence(updated, "fixture-geometry-refresh"))
    mismatched_evidence["excerpt"] += " Altered content with the same evidence ID."
    error, text, _ = record_refresh(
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
                error, text, _ = record_failed_refresh(source_revision_id)
                assert not error, text
                barrier.wait(timeout=10)
                error, text, lookup = _call(
                    "lookup_instrument_configurations",
                    {"configuration_id": load_shared_config()["configuration_id"]},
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
    updated = geometry_refresh_configuration()
    error, text, refresh = record_refresh(
        "geometry_changed",
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh found a changed product-sector half width.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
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
        if item["revision"] == load_shared_config()["revision"]
    )
    new = next(
        item
        for item in lookup["candidates"]
        if item["revision"] == "2026-10-28-fixture-2"
    )
    assert old["source_change_notices"][0]["new_revision"] == "2026-10-28-fixture-2"
    assert new["registry_status"] == "source_refresh_candidate"
    assert new["geometry"]["scan_half_width"]["value"] == 72.0

def test_geometry_refresh_can_remove_optional_beam_width():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
    updated["geometry"]["beam_width"] = None
    updated["source_claims"][-1]["supports"].append("geometry.beam_width")
    error, text, refresh = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="A sourced revision removes optional beam metadata.",
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert any(
        change["parameter"] == "geometry.beam_width"
        and change["new_value"] is None
        for change in refresh["geometry_changes"]
    )

def test_geometry_refresh_rejects_a_stale_passing_geometry_check():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
    stale_check = next(
        check
        for check in base["geometry_checks"]
        if check["check_id"] == "scan-sector-consistency"
    )
    updated["geometry_checks"].append(copy.deepcopy(stale_check))

    error, text, _ = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes geometry but keeps the prior check.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "scan-sector-consistency" in text
    assert "geometry.scan_half_width" in text

def test_geometry_refresh_allows_an_unbound_unrelated_coincident_angle_check():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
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

    error, text, refresh = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes the sector and keeps an unrelated reference angle.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["new_revision_candidate"]["revision"] == updated["revision"]

def test_geometry_refresh_rejects_a_bound_check_for_removed_optional_parameter():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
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

    error, text, _ = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture removes an optional parameter but keeps its bound check.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "beam-width-check" in text
    assert "not present" in text

def test_geometry_refresh_rejects_silently_cleared_approximations():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
    updated["approximations"] = []
    updated["approximation_status"] = "supported"

    error, text, _ = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture changes geometry and clears its limitations.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert error
    assert "removes declared approximations" in text

def test_applicability_refresh_requires_changed_dates_and_supporting_evidence():
    base = load_shared_config()
    unchanged = copy.deepcopy(base)
    unchanged["revision"] = "2026-10-29-fixture-unchanged"
    unchanged["source_revision"] = {
        **unchanged["source_revision"],
        "revision_id": "amsr2-applicability-unchanged-fixture",
    }
    error, text, _ = record_refresh(
        "applicability_changed",
        configuration=base,
        checked_source_revision_id=unchanged["source_revision"]["revision_id"],
        summary="Fixture reports no applicability change.",
        evidence_ids=["jaxa-gcom-w-status"],
        updated_configuration=unchanged,
    )
    assert error
    assert "no applicability parameter changed" in text

    unsupported = applicability_refresh_configuration()
    unsupported["revision"] = "2026-10-29-fixture-unsupported"
    unsupported["source_revision"]["revision_id"] = (
        "amsr2-applicability-unsupported-fixture"
    )
    unsupported["source_claims"][-1]["supports"] = ["geometry.scan_half_width"]
    error, text, _ = record_refresh(
        "applicability_changed",
        configuration=base,
        checked_source_revision_id=unsupported["source_revision"]["revision_id"],
        summary="Fixture changes dates without applicability evidence.",
        evidence_ids=["fixture-applicability-refresh"],
        source_evidence=[resolve_evidence(unsupported, "fixture-applicability-refresh")],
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
        updated = load_shared_config()
        updated["revision"] = "fixture-no-geometry-change"
    elif case != "missing":
        updated = geometry_refresh_configuration()

    arguments = {"updated_configuration": updated}
    if updated is not None:
        arguments["checked_source_revision_id"] = updated["source_revision"]["revision_id"]
    error, text, _ = record_refresh(status, **arguments)
    assert error
    assert message in text

    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"configuration_id": load_shared_config()["configuration_id"]},
    )
    assert not error, text
    assert lookup["candidate_count"] == 1
    assert lookup["candidates"][0]["source_change_notices"] == []

def test_geometry_refresh_may_recheck_the_same_source_document_revision():
    base = load_shared_config()
    updated = geometry_refresh_configuration()
    updated["revision"] = "2026-10-29-same-document"
    updated["source_revision"] = {
        **base["source_revision"],
        "evidence_ids": [
            *base["source_revision"]["evidence_ids"],
            "fixture-geometry-refresh",
        ],
    }

    error, text, refresh = record_refresh(
        "geometry_changed",
        configuration=base,
        checked_source_revision_id=base["source_revision"]["revision_id"],
        summary="A recheck of the same document found a revised sector width.",
        evidence_ids=["fixture-geometry-refresh"],
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
        updated_configuration=updated,
    )
    assert not error, text
    assert refresh["status"] == "geometry_changed"
    assert refresh["new_revision_candidate"]["revision"] == "2026-10-29-same-document"

def test_source_refresh_cannot_reuse_an_immutable_registry_revision():
    configuration = load_shared_config()
    updated = geometry_refresh_configuration()
    updated["revision"] = configuration["revision"]
    error, text, _ = record_refresh(
        "geometry_changed",
        configuration=configuration,
        checked_at_utc="2026-10-28T00:00:00Z",
        checked_source_revision_id=updated["source_revision"]["revision_id"],
        summary="Fixture refresh attempts to reuse an existing revision.",
        source_evidence=[resolve_evidence(updated, "fixture-geometry-refresh")],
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
