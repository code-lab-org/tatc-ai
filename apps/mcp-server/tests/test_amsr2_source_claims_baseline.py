"""Golden AMSR2 evidence captured before the source-library migration.

The fixture records the lookup candidate, prepared proposal, and accepted
setup produced by the inline-evidence record. Moving AMSR2 to source claims
must not change any of them, entry for entry and in order.
"""

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest
from fastmcp import Client

from src import configuration_registry, coverage_core, generic_coverage, result_store
from src import server as server_module

FIXTURE = (
    Path(__file__).resolve().parent / "fixtures" / "amsr2_migration_baseline.json"
)
REFERENCE = Path(__file__).resolve().parent / "fixtures" / "amsr2_conical_reference.json"
NOW = datetime(2026, 10, 5, 0, 0, tzinfo=timezone.utc)


def _sat_info(_identifier):
    reference = json.loads(REFERENCE.read_text())
    return {
        "norad_id": 38337,
        "name": "GCOM-W1 (SHIZUKU)",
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


def _normalize(value):
    """Replace per-run identifiers so the baseline is reproducible."""
    if isinstance(value, dict):
        return {
            key: (
                "<draft>"
                if key == "draft_id"
                else "<result>"
                if key == "result_id"
                else _normalize(item)
            )
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_normalize(item) for item in value]
    return value


def _baseline():
    error, text, lookup = _call(
        "lookup_instrument_configurations", {"instrument": "AMSR2"}
    )
    assert not error, text
    candidate = lookup["candidates"][0]
    error, text, draft = _call(
        "begin_access_run",
        {
            "satellite_identifier": "GCOM-W1",
            "start_time": "2026-10-05T00:00:00Z",
            "end_time": "2026-10-05T01:00:00Z",
        },
    )
    assert not error, text
    error, text, _ = _call(
        "set_access_region",
        {
            "draft_id": draft["draft_id"],
            "west_lon": 0.0,
            "south_lat": -65.0,
            "east_lon": 10.0,
            "north_lat": -55.0,
        },
    )
    assert not error, text
    error, text, proposal = _call(
        "prepare_conical_study",
        {
            "draft_id": draft["draft_id"],
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration_id": candidate["configuration_id"],
            "configuration_revision": candidate["revision"],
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
    error, text, accepted_setup = _call(
        "get_study_setup", {"result_id": summary["result_id"]}
    )
    assert not error, text
    return _normalize(
        {
            "lookup": lookup,
            "prepared_proposal": proposal,
            "accepted_setup": accepted_setup,
        }
    )


def test_amsr2_outputs_match_the_pre_migration_baseline():
    expected = json.loads(FIXTURE.read_text(encoding="utf-8"))

    assert _baseline() == expected
