from datetime import datetime, timedelta

import pytest

from src.utils import validation as v
from tests.helpers.orbits import ISS_OCTOBER_OMM as ISS_OMM



def test_norad_accepts_int_and_numeric_string():
    assert v.validate_norad_id(25544) == 25544
    assert v.validate_norad_id("25544") == 25544
    assert v.validate_norad_id(25544.0) == 25544
    assert v.validate_norad_id(100178) == 100178


def test_norad_rejects_bool_out_of_range_and_garbage():
    for bad in (True, False, 0, 1_000_000_000, -5, "abc", None, 25544.5):
        with pytest.raises(ValueError):
            v.validate_norad_id(bad)


def test_real_omm_record_passes_validation():
    assert v.validate_omm_records([ISS_OMM]) == [ISS_OMM]


def test_omm_validation_rejects_malformed_records():
    with pytest.raises(ValueError, match="non-empty"):
        v.validate_omm_records([])
    with pytest.raises(ValueError, match="must be an object"):
        v.validate_omm_records(["not a record"])
    incomplete = {k: val for k, val in ISS_OMM.items() if k != "MEAN_ANOMALY"}
    with pytest.raises(ValueError, match="MEAN_ANOMALY"):
        v.validate_omm_records([incomplete])
    with pytest.raises(ValueError, match="INCLINATION"):
        v.validate_omm_records([{**ISS_OMM, "INCLINATION": "steep"}])
    with pytest.raises(ValueError, match="NORAD_CAT_ID"):
        v.validate_omm_records([{**ISS_OMM, "NORAD_CAT_ID": 0}])


def test_time_range_accepts_valid_rejects_bad():
    start = datetime(2026, 1, 1)
    end = datetime(2026, 1, 2)
    assert v.validate_time_range(start, end) == (start, end)
    with pytest.raises(ValueError):
        v.validate_time_range(end, start)
    with pytest.raises(ValueError):
        v.validate_time_range(start, start + timedelta(days=31))
    with pytest.raises(ValueError):
        v.validate_time_range(start, end, max_duration=timedelta(hours=1))


def test_ground_track_sample_count_enforces_inclusive_limit_and_fractional_steps():
    start = datetime(2026, 1, 1)
    assert (
        v.validate_ground_track_sample_count(
            start, start + timedelta(seconds=1999), 1
        )
        == 2000
    )
    with pytest.raises(ValueError, match="2001.*2000"):
        v.validate_ground_track_sample_count(
            start, start + timedelta(seconds=2000), 1
        )

    assert (
        v.validate_ground_track_sample_count(
            start, start + timedelta(seconds=10), 2.5
        )
        == 5
    )
    assert (
        v.validate_ground_track_sample_count(
            start, start + timedelta(microseconds=10_100_000), 3
        )
        == 4
    )
    with pytest.raises(ValueError, match="positive"):
        v.validate_ground_track_sample_count(
            start, start + timedelta(seconds=1), 0.0000001
        )


def test_step_interval_rejects_nonpositive_nonfinite_and_huge():
    assert v.validate_step_interval(60) == 60.0
    assert v.validate_step_interval("30") == 30.0
    for bad in (0, -1, 3601, float("nan"), float("inf"), "abc", True):
        with pytest.raises(ValueError):
            v.validate_step_interval(bad)


def test_coordinates_validate_wrap_and_reject():
    assert v.validate_coordinates(45.0, 190.0) == (45.0, -170.0)
    with pytest.raises(ValueError):
        v.validate_coordinates(91.0, 0.0)
    with pytest.raises(ValueError):
        v.validate_coordinates(float("nan"), 0.0)
    with pytest.raises(ValueError):
        v.validate_coordinates(0.0, float("inf"))
    with pytest.raises(ValueError):
        v.validate_coordinates(True, 0.0)


def test_altitude_validates_bounds_and_rejects_nan():
    assert v.validate_altitude(408000.0) == 408000.0
    with pytest.raises(ValueError):
        v.validate_altitude(100.0, min_alt=1000.0)
    with pytest.raises(ValueError):
        v.validate_altitude(float("nan"))
    with pytest.raises(ValueError):
        v.validate_altitude(False)
