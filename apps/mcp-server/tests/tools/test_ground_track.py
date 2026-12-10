import pytest

from src.tools import visualization as srv


def test_server_rejects_oversized_ground_track_before_external_helpers(monkeypatch):
    def unexpected_call(*args, **kwargs):
        raise AssertionError("external helper must not be called")

    monkeypatch.setattr(srv.celestrak_client, "get_satellite_info", unexpected_call)
    monkeypatch.setattr(srv, "create_orbit_from_omm", unexpected_call)
    monkeypatch.setattr(srv, "compute_ground_track", unexpected_call)

    with pytest.raises(ValueError, match="2001.*2000"):
        srv._compute_ground_track(
            "ISS",
            start_time="2026-01-01T00:00:00Z",
            duration="2000 seconds",
            step_interval="1 second",
        )


def test_ground_track_footprint_opt_in_and_payload_size(monkeypatch):
    from datetime import datetime
    from unittest.mock import Mock

    from shapely.geometry import Polygon

    from tests.helpers.mcp import call_tool

    footprint = Polygon([(0, 0), (1, 0), (1, 1)])
    track = Mock(
        side_effect=lambda orbit, start, end, step, include_footprint: [
            (
                datetime(2026, 1, 1),
                12.3456789,
                -105.1234567,
                420240.527,
                footprint if include_footprint else None,
            ),
            (
                datetime(2026, 1, 1, 0, 1),
                15.4022222,
                -102.8088888,
                419999.999,
                footprint if include_footprint else None,
            ),
        ]
    )
    monkeypatch.setattr(
        srv.celestrak_client,
        "get_satellite_info",
        lambda _: {"norad_id": 25544, "name": "ISS", "omm": [{"NORAD_CAT_ID": 25544}]},
    )
    monkeypatch.setattr(srv, "create_orbit_from_omm", lambda _: object())
    monkeypatch.setattr(srv, "compute_ground_track", track)
    arguments = {
        "satellite_identifier": "ISS",
        "start_time": "2026-01-01T00:00:00Z",
        "duration": "2 minutes",
        "step_interval": "1 minute",
    }

    compact = call_tool("generate_ground_track", arguments)
    assert not compact.is_error
    assert track.call_args.kwargs["include_footprint"] is False
    points = compact.data
    assert len(points) == 2
    assert all("footprint_geojson" not in point for point in points)
    assert points[0] == {
        "id": "25544",
        "time": "2026-01-01T00:00:00Z",
        "position_lla": {"lat_deg": 12.3457, "lon_deg": -105.1235, "alt_m": 420240.5},
    }

    full = call_tool("generate_ground_track", {**arguments, "include_footprint": True})
    assert not full.is_error
    assert track.call_args.kwargs["include_footprint"] is True
    assert len(full.data) == len(points)
    assert all(point["footprint_geojson"]["type"] == "Feature" for point in full.data)
    assert len(compact.content[0].text) < len(full.content[0].text) / 2
