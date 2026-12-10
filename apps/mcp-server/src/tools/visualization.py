"""Ground-track and research visualization MCP tools."""

import json
import math
from datetime import timedelta, timezone
from uuid import UUID, uuid4
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

from fastmcp.tools.tool import ToolResult
from mcp.types import EmbeddedResource, TextContent, TextResourceContents
from pydantic import Field

from src.clients import celestrak_client
from src.coverage.coverage_analysis import (
    CoverageRequest,
    json_string_or,
    sample_orbit,
    timestamp,
)
from src.visualization.coverage_view import build_viewer_url
from src.visualization.research_data import ResearchData
from src.visualization.ground_track_view import build_ground_track_scene
from src.utils.schema_formatter import format_ground_track_response
from src.coverage.tatc_integration import (
    create_orbit_from_omm,
    generate_ground_track as compute_ground_track,
)
from src.tools.time import _utcnow_naive, parse_duration, parse_time_input
from src.tools.coverage import (
    _STUDIES, _STUDIES_LOCK, _check_study_values, _coverage_example,
    _coverage_explorer_result,
)
from src.utils.validation import (
    validate_ground_track_sample_count,
    validate_step_interval,
    validate_time_range,
)



def _compute_ground_track(
    satellite_identifier: str,
    start_time: Optional[str] = None,
    duration: Optional[str] = None,
    step_interval: Optional[str] = None,
    include_footprint: bool = False,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """Return the satellite info and its ground track telemetry."""
    start_time_dt = (
        _utcnow_naive() if start_time is None else parse_time_input(start_time)
    )
    duration_delta = (
        timedelta(hours=1) if duration is None else parse_duration(duration)
    )
    step_seconds = (
        60.0 if step_interval is None else parse_duration(step_interval).total_seconds()
    )

    end_time_dt = start_time_dt + duration_delta
    start_time_dt, end_time_dt = validate_time_range(start_time_dt, end_time_dt)
    step_seconds = validate_step_interval(step_seconds)
    validate_ground_track_sample_count(start_time_dt, end_time_dt, step_seconds)

    sat_info = celestrak_client.get_satellite_info(satellite_identifier)
    satellite = create_orbit_from_omm(sat_info["omm"])
    # Footprints are 86%+ of the payload and models rendering tables never
    # need them, so they are opt-in. Skipping also saves the compute.
    ground_track = compute_ground_track(
        satellite, start_time_dt, end_time_dt, step_seconds,
        include_footprint=include_footprint,
    )
    messages = format_ground_track_response(str(sat_info["norad_id"]), ground_track)
    return sat_info, messages


def generate_ground_track(
    satellite_identifier: str,
    start_time: Optional[str] = None,
    duration: Optional[str] = None,
    step_interval: Optional[str] = None,
    include_footprint: bool = False,
) -> List[Dict[str, Any]]:
    """Generate a satellite ground track over a time period. To show it on an
    interactive map, use the ground track map tool instead.

    Args:
        satellite_identifier: Satellite name (e.g., "ISS", "Hubble") or NORAD ID.
        start_time: Start time as ISO-8601, "now", or relative like "in one hour".
            Defaults to "now".
        duration: How long to generate, e.g. "1 hour" or "60 minutes".
            Defaults to 1 hour. Maximum 30 days and 2000 output points.
        step_interval: Time step between points, e.g. "30 sec" or "1 minute".
            Defaults to 1 minute. Between 1 second and 1 hour.
        include_footprint: Include footprint_geojson per point: the ground
            area inside a 60 degree cone under the satellite, from TAT-C, as
            a Polygon or a MultiPolygon split at the antimeridian. Defaults to
            False: footprints are ~86% of the payload and tabular answers never
            need them.

    Returns:
        Telemetry objects with id, time (ISO-8601 UTC), position_lla
        (lat_deg, lon_deg, alt_m), and optional footprint_geojson.
    """
    _, messages = _compute_ground_track(
        satellite_identifier, start_time, duration, step_interval,
        include_footprint,
    )
    return messages


def ground_track_map(
    satellite_identifier: str,
    start_time: Optional[str] = None,
    duration: Optional[str] = None,
    step_interval: Optional[str] = None,
    instrument: Optional[dict[str, Any]] = None,
    dissolve_orbits: bool = True,
) -> ToolResult:
    """Visualize, map, or plot a satellite ground track in the Cesium Study pane.

    Opens a 2D map with 3D playback, sampled-position table and CSV export.
    Without instrument, shows only the orbit and ground-track line: no sensor
    coverage is inferred. Supply a researcher-agreed native TATC instrument to
    draw dissolved sampled footprints using compute_ground_track. Basic sensors
    require name and field_of_regard; pointed sensors add cross/along-track FOV;
    conical sensors require name, cone_angle and along_track_field_of_view.
    Never invent sensor geometry. Dissolved samples are not continuous coverage.

    Args:
        satellite_identifier: Resolved satellite name or NORAD ID.
        start_time: ISO-8601, now, or relative time; defaults to now.
        duration: Defaults to 1 hour; positive and at most 30 days/2000 samples.
        step_interval: Defaults to 1 minute; from 1 second to 1 hour.
        instrument: Optional explicit native TATC instrument JSON; no default cone.
        dissolve_orbits: True combines the window; False keeps separate orbit groups.
    """
    return _ground_track_view(
        satellite_identifier,
        start_time or "now",
        duration or "1 hour",
        step_interval or "1 minute",
        instrument,
        dissolve_orbits,
    )


def _ground_track_view(
    identifier,
    start_time,
    duration,
    step_interval,
    instrument=None,
    dissolve_orbits=True,
    ui=None,
):
    start = parse_time_input(start_time).replace(tzinfo=timezone.utc)
    end = start + parse_duration(duration)
    step = parse_duration(step_interval).total_seconds()
    # Preserve the existing ground-track limits rather than route through the
    # more restrictive orbit-view defaults (24 hours, 30–300-second samples).
    info, messages = _compute_ground_track(
        identifier, timestamp(start), duration, step_interval
    )
    result = build_ground_track_scene(
        info,
        messages,
        start,
        end,
        step,
        instrument,
        dissolve_orbits,
        ui
        or {
            "presentation": "map2d",
            "view": "ground_track",
            "workspace_id": str(uuid4()),
        },
    )
    result["request"] = {
        "view": "ground_track",
        "satellite_identifiers": [identifier],
        "start_time": timestamp(start),
        "duration": duration,
        "step_interval": step_interval,
        "instrument": instrument,
        "dissolve_orbits": dissolve_orbits,
    }
    summary = (
        f"Ground track of {info['name']} (NORAD {info['norad_id']}) in the Cesium Study pane, "
        f"{timestamp(start)} to {timestamp(end)}, {len(messages)} points, sampled every {step:g} s. "
        f"Element epoch {result['scenario']['satellites'][0]['orbit_epoch']}. "
        + (
            f"TATC dissolved sampled footprint area for {instrument['name']}: "
            f"{len(result['ground_area']['features'])} polygon groups; not continuous coverage. "
            if instrument
            else "No instrument supplied; no sensor coverage or assumed footprint. "
        )
        + "Place the UI marker in your reply."
    )
    return ToolResult(
        content=[
            TextContent(type="text", text=summary),
            EmbeddedResource(
                type="resource",
                resource=TextResourceContents(
                    uri=f"ui://tatc/ground-track/{info['norad_id']}/{uuid4()}",
                    mimeType="text/uri-list",
                    text=build_viewer_url(result),
                ),
            ),
        ],
        structured_content={
            "start_time": timestamp(start),
            "end_time": timestamp(end),
            "sample_count": len(messages),
            "has_instrument": instrument is not None,
        },
    )


def visualize(
    view: Literal["orbit", "coverage", "example", "data", "ground_track"],
    satellite_identifiers: Optional[list[str]] = None,
    scenario: Optional[json_string_or(CoverageRequest)] = None,
    dataset: Optional[json_string_or(ResearchData)] = None,
    presentation: Optional[
        Literal["overview", "timeline", "table", "map2d", "simulation3d"]
    ] = None,
    analysis_id: Optional[str] = None,
    # Plain strings and ints: LibreChat hides schema errors from the model, so
    # these are validated below with messages it can act on.
    workspace_id: Optional[str] = None,
    start_time: Optional[str] = None,
    duration: Optional[str] = None,
    display_step_seconds: Optional[int] = None,
    step_interval: Optional[str] = None,
    instrument: Optional[dict[str, Any]] = None,
    dissolve_orbits: bool = True,
) -> ToolResult:
    """Create an interactive research workspace; choose the output for the question.

    This is not a keyword-triggered simulation tool. Use only when a visual or
    interactive study is wanted. Do not call it for requests to write code, or
    for text and numbers. Use conversation context; clarify only missing facts
    that affect the result. A place and date alone are not a coverage study: ask
    which satellites and sensors to use. Never invent measurements or sensor assumptions.
    Point-coverage map views draw sampled footprints and optional sampled footprint
    trails for supplied basic, pointed, and conical instruments (not continuous
    coverage; validity is checked at the footprint center).
    Not supported for point-coverage views: dissolved swath rendering (use
    ground_track_map or view='ground_track' with an explicit instrument for
    dissolved sampled footprint areas), solar-illumination masks, observation
    scheduling/tasking, ground-station downlink/latency, cost models, or
    design-space optimization. Regional coverage uses the begin, region, and
    finish coverage workflow instead. Never invent TLEs, orbits, or field of regard
    to approximate them.

    presentation selects the initial view: overview for comparisons/charts,
    timeline for observation and gap timing, table for exact values, map2d for
    geographic context, simulation3d for orbital motion/spatial geometry. Charts
    and tables do not load Cesium. All views share the same study pane and data.

    view='data': dataset contains named numeric series aligned to labels, a common
    unit, kind ('line' for a requested line chart, else 'bar') and provenance. Only
    values the user typed (provenance kind 'user') or metrics of a coverage study
    (kind 'study' with its analysis_id; labels are its point names) may be charted;
    study values are checked. Source attribution is optional;
    omit it when the prompt directly supplies the values. Use one data call for
    such plots; no satellite lookup or coverage calculation is needed. Supports
    overview (a labelled chart with axes) or table. Never invent values or sources.

    view='coverage': supply the complete agreed scenario: TATC satellites with
    explicit instruments (name and field_of_regard, or for a conical instrument
    cone_angle and along_track_field_of_view; circular orbit fields: type, mean_altitude, inclination,
    right_ascension_ascending_node, true_anomaly, epoch), study-point coordinates,
    UTC start/end, and optional display_step_seconds. Supports all presentations; defaults to overview.
    Missing mission or sensor inputs require clarification. Study-point coverage
    is not regional coverage. Use analyze_coverage for numerical results alone.
    To re-show an earlier study, pass its analysis_id instead of scenario.

    view='ground_track': re-show or rerun a ground-track map with exactly one
    satellite_identifiers entry, optional step_interval (1 second–1 hour),
    start_time/duration (up to 30 days and 2000 samples), explicit instrument and
    dissolve_orbits. No sensor geometry is assumed. Supports overview/table/map2d/simulation3d.

    view='orbit': supply 1–4 resolved satellite identifiers. Optional start_time
    defaults to now, duration to '1 hour', sampling to 60 seconds; report defaults.
    Uses current CelesTrak GP elements. Supports altitude overview, sampled-position table,
    map2d and simulation3d (default); no sensor or coverage is inferred.

    view='example': explicitly requested hypothetical coverage example, with no
    custom mission inputs; presentation may be selected. Never substitute it for
    a user scenario. Coverage/example/orbit views are at most 24 hours/6000 display samples.
    Explain limits and ask before changing the requested scope.
    workspace_id is only for UI rerun intents, copied from their params; omit it otherwise.
    """
    if workspace_id is not None:
        try:
            workspace_id = str(UUID(workspace_id))
        except ValueError:
            raise ValueError(
                f"workspace_id {workspace_id!r} is not a workspace UUID. It is only "
                "copied from UI rerun intent params; it is not the UI marker ID. "
                "Call again without workspace_id."
            ) from None
    if analysis_id is not None and view != "coverage":
        raise ValueError(
            "analysis_id re-shows an earlier study with view='coverage'. "
            "For the built-in example use view='example' without analysis_id"
        )
    ui = {
        "presentation": presentation
        or ("simulation3d" if view == "orbit" else "overview"),
        "workspace_id": workspace_id or str(uuid4()),
        "view": view,
    }
    if view == "ground_track":
        if not satellite_identifiers or len(satellite_identifiers) != 1:
            raise ValueError(
                "Ground-track view requires exactly one resolved satellite_identifier"
            )
        if any(
            x is not None
            for x in (scenario, dataset, analysis_id, display_step_seconds)
        ):
            raise ValueError(
                "Ground-track view uses step_interval and optional instrument, not coverage/data inputs"
            )
        if ui["presentation"] == "timeline":
            raise ValueError(
                "Ground-track geometry has no point observation/gap timeline"
            )
        if presentation is None:
            ui["presentation"] = "map2d"
        return _ground_track_view(
            satellite_identifiers[0],
            start_time or "now",
            duration or "1 hour",
            step_interval or "1 minute",
            instrument,
            dissolve_orbits,
            ui,
        )
    if step_interval is not None or instrument is not None or not dissolve_orbits:
        raise ValueError(
            "step_interval, instrument and dissolve_orbits belong to view='ground_track'"
        )
    if view == "data":
        if (
            dataset is None
            or scenario is not None
            or any(
                x is not None
                for x in (
                    satellite_identifiers,
                    start_time,
                    duration,
                    display_step_seconds,
                )
            )
        ):
            raise ValueError(
                "The data view requires dataset and no mission/orbit inputs"
            )
        if ui["presentation"] not in ("overview", "table"):
            raise ValueError(
                "Numerical datasets support overview charts or tables; a geographic scene requires orbit or coverage inputs"
            )
        if dataset.provenance.kind == "study":
            _check_study_values(dataset)
        data = dataset.model_dump(mode="json")
        result = {"dataset": data, "ui": ui}
        return ToolResult(
            content=[
                TextContent(
                    type="text",
                    text=(
                        f"Research workspace ready: {dataset.title!r} as a {dataset.kind} "
                        f"{'table' if ui['presentation'] == 'table' else 'chart'}. "
                        "Place its UI marker in the reply; the user can open the study pane."
                    ),
                ),
                EmbeddedResource(
                    type="resource",
                    resource=TextResourceContents(
                        uri=f"ui://tatc/data/{uuid4()}",
                        mimeType="text/uri-list",
                        text=build_viewer_url(result),
                    ),
                ),
            ],
            structured_content={
                "title": dataset.title,
                "source": dataset.source,
                "presentation": ui["presentation"],
            },
        )
    if dataset is not None:
        raise ValueError(
            "Use view='data' for a numerical dataset; do not mix it with mission inputs"
        )
    if view == "orbit" and ui["presentation"] == "timeline":
        raise ValueError(
            "Observation/gap timelines require a coverage scenario; an orbit alone has no sensor coverage"
        )
    orbit_options = (satellite_identifiers, start_time, duration, display_step_seconds)
    if view == "example":
        if scenario is not None or any(value is not None for value in orbit_options):
            raise ValueError(
                "The example view takes only view='example'; custom inputs are not used as demo settings"
            )
        return _coverage_example(ui)
    if view == "coverage":
        if any(value is not None for value in orbit_options):
            raise ValueError(
                "Put coverage inputs and display sampling inside scenario; do not mix orbit arguments with a coverage study"
            )
        if analysis_id is not None:
            if scenario is not None:
                raise ValueError("Supply either scenario or analysis_id, not both")
            with _STUDIES_LOCK:
                scenario, _ = _STUDIES.get(analysis_id, (None, None))
            if scenario is None:
                raise ValueError(
                    f"No study with analysis_id {analysis_id!r} is available on the server. "
                    "Use the analysis_id stated in the earlier result, or resend that "
                    "study's full scenario; for the built-in example use view='example'. "
                    "Do not invent a new scenario."
                )
        if scenario is None:
            raise ValueError(
                "Coverage requires a supplied scenario. Ask the user which satellites and sensor assumptions to use; do not invent them"
            )
        return _coverage_explorer_result(scenario, ui=ui)
    if scenario is not None:
        raise ValueError(
            "The orbit view uses satellite_identifiers; use view='coverage' for a supplied coverage scenario"
        )
    if satellite_identifiers is None:
        raise ValueError(
            "Specify satellite_identifiers for the orbit view; resolve ambiguous names before calling"
        )
    if not 1 <= len(satellite_identifiers) <= 4:
        raise ValueError(
            "The orbit view supports 1–4 satellite_identifiers; ask the user which to show"
        )
    if display_step_seconds is not None and not 30 <= display_step_seconds <= 300:
        raise ValueError(
            "display_step_seconds must be an integer from 30 to 300; omit it for 60 seconds"
        )
    return _orbit_view(
        satellite_identifiers,
        start_time if start_time is not None else "now",
        duration if duration is not None else "1 hour",
        display_step_seconds if display_step_seconds is not None else 60,
        ui=ui,
    )


def _orbit_view(
    satellite_identifiers: Annotated[list[str], Field(min_length=1, max_length=4)],
    start_time: str = "now",
    duration: str = "1 hour",
    display_step_seconds: Annotated[int, Field(strict=True, ge=30, le=300)] = 60,
    ui: Optional[dict] = None,
) -> ToolResult:
    """Build a catalog orbit scene without inferring sensors or coverage."""

    start = parse_time_input(start_time).replace(tzinfo=timezone.utc)
    end = start + parse_duration(duration)
    seconds = (end - start).total_seconds()
    if not 0 < seconds <= 86400:
        raise ValueError(
            f"Requested duration {duration!r} is outside the supported range: "
            "positive and at most 24 hours. Do not shorten or retry this request "
            "with changed inputs. Explain the limit and ask the user whether "
            "they want a shorter view."
        )
    if (math.ceil(seconds / display_step_seconds) + 1) * len(
        satellite_identifiers
    ) > 6000:
        raise ValueError(
            "Display exceeds 6000 samples. Explain the limit and ask the user "
            "whether to use coarser display sampling or a smaller study. "
            "Do not silently change the requested time window or satellites."
        )
    sources, tracks, ids = [], [], set()
    for identifier in satellite_identifiers:
        info = celestrak_client.get_satellite_info(identifier)
        norad_id = str(info["norad_id"])
        if norad_id in ids:
            raise ValueError(f"Duplicate satellite: NORAD {norad_id}")
        ids.add(norad_id)
        orbit = create_orbit_from_omm(info["omm"])
        sources.append({**info, "orbit_epoch": timestamp(orbit.get_epoch())})
        tracks.append(
            sample_orbit(
                f"{info['name']} ({norad_id})", orbit, start, end, display_step_seconds
            )
        )
    summary = {
        "start_time": timestamp(start),
        "end_time": timestamp(end),
        "display_step_seconds": display_step_seconds,
        "satellites": sources,
        "source": "CelesTrak GP elements propagated with TATC; interpolated display, no coverage analysis",
    }
    result = {
        "scenario": summary,
        "tracks": tracks,
        "points": [],
        "ui": ui or {},
        "request": {
            "view": "orbit",
            "satellite_identifiers": satellite_identifiers,
            "start_time": timestamp(start),
            "duration": duration,
            "display_step_seconds": display_step_seconds,
        },
    }
    return ToolResult(
        content=[
            TextContent(
                type="text",
                text=(
                    f"Orbit view for {len(tracks)} satellites, "
                    f"{timestamp(start)} to {timestamp(end)}, "
                    f"sampled every {display_step_seconds} seconds. Playback starts paused. "
                    "Orbital data: CelesTrak GP elements propagated with TATC, no sensors: "
                    + "; ".join(
                        f"{s['name']} (NORAD {s['norad_id']}), element epoch {s['orbit_epoch']}"
                        for s in sources
                    )
                    + ". Place the UI marker in your reply. For you only, not the user: "
                    "only if the user later asks for another view of these orbits, call visualize("
                    f"view='orbit', satellite_identifiers={json.dumps(satellite_identifiers)}, "
                    f"start_time='{timestamp(start)}', duration='{duration}', "
                    f"display_step_seconds={display_step_seconds}, presentation=<one>). "
                    "Do not describe this to the user or claim views that were not returned."
                ),
            ),
            EmbeddedResource(
                type="resource",
                resource=TextResourceContents(
                    uri=f"ui://tatc/orbits/{uuid4()}",
                    mimeType="text/uri-list",
                    text=build_viewer_url(result),
                ),
            ),
        ],
        structured_content=summary,
    )
