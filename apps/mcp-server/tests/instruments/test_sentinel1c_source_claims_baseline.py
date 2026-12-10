"""Golden Sentinel-1C evidence captured before the source-library migration.

The fixture records the lookup candidate, prepared proposal, and accepted
setup produced by the inline-evidence record. Its schema versions and hashes
were normalized once when the claim form became the only form, because the
schema version is part of the setup digest. Comparison still normalizes
per-run and environment-derived values. Evidence receipts are compared
exactly: moving Sentinel-1C to source claims must not change them, entry for
entry and in order.
"""

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import pytest
from tests.helpers.mcp import call_json_tool as _call, mcp_session
from starlette.testclient import TestClient

from src.instruments import configuration_registry
from src.coverage import coverage_core, generic_coverage
from src.results import result_store
from src import server as server_module
from src.instruments import source_library

FIXTURE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "sentinel1c_migration_baseline.json"
)
REFERENCE = (
    Path(__file__).resolve().parents[1] / "fixtures" / "sentinel1c_iw_reference.json"
)
CASE_ID = "ascending-right-looking"
NOW = datetime(2026, 10, 30, 1, 20, tzinfo=timezone.utc)


def _sat_info(_identifier):
    reference = json.loads(REFERENCE.read_text())
    return {
        "norad_id": 62261,
        "name": "SENTINEL-1C",
        "omm": [reference["orbit"]["omm"]],
    }


class FixtureClock(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is None else NOW.astimezone(tz)


@pytest.fixture(autouse=True)
def _clean_store(monkeypatch):
    result_store.clear()
    configuration_registry.clear_refresh_state()
    monkeypatch.setattr(
        generic_coverage.celestrak_client, "get_satellite_info", _sat_info
    )
    monkeypatch.setattr(coverage_core, "datetime", FixtureClock)
    with mcp_session():
        yield
    result_store.clear()
    configuration_registry.clear_refresh_state()


# Setup revisions and digests hash the recorded software versions, so they
# differ across Python and dependency patch levels. Evidence receipts are
# compared exactly; only these environment-derived values are normalized.
_VOLATILE = {
    "draft_id": "<draft>",
    "result_id": "<result>",
    "setup_revision": "<setup>",
    "configuration_digest": "<digest>",
    "digest": "<digest>",
    "software": "<software>",
}
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def _normalize(value):
    """Replace per-run and environment-derived values for a stable baseline."""
    if isinstance(value, dict):
        software_setting = value.get("setting") == "software"
        return {
            key: (
                "<software>"
                if software_setting and key == "value"
                else _VOLATILE[key]
                if key in _VOLATILE
                else _normalize(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    if isinstance(value, str):
        return _DIGEST.sub("sha256:<digest>", value)
    return value


def _baseline(library_after_accept=None):
    reference = json.loads(REFERENCE.read_text())
    case = next(
        item for item in reference["cases"] if item["case_id"] == CASE_ID
    )
    error, text, lookup = _call(
        "lookup_instrument_configurations",
        {"instrument": "C-SAR", "spacecraft": "Sentinel-1C", "operating_mode": "IW"},
    )
    assert not error, text
    candidate = lookup["candidates"][0]
    error, text, draft = _call(
        "begin_access_run",
        {
            "satellite_identifier": "SENTINEL-1C",
            "start_time": case["window_start_utc"],
            "end_time": case["window_end_utc_exclusive"],
        },
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": draft["draft_id"],
            "west_lon": case["target"]["longitude_deg"] - 0.001,
            "south_lat": case["target"]["latitude_deg"] - 0.001,
            "east_lon": case["target"]["longitude_deg"] + 0.001,
            "north_lat": case["target"]["latitude_deg"] + 0.001,
        },
    )
    assert not error, text
    error, text, proposal = _call(
        "prepare_pointed_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 1,
            "grid_columns": 1,
            "configuration_id": candidate["configuration_id"],
            "configuration_revision": candidate["revision"],
        },
    )
    assert not error, text
    error, text, summary = _call(
        "finish_pointed_study",
        {
            "draft_id": draft["draft_id"],
            "accepted_setup_revision": proposal["setup_revision"],
            "accept_setup": True,
        },
    )
    assert not error, text
    original_sources = source_library.SOURCES_DIR
    if library_after_accept is not None:
        source_library.SOURCES_DIR = library_after_accept
    try:
        error, text, accepted_setup = _call(
            "get_study_setup", {"result_id": summary["result_id"]}
        )
        assert not error, text
        error, text, link = _call(
            "export_study", {"result_id": summary["result_id"]}
        )
        assert not error, text
        parts = urlsplit(link["download_url"])
        with TestClient(server_module.mcp.http_app()) as client:
            response = client.get(parts.path)
        assert response.status_code == 200
        exported = response.json()
    finally:
        source_library.SOURCES_DIR = original_sources
    return (
        _normalize(
            {
                "lookup": lookup,
                "prepared_proposal": proposal,
                "accepted_setup": accepted_setup,
            }
        ),
        exported,
    )


def test_sentinel1c_outputs_match_the_pre_migration_baseline():
    expected = _normalize(json.loads(FIXTURE.read_text(encoding="utf-8")))
    actual, _ = _baseline()

    assert actual == expected


def test_saved_setup_and_export_keep_receipts_without_the_library(tmp_path):
    expected = _normalize(
        json.loads(FIXTURE.read_text(encoding="utf-8"))
    )["accepted_setup"]
    baseline, exported = _baseline(tmp_path / "empty-library")

    assert baseline["accepted_setup"] == expected
    receipts = baseline["accepted_setup"]["setup_snapshot"]["configuration"][
        "evidence"
    ]
    assert len(receipts) == 4
    assert [item["evidence_id"] for item in receipts] == [
        item["evidence_id"]
        for item in expected["setup_snapshot"]["configuration"]["evidence"]
    ]
    exported_receipts = exported["configurations"][0]["configuration"]["evidence"]
    assert exported_receipts == receipts
