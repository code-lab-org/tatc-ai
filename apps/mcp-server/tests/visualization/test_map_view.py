"""Ground-track map tool contract."""

import asyncio
import json
from datetime import datetime, timezone
from unittest import mock

from fastmcp import Client
from shapely.geometry import Polygon

from src import server as srv
from src.tools import visualization as visualization_tools


FOOTPRINT = Polygon([(0.0, 0.0), (1.0, 0.0), (1.0, 1.0)])
TRACK = [
    (datetime(2026, 1, 1, 0, 0, 0), 12.3456789, 179.5, 420240.527, FOOTPRINT),
    (datetime(2026, 1, 1, 0, 1, 0), 15.4022222, -179.5, 419999.999, FOOTPRINT),
]


def _run_map_tool(**kwargs):
    """Return the tool result and the mocked TAT-C track call."""
    async def run():
        async with Client(srv.mcp) as client:
            return await client.call_tool(
                "ground_track_map",
                {"satellite_identifier": "ISS",
                 "start_time": "2026-01-01T00:00:00Z",
                 "duration": "2 minutes", "step_interval": "1 minute",
                 **kwargs},
                raise_on_error=False)

    with mock.patch.object(
            visualization_tools.celestrak_client, "get_satellite_info",
            return_value={"norad_id": 25544, "name": "ISS (ZARYA)",
                          "omm": [{"OBJECT_NAME": "ISS (ZARYA)", "NORAD_CAT_ID": 25544}]}), \
        mock.patch.object(visualization_tools, "create_orbit_from_omm", return_value=object()), \
        mock.patch("src.visualization.ground_track_view.create_orbit_from_omm", return_value=mock.Mock(get_epoch=lambda: datetime(2026, 1, 1, tzinfo=timezone.utc))), \
        mock.patch.object(visualization_tools, "compute_ground_track", return_value=list(TRACK)) as compute:
        return asyncio.run(run()), compute


def _call_map_tool(**kwargs):
    return _run_map_tool(**kwargs)[0]


def test_map_tool_returns_summary_and_ui_resource():
    result, compute = _run_map_tool()
    assert not result.is_error
    kinds = [c.type for c in result.content]
    assert kinds == ["text", "resource"]

    summary = result.content[0].text
    assert "25544" in summary and "ISS (ZARYA)" in summary
    assert "2 points" in summary

    resource = result.content[1].resource
    assert str(resource.uri).startswith("ui://tatc/ground-track/25544/")
    assert resource.mimeType == "text/uri-list"
    import base64, gzip
    payload = resource.text.split("#v1.")[1]
    data = json.loads(gzip.decompress(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4))))
    assert [p[1] for p in data["tracks"][0]["samples"]] == [179.5, -179.5]
    assert data["points"] == []
    assert data["instrument"] is None
    assert data["ground_area"]["features"] == []
    assert compute.call_args.kwargs["include_footprint"] is False


def test_map_tool_has_no_include_footprint_parameter():
    async def schema():
        async with Client(srv.mcp) as client:
            tools = {tool.name: tool for tool in await client.list_tools()}
        return tools["ground_track_map"].inputSchema

    properties = asyncio.run(schema())["properties"]
    assert "include_footprint" not in properties
    assert set(properties) == {
        "satellite_identifier", "start_time", "duration", "step_interval", "instrument", "dissolve_orbits"}


def test_map_tool_summary_omits_point_list():
    # The point list lives only in the HTML, which LibreChat keeps out of
    # the model's context; the summary must stay a few lines.
    summary = _call_map_tool().content[0].text
    assert "position_lla" not in summary
    assert len(summary) < 800


def test_map_tool_reports_validation_errors():
    result = _call_map_tool(duration="not a duration")
    assert result.is_error
