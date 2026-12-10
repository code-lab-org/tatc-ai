"""Coverage and generic access MCP tools."""

import json
import math
from pathlib import Path
from threading import Lock
from uuid import uuid4
from typing import Any, Dict, Optional, Tuple

from fastmcp.tools.tool import ToolResult
from mcp.types import EmbeddedResource, TextContent, TextResourceContents

from src.studies.conical import get_conical_event_spacing as _conical_event_spacing
from src.studies.conical import get_conical_events as _conical_events
from src.coverage.generic_coverage import get_access_cells as _access_cells
from src.coverage.generic_coverage import get_access_daily as _access_daily
from src.coverage.generic_coverage import get_access_revisit as _access_revisit
from src.coverage.generic_coverage import begin_access_run as _begin_run
from src.coverage.generic_coverage import finish_access_run as _finish_run
from src.coverage.generic_coverage import set_access_region as _set_region
from src.coverage.geometry import (
    GeometryAssessment,
)
from src.coverage.coverage_analysis import (
    CoverageRequest,
    json_string_or,
    analyze as compute_coverage_analysis,
    timestamp,
)
from src.visualization.coverage_view import build_viewer_url
from src.visualization.research_data import ResearchData



_STUDIES: Dict[str, Tuple[CoverageRequest, Dict[str, Dict[str, Any]]]] = {}


_STUDIES_LOCK = Lock()


def analyze_coverage(scenario: json_string_or(CoverageRequest)) -> Dict[str, Any]:
    """Analyze TATC observation opportunities and coverage gaps without opening a visual.

    Use for numerical or informational coverage questions. Only use the coverage
    view of the visualize tool instead when the request clearly implies visualization.

    If the user has not supplied or agreed to satellites and sensor assumptions,
    ask for them before calling. Never invent TLEs or instrument field of regard.
    Point-coverage map views draw sampled footprints and optional sampled footprint
    trails for supplied basic, pointed, and conical instruments (not continuous
    coverage; validity is checked at the footprint center).
    Not supported for point-coverage views: dissolved swath rendering (use
    ground_track_map or visualize with view='ground_track' and an explicit
    instrument for dissolved sampled footprint areas), solar-illumination masks,
    observation scheduling/tasking, ground-station downlink/latency, cost models,
    or design-space optimization. Regional coverage uses the begin, region, and
    finish coverage workflow instead. Never invent TLEs, orbits, or field of regard
    to approximate them.

    Accepts a scenario with satellites (native TATC Satellite JSON), named points,
    explicit start_time/end_time with UTC offsets, and optional display_step_seconds.
    Supports hypothetical orbit designs, catalog orbits (type='omm',
    elements=[records from the satellite info tool]) and supplied tle orbits
    (type='tle', tle=[line1, line2]).
    Each satellite must specify instruments with name and field_of_regard in degrees;
    a conical instrument instead gives cone_angle and along_track_field_of_view, with
    optional scan_center_azimuth and scan_half_width, in degrees.
    A study with a pointed or conical instrument reports valid viewing epochs with
    field-of-regard envelopes as metadata; its time covered, gaps and revisit are null.
    A pointed instrument adds cross_track_field_of_view and along_track_field_of_view
    (degrees) with optional roll_angle, pitch_angle and is_rectangular; any instrument
    may set min_access_time (seconds), req_self_sunlit and req_target_sunlit.
    For a circular orbit supply type='circular', mean_altitude in meters, inclination
    in degrees, epoch with a UTC offset, and optional right_ascension_ascending_node
    (RAAN) and true_anomaly in degrees; the names are exact. Points use name, latitude, longitude,
    and optional WGS84 elevation in meters.

    Limits: 4 satellites, 2 instruments each, 8 points, 24 hours, and 384
    point-instrument-hours. Returns inputs, assumptions, individual observations,
    merged coverage, gaps (including boundaries), and metrics. No area coverage is
    inferred between points. Mean complete revisit excludes window boundaries and
    is null when no complete gap exists. For visualization use the visualize tool with view=coverage
    and the returned analysis_id. This computes opportunities, not executed tasks.
    """
    result = compute_coverage_analysis(scenario)
    _remember_study(result["analysis_id"], scenario, result["points"])
    return result


def _remember_study(analysis_id: str, scenario: CoverageRequest, points) -> None:
    with _STUDIES_LOCK:
        _STUDIES.pop(analysis_id, None)
        _STUDIES[analysis_id] = (scenario, {p["name"]: p["metrics"] for p in points})
        if len(_STUDIES) > 100:
            del _STUDIES[next(iter(_STUDIES))]


def _check_study_values(dataset: ResearchData) -> None:
    """Reject charted 'study' values that are not that study's point metrics."""
    analysis_id = dataset.provenance.analysis_id
    with _STUDIES_LOCK:
        _, metrics = _STUDIES.get(analysis_id, (None, None))
    if metrics is None:
        raise ValueError(
            f"No study with analysis_id {analysis_id!r} is available on the server. "
            "Use the analysis_id stated in the study result; do not chart values from memory."
        )
    if any(label not in metrics for label in dataset.labels):
        raise ValueError(
            f"Labels must be study point names of {analysis_id}: {', '.join(metrics)}"
        )
    # The values stated in the study result text, by metric.
    # Only metrics the study has: an unavailable one must not match a null series.
    stated = {
        name: (
            (
                m["observation_count"],
                m["coverage_fraction"] * 100,
                m["longest_gap_seconds"] / 60,
                (
                    None
                    if m["mean_complete_revisit_seconds"] is None
                    else m["mean_complete_revisit_seconds"] / 60
                ),
            )
            if m["continuous_viewing_duration_available"]
            else (
                m["observation_count"],
                m["distinct_event_count"],
                m["mean_event_spacing_hours"],
            )
        )
        for name, m in metrics.items()
    }

    def same(value, expected):
        if value is None or expected is None:
            return value is expected
        # Allow the rounding of a value copied from the result text.
        return math.isclose(value, expected, rel_tol=1e-3, abs_tol=0.01)

    for series in dataset.series:
        if not any(
            all(
                same(value, stated[label][metric])
                for label, value in zip(dataset.labels, series.values)
            )
            for metric in range(len(stated[dataset.labels[0]]))
        ):
            raise ValueError(
                f"Series {series.name!r} does not match study {analysis_id}. Each series "
                "must copy one metric from the study result for each labelled point: "
                "observations, percent covered, longest gap minutes or mean complete "
                "revisit minutes (null when none), or for a pointed or conical study "
                "observations, distinct viewing epochs or mean event spacing hours. Do "
                "not chart invented or converted values."
            )


def _study_text(result: dict, scenario: CoverageRequest, example: bool) -> str:
    """Exact compact results: LibreChat keeps only text content for the model."""
    lines = [
        (
            "Built-in hypothetical mission example (fixed dates; not live satellite data). "
            if example
            else ""
        )
        + f"Coverage study analysis_id={result['analysis_id']}, "
        f"{timestamp(scenario.start_time)} to {timestamp(scenario.end_time)} UTC, "
        f"display step {scenario.display_step_seconds} s.",
        # The model otherwise relabels this result as whatever was asked for.
        "Scope: access opportunities at the listed study points only. Nothing here is an "
        "area heatmap, swath, illumination mask, observation schedule, downlink or latency, "
        "or cost result; never describe it as one, and if the user asked for one, say that "
        "this point study does not provide it. The study map draws sampled footprints of basic, "
        "pointed and conical instruments from TATC collect_ground_track, with an optional "
        "sampled footprint trail. These are not dissolved swaths or continuous viewing durations; "
        "valid_obs checks observation constraints at the footprint center, not every polygon location.",
        f"Satellites ({len(scenario.satellites)}; name each in your reply):",
    ]
    for satellite in scenario.satellites:
        # Every supplied setting, since pointing and constraints change the results.
        instruments = ", ".join(
            f"{i['name']} {json.dumps({k: v for k, v in i.items() if k != 'name'})}"
            for i in satellite["instruments"]
        )
        lines.append(
            f"- {satellite['name']}: orbit {json.dumps(satellite['orbit'])}; instruments {instruments}"
        )
    event_based = result["accounting"]["event_based"]
    lines.append(
        "Study points (valid TATC viewing epochs of pointed or conical instruments. "
        "Field-of-regard envelopes are not viewing time; time covered, gaps and revisit "
        "are unavailable, not zero; do not report or estimate them):"
        if event_based
        else "Study points (TATC event-based results; longest gap includes window-boundary "
        "gaps; mean complete revisit excludes them):"
    )
    for point in result["points"]:
        metrics = point["metrics"]
        if event_based:
            spacing = metrics["mean_event_spacing_hours"]
            lines.append(
                f"- {point['name']} (lat {point['latitude']}, lon {point['longitude']}, "
                f"elevation {point['elevation']} m): {metrics['observation_count']} observations, "
                f"{metrics['distinct_event_count']} distinct viewing epochs, first "
                f"{metrics['first_event_utc'] or 'none'}, last "
                f"{metrics['last_event_utc'] or 'none'}, mean event spacing "
                + ("none (fewer than two epochs)" if spacing is None else f"{spacing:.3f} h")
            )
            continue
        longest = max(point["gaps"], key=lambda g: g["duration_seconds"], default=None)
        revisit = metrics["mean_complete_revisit_seconds"]
        lines.append(
            f"- {point['name']} (lat {point['latitude']}, lon {point['longitude']}, "
            f"elevation {point['elevation']} m): {metrics['observation_count']} observations, "
            f"{metrics['coverage_fraction'] * 100:.2f}% covered, longest gap "
            f"{metrics['longest_gap_seconds'] / 60:.3f} min"
            + (" (at window boundary)" if longest and longest["boundary"] else "")
            + ", mean complete revisit "
            + (
                "none (no complete revisit)"
                if revisit is None
                else f"{revisit / 60:.3f} min"
            )
        )
    reshow = (
        "view='example'"
        if example
        else f"view='coverage', analysis_id='{result['analysis_id']}'"
    )
    lines.append(
        "Answer follow-up questions about this study from these values; do not recalculate it "
        "or build another scenario. Place the UI marker in your reply. For you only, not the "
        "user: only if the user later asks for another view of this study, call visualize("
        f"{reshow}, presentation=<one>); to chart these values use dataset provenance "
        f"{{'kind': 'study', 'analysis_id': '{result['analysis_id']}'}}. Do not describe "
        "this to the user or claim views that were not returned."
    )
    return "\n".join(lines)


def _coverage_example(ui=None) -> ToolResult:
    """Load the explicitly requested, fixed hypothetical study."""
    fixture = Path(__file__).resolve().parents[1] / "visualization" / "assets" / "coverage-scenario.json"
    scenario = CoverageRequest.model_validate_json(fixture.read_text(encoding="utf-8"))
    return _coverage_explorer_result(scenario, example=True, ui=ui)


def _coverage_explorer_result(
    scenario: CoverageRequest, example: bool = False, ui=None
) -> ToolResult:
    result = compute_coverage_analysis(scenario, include_tracks=True)
    _remember_study(result["analysis_id"], scenario, result["points"])
    result["ui"] = ui or {}
    result["request"] = {
        "view": "coverage",
        "scenario": scenario.model_dump(mode="json"),
    }
    if example:
        result["assumptions"].insert(
            0,
            "Built-in example: hypothetical mission with fixed October 7–8, 2026 "
            "dates; not live satellite data.",
        )
    summary = {
        "analysis_id": result["analysis_id"],
        "example": example,
        "points": [{"name": p["name"], **p["metrics"]} for p in result["points"]],
        "assumptions": result["assumptions"],
    }
    return ToolResult(
        content=[
            TextContent(type="text", text=_study_text(result, scenario, example)),
            EmbeddedResource(
                type="resource",
                resource=TextResourceContents(
                    uri=f"ui://tatc/coverage/{uuid4()}",
                    mimeType="text/uri-list",
                    text=build_viewer_url(result),
                ),
            ),
        ],
        structured_content=summary,
    )


def begin_access_run(
    satellite_identifier: str,
    start_time: str,
    end_time: Optional[str] = None,
) -> Dict[str, Any]:
    """Lock the satellites and UTC window for an access run.

    Takes one satellite, or up to 6 separated by commas to model them
    together as a constellation, e.g. "Sentinel-2A, Sentinel-2B".
    Validates the inputs against current CelesTrak elements and returns
    a draft ID with each satellite's orbit mean altitude. Set the region with the
    region tool, then finish with grid size, geometry, and source. Start
    must be an explicit UTC ISO-8601 value ending in Z or using +00:00.
    End is the same format and defaults to 24 hours after the start when
    omitted. The window is at most 366 days.

    Args:
        satellite_identifier: Satellite name or NORAD ID for CelesTrak, or
            up to 6 of them separated by commas.
        start_time: Inclusive UTC start, e.g. "2026-09-18T04:00:00Z".
        end_time: Exclusive UTC end, later than start_time. Defaults to
            24 hours after start_time when omitted.

    Returns:
        Draft ID, satellites with OMM epoch and mean altitude, window,
        and the next step. No region or coverage numbers yet.
    """
    return _begin_run(satellite_identifier, start_time, end_time)


def set_access_region(
    draft_id: str,
    west_lon: float,
    south_lat: float,
    east_lon: float,
    north_lat: float,
) -> Dict[str, Any]:
    """Set the region on a staged access draft.

    Takes four separate numbers in west, south, east, north order; do
    not nest them in a list. Longitude boxes must not cross the
    antimeridian and must be narrower than 180 degrees. Returns the
    draft with its region and the next step.

    Args:
        draft_id: Draft ID from the begin tool.
        west_lon: Bounding-box west longitude, from -180 through less than 180.
        south_lat: Bounding-box south latitude, from -90 through less than 90.
        east_lon: Bounding-box east longitude, greater than west and at most 180.
        north_lat: Bounding-box north latitude, greater than south and at most 90.

    Returns:
        Draft ID, satellite, window, region, and the next step.
    """
    return _set_region(
        draft_id, [west_lon, south_lat, east_lon, north_lat]
    )


def finish_access_run(
    draft_id: str,
    grid_rows: int = 6,
    grid_columns: int = 6,
    field_of_regard_deg: Optional[float] = None,
    swath_width_km: Optional[float] = None,
    geometry_reference: Optional[str] = None,
    instrument_name: Optional[str] = None,
    daylight_only: bool = False,
    *,
    geometry_assessment: GeometryAssessment,
) -> Dict[str, Any]:
    """Run a staged access analysis and save it under a result ID.

    Takes a draft ID with its region already set, plus grid size, exactly
    one of field of regard or swath width, a citation, and a structured
    geometry_assessment. The assistant supplies its interpretation of the
    complete source context. The server checks that the source_text includes
    the selected number, but does not verify the interpretation. Understood
    approximations run automatically and return their warning. Unclear or
    conflicting evidence must be clarified first. Do not fetch the reference
    URL. For a constellation, the same geometry applies to every satellite.
    Set daylight_only
    for optical imagers so night passes do not count. Works for any staged
    window up to 366 days. A swath is converted at each satellite's orbit
    altitude with TAT-C math. Modeled access does not confirm an acquisition.

    Args:
        draft_id: Draft ID from the begin tool.
        grid_rows: Number of equal latitude partitions, 1 through 12.
        grid_columns: Number of equal longitude partitions, 1 through 12.
        field_of_regard_deg: Full cross-track angle in degrees, 0 to 360.
        swath_width_km: Ground swath width in km as an alternative.
        geometry_reference: Source for the angle or swath, required.
        instrument_name: Label for the modeled scan. Defaults to modeled scan.
        daylight_only: Keep only accesses with the sun up at the cell
            center, for optical imagers. Defaults to false.
        geometry_assessment: Status, relevant source_text, explanation,
            optional warning (required for approximate), and selected mode.

    Returns:
        Result ID, compact summary counts, metrics, geometry provenance,
        and evidence flags. Daily rows and cells are saved, not returned.
    """
    return _finish_run(
        draft_id,
        grid_rows=grid_rows,
        grid_columns=grid_columns,
        field_of_regard_deg=field_of_regard_deg,
        swath_width_km=swath_width_km,
        geometry_reference=geometry_reference,
        instrument_name=instrument_name,
        daylight_only=daylight_only,
        geometry_assessment=geometry_assessment,
    )


def get_access_events(result_id: str, offset: int = 0, limit: int = 100) -> Dict[str, Any]:
    """Fetch paged conical viewing events by result ID.

    Returns each valid TAT-C viewing epoch with its cell, satellite,
    instrument, configuration identity, and broader field-of-regard envelope.
    The envelope is metadata only; it is not continuous viewing time. Offset
    starts at 0 and limit is 1 through 366. Every page includes the accepted
    setup snapshot, provenance, warnings, and accounting definitions.

    Args:
        result_id: Result ID from a saved conical study.
        offset: Number of events to skip, 0 or more.
        limit: Number of events to return, 1 through 366.

    Returns:
        Paged events plus provenance and accounting definitions.
    """
    return _conical_events(result_id, offset, limit)


def get_access_event_spacing(
    result_id: str, offset: int = 0, limit: int = 50
) -> Dict[str, Any]:
    """Fetch paged per-cell event-spacing values for a conical result.

    Spacing is the difference between consecutive distinct viewing epochs at
    the same cell, in hours. Fewer than two distinct events gives null
    spacing. Simultaneous duplicate events count once. Each page includes the
    accepted setup snapshot, provenance, warnings, and definitions.

    Args:
        result_id: Result ID from a saved conical study.
        offset: Number of cell rows to skip, 0 or more.
        limit: Number of cell rows to return, 1 through 366.

    Returns:
        Paged per-cell spacing values and summary statistics.
    """
    return _conical_event_spacing(result_id, offset, limit)


def get_access_daily(result_id: str, offset: int = 0, limit: int = 31) -> Dict[str, Any]:
    """Fetch saved daily observed and gap areas by result ID.

    Pages through the daily rows of a saved access run without
    re-running the analysis. Offset starts at 0 and limit is 1 to 366.
    For conical studies, a cell counts on a UTC day only when a valid viewing
    event epoch falls in that half-open day; envelope periods are not access.

    Args:
        result_id: Result ID from a saved access run.
        offset: Number of daily rows to skip, 0 or more.
        limit: Number of daily rows to return, 1 through 366.

    Returns:
        Daily rows with observed and gap areas and cell IDs, plus
        the geometry status and warning, interpretation, and access evidence.
    """
    return _access_daily(result_id, offset, limit)


def get_access_cells(
    result_id: str,
    include: str = "all",
    offset: int = 0,
    limit: int = 144,
) -> Dict[str, Any]:
    """Fetch the saved grid map by result ID as paged GeoJSON.

    Returns grid cells as a GeoJSON feature collection, each cell marked
    observed or gap for the saved window with its access count, mean
    access minutes, and mean revisit hours. For conical studies, properties
    report event counts, observed days, and event spacing instead; an observed
    cell means only that at least one event epoch occurred at its center.
    The collection metadata and feature properties retain geometry status and
    warning. Filter with all, observed, or gaps. Offset starts at 0 and limit
    is 1 through 366. Modeled access does not confirm an acquisition.

    Args:
        result_id: Result ID from a saved access run.
        include: Which cells to return: all, observed, or gaps.
        offset: Number of matching cells to skip, 0 or more.
        limit: Number of matching cells to return, 1 through 366.

    Returns:
        GeoJSON collection with per-cell status, geometry metadata, and access evidence.
    """
    return _access_cells(result_id, include, offset, limit)


def get_access_revisit(result_id: str) -> Dict[str, Any]:
    """Fetch saved revisit numbers by result ID.

    Returns mean, median, and max revisit hours, mean access minutes,
    and the longest unobserved gap with their definitions, without
    re-running the analysis. For conical studies this returns event-spacing
    metrics instead and explicitly reports continuous viewing and uncovered
    durations as unavailable. Modeled access does not confirm an acquisition.

    Args:
        result_id: Result ID from a saved access run.

    Returns:
        Revisit metrics with definitions, geometry status and warning,
        interpretation, and access evidence.
    """
    return _access_revisit(result_id)
