from datetime import datetime, timedelta, timezone

import pytest

from src.tools.time import parse_duration, parse_time_input



def test_parse_time_input_now_iso_and_relative():
    now = parse_time_input("now")
    assert now.tzinfo is None
    assert (
        abs((datetime.now(timezone.utc).replace(tzinfo=None) - now).total_seconds())
        < 60
    )
    assert parse_time_input("2026-01-01T00:00:00Z") == datetime(2026, 1, 1)
    assert parse_time_input("2026-01-01 00:00:00") == datetime(2026, 1, 1)
    delta = parse_time_input("in 2 hours") - now
    assert timedelta(hours=1, minutes=55) < delta < timedelta(hours=2, minutes=5)
    delta_words = parse_time_input("in one hour") - now
    assert timedelta(minutes=55) < delta_words < timedelta(hours=1, minutes=5)
    with pytest.raises(ValueError):
        parse_time_input("not a time at all xyz")
    with pytest.raises(ValueError):
        parse_time_input(None)


def test_parse_duration_words_numbers_and_bare_default():
    assert parse_duration("1 hour") == timedelta(hours=1)
    assert parse_duration("90 seconds") == timedelta(seconds=90)
    assert parse_duration("one hour") == timedelta(hours=1)
    assert parse_duration("twenty-five minutes") == timedelta(minutes=25)
    assert parse_duration("5") == timedelta(minutes=5)
    assert parse_duration("1.5") == timedelta(minutes=1.5)
    with pytest.raises(ValueError):
        parse_duration("ten lightyears")
    with pytest.raises(ValueError):
        parse_duration("hour")
    with pytest.raises(ValueError):
        parse_duration(None)
