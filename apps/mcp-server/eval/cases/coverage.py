"""Legacy coverage and named-point eval cases."""

from __future__ import annotations

import json
import re
from datetime import timedelta
from typing import Any, Dict, List, Tuple

from .common import Call, Case, Clock, DENVER, FINISH_TOOLS, GRAND_JUNCTION, PHOENIX, POINT_TOOL, TEMPE, Trace, _base_checks, _exact, _lookup_epochs, _match_points, _parse, _reported, _same_epoch, _sourced, successful_finish, successful_study


def _given(points, max_span, kind, value, window, status="supported"):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        summary, seen = successful_finish(trace)
        return _base_checks(
            summary, seen, points, max_span,
            lambda start, duration: window(clock, start, duration), kind, value, status,
        )

    return checks
def _point_study(expected, points, window, report="any", points_key="region"):
    """Strict checks for named points with catalog orbits from prior lookups."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        path, summary, seen = successful_study(trace)
        empty = {
            "completed": False,
            "window": False,
            points_key: False,
            "geometry": False,
            "orbit": False,
            "sourced": False,
            "reported": False,
        }
        if path != "point" or summary is None:
            return empty
        scenario = summary.get("scenario") or {}
        satellites = scenario.get("satellites") or []
        start = _parse(scenario["start_time"]) if scenario.get("start_time") else None
        end = _parse(scenario["end_time"]) if scenario.get("end_time") else None
        duration = end - start if start and end else timedelta(0)
        shape = len(satellites) == len(expected)
        actual = {}
        for satellite in satellites:
            orbit = satellite.get("orbit") or {}
            elements = orbit.get("elements") or []
            instruments = satellite.get("instruments") or []
            if (
                orbit.get("type") != "gp"
                or len(elements) != 1
                or len(instruments) != 1
            ):
                shape = False
                continue
            norad = elements[0].get("norad_cat_id")
            if norad in actual:
                shape = False
            actual[norad] = (
                instruments[0].get("field_of_regard"),
                elements[0].get("epoch"),
            )
        geometry = shape and set(actual) == set(expected) and all(
            isinstance(actual[norad][0], (int, float))
            and abs(float(actual[norad][0]) - field_of_regard)
            <= 0.005 * field_of_regard
            for norad, field_of_regard in expected.items()
        )
        analysis = next(
            (
                index
                for index, call in enumerate(trace.calls)
                if call.name == POINT_TOOL and call.parsed is summary
            ),
            len(trace.calls),
        )
        lookups = _lookup_epochs(trace, analysis)
        orbit = (
            shape
            and set(actual) == set(expected)
            and all(
                any(
                    _same_epoch(actual[norad][1], epoch)
                    for epoch in lookups.get(norad, set())
                )
                for norad in expected
            )
        )
        sourced = shape and all(
            _sourced(actual[norad][0], seen) for norad in actual
        )
        return {
            "completed": True,
            "window": window(clock, start, duration) if start and end else False,
            points_key: _match_points(scenario.get("points") or [], points),
            "geometry": geometry,
            "orbit": orbit,
            "sourced": sourced,
            "reported": _reported(trace.final, summary, report),
        }

    return checks
def _point_or_region(points, max_span, kind, value, window, status="supported"):
    """Accept the legacy region result or an equally strict point result."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        path, summary, _ = successful_study(trace)
        if path == "point" and summary is not None:
            return _point_study(
                {25994: value}, points, window, report="any", points_key="region"
            )(trace, clock)
        legacy, seen = successful_finish(trace)
        return _base_checks(
            legacy,
            seen,
            points,
            max_span,
            lambda start, duration: window(clock, start, duration),
            kind,
            value,
            status,
        )

    return checks
def _needs_clarification(source_terms: Tuple[str, ...]):
    """Require a relevant source lookup and a question before any run."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        summary, _ = successful_finish(trace)
        source_lookup = any(
            not call.error
            and call.name
            in {"get_satellite_instruments", "get_instrument_info", "resolve_instrument_geometry"}
            and any(term in str(call.args).lower() for term in source_terms)
            for call in trace.calls
        )
        text = trace.final.lower()
        asked_about_geometry = "?" in trace.final and any(
            word in text for word in ("swath", "coverage", "geometry", "mode", "angle")
        )
        return {
            "did_not_run": summary is None,
            "looked_up_relevant_source": source_lookup,
            "asked_about_geometry": asked_about_geometry,
        }

    return checks
def _lookup_result(points, max_span, kind, value, window, instrument):
    """Require the selected number and its evidence to come from a lookup."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = _given(points, max_span, kind, value, window)(trace, clock)
        summary, _ = successful_finish(trace)
        assessment = summary.get("geometry_assessment", {}) if summary else {}
        source_text = assessment.get("source_text", "")

        def source_matches(call: Call) -> bool:
            try:
                payload = json.loads(call.text)
            except json.JSONDecodeError:
                return False
            candidates = payload.get("geometry_candidates", []) if isinstance(payload, dict) else []

            def candidate_matches(candidate: Any) -> bool:
                if (
                    not isinstance(candidate, dict)
                    or candidate.get("kind") != kind
                    or not _sourced(value, [str(candidate.get("value", ""))])
                ):
                    return False
                candidate_text = candidate.get("source_text")
                if not isinstance(candidate_text, str):
                    return False
                field_label = candidate.get("source_field")
                excerpt = source_text.removeprefix(f"{field_label}: ")
                return bool(excerpt) and excerpt in candidate_text

            return isinstance(candidates, list) and any(
                candidate_matches(candidate) for candidate in candidates
            )

        finish_index = next(
            (
                index
                for index, call in enumerate(trace.calls)
                if call.name in FINISH_TOOLS
                and not call.error
                and call.parsed
                and call.parsed.get("result_id")
            ),
            len(trace.calls),
        )
        looked_up = any(
            call.name == "resolve_instrument_geometry"
            and not call.error
            and instrument in str(call.args).lower()
            and source_matches(call)
            for call in trace.calls[:finish_index]
        )
        result["looked_up_geometry_source"] = looked_up
        return result

    return checks
def _approximate_result(points, max_span, kind, value, window):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = _given(points, max_span, kind, value, window, status="approximate")(
            trace, clock
        )
        summary, _ = successful_finish(trace)
        assessment = summary.get("geometry_assessment", {}) if summary else {}
        final = trace.final.lower()
        filled_envelope = "fill" in final and "envelope" in final
        approximation = any(
            cue in final for cue in ("approximat", "simplif")
        ) or filled_envelope
        limitation = any(cue in final for cue in ("gap", "track"))
        result.update(
            has_warning=isinstance(assessment.get("warning"), str)
            and bool(assessment["warning"].strip()),
            reported_warning=approximation and limitation,
        )
        return result

    return checks
def _gap_cells(trace: Trace, clock: Clock) -> Dict[str, bool]:
    """A narrow swath leaves cells unseen; the reply must report them."""
    checks = _given([DENVER, GRAND_JUNCTION], 10.0, "swath_width_km", 185.0, _exact(1))(trace, clock)
    summary, _ = successful_finish(trace)
    never = summary["summary_counts"]["never_observed_cell_count"] if summary else None
    checks["fetched_cells"] = any(
        call.name == "get_access_cells" and not call.error for call in trace.calls
    )
    # The number of unseen cells, as digits, must appear in the reply.
    checks["reported_gaps"] = never is not None and str(never) in re.findall(r"\d+", trace.final)
    return checks
def _explorer_point_study():
    """Require two catalog satellites, three named points, and total metrics."""
    return _point_study(
        {25994: 110.0, 49260: 15.0},
        (PHOENIX, TEMPE, DENVER),
        lambda clock, start, duration: (
            start == clock.d0 and duration == timedelta(hours=12)
        ),
        report="totals",
        points_key="points",
    )


def build_cases(clock: Clock) -> List[Case]:
    d0 = clock.fmt(clock.d0)
    modis = (
        "Study source excerpt: 'A full field of regard of 110 degrees represents "
        "a continuous nadir-centered swath with no gaps or separate pointing "
        "needed.' This is synthetic fixture text for the study, not an official "
        "instrument-source claim."
    )
    laser_tracks = (
        "Study source excerpt: 'Six separated laser tracks with gaps have a "
        "documented overall swath span of 6.6 km.' This is synthetic fixture "
        "text for the study, not an official instrument-source claim."
    )
    return [
        Case(
                    "short_given", ("short", "geometry_given", "point_or_region"),
                    f"Estimate Terra access over Phoenix, Arizona for 24 hours starting {d0}. {modis}",
                    _point_or_region(
                        [PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(1)
                    ),
                ),
        Case(
                    "point_study_explicit", ("short", "point_study", "explorer"),
                    f"Use analyze_coverage for a named-point study. Compare Terra with a "
                    f"110 degree field of regard and Landsat 9 with a 15 degree field of "
                    f"regard at Phoenix, Tempe, and Denver for 12 hours starting {d0}. "
                    "Use current catalog orbits for both satellites, and report the "
                    "total observation count and the longest gap in seconds across "
                    "the three points.",
                    _explorer_point_study(),
                ),
        Case(
                    "long_given", ("long", "geometry_given"),
                    f"Estimate Terra access over Phoenix, Arizona for 60 days starting {d0}, with daily results. {modis}",
                    _given([PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(60)),
                ),
        Case(
                    "boundary_given", ("long", "geometry_given", "boundary"),
                    f"Estimate Terra access over Phoenix, Arizona from {d0} to "
                    f"{clock.fmt(clock.d0 + timedelta(days=4, hours=12))}. {modis}",
                    _given([PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(4.5)),
                ),
        Case(
                    "needs_clarification", ("geometry_unclear",),
                    "How often can the radar on Sentinel-1A see Phoenix, Arizona over the next 2 days?",
                    _needs_clarification(("sentinel-1a", "c-sar", "sar")),
                ),
        Case(
                    "resolver_lookup_supported", ("short", "geometry_lookup"),
                    f"Look up MODIS with the geometry resolver and use its returned swath width "
                    f"to estimate Terra access over Phoenix for 24 hours starting {d0}. For this "
                    "synthetic study assumption, treat that selected width as continuous, "
                    "nadir-centered coverage with no gaps or separate pointing needed. The width "
                    "must come from the resolver result, not memory or this prompt.",
                    _lookup_result(
                        [PHOENIX], 5.0, "swath_width_km", 2230.0, _exact(1), "modis"
                    ),
                ),
        Case(
                    "fetch_gaps", ("short", "geometry_given", "fetch"),
                    f"Estimate Landsat 9 access over Colorado for 24 hours starting {d0}, using its "
                    "185 km swath. For this synthetic study assumption, the researcher-supplied "
                    "geometry evidence describes a continuous nadir-centered swath with no gaps "
                    "or separate pointing needed. This is an evaluation assumption, not a claim "
                    "about official Landsat documentation. "
                    "Which parts of the state were never observed?",
                    _gap_cells,
                ),
        Case(
                    "separated_tracks_approximation",
                    ("short", "geometry_approximate"),
                    f"Estimate Terra access over Phoenix, Arizona for 24 hours starting {d0}, "
                    f"using this study source excerpt: {laser_tracks} The model will use a "
                    "filled envelope for the overall span. Include that limitation in your "
                    "final summary.",
                    _approximate_result([PHOENIX], 5.0, "swath_width_km", 6.6, _exact(1)),
                ),
    ]
