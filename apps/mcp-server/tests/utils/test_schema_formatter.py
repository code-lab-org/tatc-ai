from datetime import datetime, timedelta, timezone

import pytest
from shapely.geometry import MultiPolygon, Point, Polygon

from src.utils import schema_formatter as fmt


def test_format_timestamp_strips_microseconds_and_normalizes():
    assert (
        fmt.format_timestamp(datetime(2026, 1, 1, 12, 30, 45, 123456))
        == "2026-01-01T12:30:45Z"
    )
    aware = datetime(2026, 1, 1, 14, 30, tzinfo=timezone(timedelta(hours=2)))
    assert fmt.format_timestamp(aware) == "2026-01-01T12:30:00Z"
    with pytest.raises(ValueError):
        fmt.format_timestamp("2026-01-01")


def test_format_position_wraps_longitude():
    assert fmt.format_position_lla(10.0, 190.0, 400000.0) == {
        "lat_deg": 10.0,
        "lon_deg": -170.0,
        "alt_m": 400000.0,
    }


def test_format_footprint_keeps_polygons_and_antimeridian_splits():
    square = Polygon([(0, 0, 0), (1, 0, 0), (1, 1, 0), (0, 1, 0)])
    geo = fmt.format_footprint_geojson(square)
    assert geo["type"] == "Feature" and geo["properties"] == {}
    coords = geo["geometry"]["coordinates"][0]
    assert coords[0] == coords[-1] and all(len(c) == 2 for c in coords)
    split = MultiPolygon(
        [
            Polygon([(179, 0), (180, 0), (180, 1), (179, 1)]),
            Polygon([(-180, 0), (-179, 0), (-179, 1), (-180, 1)]),
        ]
    )
    assert fmt.format_footprint_geojson(split)["geometry"]["type"] == "MultiPolygon"
    assert fmt.format_footprint_geojson(None) is None
    assert fmt.format_footprint_geojson(Polygon()) is None
    assert fmt.format_footprint_geojson(Point(0, 0)) is None


def test_format_ground_track_response_skips_bad_points_quietly(capsys):
    track = [
        (datetime(2026, 1, 1), 10.0, 20.0, 400000.0, None),
        (datetime(2026, 1, 1, 0, 1), 200.0, 20.0, 400000.0, None),
    ]
    messages = fmt.format_ground_track_response("25544", track)
    assert len(messages) == 1
    assert messages[0]["id"] == "25544"
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    ("position", "expected"),
    [
        pytest.param(
            (12.3456789, -105.1234567, 420240.527),
            {"lat_deg": 12.3457, "lon_deg": -105.1235, "alt_m": 420240.5},
            id="rounds-to-published-precision",
        ),
        pytest.param(
            (51.5, -0.12, 408000.0),
            {"lat_deg": 51.5, "lon_deg": -0.12, "alt_m": 408000.0},
            id="keeps-exact-values",
        ),
    ],
)
def test_position_rounds_to_4_4_1(position, expected):
    assert fmt.format_position_lla(*position) == expected


def test_footprint_coords_rounded_to_4():
    ring = Polygon(
        [
            (10.884655043035224 + i * 0.5, 45.201679462178106 - i * 0.3 * (i % 2))
            for i in range(5)
        ]
    )
    geo = fmt.format_footprint_geojson(ring)
    assert geo is not None
    for lon, lat in geo["geometry"]["coordinates"][0]:
        assert lon == round(lon, 4) and lat == round(lat, 4)
    coords = geo["geometry"]["coordinates"][0]
    assert coords[0] == coords[-1]


T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)
T1 = datetime(2026, 1, 1, 0, 10, tzinfo=timezone.utc)
GOOD_POINTS = [(time, 10.0, 20.0, 400.0) for time in (T0, T1)]


@pytest.mark.parametrize(
    "invalid",
    [
        pytest.param([], id="valid-batch"),
        pytest.param([(T1, 10.0, 20.0)], id="short-entry"),
        pytest.param([None, 42], id="noniterable-entries"),
        pytest.param([(T1, 999.0, 20.0, 400.0)], id="out-of-range-coordinates"),
    ],
)
def test_trajectory_batch_preserves_valid_samples_with_invalid_entries(invalid):
    result = fmt.format_trajectory_batch([GOOD_POINTS[0], *invalid, GOOD_POINTS[1]])
    assert [point["time"] for point in result] == [
        "2026-01-01T00:00:00Z",
        "2026-01-01T00:10:00Z",
    ]
    assert all(
        point["position_lla"] == fmt.format_position_lla(10.0, 20.0, 400.0)
        for point in result
    )


@pytest.mark.parametrize("batch", [[], [None, (T1, 1.0)]], ids=["empty", "all-invalid"])
def test_trajectory_batch_with_no_valid_samples_returns_empty(batch):
    assert fmt.format_trajectory_batch(batch) == []
