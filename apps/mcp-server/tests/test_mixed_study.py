"""Mixed instrument studies through the public MCP workflow."""

import asyncio
import copy
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from fastmcp import Client
from starlette.testclient import TestClient
from pyproj import Geod

from src import (
    configuration_registry,
    conical_study,
    coverage_core,
    generic_coverage,
    result_store,
    study_export,
)
from src import server as server_module
from src.conical_config import SCHEMA_VERSION as CONICAL_SCHEMA_VERSION
from src.pointed_config import SCHEMA_VERSION as POINTED_SCHEMA_VERSION
from tests.conical_fixtures import load_shared_config

REFERENCE_DIR = Path(__file__).resolve().parent / "fixtures"
CONFIGURATION_DIR = Path(__file__).resolve().parents[1] / "data" / "configurations"
SENTINEL_CONFIG = (
    CONFIGURATION_DIR / "sentinel-1c-c-sar-iw-fixed-view-2026-10-30.1.json"
)
AMSR2_REFERENCE = json.loads(
    (REFERENCE_DIR / "amsr2_conical_reference.json").read_text(encoding="utf-8")
)
SENTINEL_REFERENCE = json.loads(
    (REFERENCE_DIR / "sentinel1c_iw_reference.json").read_text(encoding="utf-8")
)
NOW = datetime(2026, 10, 5, 0, 0, tzinfo=timezone.utc)
START = "2026-10-04T07:07:22Z"
END = "2026-10-04T07:37:22Z"


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


def _sat_info(identifier):
    if identifier.strip().lower() == "gcom-w1":
        omm = copy.deepcopy(AMSR2_REFERENCE["orbit"]["omm"])
        return {"norad_id": 38337, "name": "GCOM-W1", "omm": [omm]}

    omm = copy.deepcopy(SENTINEL_REFERENCE["orbit"]["omm"])
    # Align the fixed Sentinel orbit to the AMSR2 fixture window. This is a
    # software-integration orbit fixture, not a mission prediction or validation.
    omm["EPOCH"] = "2026-10-04T07:07:22.400000"
    return {"norad_id": 62261, "name": "SENTINEL-1C", "omm": [omm]}


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    result_store.clear()
    configuration_registry.clear_refresh_state()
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


def _prepared_mixed_study(
    *,
    start=START,
    end=END,
    grid_rows=1,
    grid_columns=1,
    region=(-65.0, 0.0, -55.0, 10.0),
    configurations=None,
    omissions=None,
    assumptions=None,
    satellites="GCOM-W1, SENTINEL-1C",
):
    error, text, draft = _call(
        "begin_access_run",
        {
            "satellite_identifier": satellites,
            "start_time": start,
            "end_time": end,
        },
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": draft["draft_id"],
            "west_lon": region[0],
            "south_lat": region[1],
            "east_lon": region[2],
            "north_lat": region[3],
        },
    )
    assert not error, text
    arguments = {
        "draft_id": draft["draft_id"],
        "grid_rows": grid_rows,
        "grid_columns": grid_columns,
        "configurations": configurations or [
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            },
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    }
    if omissions is not None:
        arguments["omissions"] = omissions
    if assumptions is not None:
        arguments["applicability_assumptions"] = assumptions
    return _call("prepare_mixed_study", arguments)


def test_mixed_preparation_resolves_each_configuration_without_running_events():
    error, text, proposal = _prepared_mixed_study()

    assert not error, text
    assert proposal["status"] == "awaiting_acceptance"
    assert "result_id" not in proposal
    assert proposal["grid"]["cell_count"] == 1
    assert proposal["evaluated_configuration_count"] == 2
    assert [
        item["configuration_id"] for item in proposal["configurations"]
    ] == [
        "amsr2-gcom-w1-conical-product-sector",
        "sentinel-1c-c-sar-iw-fixed-view",
    ]
    assert [item["configuration"]["schema_version"] for item in proposal["configurations"]] == [
        CONICAL_SCHEMA_VERSION,
        POINTED_SCHEMA_VERSION,
    ]
    assert [item["configuration_revision"] for item in proposal["configurations"]] == [
        "2026-10-27.1",
        "2026-10-30.1",
    ]
    assert all(item["configuration"]["evidence"] for item in proposal["configurations"])
    assert all(item["satellite"]["omm_hash"] for item in proposal["configurations"])
    assert [
        item["configuration"]["geometry"]["illumination_requirement"]
        for item in proposal["configurations"]
    ] == ["none", "none"]


def test_mixed_finish_and_fetch_support_combined_and_configuration_scopes():
    error, text, proposal = _prepared_mixed_study()
    assert not error, text

    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["result_kind"] == "mixed_study"
    assert summary["accounting_method"] == "mixed_events_union_v1"
    assert summary["setup_revision"] == proposal["setup_revision"]
    assert summary["completeness_status"] == "complete"
    assert summary["accepted_setup_revision"] == proposal["setup_revision"]
    assert [item["configuration_id"] for item in summary["modeled_configurations"]] == [
        "amsr2-gcom-w1-conical-product-sector",
        "sentinel-1c-c-sar-iw-fixed-view",
    ]
    snapshots = summary["provenance"]["setup_snapshot"]["configurations"]
    assert len(snapshots) == 2
    assert [item["configuration_revision"] for item in snapshots] == [
        "2026-10-27.1",
        "2026-10-30.1",
    ]
    assert all(item["configuration"]["evidence"] for item in snapshots)
    assert all(item["satellite"]["omm_hash"] for item in snapshots)
    assert all(
        all("excerpt" in evidence for evidence in item["configuration"]["evidence"])
        for item in snapshots
    )
    stored = result_store.get_result(summary["result_id"])
    assert "configurations" not in stored
    assert all(
        "configuration" not in item and "registry_selection" not in item
        for item in stored["configuration_results"].values()
    )
    assert all(
        item["configuration"]["evidence"]
        for item in stored["provenance"]["setup_snapshot"]["configurations"]
    )

    fetches = {
        "get_mixed_events": "events",
        "get_mixed_daily": "daily",
        "get_mixed_cells": "cells",
        "get_mixed_revisit": "revisit",
        "get_mixed_event_spacing": "spacing",
    }
    for configuration_id in (
        None,
        "amsr2-gcom-w1-conical-product-sector",
        "sentinel-1c-c-sar-iw-fixed-view",
    ):
        selector = "combined" if configuration_id is None else "configuration"
        for tool_name, result_key in fetches.items():
            arguments = {"result_id": summary["result_id"]}
            if configuration_id is not None:
                arguments["configuration_id"] = configuration_id
            error, text, fetched = _call(tool_name, arguments)
            assert not error, text
            assert fetched["scope"] == selector
            assert fetched["configuration_id"] == configuration_id
            assert "configurations" not in fetched
            assert [
                item["configuration_id"]
                for item in fetched["modeled_configurations"]
            ] == [
                "amsr2-gcom-w1-conical-product-sector",
                "sentinel-1c-c-sar-iw-fixed-view",
            ]
            assert fetched["accounting_method"] in {
                "mixed_events_union_v1",
                "mixed_configuration_events_v1",
            }
            assert fetched["provenance"]["setup_revision"] == proposal["setup_revision"]
            if configuration_id is None:
                assert fetched["warnings"] == summary["warnings"]
            else:
                assert fetched["warnings"]
                assert all(
                    warning.startswith(f"{configuration_id}: ")
                    for warning in fetched["warnings"]
                )
            provenance_bytes = json.dumps(
                fetched["provenance"], separators=(",", ":")
            )
            response_bytes = json.dumps(fetched, separators=(",", ":"))
            assert len(provenance_bytes) < 10_000, (
                f"repeated provenance header is {len(provenance_bytes)} characters"
            )
            # The pass-direction filter adds a small per-fetch record.
            assert len(response_bytes) < 26_000, (
                f"sample fetch response is {len(response_bytes)} characters"
            )
            compact_snapshots = fetched["provenance"]["setup_snapshot"]["configurations"]
            assert len(compact_snapshots) == len(snapshots)
            for compact, full in zip(compact_snapshots, snapshots):
                configuration = full["configuration"]
                canonical = json.dumps(
                    configuration, sort_keys=True, separators=(",", ":"), default=str
                ).encode("utf-8")
                assert compact["configuration_sha256"] == hashlib.sha256(canonical).hexdigest()
                assert compact["configuration_id"] == full["configuration_id"]
                assert compact["configuration_revision"] == full["configuration_revision"]
                assert compact["instrument"] == configuration["instrument"]
                assert compact["source_revision_id"] == configuration["source_revision"]["revision_id"]
                assert compact["source_choices"] == [
                    {
                        key: choice[key]
                        for key in ("conflict_id", "chosen_option_id")
                    }
                    for choice in full["source_choices"]
                ]
                assert all("rationale" in choice for choice in full["source_choices"])
                assert compact["geometry"]["model_family"] == configuration["geometry"]["model_family"]
                assert compact["geometry"]["illumination_requirement"] == configuration["geometry"]["illumination_requirement"]
                assert compact["geometry"]["tatc_mapping"] == configuration["tatc_mapping"]
                assert compact["applicability"] == full["applicability"]
                assert compact["spacecraft"] == full["satellite"]
                assert [
                    (item["evidence_id"], item["url"])
                    for item in compact["source_evidence"]
                ] == [
                    (item["evidence_id"], item["url"])
                    for item in configuration["evidence"]
                ]
            assert "excerpt" not in json.dumps(fetched["provenance"])
            assert fetched["warnings"]
            assert fetched["definitions"]["event"]
            if result_key == "events":
                assert isinstance(fetched["events"], list)
                assert fetched["limit"] == 5
            elif result_key == "daily":
                assert isinstance(fetched["daily"], list)
            elif result_key == "cells":
                assert fetched["geojson"]["type"] == "FeatureCollection"
                assert fetched["geojson"]["metadata"]["setup_revision"] == proposal[
                    "setup_revision"
                ]
                assert "provenance" not in fetched["geojson"]["metadata"]
                assert fetched["limit"] == 2
            elif result_key == "revisit":
                assert "event_spacing_sample_count" in fetched["metrics"]
                assert "event_spacing" not in fetched
                assert "mean_event_spacing_hours" in fetched["metrics"]
            else:
                assert isinstance(fetched["event_spacing"], list)
                assert fetched["limit"] == 5

    oversized_pages = {
        "get_mixed_events": 20,
        "get_mixed_cells": 10,
        "get_mixed_event_spacing": 20,
    }
    for tool_name, max_limit in oversized_pages.items():
        error, text, fetched = _call(
            tool_name, {"result_id": summary["result_id"], "limit": 100}
        )
        assert not error, text
        assert fetched["limit"] == max_limit


def test_known_events_use_exact_epoch_union_and_independent_cell_area(monkeypatch):
    fixture = json.loads(
        (REFERENCE_DIR / "mixed_known_events.json").read_text(encoding="utf-8")
    )
    conical = load_shared_config()
    conical["configuration_id"] = "amsr2-gcom-w1-conical-accounting-copy"
    conical["revision"] = "fixture-1"
    selections = [
        {
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "configuration_revision": "2026-10-27.1",
        },
        {"configuration": conical},
        {
            "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
            "configuration_revision": "2026-10-30.1",
        },
    ]
    error, text, proposal = _prepared_mixed_study(
        start=fixture["window_start_utc"],
        end=fixture["window_end_utc_exclusive"],
        grid_rows=2,
        grid_columns=2,
        configurations=selections,
    )
    assert not error, text
    event_rows = [
        {
            **event,
            "epoch": datetime.fromisoformat(event["epoch"].replace("Z", "+00:00")),
        }
        for event in fixture["events"]
    ]
    for event in event_rows:
        if event["cell_id"] == 0 and event["epoch"].isoformat() == "2026-10-04T23:10:00+00:00":
            if event["configuration_id"] == "amsr2-gcom-w1-conical-product-sector":
                event["envelope_start"] = event["epoch"] - timedelta(minutes=10)
                event["envelope_end"] = event["epoch"] + timedelta(minutes=10)
            else:
                event["envelope_start"] = event["epoch"] - timedelta(minutes=15)
                event["envelope_end"] = event["epoch"] + timedelta(minutes=5)
    duplicate_base_event = next(
        event
        for event in event_rows
        if event["cell_id"] == 0
        and event["epoch"].isoformat() == "2026-10-04T23:10:00+00:00"
        and event["configuration_id"] == "amsr2-gcom-w1-conical-product-sector"
    ).copy()
    duplicate_base_event["envelope_start"] = duplicate_base_event["epoch"] - timedelta(
        minutes=12
    )
    duplicate_base_event["envelope_end"] = duplicate_base_event["epoch"] + timedelta(
        minutes=15
    )
    event_rows.append(duplicate_base_event)
    monkeypatch.setattr(
        conical_study,
        "_collect_tasks",
        lambda _tasks, _workers, _work: event_rows,
    )
    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["summary_counts"]["event_count"] == 5
    assert summary["configuration_summaries"][2]["summary_counts"]["event_count"] == 0

    error, text, combined_events = _call(
        "get_mixed_events", {"result_id": summary["result_id"]}
    )
    assert not error, text
    assert combined_events["total_events"] == 5
    simultaneous = next(
        event
        for event in combined_events["events"]
        if event["cell_id"] == 0 and event["epoch_utc"] == "2026-10-04T23:10:00Z"
    )
    assert simultaneous["contributors"] == [
        "amsr2-gcom-w1-conical-accounting-copy",
        "amsr2-gcom-w1-conical-product-sector",
    ]
    assert simultaneous["envelope_semantics"] == "contributor_hull"
    assert simultaneous["envelope_start_utc"] == "2026-10-04T22:55:00Z"
    assert simultaneous["envelope_end_utc"] == "2026-10-04T23:25:00Z"
    assert simultaneous["envelope_duration_hours"] == pytest.approx(0.5)
    assert len(simultaneous["contributor_configurations"]) == 2
    contributor_envelopes = {
        item["configuration_id"]: item for item in simultaneous["contributor_configurations"]
    }
    assert contributor_envelopes[
        "amsr2-gcom-w1-conical-product-sector"
    ]["envelope_start_utc"] == "2026-10-04T22:58:00Z"
    assert contributor_envelopes[
        "amsr2-gcom-w1-conical-product-sector"
    ]["envelope_end_utc"] == "2026-10-04T23:25:00Z"
    assert contributor_envelopes[
        "amsr2-gcom-w1-conical-accounting-copy"
    ]["envelope_start_utc"] == "2026-10-04T22:55:00Z"
    assert contributor_envelopes[
        "amsr2-gcom-w1-conical-accounting-copy"
    ]["envelope_end_utc"] == "2026-10-04T23:15:00Z"
    assert combined_events["metrics"]["envelope_period_count"] == 7
    assert "hull" in combined_events["definitions"]["envelope"].lower()
    assert "not one tat-c field-of-regard period" in combined_events["definitions"]["envelope"].lower()
    assert len(
        [event for event in combined_events["events"] if event["cell_id"] == 0]
    ) == 2
    error, text, configuration_events = _call(
        "get_mixed_events",
        {
            "result_id": summary["result_id"],
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "limit": 20,
        },
    )
    assert not error, text
    retained = next(
        event
        for event in configuration_events["events"]
        if event["cell_id"] == 0 and event["epoch_utc"] == "2026-10-04T23:10:00Z"
    )
    assert retained["envelope_start_utc"] == "2026-10-04T22:58:00Z"
    assert retained["envelope_end_utc"] == "2026-10-04T23:25:00Z"

    error, text, daily = _call("get_mixed_daily", {"result_id": summary["result_id"]})
    assert not error, text
    assert [row["utc_date"] for row in daily["daily"]] == ["2026-10-04", "2026-10-05"]
    assert [row["envelope_period_count"] for row in daily["daily"]] == [4, 3]
    assert daily["daily"][0]["observed_cell_ids"] == [0, 1]
    assert daily["daily"][1]["observed_cell_ids"] == [1, 2]
    geod = Geod(ellps="WGS84")

    def area(west, south, east, north):
        area_m2, _ = geod.polygon_area_perimeter(
            [west, east, east, west], [south, south, north, north]
        )
        return abs(area_m2) / 1_000_000

    expected_first_day = round(
        area(-65.0, 0.0, -60.0, 5.0) + area(-60.0, 0.0, -55.0, 5.0), 3
    )
    expected_second_day = round(
        area(-60.0, 0.0, -55.0, 5.0) + area(-65.0, 5.0, -60.0, 10.0), 3
    )
    assert abs(daily["daily"][0]["observed_area_km2"] - expected_first_day) <= 0.001
    assert abs(daily["daily"][1]["observed_area_km2"] - expected_second_day) <= 0.001
    error, text, one_configuration_daily = _call(
        "get_mixed_daily",
        {
            "result_id": summary["result_id"],
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
        },
    )
    assert not error, text
    assert [row["observed_area_km2"] for row in one_configuration_daily["daily"]] == [
        row["observed_area_km2"] for row in daily["daily"]
    ]

    error, text, cells = _call(
        "get_mixed_cells", {"result_id": summary["result_id"], "limit": 4}
    )
    assert not error, text
    by_id = {
        item["properties"]["id"]: item["properties"]
        for item in cells["geojson"]["features"]
    }
    assert by_id[0]["event_count"] == 2
    assert by_id[0]["mean_event_spacing_hours"] == pytest.approx(0.000139)
    assert by_id[1]["event_count"] == 2
    assert by_id[1]["mean_event_spacing_hours"] == pytest.approx(0.000278)
    assert by_id[3]["event_count"] == 0
    assert by_id[3]["mean_event_spacing_hours"] is None
    assert by_id[3]["status"] == "gap"
    assert [row["event_count"] for row in daily["daily"]] == [3, 2]
    error, text, spacing = _call(
        "get_mixed_event_spacing", {"result_id": summary["result_id"]}
    )
    assert not error, text
    spacing_by_id = {row["cell_id"]: row for row in spacing["event_spacing"]}
    assert spacing_by_id[0]["event_spacing_hours"] == pytest.approx([0.000139])
    assert spacing_by_id[3]["spacing_status"] == "null_fewer_than_two_distinct_events"

    error, text, zero_events = _call(
        "get_mixed_events",
        {
            "result_id": summary["result_id"],
            "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
        },
    )
    assert not error, text
    assert zero_events["total_events"] == 0
    assert zero_events["metrics"]["mean_event_spacing_hours"] is None


def test_daylight_assumption_is_applied_per_configuration_on_shared_spacecraft():
    daylight = load_shared_config()
    daylight["configuration_id"] = "amsr2-gcom-w1-daylight-study-assumption"
    daylight["revision"] = "fixture-daylight-1"
    daylight["geometry"]["illumination_requirement"] = "target_sunlit"
    daylight["geometry"]["illumination_requirement_basis"] = "study_assumption"
    daylight_note = (
        "A daylight sensitivity filter selected for this study only; the source "
        "does not establish a daylight-only AMSR2 requirement."
    )
    daylight["geometry"]["illumination_requirement_note"] = daylight_note
    for claim in daylight["source_claims"]:
        claim["supports"] = [
            field
            for field in claim["supports"]
            if field != "geometry.illumination_requirement"
        ]
    daylight["interpretation"]["limitations"].append(daylight_note)
    selections = [
        {
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "configuration_revision": "2026-10-27.1",
        },
        {"configuration": daylight},
        {
            "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
            "configuration_revision": "2026-10-30.1",
        },
    ]
    error, text, proposal = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-05T00:00:00Z",
        grid_rows=2,
        grid_columns=2,
        region=(-65.0, 0.0, -55.0, 10.0),
        configurations=selections,
    )
    assert not error, text
    base, filtered = proposal["configurations"][:2]
    assert base["spacecraft"]["norad_id"] == filtered["spacecraft"]["norad_id"]
    assert base["configuration"]["geometry"]["illumination_requirement"] == "none"
    assert filtered["configuration"]["geometry"]["illumination_requirement"] == "target_sunlit"
    assert filtered["configuration"]["geometry"]["illumination_requirement_basis"] == "study_assumption"
    assert filtered["configuration"]["tatc_mapping"]["req_target_sunlit"] is True
    daylight_evidence = filtered["configuration"]["evidence"]
    assert any(
        item["evidence_id"] == "jaxa-amsr2-passive-microwave" and item["excerpt"]
        for item in daylight_evidence
    )
    assert not any(
        "geometry.illumination_requirement" in item["supports"]
        for item in daylight_evidence
    )
    assert any("not a source-established scientific requirement" in warning for warning in filtered["warnings"])

    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    configuration_counts = {
        item["configuration_id"]: item["summary_counts"]["event_count"]
        for item in summary["configuration_summaries"]
    }
    base_events = configuration_counts["amsr2-gcom-w1-conical-product-sector"]
    daylight_events = configuration_counts[
        "amsr2-gcom-w1-daylight-study-assumption"
    ]
    radar_events = configuration_counts["sentinel-1c-c-sar-iw-fixed-view"]
    combined_events = summary["summary_counts"]["event_count"]
    assert base_events == 5
    assert 0 < daylight_events <= base_events
    assert radar_events == 1
    assert 0 < combined_events < sum(configuration_counts.values())
    assert any("not a source-established scientific requirement" in warning for warning in summary["warnings"])

    error, text, combined = _call(
        "get_mixed_events", {"result_id": summary["result_id"], "limit": 20}
    )
    assert not error, text
    assert combined["total_events"] == combined_events
    assert any(len(event["contributor_configurations"]) > 1 for event in combined["events"])
    error, text, radar = _call(
        "get_mixed_events",
        {
            "result_id": summary["result_id"],
            "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
        },
    )
    assert not error, text
    assert radar["total_events"] == radar_events > 0


def test_mixed_daylight_study_assumption_rejects_source_support_claim():
    daylight = load_shared_config()
    daylight["configuration_id"] = "amsr2-daylight-contradictory-evidence"
    daylight["revision"] = "fixture-contradictory-1"
    daylight["geometry"]["illumination_requirement"] = "target_sunlit"
    daylight["geometry"]["illumination_requirement_basis"] = "study_assumption"
    daylight["geometry"]["illumination_requirement_note"] = "Study sensitivity only."

    error, text, _ = _prepared_mixed_study(
        configurations=[{"configuration": daylight}]
    )
    assert error
    assert "study assumption cannot be source-supported" in text


def test_mixed_preparation_rejects_duplicate_and_unknown_registry_selections():
    duplicate = {
        "configuration_id": "amsr2-gcom-w1-conical-product-sector",
        "configuration_revision": "2026-10-27.1",
    }
    error, text, _ = _prepared_mixed_study(configurations=[duplicate, duplicate])
    assert error
    assert "selected more than once" in text

    error, text, _ = _prepared_mixed_study(
        configurations=[
            {"configuration_id": "not-a-reviewed-configuration", "configuration_revision": "1"}
        ]
    )
    assert error
    assert "no configuration revision" in text.lower()
    assert "not-a-reviewed-configuration" in text

    amsr2 = load_shared_config()
    changed_revision = copy.deepcopy(amsr2)
    changed_revision["revision"] = "fixture-other-revision"
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {"configuration": amsr2},
            {"configuration": changed_revision},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ]
    )
    assert error
    assert "inconsistent revisions or instrument identity" in text

    error, text, _ = _prepared_mixed_study(
        configurations=[{"configuration": {"schema_version": "unsupported-v9"}}]
    )
    assert error
    assert "unsupported mixed configuration schema_version" in text.lower()


def test_mixed_preparation_rejects_spacecraft_identity_mismatch():
    amsr2 = load_shared_config()
    amsr2["configuration_id"] = "amsr2-wrong-spacecraft-fixture"
    amsr2["revision"] = "fixture-identity-1"
    amsr2["spacecraft"]["norad_id"] = 62261
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {"configuration": amsr2},
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            },
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ]
    )
    assert error
    assert "but staged norad 62261 resolves" in text.lower()


def test_mixed_preparation_accepts_claim_form_study_configurations():
    conical = load_shared_config()
    conical["configuration_id"] = "amsr2-gcom-w1-conical-claim-study"
    conical["revision"] = "fixture-claim-1"
    sentinel = json.loads(SENTINEL_CONFIG.read_text(encoding="utf-8"))
    sentinel["configuration_id"] = "sentinel-1c-c-sar-iw-claim-study"
    sentinel["revision"] = "fixture-claim-1"

    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {"configuration": conical},
            {"configuration": sentinel},
        ]
    )

    assert not error, text
    assert proposal["status"] == "awaiting_acceptance"
    assert [item["configuration_revision"] for item in proposal["configurations"]] == [
        "fixture-claim-1",
        "fixture-claim-1",
    ]
    assert all(
        item["configuration"]["evidence"] for item in proposal["configurations"]
    )


def test_mixed_preparation_rejects_a_preexisting_single_configuration_proposal():
    error, text, draft = _call(
        "begin_access_run",
        {
            "satellite_identifier": "GCOM-W1",
            "start_time": START,
            "end_time": END,
        },
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": draft["draft_id"],
            "west_lon": -65.0,
            "south_lat": 0.0,
            "east_lon": -55.0,
            "north_lat": 10.0,
        },
    )
    assert not error, text
    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "configuration_revision": "2026-10-27.1",
        },
    )
    assert not error, text
    error, text, _ = _call(
        "prepare_mixed_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configurations": [
                {
                    "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                    "configuration_revision": "2026-10-27.1",
                }
            ],
        },
    )
    assert error
    assert "single-configuration conical proposal" in text.lower()


def test_mixed_workload_limits_are_rejected_before_tatc_resolution(monkeypatch):
    def unexpected_tatc_resolution(*args, **kwargs):
        raise AssertionError("TAT-C configuration resolution must not run")

    monkeypatch.setattr(
        conical_study, "resolved_snapshot", unexpected_tatc_resolution
    )
    error, text, _ = _prepared_mixed_study(grid_rows=13, grid_columns=12)
    assert error
    assert "between 1 and 12" in text

    amsr2 = load_shared_config()
    amsr2["configuration_id"] = "amsr2-gcom-w1-conical-product-sector-study-copy"
    amsr2["revision"] = "fixture-study-copy-1"
    error, text, _ = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-08T00:00:00Z",
        grid_rows=5,
        grid_columns=5,
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            },
            {"configuration": amsr2},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert error
    assert "25 cells x 3 configurations = 75" in text

    error, text, _ = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-08T00:00:00Z",
        grid_rows=7,
        grid_columns=6,
    )
    assert error
    assert "at most 36 cells" in text

    selection = {
        "configuration_id": "amsr2-gcom-w1-conical-product-sector",
        "configuration_revision": "2026-10-27.1",
    }
    error, text, _ = _prepared_mixed_study(configurations=[selection] * 7)
    assert error
    assert "at most 6 instrument configurations" in text.lower()


def test_mixed_long_window_warning_survives_execution_and_fetch(monkeypatch):
    from src import conical_tatc, pointed_tatc
    import pandas as pd

    monkeypatch.setattr(conical_tatc, "collect_observations", lambda *a, **kw: pd.DataFrame())
    monkeypatch.setattr(pointed_tatc, "collect_observations", lambda *a, **kw: pd.DataFrame())
    error, text, proposal = _prepared_mixed_study(end="2026-10-24T07:37:22Z")
    assert not error, text
    assert any("only aggregate statistics" in item for item in proposal["limits"])
    summary = conical_study.finish_mixed_study(
        proposal["draft_id"], proposal["setup_revision"], True, _max_workers=1
    )
    assert any("only aggregate statistics" in item for item in summary["limits"])
    error, text, daily = _call("get_mixed_daily", {"result_id": summary["result_id"]})
    assert not error, text
    assert any("only aggregate statistics" in item for item in daily["limits"])


def test_mixed_failure_identifies_configuration_and_revision(monkeypatch):
    from src import conical_tatc

    def fail(*args, **kwargs):
        raise RuntimeError("upstream fixture failure")

    saved = []
    monkeypatch.setattr(conical_tatc, "collect_observations", fail)
    monkeypatch.setattr(
        conical_study, "_save_result", lambda payload: saved.append(payload)
    )
    error, text, proposal = _prepared_mixed_study()
    assert not error, text
    error, text, _ = _call(
        "finish_mixed_study",
        {"draft_id": proposal["draft_id"], "accepted_setup_revision": proposal["setup_revision"], "accept_setup": True},
    )
    assert error
    assert "amsr2-gcom-w1-conical-product-sector" in text
    assert "2026-10-27.1" in text
    assert "upstream fixture failure" in text
    assert "No result was saved" in text
    assert "new acceptance" in text
    assert saved == []


def test_mixed_preparation_accepts_the_short_window_144_cell_limit():
    error, text, proposal = _prepared_mixed_study(grid_rows=12, grid_columns=12)
    assert not error, text
    assert proposal["grid"]["cell_count"] == 144
    assert proposal["status"] == "awaiting_acceptance"


def test_mixed_preparation_requires_full_window_applicability():
    amsr2 = load_shared_config()
    amsr2["configuration_id"] = "amsr2-gcom-w1-limited-applicability"
    amsr2["revision"] = "fixture-applicability-1"
    amsr2["applicability"]["end_utc_exclusive"] = "2026-10-04T07:20:00Z"
    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {"configuration": amsr2},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["unresolved_dates"][0]["configuration_id"] == (
        "amsr2-gcom-w1-limited-applicability"
    )
    assert proposal["unresolved_dates"][0]["start_utc"] == "2026-10-04T07:20:00Z"


def test_mixed_and_single_configuration_workflows_cannot_share_a_draft():
    error, text, proposal = _prepared_mixed_study()
    assert not error, text

    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": proposal["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "configuration_revision": "2026-10-27.1",
        },
    )
    assert error
    assert "mixed proposal" in text.lower()

    error, text, _ = _call(
        "finish_conical_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert error
    assert "mixed proposal" in text.lower()

    error, text, _ = _call(
        "finish_access_run",
        {
            "draft_id": proposal["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "field_of_regard_deg": 1,
            "geometry_reference": "test only",
            "geometry_assessment": {
                "status": "supported",
                "source_text": "test only",
                "explanation": "test only",
            },
        },
    )
    assert error
    assert "mixed finish tool" in text.lower()


OMITTED_NISAR = {
    "instrument": "NISAR",
    "spacecraft": "NISAR",
    "mode": "L-band SAR",
    "status": "omitted",
    "reason_code": "unsupported_instrument",
    "reason": "No reviewed conical or pointed configuration covers NISAR in this increment.",
    "evidence": [
        {
            "authority": "NASA",
            "title": "NISAR instrument overview",
            "url": "https://example.test/nisar",
            "excerpt": "NISAR uses a swept L-band array.",
        }
    ],
}


def _finish_partial(proposal, accepted_omissions, revision=None):
    arguments = {
        "draft_id": proposal["draft_id"],
        "accepted_setup_revision": revision or proposal["setup_revision"],
        "accept_setup": True,
    }
    if accepted_omissions is not None:
        arguments["accepted_omissions"] = accepted_omissions
    return _call("finish_mixed_study", arguments)


def test_partial_proposal_requires_exact_omission_acceptance_and_reports_unknown_access():
    error, text, proposal = _prepared_mixed_study(omissions=[OMITTED_NISAR])
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["requested_configuration_count"] == 3
    assert proposal["modeled_configuration_count"] == 2
    assert proposal["omitted_configuration_count"] == 1
    assert proposal["awaiting_clarification_count"] == 0
    omitted = proposal["omitted_configurations"]
    assert len(omitted) == 1
    entry = omitted[0]
    assert entry["instrument"] == "NISAR"
    assert entry["status"] == "omitted"
    assert entry["access_status"] == "unknown"
    assert entry["reason_code"] == "unsupported_instrument"
    assert entry["evidence"][0]["url"] == "https://example.test/nisar"
    omission_id = entry["omission_id"]
    assert proposal["acceptance"]["accepted_omissions"] == [omission_id]
    assert any("NISAR" in warning and "unknown" in warning for warning in proposal["warnings"])

    error, text, _ = _finish_partial(proposal, None)
    assert error
    assert omission_id in text
    assert "accepted_omissions" in text
    assert "No calculation was run" in text

    error, text, _ = _finish_partial(proposal, ["omission:wrong"])
    assert error
    assert "does not match" in text

    error, text, summary = _finish_partial(proposal, [omission_id])
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert [item["configuration_id"] for item in summary["modeled_configurations"]] == [
        "amsr2-gcom-w1-conical-product-sector",
        "sentinel-1c-c-sar-iw-fixed-view",
    ]
    assert [item["omission_id"] for item in summary["omitted_configurations"]] == [
        omission_id
    ]
    assert summary["omitted_configurations"][0]["access_status"] == "unknown"
    assert summary["summary_counts"]["requested_configuration_count"] == 3
    assert summary["summary_counts"]["modeled_configuration_count"] == 2
    assert summary["summary_counts"]["omitted_configuration_count"] == 1
    assert summary["definitions"]["omitted_access"]
    assert any("NISAR" in warning for warning in summary["warnings"])
    assert summary["provenance"]["setup_snapshot"]["omissions"][0][
        "omission_id"
    ] == omission_id

    for scope in (None, "amsr2-gcom-w1-conical-product-sector"):
        for tool_name in (
            "get_mixed_events",
            "get_mixed_daily",
            "get_mixed_cells",
            "get_mixed_revisit",
            "get_mixed_event_spacing",
        ):
            arguments = {"result_id": summary["result_id"]}
            if scope is not None:
                arguments["configuration_id"] = scope
            error, text, fetched = _call(tool_name, arguments)
            assert not error, text
            assert fetched["completeness_status"] == "partial"
            if scope is None:
                assert fetched["summary_counts"]["omitted_configuration_count"] == 1
                assert fetched["summary_counts"]["requested_configuration_count"] == 3
            assert [item["omission_id"] for item in fetched["omitted_configurations"]] == [
                omission_id
            ]
            assert fetched["omitted_configurations"][0]["access_status"] == "unknown"
            assert (
                fetched["omitted_configurations"][0]["evidence"][0]["url"]
                == "https://example.test/nisar"
            )
            assert fetched["definitions"]["omitted_access"]

    error, text, _ = _call(
        "get_mixed_events",
        {"result_id": summary["result_id"], "configuration_id": omission_id},
    )
    assert error
    assert "omitted" in text
    assert "unknown" in text


def test_partial_combined_totals_match_the_modeled_subset():
    window = {
        "start": "2026-10-04T05:30:00Z",
        "end": "2026-10-04T11:30:00Z",
        "grid_rows": 2,
        "grid_columns": 2,
    }
    amsr2 = {
        "configuration_id": "amsr2-gcom-w1-conical-product-sector",
        "configuration_revision": "2026-10-27.1",
    }
    s1c = {
        "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
        "configuration_revision": "2026-10-30.1",
    }

    error, text, complete_proposal = _prepared_mixed_study(
        configurations=[amsr2, s1c],
        **window,
    )
    assert not error, text
    error, text, complete = _call(
        "finish_mixed_study",
        {
            "draft_id": complete_proposal["draft_id"],
            "accepted_setup_revision": complete_proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text

    error, text, amsr2_proposal = _prepared_mixed_study(
        satellites="GCOM-W1",
        configurations=[amsr2],
        **window,
    )
    assert not error, text
    error, text, amsr2_only = _call(
        "finish_mixed_study",
        {
            "draft_id": amsr2_proposal["draft_id"],
            "accepted_setup_revision": amsr2_proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text

    error, text, partial_proposal = _prepared_mixed_study(
        configurations=[amsr2],
        omissions=[
            {
                "instrument": "C-SAR",
                "spacecraft": "SENTINEL-1C",
                "mode": "IW",
                "status": "omitted",
                "reason_code": "missing_evidence",
                "reason": "The Sentinel-1C IW configuration is omitted from this comparison.",
            }
        ],
        **window,
    )
    assert not error, text
    assert partial_proposal["completeness_status"] == "partial"
    assert [
        item["configuration_id"] for item in partial_proposal["configurations"]
    ] == ["amsr2-gcom-w1-conical-product-sector"]
    omission_id = partial_proposal["omitted_configurations"][0]["omission_id"]
    error, text, partial = _finish_partial(partial_proposal, [omission_id])
    assert not error, text

    assert complete["summary_counts"]["event_count"] > partial["summary_counts"]["event_count"]
    assert partial["summary_counts"]["event_count"] > 0
    for key in ("event_count", "observed_cell_count", "gap_days"):
        assert (
            partial["summary_counts"][key] == amsr2_only["summary_counts"][key]
        ), (key, partial["summary_counts"][key], amsr2_only["summary_counts"][key])
    assert partial["total_roi_area_km2"] == amsr2_only["total_roi_area_km2"]
    assert partial["metrics"] == amsr2_only["metrics"]
    for summary in (complete, partial, amsr2_only):
        error, text, daily = _call(
            "get_mixed_daily", {"result_id": summary["result_id"]}
        )
        assert not error, text
        summary["_daily"] = daily["daily"]
    assert partial["_daily"] == amsr2_only["_daily"]
    assert sum(row["event_count"] for row in complete["_daily"]) > sum(
        row["event_count"] for row in partial["_daily"]
    )


def test_zero_event_modeled_configuration_is_not_an_omission(monkeypatch):
    monkeypatch.setattr(conical_study, "_collect_tasks", lambda _tasks, _workers, _work: [])
    error, text, proposal = _prepared_mixed_study(omissions=[OMITTED_NISAR])
    assert not error, text
    omission_id = proposal["omitted_configurations"][0]["omission_id"]
    error, text, summary = _finish_partial(proposal, [omission_id])
    assert not error, text

    assert summary["completeness_status"] == "partial"
    assert summary["summary_counts"]["zero_event_configuration_count"] == 2
    assert summary["summary_counts"]["event_count"] == 0
    assert all(
        item["access_status"] == "modeled" and item["event_count"] == 0
        for item in summary["modeled_configurations"]
    )
    assert summary["omitted_configurations"][0]["access_status"] == "unknown"
    assert "summary_counts" not in summary["omitted_configurations"][0]
    assert "event_count" not in summary["omitted_configurations"][0]
    error, text, daily = _call("get_mixed_daily", {"result_id": summary["result_id"]})
    assert not error, text
    assert all(row["event_count"] == 0 for row in daily["daily"])
    assert daily["definitions"]["omitted_access"]
    assert summary["definitions"]["omitted_access"]


def test_all_unresolved_request_is_rejected_without_a_proposal():
    error, text, draft = _call(
        "begin_access_run",
        {"satellite_identifier": "GCOM-W1", "start_time": START, "end_time": END},
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": draft["draft_id"],
            "west_lon": -65.0,
            "south_lat": 0.0,
            "east_lon": -55.0,
            "north_lat": 10.0,
        },
    )
    assert not error, text
    error, text, proposal = _call(
        "prepare_mixed_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configurations": [],
            "omissions": [OMITTED_NISAR],
        },
    )
    assert error
    assert "at least one calculable configuration" in text
    assert "zero-coverage" in text
    assert proposal is None


def test_awaiting_clarification_blocks_finish_then_becomes_an_accepted_omission():
    awaiting = {
        **OMITTED_NISAR,
        "status": "awaiting_clarification",
        "reason_code": "unresolved_source_conflict",
        "reason": "Two sources disagree about the swath and neither has been chosen.",
        "question": "Should the study use the 240 km or 350 km NISAR swath?",
    }
    awaiting.pop("evidence", None)
    error, text, proposal = _prepared_mixed_study(omissions=[awaiting])
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["omitted_configuration_count"] == 0
    assert proposal["awaiting_clarification_count"] == 1
    assert proposal["awaiting_clarification"][0]["question"] in proposal["warnings"][-2]
    old_revision = proposal["setup_revision"]

    error, text, _ = _finish_partial(proposal, [])
    assert error
    assert "awaiting clarification" in text
    assert "240 km or 350 km" in text
    assert "No calculation was run" in text

    error, text, resolved = _call(
        "prepare_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configurations": [
                {
                    "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                    "configuration_revision": "2026-10-27.1",
                },
                {
                    "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                    "configuration_revision": "2026-10-30.1",
                },
            ],
            "omissions": [OMITTED_NISAR],
        },
    )
    assert not error, text
    assert resolved["setup_revision"] != old_revision
    omission_id = resolved["omitted_configurations"][0]["omission_id"]

    error, text, _ = _finish_partial(resolved, [omission_id], revision=old_revision)
    assert error
    assert "does not match" in text

    error, text, summary = _finish_partial(resolved, [omission_id])
    assert not error, text
    assert summary["completeness_status"] == "partial"


def test_staged_spacecraft_with_only_an_omission_is_allowed():
    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
        omissions=[
            {
                "instrument": "C-SAR",
                "spacecraft": "SENTINEL-1C",
                "mode": "IW",
                "status": "omitted",
                "reason_code": "missing_evidence",
                "reason": "The only review candidate still lacks a source for its IW view angles.",
            }
        ],
    )
    assert not error, text
    assert proposal["evaluated_configuration_count"] == 1
    assert proposal["spacecraft_count"] == 2
    omission_id = proposal["omitted_configurations"][0]["omission_id"]
    error, text, summary = _finish_partial(proposal, [omission_id])
    assert not error, text
    assert [item["configuration_id"] for item in summary["modeled_configurations"]] == [
        "amsr2-gcom-w1-conical-product-sector"
    ]
    assert summary["omitted_configurations"][0]["spacecraft"] == "SENTINEL-1C"


def test_partial_omission_requires_a_staged_spacecraft_to_be_covered():
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
        omissions=[OMITTED_NISAR],
    )
    assert error
    assert "without a selected configuration or recorded omission" in text
    assert "62261" in text


def test_omission_entries_are_validated_and_cannot_repeat_a_modeled_configuration():
    error, text, _ = _prepared_mixed_study(
        omissions=[{**OMITTED_NISAR, "reason_code": "not-a-code"}]
    )
    assert error
    assert "reason_code" in text

    error, text, _ = _prepared_mixed_study(
        omissions=[
            {
                "instrument": "SeaWiFS",
                "spacecraft": "OrbView-2",
                "status": "awaiting_clarification",
                "reason_code": "unresolved_source_conflict",
                "reason": "Two sources disagree.",
            }
        ]
    )
    assert error
    assert "question" in text

    error, text, _ = _prepared_mixed_study(
        omissions=[
            {
                "instrument": "AMSR2",
                "spacecraft": "GCOM-W1",
                "status": "omitted",
                "reason_code": "unsupported_mode",
                "reason": "Duplicate of the modeled configuration.",
            }
        ]
    )
    assert error
    assert "both a modeled configuration and an omission" in text


def test_staged_norad_id_is_the_authoritative_omission_identity():
    error, text, _ = _prepared_mixed_study(
        omissions=[
            {
                "instrument": "AMSR-E",
                "spacecraft": "GCOM-W1",
                "norad_id": 62261,
                "status": "omitted",
                "reason_code": "unsupported_instrument",
                "reason": "No reviewed configuration exists.",
            }
        ]
    )
    assert error
    assert "resolves to NORAD 38337" in text
    assert "norad_id is 62261" in text

    error, text, proposal = _prepared_mixed_study(
        omissions=[
            {
                "instrument": "AMSR-E",
                "spacecraft": "SENTINEL 1C",
                "norad_id": 62261,
                "status": "omitted",
                "reason_code": "unsupported_instrument",
                "reason": "No reviewed configuration exists.",
            }
        ]
    )
    assert not error, text
    assert proposal["omitted_configurations"][0]["norad_id"] == 62261

    error, text, _ = _prepared_mixed_study(
        omissions=[
            {
                "instrument": "AMSR-E",
                "spacecraft": "GCOM-W1",
                "norad_id": 99999,
                "status": "omitted",
                "reason_code": "unsupported_instrument",
                "reason": "No reviewed configuration exists.",
            }
        ]
    )
    assert error
    assert "names NORAD 99999" in text
    assert "GCOM-W1" in text


def test_omission_names_must_match_a_staged_spacecraft_exactly():
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
        omissions=[
            {
                "instrument": "OLCI",
                "spacecraft": "Sentinel-1",
                "status": "omitted",
                "reason_code": "unsupported_instrument",
                "reason": "No reviewed configuration exists.",
            }
        ],
    )
    assert error
    assert "without a selected configuration or recorded omission" in text
    assert "62261" in text


def test_omission_identity_accepts_real_celestraknames(monkeypatch):
    original = _sat_info

    def display_names(identifier):
        info = copy.deepcopy(original(identifier))
        if int(info["norad_id"]) == 38337:
            info["name"] = "GCOM-W1 (SHIZUKU)"
        return info

    monkeypatch.setattr(
        generic_coverage.celestrak_client, "get_satellite_info", display_names
    )
    s1c = {
        "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
        "configuration_revision": "2026-10-30.1",
    }
    base_omission = {
        "instrument": "AMSR2",
        "spacecraft": "GCOM-W1",
        "status": "omitted",
        "reason_code": "other",
        "reason": "The researcher excluded AMSR2 from this study.",
    }
    error, text, proposal = _prepared_mixed_study(
        configurations=[s1c], omissions=[base_omission]
    )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["omitted_configurations"][0]["instrument"] == "AMSR2"

    error, text, proposal = _prepared_mixed_study(
        configurations=[s1c],
        omissions=[{**base_omission, "spacecraft": "SHIZUKU", "norad_id": 38337}],
    )
    assert not error, text
    assert proposal["omitted_configurations"][0]["norad_id"] == 38337

    error, text, _ = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            },
            s1c,
        ],
        omissions=[{**base_omission, "norad_id": 99999}],
    )
    assert error
    assert "both a modeled configuration and an omission" in text


def test_omission_duplicate_is_rechecked_after_staged_name_resolution(monkeypatch):
    original = _sat_info

    def display_names(identifier):
        info = copy.deepcopy(original(identifier))
        if int(info["norad_id"]) == 38337:
            info["name"] = "GCOM-W1 (SHIZUKU)"
        return info

    monkeypatch.setattr(
        generic_coverage.celestrak_client, "get_satellite_info", display_names
    )
    inline = load_shared_config()
    inline["spacecraft"]["aliases"] = ["GCOM-W"]
    error, text, _ = _prepared_mixed_study(
        satellites="GCOM-W1",
        configurations=[{"configuration": inline}],
        omissions=[
            {
                "instrument": "AMSR2",
                "spacecraft": "SHIZUKU",
                "status": "omitted",
                "reason_code": "other",
                "reason": "This duplicates the modeled AMSR2 configuration.",
            }
        ],
    )
    assert error
    assert "both a modeled configuration and an omission" in text


def test_omissions_cannot_repeat_after_spacecraft_resolution(monkeypatch):
    original = _sat_info

    def display_names(identifier):
        info = copy.deepcopy(original(identifier))
        if int(info["norad_id"]) == 38337:
            info["name"] = "GCOM-W1 (SHIZUKU)"
        return info

    monkeypatch.setattr(
        generic_coverage.celestrak_client, "get_satellite_info", display_names
    )
    omission = {
        "instrument": "AMSR2",
        "status": "omitted",
        "reason_code": "other",
        "reason": "The researcher excluded AMSR2 from this study.",
    }
    for second in (
        {**omission, "spacecraft": "SHIZUKU"},
        {**omission, "spacecraft": "Shizuku-sat", "norad_id": 38337},
    ):
        error, text, _ = _prepared_mixed_study(
            configurations=[
                {
                    "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                    "configuration_revision": "2026-10-30.1",
                }
            ],
            omissions=[{**omission, "spacecraft": "GCOM-W1"}, second],
        )
        assert error
        assert "repeats the requested instrument" in text


def test_omission_entries_cannot_repeat():
    error, text, _ = _prepared_mixed_study(
        omissions=[OMITTED_NISAR, copy.deepcopy(OMITTED_NISAR)]
    )
    assert error
    assert "repeats the requested instrument" in text


def test_fetch_scope_uses_omission_id_or_instrument_not_shared_spacecraft():
    error, text, proposal = _prepared_mixed_study(
        satellites="GCOM-W1",
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
        omissions=[
            {
                "instrument": "SGLI",
                "spacecraft": "GCOM-W1",
                "status": "omitted",
                "reason_code": "unsupported_instrument",
                "reason": "No reviewed SGLI configuration exists in this increment.",
            }
        ],
    )
    assert not error, text
    omission_id = proposal["omitted_configurations"][0]["omission_id"]
    error, text, summary = _finish_partial(proposal, [omission_id])
    assert not error, text

    error, text, _ = _call(
        "get_mixed_events",
        {"result_id": summary["result_id"], "configuration_id": "GCOM-W1"},
    )
    assert error
    assert "was omitted" not in text
    assert "not in this result" in text

    error, text, _ = _call(
        "get_mixed_events",
        {"result_id": summary["result_id"], "configuration_id": "SGLI"},
    )
    assert error
    assert "was omitted" in text
    assert "access is unknown" in text


def test_result_assembly_failure_says_the_setup_can_be_retried(monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("snapshot serialization failure")

    monkeypatch.setattr(conical_study, "_mixed_result_payload", fail)
    error, text, proposal = _prepared_mixed_study()
    assert not error, text
    error, text, _ = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert error
    assert "result assembly failed" in text
    assert "No result was saved" in text
    assert "retry the same finish call" in text


def test_unsupported_mode_omission_runs_as_a_partial_study():
    omission = {
        "instrument": "C-SAR",
        "spacecraft": "SENTINEL-1C",
        "mode": "strip-map",
        "status": "omitted",
        "reason_code": "unsupported_mode",
        "reason": "Only the IW mode has a reviewed configuration in this increment.",
    }
    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
        omissions=[omission],
    )
    assert not error, text
    assert proposal["omitted_configurations"][0]["reason_code"] == "unsupported_mode"
    omission_id = proposal["omitted_configurations"][0]["omission_id"]
    error, text, summary = _finish_partial(proposal, [omission_id])
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert summary["omitted_configurations"][0]["reason_code"] == "unsupported_mode"


def test_real_calculation_can_report_a_modeled_zero():
    error, text, proposal = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-04T00:30:00Z",
        satellites="GCOM-W1",
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
            }
        ],
    )
    assert not error, text
    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "complete"
    assert summary["summary_counts"]["event_count"] == 0
    assert summary["summary_counts"]["zero_event_configuration_count"] == 1
    assert summary["modeled_configurations"][0]["access_status"] == "modeled"
    assert summary["omitted_configurations"] == []


def test_partial_failure_after_acceptance_requires_a_new_scope(monkeypatch):
    from src import conical_tatc

    original = conical_tatc.collect_observations

    def fail_once(*args, **kwargs):
        conical_tatc.collect_observations = original
        raise RuntimeError("fixture failure")

    saved = []
    monkeypatch.setattr(conical_tatc, "collect_observations", fail_once)
    monkeypatch.setattr(
        conical_study, "_save_result", lambda payload: saved.append(payload)
    )
    error, text, proposal = _prepared_mixed_study(omissions=[OMITTED_NISAR])
    assert not error, text
    omission_id = proposal["omitted_configurations"][0]["omission_id"]
    error, text, _ = _finish_partial(proposal, [omission_id])
    assert error
    assert "amsr2-gcom-w1-conical-product-sector" in text
    assert "fixture failure" in text
    assert "No result was saved" in text
    assert saved == []

    error, text, replacement = _prepared_mixed_study(
        configurations=[
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            }
        ],
        omissions=[
            {
                "instrument": "AMSR2",
                "spacecraft": "GCOM-W1",
                "status": "omitted",
                "reason_code": "other",
                "reason": "The accepted AMSR2 calculation failed and was dropped.",
            },
            OMITTED_NISAR,
        ],
    )
    assert not error, text
    accepted = [item["omission_id"] for item in replacement["omitted_configurations"]]
    error, text, summary = _finish_partial(replacement, accepted)
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert [item["configuration_id"] for item in summary["modeled_configurations"]] == [
        "sentinel-1c-c-sar-iw-fixed-view"
    ]
    assert len(saved) == 1


def _limited_amsr2(end_utc):
    configuration = load_shared_config()
    configuration["configuration_id"] = "amsr2-gcom-w1-limited-applicability"
    configuration["revision"] = "fixture-applicability-1"
    configuration["applicability"]["end_utc_exclusive"] = end_utc
    return configuration


def test_mixed_partial_dates_are_reported_and_never_become_zero_access():
    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {"configuration": _limited_amsr2("2026-10-04T07:20:00Z")},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    assert proposal["applicability_status"] == "partial"
    assert proposal["unresolved_dates"][0]["configuration_id"] == (
        "amsr2-gcom-w1-limited-applicability"
    )
    assert proposal["unresolved_dates"][0]["start_utc"] == "2026-10-04T07:20:00Z"

    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert summary["unresolved_dates"] == proposal["unresolved_dates"]
    error, text, daily = _call(
        "get_mixed_daily",
        {"result_id": summary["result_id"], "limit": 5, "offset": 0},
    )
    assert not error, text
    row = daily["daily"][0]
    assert row["coverage_status"] == "partial_day"
    assert row["modeled_intervals"]
    assert row["unresolved_intervals"] == [
        {
            "start_utc": "2026-10-04T07:20:00Z",
            "end_utc_exclusive": "2026-10-04T07:37:22Z",
            "reason": "no_modeled_interval",
        }
    ]
    assert row["unresolved_hours"] > 0
    assert daily["unresolved_dates"] == proposal["unresolved_dates"]


def test_accepted_applicability_assumption_is_recorded_and_modeled():
    assumption = {
        "configuration_id": "amsr2-gcom-w1-limited-applicability",
        "start_utc": "2026-10-04T07:20:00Z",
        "end_utc_exclusive": "2026-10-04T07:37:22Z",
        "rationale": "The researcher accepted extrapolating the established scan record for this half hour.",
    }
    error, text, proposal = _prepared_mixed_study(
        configurations=[
            {"configuration": _limited_amsr2("2026-10-04T07:20:00Z")},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
        assumptions=[assumption],
    )
    assert not error, text
    assert proposal["completeness_status"] == "complete_under_assumptions"
    assert proposal["applicability_status"] == "complete_under_assumptions"
    assert proposal["applicability_assumptions"][0]["rationale"] == assumption["rationale"]
    covered = proposal["configurations"][0]["applicability"]
    assert [row["basis"] for row in covered["modeled_intervals"]] == [
        "established",
        "assumption",
    ]

    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "complete_under_assumptions"
    assert summary["applicability_assumptions"][0]["rationale"] == assumption["rationale"]


def test_mixed_no_overlap_requires_an_omission_or_assumption():
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {"configuration": _limited_amsr2("2026-10-04T07:00:00Z")},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert error
    assert "no calculable overlap" in text
    assert "omission" in text
    assert "assumption" in text


def test_applicability_assumption_must_extend_the_established_interval():
    error, text, _ = _prepared_mixed_study(
        configurations=[
            {"configuration": _limited_amsr2("2026-10-04T07:30:00Z")},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
        assumptions=[
            {
                "configuration_id": "amsr2-gcom-w1-limited-applicability",
                "start_utc": "2026-10-04T07:10:00Z",
                "end_utc_exclusive": "2026-10-04T07:15:00Z",
                "rationale": "Redundant assumption.",
            }
        ],
    )
    assert error
    assert "adds no modeled time" in text


def test_multi_day_mixed_study_handles_unmodeled_days(monkeypatch):
    error, text, proposal = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-06T00:00:00Z",
        configurations=[
            {"configuration": _limited_amsr2("2026-10-04T12:00:00Z")},
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert not error, text
    assert proposal["completeness_status"] == "partial"
    monkeypatch.setattr(conical_study, "_collect_tasks", lambda *args, **kwargs: [])
    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert summary["completeness_status"] == "partial"
    assert summary["summary_counts"]["unmodeled_days"] >= 0


def test_mixed_pass_direction_filter_keeps_only_matching_events():
    config = {
        "configuration_id": "amsr2-gcom-w1-conical-product-sector",
        "configuration_revision": "2026-10-27.1",
    }
    scenarios = [
        {
            "direction": "descending",
            "region": (0.0, -65.0, 10.0, -55.0),
            "start": "2026-10-05T00:00:00Z",
            "end": "2026-10-05T01:00:00Z",
            "expected": 4,
        },
        {
            "direction": "ascending",
            "region": (-172.0, 0.0, -158.0, 10.0),
            "start": "2026-10-05T00:40:00Z",
            "end": "2026-10-05T01:00:00Z",
            "expected": 4,
        },
    ]
    for scenario in scenarios:
        for direction in ("descending", "ascending"):
            selected = {**config, "orbit_direction": direction}
            error, text, proposal = _prepared_mixed_study(
                start=scenario["start"],
                end=scenario["end"],
                grid_rows=2,
                grid_columns=2,
                region=scenario["region"],
                configurations=[selected],
                satellites="GCOM-W1",
            )
            assert not error, text
            assert (
                proposal["configurations"][0]["orbit_direction_filter"]
                == direction
            )
            assert proposal["configurations"][0]["warnings"]
            error, text, summary = _call(
                "finish_mixed_study",
                {
                    "draft_id": proposal["draft_id"],
                    "accepted_setup_revision": proposal["setup_revision"],
                    "accept_setup": True,
                },
            )
            assert not error, text
            assert summary["event_filter"]["orbit_direction"] == "per_configuration"
            assert summary["event_filter"]["by_configuration"][
                "amsr2-gcom-w1-conical-product-sector"
            ]["orbit_direction"] == direction
            count = summary["configuration_summaries"][0]["summary_counts"][
                "event_count"
            ]
            expected = scenario["expected"] if direction == scenario["direction"] else 0
            assert count == expected
            error, text, page = _call(
                "get_mixed_events",
                {
                    "result_id": summary["result_id"],
                    "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                    "limit": 20,
                },
            )
            assert not error, text
            assert page["total_events"] == count
            assert all(
                event["orbit_direction"] == direction for event in page["events"]
            )


def test_export_study_returns_a_downloadable_file_with_exact_orbits():
    error, text, proposal = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-05T00:00:00Z",
        grid_rows=2,
        grid_columns=2,
        configurations=[
            {
                "configuration_id": "amsr2-gcom-w1-conical-product-sector",
                "configuration_revision": "2026-10-27.1",
                "orbit_direction": "descending",
            },
            {
                "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
                "configuration_revision": "2026-10-30.1",
            },
        ],
    )
    assert not error, text
    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text

    error, text, link = _call("export_study", {"result_id": summary["result_id"]})
    assert not error, text
    assert link["file_name"].endswith(".json")
    parts = urlsplit(link["download_url"])
    assert parts.path.startswith("/study-export/")

    with TestClient(server_module.mcp.http_app()) as client:
        response = client.get(parts.path)
    assert response.status_code == 200
    assert "attachment" in response.headers["content-disposition"]
    document = response.json()
    assert document["schema_version"] == "tatc-study-export-v1"
    assert document["study"]["result_id"] == summary["result_id"]
    assert len(document["configurations"]) == 2
    assert len(document["orbits"]) == 2
    assert all(orbit["omm_records"] for orbit in document["orbits"])
    assert document["software"]
    assert document["results"]["combined"]["events"]
    assert (
        document["results"]["by_configuration"][
            "amsr2-gcom-w1-conical-product-sector"
        ]["events"]
    )
    replay_configurations = document["replay"]["prepare"]["configurations"]
    assert replay_configurations
    assert replay_configurations[0]["orbit_direction"] == "descending"
    for selection in replay_configurations:
        replay_configuration = selection.get("configuration")
        if replay_configuration is not None:
            assert "tatc_mapping" not in replay_configuration
            assert "software" not in replay_configuration
    assert document["configurations"][0]["orbit_direction_filter"] == "descending"
    assert document["replay"]["begin"]["satellite_identifier"] == (
        "GCOM-W1, SENTINEL-1C"
    )

    replay = document["replay"]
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
        "prepare_mixed_study",
        {"draft_id": replay_draft["draft_id"], **replay["prepare"]},
    )
    assert not error, text
    assert replayed["setup_revision"] == summary["setup_revision"]

    with TestClient(server_module.mcp.http_app()) as client:
        tampered = client.get(parts.path[:-1] + "0")
        expired = client.get(
            "/study-export/"
            + study_export._token(summary["result_id"], time.time() - 1)
        )
    assert tampered.status_code == 404
    assert expired.status_code == 410

    result_store.clear()
    with TestClient(server_module.mcp.http_app()) as client:
        missing = client.get(
            "/study-export/"
            + study_export._token(summary["result_id"], time.time() + 60)
        )
    assert missing.status_code == 404


def test_mixed_finish_hides_replay_inputs_but_export_keeps_them():
    amsr2 = load_shared_config()
    amsr2["configuration_id"] = "amsr2-gcom-w1-conical-replay-study"
    amsr2["revision"] = "fixture-replay-1"
    error, text, proposal = _prepared_mixed_study(
        satellites="GCOM-W1",
        configurations=[{"configuration": amsr2}],
    )
    assert not error, text
    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    assert "replay_configurations" not in summary["provenance"]
    assert summary["provenance"]["setup_snapshot"]["configurations"]
    assert summary["provenance"]["accepted_setup_revision"] == (
        proposal["setup_revision"]
    )
    stored = result_store.get_result(summary["result_id"])
    assert stored["provenance"]["replay_configurations"]

    error, text, link = _call("export_study", {"result_id": summary["result_id"]})
    assert not error, text
    with TestClient(server_module.mcp.http_app()) as client:
        response = client.get(urlsplit(link["download_url"]).path)
    assert response.status_code == 200
    document = response.json()
    replay = document["replay"]
    replay_configuration = replay["prepare"]["configurations"][0]["configuration"]
    assert replay_configuration["configuration_id"] == (
        "amsr2-gcom-w1-conical-replay-study"
    )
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
        "prepare_mixed_study",
        {"draft_id": replay_draft["draft_id"], **replay["prepare"]},
    )
    assert not error, text
    assert replayed["setup_revision"] == proposal["setup_revision"]


def test_mixed_setup_getter_returns_the_full_accepted_snapshot():
    error, text, proposal = _prepared_mixed_study(
        start="2026-10-04T00:00:00Z",
        end="2026-10-05T00:00:00Z",
        grid_rows=2,
        grid_columns=2,
    )
    assert not error, text
    error, text, draft_setup = _call(
        "get_study_setup",
        {
            "draft_id": proposal["draft_id"],
            "setup_revision": proposal["setup_revision"],
        },
    )
    assert not error, text
    assert draft_setup["study_kind"] == "mixed"
    assert len(draft_setup["setup_snapshot"]["configurations"]) == 2

    error, text, summary = _call(
        "finish_mixed_study",
        {
            "draft_id": proposal["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    error, text, setup = _call(
        "get_study_setup",
        {"result_id": summary["result_id"], "study_kind": "mixed"},
    )
    assert not error, text
    assert setup["status"] == "accepted"
    assert setup["setup_revision"] == proposal["setup_revision"]
    assert [
        item["configuration_id"]
        for item in setup["setup_snapshot"]["configurations"]
    ] == [
        "amsr2-gcom-w1-conical-product-sector",
        "sentinel-1c-c-sar-iw-fixed-view",
    ]
