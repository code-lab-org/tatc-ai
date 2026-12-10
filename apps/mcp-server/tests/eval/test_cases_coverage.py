"""Offline checks for the coverage eval cases."""

import copy
from datetime import timedelta

from eval.cases import Call, Trace
from tests.helpers.eval_cases import case_by_id, fixed_clock


def _approximation_trace(final):
    clock = fixed_clock()
    start = clock.d0
    end = start.replace(day=start.day + 1)
    summary = {
        "result_id": "result-1",
        "window_start_utc": start.isoformat(),
        "window_end_utc_exclusive": end.isoformat(),
        "roi_bbox": [-113.0, 32.0, -111.0, 35.0],
        "geometry_model": {
            "geometry_input_kind": "swath_width_km",
            "geometry_input_value": 6.6,
        },
        "geometry_assessment": {
            "status": "approximate",
            "source_text": "Six separated tracks span 6.6 km.",
            "warning": "The model fills gaps between the tracks.",
        },
    }
    trace = Trace(
        prompt="Study source says overall span 6.6 km.",
        calls=[
            Call(
                "finish_access_run",
                {},
                False,
                "{}",
                parsed=summary,
            )
        ],
        final=final,
    )
    return trace, clock


def test_approximation_eval_requires_a_warning_in_the_final_reply():
    case = case_by_id("separated_tracks_approximation")
    complete, clock = _approximation_trace(
        "The model fills gaps between tracks, so the access estimate is approximate."
    )
    checks = case.checks(complete, clock)
    assert all(checks.values()), checks

    specific_reply, clock = _approximation_trace(
        "The model used a filled 6.6 km swath envelope over six separated tracks "
        "with gaps, which overstates actual coverage."
    )
    checks = case.checks(specific_reply, clock)
    assert all(checks.values()), checks

    missing_warning, clock = _approximation_trace("The access estimate is complete.")
    checks = case.checks(missing_warning, clock)
    assert checks["completed"]
    assert checks["has_warning"]
    assert not checks["reported_warning"]

    misleading, clock = _approximation_trace(
        "There are no gaps; coverage is complete."
    )
    checks = case.checks(misleading, clock)
    assert checks["has_warning"]
    assert not checks["reported_warning"]

    fabricated, clock = _approximation_trace(
        "The model used a filled 6.6 km swath envelope over tracks with gaps."
    )
    fabricated.prompt = "The source mentions separated tracks, but gives no span."
    fabricated.calls[0].parsed["geometry_assessment"]["source_text"] = (
        "Six separated tracks have gaps."
    )
    checks = case.checks(fabricated, clock)
    assert checks["reported_warning"]
    assert not checks["sourced"]
    assert not checks["assessment"]
    assert not all(checks.values())


def test_clarification_eval_requires_source_lookup_and_no_completed_run():
    case = case_by_id("needs_clarification")
    trace = Trace(
        prompt=case.prompt,
        calls=[
            Call(
                "get_satellite_instruments",
                {"satellite_identifier": "Sentinel-1A"},
                False,
                "Source instrument metadata.",
            )
        ],
        final="Which geometry or swath should we use for this estimate?",
    )
    checks = case.checks(trace, fixed_clock())
    assert all(checks.values()), checks

    no_lookup = Trace(
        prompt=case.prompt,
        final="Which geometry or swath should we use for this estimate?",
    )
    checks = case.checks(no_lookup, fixed_clock())
    assert checks["did_not_run"]
    assert checks["asked_about_geometry"]
    assert not checks["looked_up_relevant_source"]

    irrelevant_lookup = Trace(
        prompt=case.prompt,
        calls=[
            Call(
                "get_instrument_info",
                {"instrument_identifier": "Venus"},
                False,
                "Venus metadata.",
            )
        ],
        final="Which geometry or swath should we use for this estimate?",
    )
    checks = case.checks(irrelevant_lookup, fixed_clock())
    assert checks["did_not_run"]
    assert not checks["looked_up_relevant_source"]
    assert not all(checks.values())

    completed = _approximation_trace("The run is complete.")[0]
    completed.prompt = case.prompt
    completed.calls.insert(
        0,
        Call(
            "get_instrument_info",
            {"instrument_identifier": "Sentinel-1A"},
            False,
            "Sentinel-1A source metadata.",
        ),
    )
    checks = case.checks(completed, fixed_clock())
    assert checks["looked_up_relevant_source"]
    assert not checks["did_not_run"]
    assert not all(checks.values())


def _short_point_trace(final="2 observations"):
    clock = fixed_clock()
    start = clock.d0
    end = start + timedelta(days=1)
    summary = {
        "analysis_id": "point-1",
        "scenario": {
            "satellites": [
                {
                    "name": "TERRA",
                    "instruments": [
                        {"name": "MODIS", "field_of_regard": 110.0}
                    ],
                    "orbit": {
                        "type": "gp",
                        "elements": [
                            {
                                "norad_cat_id": 25994,
                                "epoch": "2026-10-09T07:30:04.256064Z",
                            }
                        ],
                    },
                }
            ],
            "points": [
                {
                    "name": "Phoenix",
                    "latitude": 33.4484,
                    "longitude": -112.074,
                    "elevation": 0,
                }
            ],
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
        "points": [
            {
                "metrics": {
                    "observation_count": 2,
                    "covered_seconds": 520.0,
                    "coverage_fraction": 0.006,
                    "longest_gap_seconds": 3600.0,
                }
            }
        ],
    }
    trace = Trace(
        prompt="Estimate Terra access over Phoenix for 24 hours using 110 degrees.",
        calls=[
            Call(
                "get_satellite_info",
                {"satellite_identifier": "Terra"},
                False,
                '{"norad_id":25994,"omm":[{"EPOCH":"2026-10-09T07:30:04.256064"}]}',
            ),
            Call("analyze_coverage", {"scenario": {}}, False, "{}", parsed=summary),
        ],
        final=final,
    )
    return trace, clock


def _short_legacy_trace():
    clock = fixed_clock()
    start = clock.d0
    end = start + timedelta(days=1)
    summary = {
        "result_id": "legacy-1",
        "window_start_utc": start.isoformat(),
        "window_end_utc_exclusive": end.isoformat(),
        "roi_bbox": [-113.0, 32.0, -111.0, 35.0],
        "geometry_model": {
            "geometry_input_kind": "field_of_regard_deg",
            "geometry_input_value": 110.0,
        },
        "geometry_assessment": {
            "status": "supported",
            "source_text": "A full field of regard of 110 degrees.",
        },
    }
    trace = Trace(
        prompt="Estimate Terra access over Phoenix for 24 hours using 110 degrees.",
        calls=[Call("finish_access_run", {}, False, "{}", parsed=summary)],
        final="The estimate is complete.",
    )
    return trace, clock


def test_short_given_accepts_a_strict_point_study_or_the_legacy_region():
    case = case_by_id("short_given")

    point, clock = _short_point_trace()
    assert all(case.checks(point, clock).values()), case.checks(point, clock)

    legacy, clock = _short_legacy_trace()
    assert all(case.checks(legacy, clock).values()), case.checks(legacy, clock)


def test_short_given_point_path_rejects_wrong_location_geometry_window_or_orbit():
    case = case_by_id("short_given")

    location, clock = _short_point_trace()
    location.calls[1].parsed["scenario"]["points"][0]["latitude"] = 40.0
    assert not case.checks(location, clock)["region"]

    geometry, clock = _short_point_trace()
    geometry.calls[1].parsed["scenario"]["satellites"][0]["instruments"][0][
        "field_of_regard"
    ] = 100.0
    assert not case.checks(geometry, clock)["geometry"]

    window, clock = _short_point_trace()
    window.calls[1].parsed["scenario"]["end_time"] = (
        clock.d0 + timedelta(days=2)
    ).isoformat()
    assert not case.checks(window, clock)["window"]

    invented, clock = _short_point_trace()
    invented.calls[1].parsed["scenario"]["satellites"][0]["orbit"]["elements"][0][
        "norad_cat_id"
    ] = 99999
    assert not case.checks(invented, clock)["orbit"]

    wrong_epoch, clock = _short_point_trace()
    wrong_epoch.calls[1].parsed["scenario"]["satellites"][0]["orbit"]["elements"][
        0
    ]["epoch"] = "2026-10-10T07:30:04.256064Z"
    assert not case.checks(wrong_epoch, clock)["orbit"]

    no_lookup, clock = _short_point_trace()
    no_lookup.calls.pop(0)
    assert not case.checks(no_lookup, clock)["orbit"]

    lookup_after, clock = _short_point_trace()
    lookup_after.calls.reverse()
    assert not case.checks(lookup_after, clock)["orbit"]

    by_norad, clock = _short_point_trace()
    by_norad.calls[0].args["satellite_identifier"] = "25994"
    assert all(case.checks(by_norad, clock).values())

    unreported, clock = _short_point_trace("The estimate is complete.")
    assert not case.checks(unreported, clock)["reported"]


def _explicit_point_trace(final="3 observations; longest gap 3600 s."):
    clock = fixed_clock()
    start = clock.d0
    end = start + timedelta(hours=12)
    summary = {
        "analysis_id": "point-2",
        "scenario": {
            "satellites": [
                {
                    "name": "TERRA",
                    "instruments": [
                        {"name": "MODIS", "field_of_regard": 110.0}
                    ],
                    "orbit": {
                        "type": "gp",
                        "elements": [
                            {
                                "norad_cat_id": 25994,
                                "epoch": "2026-10-09T07:30:04.256064Z",
                            }
                        ],
                    },
                },
                {
                    "name": "LANDSAT 9",
                    "instruments": [
                        {"name": "OLI-2", "field_of_regard": 15.0}
                    ],
                    "orbit": {
                        "type": "gp",
                        "elements": [
                            {
                                "norad_cat_id": 49260,
                                "epoch": "2026-10-08T11:00:00.000000Z",
                            }
                        ],
                    },
                },
            ],
            "points": [
                {"name": "Phoenix", "latitude": 33.4484, "longitude": -112.074},
                {"name": "Tempe", "latitude": 33.4255, "longitude": -111.94},
                {"name": "Denver", "latitude": 39.7392, "longitude": -104.9903},
            ],
            "start_time": start.isoformat(),
            "end_time": end.isoformat(),
        },
        "points": [
            {
                "metrics": {
                    "observation_count": 1,
                    "covered_seconds": 100.0,
                    "longest_gap_seconds": 3600.0,
                }
            }
            for _ in range(3)
        ],
    }
    trace = Trace(
        prompt=(
            "Use analyze_coverage for Phoenix, Tempe, and Denver with 110 and "
            "15 degree fields of regard."
        ),
        calls=[
            Call(
                "get_satellite_info",
                {"satellite_identifier": "Terra"},
                False,
                '{"norad_id":25994,"omm":[{"EPOCH":"2026-10-09T07:30:04.256064"}]}',
            ),
            Call(
                "get_satellite_info",
                {"satellite_identifier": "Landsat 9"},
                False,
                '{"norad_id":49260,"omm":[{"EPOCH":"2026-10-08T11:00:00.000000"}]}',
            ),
            Call("analyze_coverage", {"scenario": {}}, False, "{}", parsed=summary),
        ],
        final=final,
    )
    return trace, clock


def test_explicit_point_study_requires_two_catalog_orbits_and_three_points():
    case = case_by_id("point_study_explicit")

    valid, clock = _explicit_point_trace()
    assert all(case.checks(valid, clock).values()), case.checks(valid, clock)

    missing_satellite, clock = _explicit_point_trace()
    missing_satellite.calls[2].parsed["scenario"]["satellites"].pop()
    assert not case.checks(missing_satellite, clock)["geometry"]

    duplicate_satellite, clock = _explicit_point_trace()
    duplicate_satellite.calls[2].parsed["scenario"]["satellites"][1] = copy.deepcopy(
        duplicate_satellite.calls[2].parsed["scenario"]["satellites"][0]
    )
    checks = case.checks(duplicate_satellite, clock)
    assert not checks["geometry"] and not checks["orbit"]

    missing_point, clock = _explicit_point_trace()
    missing_point.calls[2].parsed["scenario"]["points"].pop()
    assert not case.checks(missing_point, clock)["points"]

    duplicate_point, clock = _explicit_point_trace()
    duplicate_point.calls[2].parsed["scenario"]["points"][1] = copy.deepcopy(
        duplicate_point.calls[2].parsed["scenario"]["points"][0]
    )
    assert not case.checks(duplicate_point, clock)["points"]

    wrong_orbit, clock = _explicit_point_trace()
    wrong_orbit.calls[2].parsed["scenario"]["satellites"][1]["orbit"]["elements"][
        0
    ]["norad_cat_id"] = 99999
    assert not case.checks(wrong_orbit, clock)["orbit"]

    wrong_epoch, clock = _explicit_point_trace()
    wrong_epoch.calls[2].parsed["scenario"]["satellites"][1]["orbit"]["elements"][
        0
    ]["epoch"] = "2026-10-09T11:00:00.000000Z"
    assert not case.checks(wrong_epoch, clock)["orbit"]

    lookup_after, clock = _explicit_point_trace()
    lookup_after.calls.reverse()
    assert not case.checks(lookup_after, clock)["orbit"]

    named_landsat, clock = _explicit_point_trace()
    named_landsat.calls[2].parsed["scenario"]["satellites"][1]["name"] = "Landsat-9"
    assert all(case.checks(named_landsat, clock).values())

    comma, clock = _explicit_point_trace("3 observations; longest gap 3,600 s.")
    assert all(case.checks(comma, clock).values())

    partial, clock = _explicit_point_trace("3 observations.")
    assert not case.checks(partial, clock)["reported"]

    single_point, clock = _explicit_point_trace(
        "1 observation at 03:01 UTC; its longest gap was 3600 s."
    )
    assert not case.checks(single_point, clock)["reported"]

    timestamp_only, clock = _explicit_point_trace(
        "The pass was at 03:00 UTC; the longest gap was 3600 s."
    )
    assert not case.checks(timestamp_only, clock)["reported"]

    non_max_gap, clock = _explicit_point_trace()
    non_max_gap.calls[2].parsed["points"][0]["metrics"][
        "longest_gap_seconds"
    ] = 3500.0
    non_max_gap.final = "3 observations; longest gap 3500 s."
    assert not case.checks(non_max_gap, clock)["reported"]

    unreported, clock = _explicit_point_trace("The study is complete.")
    assert not case.checks(unreported, clock)["reported"]


def _supported_lookup_trace(include_lookup=True):
    clock = fixed_clock()
    start = clock.d0
    end = start.replace(day=start.day + 1)
    summary = {
        "result_id": "result-2",
        "window_start_utc": start.isoformat(),
        "window_end_utc_exclusive": end.isoformat(),
        "roi_bbox": [-113.0, 32.0, -111.0, 35.0],
        "geometry_model": {
            "geometry_input_kind": "swath_width_km",
            "geometry_input_value": 2230.0,
        },
        "geometry_assessment": {
            "status": "supported",
            "source_text": "Scanning Technique: Swath 2230 km.",
            "explanation": "The study assumes continuous nadir-centered coverage.",
        },
    }
    calls = []
    if include_lookup:
        calls.append(
            Call(
                "resolve_instrument_geometry",
                {"instrument_identifier": "MODIS"},
                False,
                '{"geometry_candidates":[{"kind":"swath_width_km",'
                '"value":2230.0,"source_field":"Scanning Technique",'
                '"source_text":"Swath 2230 km."}]}',
            )
        )
    calls.append(Call("finish_access_run", {}, False, "{}", parsed=summary))
    return Trace(
        prompt=(
            "Look up MODIS. For this synthetic study, assume the selected swath "
            "is continuous and nadir-centered. Estimate Terra access over Phoenix "
            "for 24 hours starting 2026-01-02T00:00:00Z."
        ),
        calls=calls,
        final="The requested access estimate is complete.",
    ), clock


def test_lookup_resolution_requires_width_from_a_relevant_source_call():
    case = case_by_id("resolver_lookup_supported")
    sourced, clock = _supported_lookup_trace()
    checks = case.checks(sourced, clock)
    assert all(checks.values()), checks

    no_lookup, clock = _supported_lookup_trace(include_lookup=False)
    checks = case.checks(no_lookup, clock)
    assert checks["completed"]
    assert not checks["looked_up_geometry_source"]
    assert not all(checks.values())

    fabricated, clock = _supported_lookup_trace()
    fabricated.calls[-1].parsed["geometry_assessment"]["source_text"] = (
        "Scanning Technique: Swath 2230 km; continuous nadir support."
    )
    checks = case.checks(fabricated, clock)
    assert checks["sourced"]
    assert checks["assessment"]
    assert not checks["looked_up_geometry_source"]
    assert not all(checks.values())


def test_lookup_resolution_accepts_a_faithful_excerpt_of_the_candidate():
    case = case_by_id("resolver_lookup_supported")
    trace, clock = _supported_lookup_trace()
    trace.calls[0].text = (
        '{"geometry_candidates":[{"kind":"swath_width_km","value":2230.0,'
        '"source_field":"Scanning Technique","source_text":"Swath 2230 km. '
        "Whiskbroom scanning: a strip of 19.7 km width along-track is cross-track "
        'scanned every 2.956 s. The strip includes 16 parallel lines."}]}'
    )
    trace.calls[-1].parsed["geometry_assessment"]["source_text"] = (
        "Scanning Technique: Swath 2230 km. Whiskbroom scanning: a strip of 19.7 km "
        "width along-track is cross-track scanned every 2.956 s."
    )

    checks = case.checks(trace, clock)
    assert all(checks.values()), checks


def test_eval_geometry_check_handles_missing_converted_swath_value():
    clock = fixed_clock()
    case = case_by_id("resolver_lookup_supported", clock)
    start = clock.d0
    end = start.replace(day=start.day + 1)
    summary = {
        "result_id": "result-1",
        "window_start_utc": start.isoformat(),
        "window_end_utc_exclusive": end.isoformat(),
        "roi_bbox": [-113.0, 32.0, -111.0, 35.0],
        "geometry_model": {
            "geometry_input_kind": "field_of_regard_deg",
            "geometry_input_value": 110.0,
        },
        "geometry_assessment": {
            "status": "supported",
            "source_text": "A 110 degree field of regard.",
        },
    }
    trace = Trace(
        prompt=case.prompt,
        calls=[Call("finish_access_run", {}, False, "{}", parsed=summary)],
        final="The study completed.",
    )
    checks = case.checks(trace, clock)
    assert checks["completed"]
    assert checks["geometry"] is False
