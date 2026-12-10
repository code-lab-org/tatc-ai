"""Catalog, geometry, and registry MCP tools."""

from typing import Any, Dict, List, Literal, Optional

from pydantic import AwareDatetime

from src.clients import celestrak_client, oscar_client
from src.instruments.configuration_registry import (
    lookup_instrument_configurations as _lookup_instrument_configurations,
    record_instrument_configuration_refresh as _record_instrument_configuration_refresh,
)
from src.instruments.conical_config import ConicalConfiguration, SourceEvidence
from src.coverage.geometry import (
    convert_swath_to_for,
    extract_geometry_candidates,
    numeric_certainty,
)



def get_satellite_info(satellite_identifier: str) -> Dict[str, Any]:
    """Get satellite metadata and current GP (OMM) elements from CelesTrak.

    Args:
        satellite_identifier: Satellite name (e.g., "ISS") or NORAD ID.

    Returns:
        Object with norad_id, name, and omm (a list of OMM element records).
    """
    return celestrak_client.get_satellite_info(satellite_identifier)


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
