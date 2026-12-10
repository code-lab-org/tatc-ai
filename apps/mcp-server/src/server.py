"""TAT-C MCP server: satellite tools behind the FastMCP stack used by tatc-ai."""

import os
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock
from uuid import UUID, uuid4
from typing import Annotated, Any, Dict, List, Literal, Optional, Tuple

from dateutil import parser as date_parser
from fastmcp import FastMCP
from fastmcp.tools.tool import ToolResult
from mcp.types import EmbeddedResource, TextContent, TextResourceContents
from pydantic import AwareDatetime, Field

from . import celestrak_client, oscar_client
from .configuration_registry import (
    lookup_instrument_configurations as _lookup_instrument_configurations,
    record_instrument_configuration_refresh as _record_instrument_configuration_refresh,
)
from .conical_config import ConicalConfiguration, SourceEvidence
from .applicability import ApplicabilityAssumption
from .conical_study import OmissionRequest
from .conical_study import finish_conical_study as _finish_conical
from .conical_study import finish_mixed_study as _finish_mixed
from .conical_study import get_conical_event_spacing as _conical_event_spacing
from .conical_study import get_conical_events as _conical_events
from .conical_study import get_mixed_cells as _mixed_cells
from .conical_study import get_mixed_daily as _mixed_daily
from .conical_study import get_mixed_event_spacing as _mixed_event_spacing
from .conical_study import get_mixed_events as _mixed_events
from .conical_study import get_mixed_revisit as _mixed_revisit
from .conical_study import prepare_conical_study as _prepare_conical
from .conical_study import prepare_mixed_study as _prepare_mixed
from .conical_study import finish_pointed_study as _finish_pointed
from .conical_study import get_study_setup as _get_study_setup
from .conical_study import get_pointed_cells as _pointed_cells
from .conical_study import get_pointed_daily as _pointed_daily
from .conical_study import get_pointed_event_spacing as _pointed_event_spacing
from .conical_study import get_pointed_events as _pointed_events
from .conical_study import get_pointed_revisit as _pointed_revisit
from .conical_study import prepare_pointed_study as _prepare_pointed
from .pointed_config import PointedConfiguration
from .generic_coverage import get_access_cells as _access_cells
from .generic_coverage import get_access_daily as _access_daily
from .generic_coverage import get_access_revisit as _access_revisit
from .generic_coverage import begin_access_run as _begin_run
from .generic_coverage import finish_access_run as _finish_run
from .generic_coverage import set_access_region as _set_region
from .geometry import (
    GeometryAssessment,
    convert_swath_to_for,
    extract_geometry_candidates,
    numeric_certainty,
)
from .coverage_analysis import (
    CoverageRequest,
    json_string_or,
    analyze as compute_coverage_analysis,
    sample_orbit,
    timestamp,
)
from .coverage_view import build_viewer_url, register_viewer_routes
from .research_data import ResearchData
from .study_export import export_link as _export_link
from .study_export import register_export_route
from .ground_track_view import build_ground_track_scene
from .schema_formatter import format_ground_track_response
from .tatc_integration import (
    create_orbit_from_omm,
    generate_ground_track as compute_ground_track,
)
from .validation import (
    validate_ground_track_sample_count,
    validate_step_interval,
    validate_time_range,
)


def _build_auth():
    """OIDC auth against Dex, enabled only when the deploy stack configures it.

    The dev compose file sets none of these, so the dev server stays open.
    """
    issuer_url = os.environ.get("MCP_OIDC_ISSUER_URL")
    if not issuer_url:
        return None

    from fastmcp.server.auth.oidc_proxy import OIDCProxy

    return OIDCProxy(
        config_url=f"{issuer_url}/.well-known/openid-configuration",
        client_id=os.environ["MCP_OIDC_CLIENT_ID"],
        client_secret=os.environ["MCP_OIDC_CLIENT_SECRET"],
        base_url=os.environ["MCP_BASE_URL"],
        # Must match the mcp-server redirectURIs entry in config/dex/start-dex.sh.
        redirect_path="/oauth/callback",
        required_scopes=["openid", "profile", "email"],
        # Dex's access token carries no scope claim (it's an opaque-style
        # token; the real JWT is the id_token), so validate that instead of
        # the access_token. Requires fastmcp>=3.0.1.
        verify_id_token=True,
    )


SERVER_INSTRUCTIONS = (
    # Describe tools by role, not by their bare MCP names: chat clients
    # register them under prefixed/suffixed names (e.g. search_satellites_mcp_tatc),
    # and models that follow these instructions literally call the bare name,
    # which fails with "tool not found".
    "Use the satellite search tool when a satellite name is broad or ambiguous. "
    "Use the satellite info tool for metadata and current GP (OMM) elements. "
    "Use the ground-track tool only after resolving an exact satellite name or "
    "NORAD ID; its times are UTC and its position altitude is in meters. "
    "Use the instrument search tool to find sensors by name, acronym, or type. "
    "Use the satellite-instruments tool when you need to compare the payloads "
    "on a satellite. "
    "Use the instrument info tool for an instrument's measurement specs and "
    "carrying satellites; its spec values are source text, not parsed numbers. "
    "The geometry resolver returns source context and numeric candidates; it "
    "does not assess compatibility. Read the complete instrument context, identify "
    "the source value and mode for this study, and assess whether the coverage "
    "model represents that geometry. Mark geometry supported only when the "
    "source evidence establishes continuous nadir-centered coverage without "
    "gaps or separate pointing. For separated tracks with a documented overall "
    "span, use that span only as an approximate filled envelope and warn that "
    "gaps count as accessible in the model. Do not present it as continuous "
    "coverage. For any known mismatch, provide status approximate and a specific "
    "warning about what the model simplifies. Approximate runs automatically "
    "without confirmation, and the warning remains with summaries and fetched "
    "views. Before any run, ask the researcher to resolve an applicable mode or "
    "value left unclear by the source, insufficient evidence, or conflicting "
    "source facts. Never choose a typical, widest, or best-case option for the "
    "researcher. Keep source_text faithful to returned evidence; never add a "
    "selected value or mode to make it appear sourced. Supply a "
    "geometry_assessment with relevant source_text and an "
    "explanation to the finish tool. Its checks validate the structure and "
    "numeric value, not the scientific interpretation or source authenticity. "
    "A citation alone is not evidence. Do not fetch arbitrary reference URLs. "
    "For a legacy run, a researcher-supplied synthetic study excerpt is valid "
    "evidence for that study assumption. Do not mark a legacy run approximate "
    "only because the excerpt is synthetic or because the real instrument is "
    "more complex. Mark it approximate when the excerpt itself documents a gap, "
    "separate pointing, or another mismatch with the continuous model, or when "
    "the researcher's explicit assumption leaves that mismatch unresolved. "
    "The conical source-conflict and approximation rules apply only to conical "
    "preparation; they do not relabel a legacy geometry assessment. "
    "For coverage, call the begin tool, then the region tool, then the finish "
    "tool, then the fetch tools by result ID for daily rows, coverage cells "
    "as GeoJSON, or "
    "revisit numbers. The begin tool takes several satellites separated by "
    "commas to model a constellation. Set daylight_only on the finish tool for "
    "optical imagers. "
    "For a conical scanner, use the separate conical preparation and finish "
    "workflow instead of legacy field_of_regard_deg or swath_width_km. First "
    "use the shared configuration lookup tool to inspect matching revisions. "
    "It returns candidates but does not select one. Pass the researcher's "
    "explicit configuration_id and revision to preparation; never choose the "
    "latest revision implicitly. A researcher may instead supply one complete "
    "study-specific sourced conical configuration. The "
    "configuration: identity, spacecraft and orbit-provider identity, mode, "
    "channel, applicability interval, typed angles with units and frames, "
    "source_claims that cite the shared source library as "
    "document_id@revision#excerpt_id with each claim's interpretation and "
    "supported fields, source revision, source conflicts and chosen rationale, "
    "reported geometry checks, approximation status, and approximations. Inline "
    "evidence is retired for reviewed and study-specific configurations. Never "
    "invent cone angles, sector widths, dates, or sources. A nominal swath or "
    "ground incidence angle does not establish the cone/sector mapping. The "
    "conical preparation tool returns "
    "the region, grid, window, consequential settings, conflicts, "
    "approximations, warnings, and a setup revision, but runs no calculation. "
    "Show those choices to the researcher and obtain their acceptance; only "
    "then call the conical finish tool with that exact setup revision and "
    "accept_setup=true. Never set accept_setup true without the researcher's "
    "acceptance. If region, grid, window, orbit, configuration, source choice, "
    "approximation, or software changed, prepare again for a new revision. The "
    "finish tool rejects stale revisions and runs no calculation for them. "
    "Use the instrument configuration refresh tool only when the assistant or maintainer has "
    "checked source evidence. It records unchanged, documentation-only, "
    "changed-geometry, changed-applicability, or failed checks. A "
    "documentation-only change adds a review notice without a new revision. A "
    "geometry or applicability change creates a separate selectable immutable "
    "revision and a notice on the prior one. A failed check means the source "
    "status is unknown. The "
    "server intersects established applicability with the requested window. "
    "Dates it cannot establish are unresolved, not zero access. The single-"
    "configuration conical and pointed workflows prepare a partial-date proposal "
    "when part of the window is unresolved, and require acceptance before running. "
    "An explicit applicability_assumption may extend a configuration only when "
    "the proposed setup records its rationale and the researcher accepts the "
    "revised setup; a result modeled under assumptions is not independently "
    "established. "
    "Conical results preserve each valid TAT-C viewing epoch. The broader "
    "field-of-regard period is envelope metadata only: never describe it as "
    "continuous viewing, access duration, or uncovered duration. Daily area "
    "counts a cell once per half-open UTC day when an event epoch falls in that "
    "day. Cell-center sampling does not mean an entire cell was viewed. Event "
    "spacing is null with fewer than two distinct events at a cell. Use the "
    "viewing-event fetch tool for paged epochs, the event-spacing fetch tool "
    "for paged per-cell spacing, and the usual daily, cell, and revisit fetches "
    "for the other views. Preparation, finish, and paged fetches carry the "
    "accepted setup revision, configuration digest, and a snapshot reference; "
    "use the study setup getter with the draft or result ID to retrieve the full "
    "configuration, resolved source evidence receipts, rationales, warnings, and "
    "definitions. Input configurations cite excerpts through source_claims; the "
    "setup snapshot stores the resolved receipts. "
    "A study may set orbit_direction to ascending or descending per configuration; "
    "the filter keeps only events whose TAT-C propagated latitude is increasing or "
    "decreasing at the event epoch. State that filter and its events excluded. "
    "Use the study export tool with a saved result ID when the researcher wants a "
    "durable file. The download link is valid for 15 minutes and the JSON file "
    "contains the exact orbit records, accepted setup, software versions, "
    "assumptions, results, and a replay block. "
    "Results and drafts expire after 24 hours and can be lost earlier on restart "
    "or capacity eviction. Study-specific settings are not promoted to a shared "
    "registry. "
    "For a side-looking radar, use the pointed preparation and finish workflow. "
    "Inspect the spacecraft-specific registry record, choose an exact revision, "
    "and keep off-nadir look angles separate from ground incidence angles. "
    "Preserve look direction, velocity and nadir frames, roll and pitch "
    "assumptions, applicability, subswath ranges by altitude, source_claims that "
    "cite the shared source library as document_id@revision#excerpt_id with "
    "interpretation and supported fields, measured residuals, tolerances, and "
    "approximation warnings. Inline evidence is retired for reviewed and "
    "study-specific records. A limited pointed record "
    "requires researcher acceptance and does not establish an acquisition "
    "schedule or mission capability. Use its pointed event, daily, cell, and "
    "revisit fetches. Field-of-regard envelopes remain metadata; count access "
    "only at valid TAT-C event epochs. "
    "For more than one selected configuration, use the mixed study preparation "
    "tool and mixed study finish tool. It accepts one to six exact registry revisions or "
    "complete study-specific configurations, across at most six spacecraft. "
    "Add orbit_direction to an individual selection to keep only its ascending or "
    "descending passes; each configuration can use a different direction. "
    "Every staged spacecraft must have a selected configuration or recorded "
    "omission. Established applicability is intersected with the window; "
    "unresolved dates remain explicit and make the result partial. "
    "When a requested instrument cannot be modeled, prepare a partial proposal "
    "with omissions: name the instrument and spacecraft, choose a reason_code, "
    "give the reason, and attach evidence when a source conflict or missing "
    "evidence caused it. Use awaiting_clarification plus the question when a "
    "choice is still open. A partial proposal needs at least one calculable "
    "configuration; never turn an all-unresolved request into a zero-coverage "
    "study. Finish a partial proposal only with accepted_omissions set to exactly "
    "the returned omission IDs. Report completeness_status partial, name every "
    "omitted instrument and its reason, and say its access is unknown; never "
    "report an omission as zero events. A modeled configuration with zero valid "
    "events is a modeled zero over its interval, not an omission. If a "
    "calculation fails after acceptance, name the failed configuration, save "
    "nothing, and prepare a newly accepted proposal before dropping it. Keep each configuration's "
    "identity, source revision, orbit, geometry, and illumination setting separate. "
    "A target-sunlit filter may be a study assumption; report its note and do not "
    "call it a source-established scientific requirement. TAT-C applies each "
    "configuration's filter independently, including for configurations sharing "
    "a spacecraft. Mixed fetches return the combined cell-union scope when "
    "configuration_id is omitted, or one configuration's contribution when its "
    "exact ID is supplied. Exact simultaneous events retain all contributors and "
    "count once for combined spacing; nearby epochs remain separate. Combined "
    "daily area counts each visited cell ID once. Keep the setup provenance, "
    "warnings, completeness status, and accounting definitions with every view. "
    "Coverage is modeled access at each grid-cell center only: never claim "
    "every point of the region was scanned or that an acquisition occurred. "
    "A daily gap_area_km2 of 0 means every cell center had access that UTC "
    "day, not continuous observation. "
    "Talk to the researcher like a companion, in plain sentences with every "
    "number that matters: the geometry value and its source, the metrics, "
    "the window. Show the result ID once, since follow-up questions need it. "
    "Never show draft IDs, function names, call syntax, or raw payloads, and "
    "never narrate your tool steps. Ask for missing pieces conversationally, "
    "like a place and dates. "
    "When the user asks to visualize, map, plot, or show a ground track, use "
    "the ground track map tool with the satellite, start time, duration, and "
    "step interval you would give the ground-track tool. It opens the Cesium Study pane. "
    "A satellite-only ground track has no sensor coverage. Supply an instrument only "
    "when the researcher supplied or agreed to its geometry; never assume a cone. "
    "All tools are read-only. "
    "Never write tool-call syntax such as <function=...> in a reply; call the tool or answer in prose. "
    "Ground-track requests and regional studies keep the workflows above. Everything after this sentence "
    "applies only to the point-coverage explorer: the coverage analysis and research visualization tools. "
    "Point coverage studies of mission designs the user supplies (satellite orbits, instruments, and named "
    "study locations) use the coverage analysis tool for numbers and the research visualization tool for the "
    "study pane. "
    "Choose the explorer's presentation from the research question and conversation context, not trigger words: "
    "it can be a chart, a table, a timeline, a geographic map, or an orbital simulation, not always a Cesium "
    "scene. Ask a focused question only when missing inputs or competing interpretations would materially "
    "change the study. Do not ask the user to write tool names or special prompt syntax. "
    "Use the research visualization tool when a visual or interactive point study is requested or clearly implied: "
    "coverage comparisons as overview charts, access/gap timing as timelines, exact values as tables, "
    "geography as map2d, and orbital motion or spatial geometry as simulation3d. "
    "The data view renders values from an earlier analysis or supplied dataset without rerunning physics. "
    "The orbit view can also show altitude charts and sampled-position tables without loading a globe. "
    "Informational questions, TLE text, requests to write plotting code, and numerical answers do not "
    "automatically request an interactive scene. "
    "Preserve a point study's requested time windows and scope; explain its limits and ask before shortening or reducing inputs. "
    "A point coverage study requires satellites, instruments and study locations supplied or agreed in this "
    "conversation. An orbit alone is not sensor coverage. "
    "Use the built-in example only when the user requests an example. "
    "Answer follow-up questions about an earlier study from the exact values in its tool result, and re-show "
    "it in another presentation with the visualize call that result states; never rebuild it from memory. "
    "For UI-originated rerun_tatc_study intents, call the registered visualization tool using the exact params "
    "provided, preserving workspace_id so the study pane receives the new result. Do not substitute the example. "
    "Coverage gaps at the window boundaries are not complete revisits; interpolated display samples are not "
    "the event analysis resolution. A point study evaluates only the supplied points, not the area between them. "
    "A point study with a pointed or conical instrument counts only valid viewing epochs: its field-of-regard "
    "envelopes are not viewing time, and its time covered, gaps and revisit are unavailable, not zero. "
    "In a point study, use only values the user supplied or tools returned in this conversation; never invent "
    "satellites, TLEs, orbits, sensor field of regard, locations, dates or metrics. Place names such as Phoenix are study points "
    "or ground stations, not satellites. "
    "The study pane draws supplied basic, pointed and conical instrument footprints and sampled footprint trails; it does not render dissolved swaths or "
    "solar-illumination masks. The explorer does not support observation scheduling, downlink latency, cost "
    "models or design-space optimization: say so plainly, offer what is supported, and never suggest tool calls "
    "with placeholder inputs. After an explorer error that user-supplied values cannot fix, stop and ask the user."
)

mcp = FastMCP(
    "tatc-ai-mcp-server",
    instructions=SERVER_INSTRUCTIONS,
    auth=_build_auth(),
)


register_viewer_routes(mcp)
register_export_route(mcp)

# Time unit normalization mapping
_TIME_UNITS = {
    "second": "seconds",
    "sec": "seconds",
    "secs": "seconds",
    "minute": "minutes",
    "min": "minutes",
    "mins": "minutes",
    "hour": "hours",
    "hr": "hours",
    "hrs": "hours",
    "day": "days",
}

_UNIT_TO_DELTA = {
    "seconds": lambda amount: timedelta(seconds=amount),
    "minutes": lambda amount: timedelta(minutes=amount),
    "hours": lambda amount: timedelta(hours=amount),
    "days": lambda amount: timedelta(days=amount),
}

_WORD_NUMBERS = {
    "a": 1,
    "an": 1,
    "zero": 0,
    "one": 1,
    "two": 2,
    "three": 3,
    "four": 4,
    "five": 5,
    "six": 6,
    "seven": 7,
    "eight": 8,
    "nine": 9,
    "ten": 10,
    "eleven": 11,
    "twelve": 12,
    "thirteen": 13,
    "fourteen": 14,
    "fifteen": 15,
    "sixteen": 16,
    "seventeen": 17,
    "eighteen": 18,
    "nineteen": 19,
    "twenty": 20,
    "thirty": 30,
    "forty": 40,
    "fifty": 50,
    "sixty": 60,
    "seventy": 70,
    "eighty": 80,
    "ninety": 90,
}


def _utcnow_naive() -> datetime:
    """Return the current UTC time as a naive datetime for TAT-C compatibility."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _parse_time_unit(unit: str) -> Optional[str]:
    """Normalize a time unit string."""
    normalized = unit.lower()
    return _TIME_UNITS.get(
        normalized, normalized if normalized in _UNIT_TO_DELTA else None
    )


def _unit_to_timedelta(unit: str, amount: float) -> timedelta:
    """Convert normalized unit and amount to timedelta."""
    converter = _UNIT_TO_DELTA.get(unit)
    if not converter:
        raise ValueError(f"Unknown time unit: {unit}")
    return converter(amount)


def _parse_amount_phrase(amount_str: str) -> float:
    """Parse a numeric or simple word-number amount."""
    normalized = amount_str.strip().lower().replace("-", " ")
    if not normalized:
        raise ValueError("Amount is required")

    try:
        return float(normalized)
    except ValueError:
        pass

    total = 0
    for token in normalized.split():
        if token not in _WORD_NUMBERS:
            raise ValueError(f"Unknown amount token: {token}")
        total += _WORD_NUMBERS[token]

    return float(total)


def _parse_relative_time(time_str: str) -> Optional[datetime]:
    """Parse relative time expressions like 'in 1 hour' or 'in one hour'."""
    if not time_str.startswith("in "):
        return None

    try:
        parts = time_str[3:].split()
        if len(parts) < 2:
            return None

        amount = _parse_amount_phrase(" ".join(parts[:-1]))
        unit = _parse_time_unit(parts[-1])
        if not unit:
            return None

        return _utcnow_naive() + _unit_to_timedelta(unit, amount)
    except (ValueError, IndexError):
        return None


def parse_time_input(time_str: str) -> datetime:
    """Parse a time input string to a naive UTC datetime.

    Supports ISO-8601 format, "now", "current", and relative expressions like
    "in 1 hour" or "in one hour".
    """
    if not isinstance(time_str, str):
        raise ValueError(f"Time must be a string, got {type(time_str)}")
    normalized = time_str.strip().lower()

    if normalized in ("now", "current"):
        return _utcnow_naive()

    relative = _parse_relative_time(normalized)
    if relative:
        return relative

    try:
        dt = date_parser.parse(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        else:
            dt = dt.astimezone(timezone.utc)
        return dt.replace(tzinfo=None)
    except Exception as exc:
        raise ValueError(f"Could not parse time string '{time_str}': {exc}") from exc


def parse_duration(duration_str: str) -> timedelta:
    """Parse a duration string such as "1 hour", "one hour", or "60 minutes".

    A bare number with no unit means minutes.
    """
    if not isinstance(duration_str, str):
        raise ValueError(f"Duration must be a string, got {type(duration_str)}")
    normalized = duration_str.strip().lower()

    try:
        return timedelta(minutes=float(normalized))
    except ValueError:
        pass

    try:
        parts = normalized.split()
        if len(parts) < 2:
            raise ValueError("Duration must include a unit")

        amount = _parse_amount_phrase(" ".join(parts[:-1]))
        unit = _parse_time_unit(parts[-1])
        if not unit:
            raise ValueError(f"Unknown time unit: {parts[-1]}")

        return _unit_to_timedelta(unit, amount)
    except (ValueError, IndexError) as exc:
        raise ValueError(
            f"Could not parse duration string '{duration_str}': {exc}"
        ) from exc


# Tool handlers. Sync functions on purpose: FastMCP runs them in a worker
# thread, so the blocking CelesTrak HTTP calls and TAT-C propagation do not
# block the event loop.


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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


# Recent scenarios by analysis_id, so a follow-up can re-show a study without the
# model resending (or reinventing) its inputs. Kept in memory only.
# Point metrics are kept too, to check charted study values.
_STUDIES: Dict[str, Tuple[CoverageRequest, Dict[str, Dict[str, Any]]]] = {}
_STUDIES_LOCK = Lock()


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
    fixture = Path(__file__).with_name("coverage-scenario.json")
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


@mcp.tool
def get_satellite_info(satellite_identifier: str) -> Dict[str, Any]:
    """Get satellite metadata and current GP (OMM) elements from CelesTrak.

    Args:
        satellite_identifier: Satellite name (e.g., "ISS") or NORAD ID.

    Returns:
        Object with norad_id, name, and omm (a list of OMM element records).
    """
    return celestrak_client.get_satellite_info(satellite_identifier)


@mcp.tool
def search_satellites(query: str, limit: int = 10) -> List[Dict[str, Any]] | str:
    """Search currently orbiting satellites by name in the CelesTrak database.

    Decayed objects are excluded so returned names and NORAD IDs work with
    the other tools. Use this first when the exact name is unknown.

    Args:
        query: Satellite name or partial name (e.g., "Starlink", "GPS").
        limit: Maximum number of results, between 1 and 50. Defaults to 10.

    Returns:
        Objects with norad_id, name, object_type, country, and launch_date, or
        a message when nothing matches; upstream failures are reported as errors.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    results = celestrak_client.search_satellites_by_name(query, limit=limit)
    # LibreChat shows an empty list to the model as "(No response)".
    if not results:
        return (
            f"No orbiting satellite matches {query!r}. It may be a place or a "
            "non-catalog name; ask the user which satellite they mean. Do not "
            "invent a satellite or its TLE."
        )
    return results


@mcp.tool
def search_instruments(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    """Search the WMO OSCAR database for Earth observation instruments.

    Args:
        query: Instrument name, acronym, or partial name (e.g., "ABI", "MODIS").
        limit: Maximum number of results, between 1 and 50. Defaults to 10.

    Returns:
        Objects with slug, label, and oscar_url. Follow oscar_url for the
        full OSCAR record, or use the satellite-instruments tool for a
        satellite's instrument list with status and latency fields.
    """
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
        raise ValueError("limit must be an integer between 1 and 50")
    return oscar_client.search_instruments(query, limit=limit)


@mcp.tool
def get_satellite_instruments(satellite_identifier: str) -> Dict[str, Any]:
    """Get the instruments on a satellite, with OSCAR mission metadata.

    Use this to build the instrument model input for observation or
    coverage analysis. Resolves names and acronyms against the full OSCAR
    satellite list; unknown or ambiguous names return an error.

    Args:
        satellite_identifier: Satellite acronym, name, or OSCAR slug.

    Returns:
        Satellite metadata (agency, status, orbit, altitude, launch and
        end-of-life dates, oscar_url) plus instruments with per-satellite
        status, start date, end of life, and data latency.
    """
    return oscar_client.resolve_satellite(satellite_identifier)


@mcp.tool
def get_instrument_info(instrument_identifier: str) -> Dict[str, Any]:
    """Get an OSCAR instrument record with measurement specs.

    Resolves an instrument by acronym, name, or OSCAR slug. Spec fields
    such as Resolution, Coverage / Cycle, and Scanning Technique are source
    text from the OSCAR instrument page, not parsed numbers.

    Args:
        instrument_identifier: Instrument acronym, name, or OSCAR slug.

    Returns:
        Instrument identity, classification, measured variables, carrying
        satellites with dates and latency, spec fields, and oscar_url.
    """
    return oscar_client.get_instrument(instrument_identifier)


@mcp.tool
def resolve_instrument_geometry(instrument_identifier: str) -> Dict[str, Any]:
    """Extract numeric candidates with provenance for assistant assessment.

    Resolves an instrument by acronym, name, or OSCAR slug, then parses
    numeric values from its specs and instrument descriptions. This tool
    does not assess compatibility; read all returned context and provide a
    geometry_assessment when finishing a run.

    Args:
        instrument_identifier: Instrument acronym, name, or OSCAR slug.

    Returns:
        Complete source context, numeric candidates with provenance, and
        numeric certainty. No compatibility status is inferred.
    """
    record = oscar_client.get_instrument(instrument_identifier)
    specs = record.get("specs") if isinstance(record, dict) else None
    candidate_sources = dict(specs) if isinstance(specs, dict) else {}
    for key, label in (
        ("api_description", "API description"),
        ("page_description", "Instrument page description"),
        ("description", "Instrument description"),
    ):
        description = record.get(key)
        if key == "description" and any(
            description == record.get(source_key)
            for source_key in ("api_description", "page_description")
        ):
            continue
        if isinstance(description, str) and description.strip():
            candidate_sources[label] = description
    candidates = extract_geometry_candidates(candidate_sources)
    return {
        "source_context": record,
        "geometry_candidates": candidates,
        "numeric_certainty": numeric_certainty(candidates),
        "next_step": (
            "Read the complete source_context, choose the value and mode for "
            "this study, and provide geometry_assessment to the finish tool. "
            "Ask the researcher first if the evidence is unclear or conflicting."
        ),
    }


@mcp.tool
def convert_swath_to_field_of_regard(
    swath_width_km: float,
    orbit_altitude_m: float,
) -> Dict[str, Any]:
    """Convert a ground swath width at an altitude to a field of regard.

    Uses the same TAT-C math the generic coverage tool uses, so the
    number matches the later run. Both inputs are flat numbers.

    Args:
        swath_width_km: Ground swath width in km, positive and finite.
        orbit_altitude_m: Orbit altitude in meters, positive and finite.

    Returns:
        Field of regard in degrees with the inputs echoed back.
    """
    return {
        "field_of_regard_deg": convert_swath_to_for(swath_width_km, orbit_altitude_m),
        "swath_width_km": float(swath_width_km),
        "orbit_altitude_m": float(orbit_altitude_m),
    }


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
def lookup_instrument_configurations(
    instrument: Optional[str] = None,
    spacecraft: Optional[str] = None,
    operating_mode: Optional[str] = None,
    configuration_id: Optional[str] = None,
    revision: Optional[str] = None,
) -> Dict[str, Any]:
    """Find reviewed shared instrument configuration revisions.

    The lookup matches instrument, spacecraft name or alias, operating mode,
    configuration ID, and revision. It returns identity, channel, applicability,
    geometry, source evidence, geometry checks, source revision, interpretation,
    approximations, source conflicts, and recorded source checks for each match.
    It never chooses a configuration for a study. Pass the exact configuration
    ID and revision returned here to the preparation tool.

    Args:
        instrument: Instrument name or part of its name.
        spacecraft: Spacecraft name or alias.
        operating_mode: Operating mode or part of its name.
        configuration_id: Stable configuration identifier.
        revision: Exact immutable configuration revision, matched by equality.

    Returns:
        Matching revision candidates and an explicit-selection requirement.
    """
    return _lookup_instrument_configurations(
        instrument, spacecraft, operating_mode, configuration_id, revision
    )


@mcp.tool
def record_instrument_configuration_refresh(
    configuration_id: str,
    base_revision: str,
    status: Literal[
        "unchanged",
        "documentation_changed",
        "geometry_changed",
        "applicability_changed",
        "failed",
    ],
    checked_at_utc: AwareDatetime,
    checked_source_revision_id: str,
    reported_by: Literal["assistant", "maintainer"],
    summary: str,
    evidence_ids: Optional[List[str]] = None,
    source_evidence: Optional[List[SourceEvidence]] = None,
    updated_configuration: Optional[ConicalConfiguration] = None,
    failure_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """Record a source check supplied by the assistant or a maintainer.

    This tool does not fetch source documents or edit the repository registry.
    A changed geometry or applicability interval requires a complete sourced
    configuration with a new immutable revision. The refresh record and candidate
    remain in memory for this server process; a shared registry update requires a
    reviewed repository change. A failed check records uncertainty and does not
    claim that sources or geometry remain unchanged. Refresh state is capped at
    256 records, 32 candidate revisions, and 1 MiB of serialized data. New checks
    are rejected at capacity; existing notices are never evicted. Repeating an
    identical check is idempotent, including equivalent UTC instants written with
    other offsets. Source evidence for changed geometry or applicability must
    exactly match the evidence retained in the updated configuration. A geometry
    check may bind its reported value to a geometry parameter with
    geometry_parameter. A revised geometry cannot keep a bound check that reports
    the prior value, must cite the refresh evidence, and cannot silently remove
    or narrow an approximation; removal requires evidence supporting
    approximation.<id>.removed.

    Args:
        configuration_id: Stable ID of the reviewed shared configuration.
        base_revision: Exact shared revision against which the source was checked.
        status: Whether evidence was unchanged, changed without geometry or
            applicability impact, changed the geometry or applicability, or could
            not be checked.
        checked_at_utc: UTC time when the source check was performed.
        checked_source_revision_id: Source document revision or attempted check ID.
        reported_by: Whether the supplied finding came from the assistant or maintainer.
        summary: Short account of the source check and its findings.
        evidence_ids: Existing evidence IDs supporting this check.
        source_evidence: New source evidence retained with the check.
        updated_configuration: Complete new configuration for a changed geometry
            or applicability interval.
        failure_reason: Required explanation when status is failed.

    Returns:
        The recorded check, any measured geometry or applicability differences,
        and a new revision candidate when the supplied source reports changed
        geometry or applicability.
    """
    return _record_instrument_configuration_refresh(
        configuration_id=configuration_id,
        base_revision=base_revision,
        status=status,
        checked_at_utc=checked_at_utc,
        checked_source_revision_id=checked_source_revision_id,
        reported_by=reported_by,
        summary=summary,
        evidence_ids=evidence_ids,
        source_evidence=source_evidence,
        updated_configuration=updated_configuration,
        failure_reason=failure_reason,
    )


@mcp.tool
def prepare_conical_study(
    draft_id: str,
    grid_rows: int,
    grid_columns: int,
    configuration: Optional[ConicalConfiguration] = None,
    configuration_id: Optional[str] = None,
    configuration_revision: Optional[str] = None,
    applicability_assumptions: Optional[List[Dict[str, Any]]] = None,
    orbit_direction: Optional[Literal["ascending", "descending"]] = None,
) -> Dict[str, Any]:
    """Prepare one sourced conical-scanning study without calculating.

    Use this separate path for a conical scanner. Supply one complete
    configuration with explicit units and reference frames, source evidence,
    source revision, source conflicts and a chosen rationale, reported
    geometry checks, applicability dates, and approximations, or select an
    exact shared configuration ID and revision returned by the lookup tool.
    The server validates the structure and values but does not authenticate
    source text.
    It returns the normalized proposal, region, grid, window, consequential
    settings, warnings, and a setup revision. No TAT-C analysis runs yet.

    The configuration describes one instrument on one spacecraft. Registry
    lookup and explicit revision selection are supported, but multi-instrument
    studies are not supported in this increment.
    Cone angles, scan sector, velocity frame, nadir reference, and along-track
    view are distinct from ground incidence and nominal swath width; do not
    invent or silently convert them. Missing evidence, invalid units or
    ranges, incompatible fields, unresolved source conflicts, failed checks,
    unsupported model families, and windows outside the established
    applicability interval are rejected before calculation.

    Args:
        draft_id: Draft ID from the begin tool.
        grid_rows: Equal latitude partitions, 1 through 12.
        grid_columns: Equal longitude partitions, 1 through 12.
        configuration: One study-specific conical configuration with identity, spacecraft,
            mode, channel, applicability, typed geometry, evidence, source
            revision, interpretation, approximation status and approximations,
            source conflicts with chosen options, and geometry checks.
        configuration_id: Exact shared registry ID, used together with
            configuration_revision and instead of configuration.
        configuration_revision: Exact immutable shared registry revision. The
            latest revision is never selected implicitly.
        applicability_assumptions: Optional JSON list of explicit
            {configuration_id, start_utc, end_utc_exclusive, rationale}
            extensions outside the established interval. They become part of
            the accepted setup revision.
        orbit_direction: Optional "ascending" or "descending" filter. It keeps
            only events whose TAT-C propagated latitude is increasing or
            decreasing at the event epoch. Omit it to count both directions.

    Returns:
        Proposal with setup_revision, region, grid, window, configuration
        snapshot, modeled and unresolved intervals, consequential settings,
        conflicts, approximations, warnings, limits, and the explicit
        acceptance requirement. No result ID yet.
    """
    return _prepare_conical(
        draft_id,
        grid_rows,
        grid_columns,
        configuration,
        configuration_id,
        configuration_revision,
        applicability_assumptions,
        orbit_direction,
    )


@mcp.tool
def finish_conical_study(
    draft_id: str,
    accepted_setup_revision: str,
    accept_setup: bool,
) -> Dict[str, Any]:
    """Run only a fully accepted, current conical study proposal.

    Call the conical preparation tool first, show its choices and warnings to
    the researcher, and wait for their acceptance. Pass the proposal's exact
    setup revision and accept_setup=true only after that acceptance. This tool
    runs real TAT-C conical analysis at grid-cell centers and saves a result.
    A stale revision, changed region or grid, changed orbit, changed
    configuration, or missing acceptance fails before calculation. Do not add
    legacy field_of_regard_deg or swath_width_km arguments; use the legacy
    finish tool for those.

    Args:
        draft_id: Draft ID from the begin tool with a prepared proposal.
        accepted_setup_revision: Exact setup_revision returned by the latest
            conical preparation for this draft.
        accept_setup: True only when the researcher has accepted this proposal.

    Returns:
        Compact result ID, provenance, summary counts, event-spacing metrics,
        warnings, limits, and fetch guidance. Events and daily/cell rows are
        saved for paged retrieval, not returned in full.
    """
    return _finish_conical(draft_id, accepted_setup_revision, accept_setup)


@mcp.tool
def prepare_pointed_study(
    draft_id: str,
    grid_rows: int,
    grid_columns: int,
    configuration: Optional[PointedConfiguration] = None,
    configuration_id: Optional[str] = None,
    configuration_revision: Optional[str] = None,
    applicability_assumptions: Optional[List[Dict[str, Any]]] = None,
    orbit_direction: Optional[Literal["ascending", "descending"]] = None,
) -> Dict[str, Any]:
    """Prepare one sourced pointed-instrument study without calculating.

    Supply one complete typed pointed configuration or select an exact shared
    configuration ID and revision returned by the lookup tool. Geometry must
    state spacecraft, mode, look direction, off-nadir and incidence references
    separately, cross-track and along-track angles, nadir and velocity frames,
    roll and pitch assumptions, applicability, evidence, measured checks,
    tolerances, and approximations. Multiple configured instruments are
    rejected. No TAT-C analysis runs until the proposal is accepted.

    Args:
        draft_id: Draft ID from the begin tool.
        grid_rows: Equal latitude partitions, 1 through 12.
        grid_columns: Equal longitude partitions, 1 through 12.
        configuration: One complete study-specific pointed configuration.
        configuration_id: Exact shared registry ID, used with configuration_revision.
        configuration_revision: Exact immutable shared registry revision.
        orbit_direction: Optional "ascending" or "descending" filter. It keeps
            only events whose TAT-C propagated latitude is increasing or
            decreasing at the event epoch. Omit it to count both directions.

    Returns:
        Proposal, source evidence, measured checks, warnings, and acceptance revision.
    """
    return _prepare_pointed(
        draft_id,
        grid_rows,
        grid_columns,
        configuration,
        configuration_id,
        configuration_revision,
        applicability_assumptions,
        orbit_direction,
    )


@mcp.tool
def finish_pointed_study(
    draft_id: str,
    accepted_setup_revision: str,
    accept_setup: bool,
) -> Dict[str, Any]:
    """Run only the current accepted pointed study proposal."""
    return _finish_pointed(draft_id, accepted_setup_revision, accept_setup)


@mcp.tool
def get_study_setup(
    draft_id: Optional[str] = None,
    result_id: Optional[str] = None,
    setup_revision: Optional[str] = None,
    study_kind: Optional[Literal["conical", "pointed", "mixed"]] = None,
) -> Dict[str, Any]:
    """Retrieve the full immutable setup for one draft or saved result.

    Preparation, finish, and paged fetch responses are compact: they carry the
    accepted setup revision, configuration digest, and a snapshot reference.
    Use this tool with exactly one of draft_id or result_id to retrieve the
    complete configuration, resolved source evidence receipts, rationales,
    warnings, and limits. Input configurations cite excerpts through
    source_claims as document_id@revision#excerpt_id; the snapshot stores the
    resolved receipts and inline evidence is retired. Pass setup_revision to
    verify the acceptance identity. The getter reads only the temporary store
    and never re-resolves the latest registry revision. Results and drafts
    expire after 24 hours.

    Args:
        draft_id: Draft ID whose prepared setup should be returned.
        result_id: Saved conical or pointed result ID to return.
        setup_revision: Optional exact setup revision to verify.
        study_kind: Optional conical, pointed, or mixed kind to verify.

    Returns:
        The full setup snapshot or an honest unknown, expired, kind, or
        revision error.
    """
    return _get_study_setup(draft_id, result_id, setup_revision, study_kind)


@mcp.tool
def export_study(result_id: str) -> Dict[str, Any]:
    """Return a short-lived download link for one saved study.

    The downloaded JSON file contains the exact orbit records, the accepted
    configuration and source snapshots, software versions, assumptions,
    combined and per-configuration results, and a replay block. The link is
    valid for 15 minutes and also stops if the result disappears. It does not
    import or rerun the study.

    Args:
        result_id: Result ID from a conical, pointed, or mixed study.

    Returns:
        Download URL, file name, and expiry time.
    """
    return _export_link(result_id)


@mcp.tool
def prepare_mixed_study(
    draft_id: str,
    grid_rows: int,
    grid_columns: int,
    configurations: List[Dict[str, Any]],
    omissions: Optional[List[OmissionRequest]] = None,
    applicability_assumptions: Optional[List[ApplicabilityAssumption]] = None,
) -> Dict[str, Any]:
    """Prepare one through six sourced conical or pointed configurations.

    configurations must be a JSON list of objects. Each item is either an
    exact registry selection with configuration_id and configuration_revision,
    or a complete study-specific configuration nested as an object under
    configuration; do not pass a JSON-encoded string. Each item may also carry
    orbit_direction set to ascending or descending to keep only events on that
    pass direction for that configuration. Every staged spacecraft
    must have a selected configuration or a recorded omission. Preparation
    checks established applicability and workload limits but runs no
    viewing-event calculation. applicability_assumptions is an optional JSON
    list of {configuration_id, start_utc, end_utc_exclusive, rationale}
    entries that extend a selected configuration only when the researcher
    explicitly accepts them.

    omissions is an optional JSON list of requested instruments this study
    cannot calculate. Each item names instrument and spacecraft plus an
    optional mode and norad_id, a status of omitted or awaiting_clarification,
    a reason_code of missing_evidence, unsupported_instrument,
    unsupported_mode, unresolved_source_conflict, or other, and a reason;
    awaiting entries also carry the question to resolve. Evidence entries may
    carry authority, title, url, locator, excerpt, and note. A partial proposal
    requires at least one calculable configuration.

    The returned proposal preserves each identity, revision, source evidence,
    orbit, geometry, illumination setting, and acceptance revision, plus every
    omission and its reason. Accept the proposal before calling the mixed
    finish tool; a partial proposal also requires accepting its exact omission
    scope.
    """
    return _prepare_mixed(
        draft_id,
        grid_rows,
        grid_columns,
        configurations,
        omissions,
        applicability_assumptions,
    )


@mcp.tool
def finish_mixed_study(
    draft_id: str,
    accepted_setup_revision: str,
    accept_setup: bool,
    accepted_omissions: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Run only the current, explicitly accepted mixed study proposal.

    When the proposal records omitted instruments, pass accepted_omissions
    with exactly the omission IDs it returned, in addition to
    accept_setup=true. An awaiting-clarification item must be resolved or
    re-prepared as an explicit omission before the study can run.
    """
    return _finish_mixed(
        draft_id, accepted_setup_revision, accept_setup, accepted_omissions
    )


@mcp.tool
def get_mixed_events(
    result_id: str,
    configuration_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 5,
) -> Dict[str, Any]:
    """Fetch events for one configuration or the combined exact-epoch union.

    Omit configuration_id for the combined scope. Pass one exact configuration
    ID from the result to fetch its separate contribution. Pages default to
    five events and cap at 20; use offset to retrieve later pages.
    """
    return _mixed_events(result_id, configuration_id, offset, limit)


@mcp.tool
def get_mixed_daily(
    result_id: str,
    configuration_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 31,
) -> Dict[str, Any]:
    """Fetch per-configuration or combined union area by half-open UTC day."""
    return _mixed_daily(result_id, configuration_id, offset, limit)


@mcp.tool
def get_mixed_cells(
    result_id: str,
    configuration_id: Optional[str] = None,
    include: str = "all",
    offset: int = 0,
    limit: int = 2,
) -> Dict[str, Any]:
    """Fetch up to ten per-configuration or combined GeoJSON cells (default two)."""
    return _mixed_cells(result_id, configuration_id, include, offset, limit)


@mcp.tool
def get_mixed_revisit(
    result_id: str, configuration_id: Optional[str] = None
) -> Dict[str, Any]:
    """Fetch combined or per-configuration event-spacing summary metrics."""
    return _mixed_revisit(result_id, configuration_id)


@mcp.tool
def get_mixed_event_spacing(
    result_id: str,
    configuration_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 5,
) -> Dict[str, Any]:
    """Fetch up to 20 spacing rows (default five) for combined or selected scope."""
    return _mixed_event_spacing(result_id, configuration_id, offset, limit)


@mcp.tool
def get_pointed_events(
    result_id: str, offset: int = 0, limit: int = 100
) -> Dict[str, Any]:
    """Fetch paged TAT-C pointed viewing epochs and envelope metadata."""
    return _pointed_events(result_id, offset, limit)


@mcp.tool
def get_pointed_daily(
    result_id: str, offset: int = 0, limit: int = 31
) -> Dict[str, Any]:
    """Fetch half-open UTC-day event accounting for a pointed study."""
    return _pointed_daily(result_id, offset, limit)


@mcp.tool
def get_pointed_cells(
    result_id: str,
    include: str = "all",
    offset: int = 0,
    limit: int = 144,
) -> Dict[str, Any]:
    """Fetch paged GeoJSON cells and event counts for a pointed study."""
    return _pointed_cells(result_id, include, offset, limit)


@mcp.tool
def get_pointed_revisit(result_id: str) -> Dict[str, Any]:
    """Fetch event-spacing metrics for a pointed study."""
    return _pointed_revisit(result_id)


@mcp.tool
def get_pointed_event_spacing(
    result_id: str, offset: int = 0, limit: int = 50
) -> Dict[str, Any]:
    """Fetch paged per-cell event-spacing values for a pointed study."""
    return _pointed_event_spacing(result_id, offset, limit)


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


@mcp.tool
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


def main() -> None:
    mcp.run(
        transport="streamable-http",
        host="0.0.0.0",
        port=8000,
        # Behind Traefik, uvicorn otherwise only trusts X-Forwarded-* from
        # 127.0.0.1: it would see every request as http on the container's
        # internal address, mismatching the https public URL OIDCProxy uses
        # for token audiences, and rejecting every token as invalid.
        uvicorn_config={"proxy_headers": True, "forwarded_allow_ips": "*"},
    )


if __name__ == "__main__":
    main()
