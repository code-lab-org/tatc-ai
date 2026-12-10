"""Conical, pointed, mixed, setup, and export MCP tools."""

from typing import Any, Dict, List, Literal, Optional


from src.instruments.conical_config import ConicalConfiguration
from src.instruments.applicability import ApplicabilityAssumption
from src.studies.common import OmissionRequest
from src.studies.conical import finish_conical_study as _finish_conical
from src.studies.mixed import finish_mixed_study as _finish_mixed
from src.studies.mixed import get_mixed_cells as _mixed_cells
from src.studies.mixed import get_mixed_daily as _mixed_daily
from src.studies.mixed import get_mixed_event_spacing as _mixed_event_spacing
from src.studies.mixed import get_mixed_events as _mixed_events
from src.studies.mixed import get_mixed_revisit as _mixed_revisit
from src.studies.conical import prepare_conical_study as _prepare_conical
from src.studies.mixed import prepare_mixed_study as _prepare_mixed
from src.studies.pointed import finish_pointed_study as _finish_pointed
from src.studies.single import get_study_setup as _get_study_setup
from src.studies.pointed import get_pointed_cells as _pointed_cells
from src.studies.pointed import get_pointed_daily as _pointed_daily
from src.studies.pointed import get_pointed_event_spacing as _pointed_event_spacing
from src.studies.pointed import get_pointed_events as _pointed_events
from src.studies.pointed import get_pointed_revisit as _pointed_revisit
from src.studies.pointed import prepare_pointed_study as _prepare_pointed
from src.instruments.pointed_config import PointedConfiguration
from src.results.study_export import export_link as _export_link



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


def finish_pointed_study(
    draft_id: str,
    accepted_setup_revision: str,
    accept_setup: bool,
) -> Dict[str, Any]:
    """Run only the current accepted pointed study proposal."""
    return _finish_pointed(draft_id, accepted_setup_revision, accept_setup)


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


def get_mixed_daily(
    result_id: str,
    configuration_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 31,
) -> Dict[str, Any]:
    """Fetch per-configuration or combined union area by half-open UTC day."""
    return _mixed_daily(result_id, configuration_id, offset, limit)


def get_mixed_cells(
    result_id: str,
    configuration_id: Optional[str] = None,
    include: str = "all",
    offset: int = 0,
    limit: int = 2,
) -> Dict[str, Any]:
    """Fetch up to ten per-configuration or combined GeoJSON cells (default two)."""
    return _mixed_cells(result_id, configuration_id, include, offset, limit)


def get_mixed_revisit(
    result_id: str, configuration_id: Optional[str] = None
) -> Dict[str, Any]:
    """Fetch combined or per-configuration event-spacing summary metrics."""
    return _mixed_revisit(result_id, configuration_id)


def get_mixed_event_spacing(
    result_id: str,
    configuration_id: Optional[str] = None,
    offset: int = 0,
    limit: int = 5,
) -> Dict[str, Any]:
    """Fetch up to 20 spacing rows (default five) for combined or selected scope."""
    return _mixed_event_spacing(result_id, configuration_id, offset, limit)


def get_pointed_events(
    result_id: str, offset: int = 0, limit: int = 100
) -> Dict[str, Any]:
    """Fetch paged TAT-C pointed viewing epochs and envelope metadata."""
    return _pointed_events(result_id, offset, limit)


def get_pointed_daily(
    result_id: str, offset: int = 0, limit: int = 31
) -> Dict[str, Any]:
    """Fetch half-open UTC-day event accounting for a pointed study."""
    return _pointed_daily(result_id, offset, limit)


def get_pointed_cells(
    result_id: str,
    include: str = "all",
    offset: int = 0,
    limit: int = 144,
) -> Dict[str, Any]:
    """Fetch paged GeoJSON cells and event counts for a pointed study."""
    return _pointed_cells(result_id, include, offset, limit)


def get_pointed_revisit(result_id: str) -> Dict[str, Any]:
    """Fetch event-spacing metrics for a pointed study."""
    return _pointed_revisit(result_id)


def get_pointed_event_spacing(
    result_id: str, offset: int = 0, limit: int = 50
) -> Dict[str, Any]:
    """Fetch paged per-cell event-spacing values for a pointed study."""
    return _pointed_event_spacing(result_id, offset, limit)
