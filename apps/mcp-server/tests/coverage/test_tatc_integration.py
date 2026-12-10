from datetime import datetime, timedelta

import pytest
from shapely.geometry import Point

from src.coverage import tatc_integration as ti
from tests.helpers.orbits import ISS_OCTOBER_OMM as ISS_OMM


def test_ground_track_and_footprints_come_from_tatc():
    orbit = ti.create_orbit_from_omm([ISS_OMM])
    start = datetime(2026, 10, 10)
    track = ti.generate_ground_track(
        orbit, start, start + timedelta(minutes=90), 60, include_footprint=True
    )
    assert len(track) == 91
    time, lat, lon, alt, footprint = track[0]
    assert time == start and time.tzinfo is None
    assert -51.7 < lat < 51.7 and 380_000 < alt < 460_000
    assert footprint.geom_type in ("Polygon", "MultiPolygon")
    assert footprint.contains(Point(lon, lat))
    # A 90-minute ISS track crosses the antimeridian; TAT-C splits it there.
    assert any(f.geom_type == "MultiPolygon" for *_, f in track)
    assert all(f is None for *_, f in ti.generate_ground_track(orbit, start, start, 60))


def test_ground_track_rejects_bad_step_and_oversized_tracks_before_tatc():
    class ExplodingOrbit:
        def __getattr__(self, name):
            raise AssertionError("TAT-C must not be called")

    start = datetime(2026, 1, 1)
    for bad_step in (0, -60, float("nan"), "abc"):
        with pytest.raises(ValueError):
            ti.generate_ground_track(
                ExplodingOrbit(), start, start + timedelta(days=1), bad_step
            )
    with pytest.raises(ValueError, match="2001.*2000"):
        ti.generate_ground_track(
            ExplodingOrbit(), start, start + timedelta(seconds=2000), 1
        )


def test_ensure_utc_rejects_non_datetimes():
    with pytest.raises(ValueError):
        ti._ensure_utc("now")


def test_create_orbit_rejects_garbage_omm_offline():
    with pytest.raises(ValueError, match="OMM"):
        ti.create_orbit_from_omm([{"OBJECT_NAME": "X"}])
