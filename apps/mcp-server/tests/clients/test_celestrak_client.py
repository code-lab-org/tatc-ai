import json

import pytest
import requests

from src.clients import celestrak_client
from src.clients import celestrak_client as cc
from tests.helpers.orbits import ISS_OMM



def _fake_response(records, text=None):
    return _response(records, text=text)


def test_fetch_omm_requests_json_and_validates_records(monkeypatch):
    def fake_get(url, **kwargs):
        assert url == celestrak_client.GP_URL
        assert kwargs["params"] == {"CATNR": 25544, "FORMAT": "json"}
        assert kwargs["allow_redirects"] is False
        assert kwargs["timeout"] == (10, 30)
        return _fake_response([ISS_OMM])

    monkeypatch.setattr(celestrak_client.requests, "get", fake_get)

    assert celestrak_client.fetch_omm(25544) == [ISS_OMM]


def test_fetch_omm_rejects_celestrak_errors_and_bad_json(monkeypatch):
    responses = iter(
        [
            _fake_response(None, text="No GP data found"),
            _fake_response(None, text="<html>not json</html>"),
        ]
    )
    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *args, **kwargs: next(responses)
    )

    with pytest.raises(ValueError, match="not available"):
        celestrak_client.fetch_omm(25544)
    with pytest.raises(requests.RequestException, match="invalid response"):
        celestrak_client.fetch_omm(20580)


def test_get_satellite_info_uses_omm_name(monkeypatch):
    monkeypatch.setattr(celestrak_client, "get_norad_id", lambda identifier: 25544)
    monkeypatch.setattr(celestrak_client, "fetch_omm", lambda norad_id: [ISS_OMM])

    assert celestrak_client.get_satellite_info("ISS") == {
        "norad_id": 25544,
        "name": "ISS (ZARYA)",
        "omm": [ISS_OMM],
    }


def test_satcat_search_skips_decayed_objects_before_applying_limit(monkeypatch):
    records = [
        {
            "OBJECT_NAME": "STARLINK-31",
            "NORAD_CAT_ID": 44235,
            "OBJECT_TYPE": "PAY",
            "OWNER": "US",
            "LAUNCH_DATE": "2019-05-24",
            "DECAY_DATE": "2020-10-01",
        },
        {
            "OBJECT_NAME": "STARLINK-1008",
            "NORAD_CAT_ID": 44714,
            "OBJECT_TYPE": "PAY",
            "OWNER": "US",
            "LAUNCH_DATE": "2019-11-11",
            "DECAY_DATE": "",
        },
    ]

    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *args, **kwargs: _response(records)
    )

    assert celestrak_client.search_satellites_by_name("STARLINK", limit=1) == [
        {
            "norad_id": 44714,
            "name": "STARLINK-1008",
            "object_type": "PAY",
            "country": "US",
            "launch_date": "2019-11-11",
        }
    ]


def _response(data=None, *, text=None, status=200):
    response = requests.Response()
    response.status_code = status
    response._content = (json.dumps(data) if text is None else text).encode()
    response._content_consumed = True
    return response


def _record(name, norad_id):
    return {"OBJECT_NAME": name, "NORAD_CAT_ID": norad_id, "DECAY_DATE": ""}


@pytest.mark.parametrize("limit", [1, 10, 50])
def test_search_ranks_exact_match_after_all_candidates(monkeypatch, limit):
    records = [_record(f"TARGET {i}", i + 1) for i in range(75)]
    records.append(_record("TARGET", 100))
    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *a, **k: _response(records)
    )

    result = celestrak_client.search_satellites_by_name("TARGET", limit)

    assert len(result) == limit
    assert result[0]["norad_id"] == 100
    assert celestrak_client.get_norad_id("TARGET") == 100


def test_search_ranks_and_deduplicates_across_spellings(monkeypatch):
    partial = _record("TARGET-1 BACKUP", 1)
    exact = _record("TARGET 1", 2)

    def get(*args, **kwargs):
        return _response(
            [partial] if kwargs["params"]["NAME"] == "TARGET-1" else [partial, exact]
        )

    monkeypatch.setattr(celestrak_client.requests, "get", get)
    assert [
        r["norad_id"] for r in celestrak_client.search_satellites_by_name("TARGET-1")
    ] == [2, 1]


@pytest.mark.parametrize(
    "text", ["[]", "No SATCAT records found", "No SATCAT records found.\n"]
)
def test_search_preserves_genuine_no_matches(monkeypatch, text):
    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *a, **k: _response(text=text)
    )
    assert celestrak_client.search_satellites_by_name("UNKNOWN") == []


@pytest.mark.parametrize(
    "error", [requests.Timeout("timeout"), requests.ConnectionError("offline")]
)
def test_search_and_resolution_report_upstream_outage(monkeypatch, error):
    def get(*args, **kwargs):
        raise error

    monkeypatch.setattr(celestrak_client.requests, "get", get)
    for lookup in (
        celestrak_client.search_satellites_by_name,
        celestrak_client.get_norad_id,
    ):
        with pytest.raises(requests.RequestException, match="CelesTrak.*unavailable"):
            lookup("TARGET")


@pytest.mark.parametrize("status", [429, 500, 503])
def test_search_reports_http_failure(monkeypatch, status):
    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *a, **k: _response([], status=status)
    )
    with pytest.raises(requests.RequestException, match="CelesTrak.*unavailable"):
        celestrak_client.search_satellites_by_name("TARGET")


@pytest.mark.parametrize(
    "text", ["", "<html>Unavailable</html>", "{broken", "{}", '["bad record"]']
)
def test_search_reports_invalid_response(monkeypatch, text):
    monkeypatch.setattr(
        celestrak_client.requests, "get", lambda *a, **k: _response(text=text)
    )
    with pytest.raises(requests.RequestException, match="CelesTrak.*invalid response"):
        celestrak_client.search_satellites_by_name("TARGET")


@pytest.mark.parametrize("failed_first", [True, False])
def test_alternate_spelling_stops_on_failure(monkeypatch, failed_first):
    calls = []

    def get(*args, **kwargs):
        calls.append(kwargs["params"]["NAME"])
        if (calls[-1] == "TARGET-1") == failed_first:
            raise requests.Timeout("timeout")
        return _response([_record("TARGET 1", 1)])

    monkeypatch.setattr(celestrak_client.requests, "get", get)
    with pytest.raises(requests.RequestException, match="unavailable"):
        celestrak_client.search_satellites_by_name("TARGET-1")
    assert calls == (["TARGET-1"] if failed_first else ["TARGET-1", "TARGET 1"])


def test_optional_name_lookup_reports_outage(monkeypatch):
    nameless = {**ISS_OMM, "OBJECT_NAME": ""}
    monkeypatch.setattr(celestrak_client, "fetch_omm", lambda norad_id: [nameless])

    def unavailable(*args, **kwargs):
        raise requests.RequestException("unavailable")

    monkeypatch.setattr(celestrak_client, "_resolve_search_result", unavailable)
    with pytest.raises(requests.RequestException, match="unavailable"):
        celestrak_client.get_satellite_info("ISS")


def test_normalize_and_score_rank_exact_first():
    assert cc._normalize_name("NOAA-19") == "NOAA 19"
    exact = cc._score_search_result("NOAA-19", "NOAA 19")
    partial = cc._score_search_result("NOAA", "NOAA 19")
    assert exact > partial > 0


def test_query_variants_expand_dashes():
    assert cc._satcat_query_variants("NOAA-19") == ["NOAA-19", "NOAA 19"]
    assert cc._satcat_query_variants("ISS") == ["ISS"]


def test_format_satcat_record_filters_decayed_and_idless():
    assert (
        cc._format_satcat_record(
            {"OBJECT_NAME": "X", "NORAD_CAT_ID": 1, "DECAY_DATE": "2020-01-01"}
        )
        is None
    )
    assert cc._format_satcat_record({"OBJECT_NAME": "X", "DECAY_DATE": ""}) is None
    assert cc._format_satcat_record("not a dict") is None
    assert (
        cc._format_satcat_record(
            {"OBJECT_NAME": 123, "NORAD_CAT_ID": 1, "DECAY_DATE": ""}
        )["name"]
        == "123"
    )
    good = cc._format_satcat_record(
        {
            "OBJECT_NAME": "X",
            "NORAD_CAT_ID": 1,
            "OBJECT_TYPE": "PAY",
            "OWNER": "US",
            "LAUNCH_DATE": "2020-01-01",
            "DECAY_DATE": "",
        }
    )
    assert good["norad_id"] == 1


def test_aliases_resolve_without_network():
    assert cc.get_norad_id("25544") == 25544
    assert cc.get_norad_id(25544) == 25544
    assert cc.get_norad_id("ISS") == 25544
    assert cc.get_norad_id("hubble") == 20580
    assert cc.get_norad_id("Tiangong") == 48274
    assert cc.get_norad_id(None) is None
    assert cc._resolve_alias("NOAA-19") is None


def test_decayed_hint_names_the_dead_objects(monkeypatch):
    response = cc.requests.Response()
    response.status_code = 200
    response._content = json.dumps([
        {
            "OBJECT_NAME": "TIANGONG-1",
            "NORAD_CAT_ID": 37820,
            "DECAY_DATE": "2018-04-02",
        },
    ]).encode()
    response._content_consumed = True
    monkeypatch.setattr(cc.requests, "get", lambda *a, **k: response)
    with pytest.raises(ValueError) as error:
        cc.get_satellite_info("TIANGONG-1")
    hint = str(error.value)
    assert "TIANGONG-1" in hint and "37820" in hint and "2018-04-02" in hint
