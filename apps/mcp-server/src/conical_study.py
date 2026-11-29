"""Staged conical, pointed, and mixed instrument studies.

The workflow mirrors the legacy staged access path: begin locks the
spacecraft and window, region sets the bounds, prepare resolves a sourced
instrument configuration and returns an acceptance revision, and finish runs
only the accepted proposal. TAT-C does all propagation and viewing-event
geometry; application code only validates inputs and applies UTC-day and
spacing accounting.
"""

from __future__ import annotations

import copy
import hashlib
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

from .applicability import (
    ApplicabilityAssumption,
    combined_coverage_status,
    compute_coverage,
    configuration_established_intervals,
    merge_intervals,
    parse_iso,
    result_completeness,
    subtract_intervals,
)
from .conical_accounting import (
    ACCOUNTING_METHOD,
    EVENT_DEFINITION,
    MIXED_ACCOUNTING_METHOD,
    MIXED_CONFIGURATION_ACCOUNTING_METHOD,
    POINTED_ACCOUNTING_METHOD,
    POINTED_EVENT_DEFINITION,
    normalize_mixed_events,
    normalize_events,
    summarize_events,
)
from .configuration_registry import resolve_instrument_configuration
from .conical_config import (
    SCHEMA_VERSION,
    ConicalConfiguration,
    configuration_from_snapshot as conical_configuration_from_snapshot,
    iso_utc,
    source_choices_from_snapshot,
)
from .instrument_tatc import collect_cell_events, resolved_snapshot
from .pointed_config import (
    SCHEMA_VERSION as POINTED_SCHEMA_VERSION,
    PointedConfiguration,
    configuration_from_snapshot as pointed_configuration_from_snapshot,
)
from .software import server_build
from .coverage_core import (
    MAX_GRID_CELLS,
    MAX_YEAR_CELL_CONFIGURATIONS,
    MAX_YEAR_GRID_CELLS,
    MAX_YEAR_WORKERS,
    SHORT_WINDOW_MAX,
    _build_grid,
    _parse_utc,
    _public_satellites,
)
from .result_store import (
    get_draft as _get_draft,
    get_result as _get_saved,
    paginate as _paginate,
    save_result as _save_result,
    set_draft_study_proposal as _set_proposal,
)

InstrumentConfiguration = Union[ConicalConfiguration, PointedConfiguration]

MAX_EVALUATED_CONFIGURATIONS = 1
MAX_MIXED_CONFIGURATIONS = 6
MAX_MIXED_EVENT_PAGE_SIZE = 20
MAX_MIXED_CELL_PAGE_SIZE = 10
MAX_MIXED_SPACING_PAGE_SIZE = 20
MAX_APPLICABILITY_ASSUMPTIONS = 24
# Below this many cell-days, starting worker processes costs more than it saves.
POOL_MIN_CELL_DAYS = 100

OMITTED_ACCESS_DEFINITION = (
    "A requested configuration recorded as omitted has unknown access. It "
    "contributes no events, cells, or area and is not a modeled zero. A modeled "
    "configuration with zero valid events is a modeled zero over its established "
    "applicability interval."
)


class OmissionEvidence(BaseModel):
    """A source reference retained with a requested-but-unmodeled instrument."""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    authority: str = Field(min_length=1, max_length=200)
    title: str = Field(min_length=1, max_length=300)
    url: str = Field(min_length=1, max_length=2048)
    locator: Optional[str] = Field(default=None, max_length=500)
    excerpt: Optional[str] = Field(default=None, max_length=4000)
    note: Optional[str] = Field(default=None, max_length=2000)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("omission evidence url must be an http(s) URL")
        return value


class OmissionRequest(BaseModel):
    """One requested instrument this study cannot model.

    Omitted entries are part of the accepted scope. An awaiting-clarification
    entry records the open question without pretending the instrument is either
    modeled or explicitly omitted. Mode comparison for duplicate detection is
    exact text after trimming, so a descriptive alias does not match the
    configuration's operating_mode.
    """

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    instrument: str = Field(min_length=1, max_length=200)
    spacecraft: str = Field(min_length=1, max_length=200)
    norad_id: Optional[int] = Field(default=None, gt=0)
    mode: Optional[str] = Field(default=None, max_length=200)
    status: Literal["omitted", "awaiting_clarification"] = "omitted"
    reason_code: Literal[
        "missing_evidence",
        "unsupported_instrument",
        "unsupported_mode",
        "unresolved_source_conflict",
        "outside_applicability",
        "other",
    ]
    reason: str = Field(min_length=1, max_length=4000)
    question: Optional[str] = Field(default=None, max_length=2000)
    evidence: List[OmissionEvidence] = Field(default_factory=list, max_length=10)

    @field_validator("norad_id", mode="before")
    @classmethod
    def _reject_bool_norad(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("norad_id must be an integer, not a boolean")
        return value

    @model_validator(mode="after")
    def _check_status_detail(self) -> "OmissionRequest":
        if self.status == "awaiting_clarification" and not (
            self.question and self.question.strip()
        ):
            raise ValueError(
                "awaiting_clarification omissions require question to resolve"
            )
        if self.status == "omitted" and self.question is not None:
            raise ValueError(
                "question is only valid when status is awaiting_clarification"
            )
        return self


EVIDENCE_NOTE = (
    "Viewing events are modeled access at grid-cell centers. This does not "
    "confirm an actual acquisition, cloud-free pixels, or usable imagery."
)

EVENT_FILTER_DEFINITION = (
    "Pass direction is the sign of the TAT-C propagated geodetic latitude change "
    "around the event epoch. A zero change is unclassified; when a filter is set, "
    "unclassified events are excluded."
)

BASE_LIMITS = [
    "Modeled orbital access is not confirmation of an actual instrument acquisition.",
    "Cloud conditions and retrieval quality are not modeled.",
    "Grid-cell center sampling is not pixel-resolution mapping; an observed cell does not mean every point in that cell or part of the ROI was viewed.",
    "The within-14-day window relative to the latest OMM epoch is our chosen request guardrail, not a guarantee of prediction accuracy.",
    "A daily observed area counts each visited cell once per day; it is not continuous observation time.",
    "Field-of-regard envelopes are retained as event metadata only. Their durations are not viewing duration or uncovered duration.",
    "Continuous viewing duration and continuous uncovered duration are unavailable for this event-based result.",
    "Calculations are clipped to each configuration's established applicability and any accepted study assumption. Unresolved dates are reported as unknown, never as zero-access observations.",
    "Configuration applicability is not orbit availability or a confirmed acquisition schedule; orbit freshness is checked separately.",
    "The server validates configuration structure, units, ranges, and evidence references; it does not authenticate source text or independently verify the researcher's conversation.",
    "This is a geometric-access and software-integration exercise, not mission validation or an acquisition schedule.",
    "Results and drafts expire 24 hours after saving; an earlier server restart clears them and capacity eviction can remove older entries.",
]

YEAR_LIMITS = [
    "Long-horizon runs propagate one OMM epoch far beyond the 14-day short-window guardrail; timing of individual events drifts and only aggregate statistics should be quoted.",
    f"Windows over 3 days allow at most {MAX_YEAR_GRID_CELLS} cells and {MAX_YEAR_CELL_CONFIGURATIONS} cells times evaluated configurations.",
]


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _validated_orbit_direction(value: Any) -> Optional[str]:
    """Validate a study-level pass-direction filter."""
    if value is None:
        return None
    if not isinstance(value, str) or value.strip().lower() not in (
        "ascending",
        "descending",
    ):
        raise ValueError(
            "orbit_direction must be None, 'ascending', or 'descending'"
        )
    return value.strip().lower()


def _canonical(payload: Any) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)


def _sha256(payload: Any) -> str:
    return hashlib.sha256(_canonical(payload).encode("utf-8")).hexdigest()


def _omission_id(item: Dict[str, Any]) -> str:
    """Return a deterministic ID for one requested instrument identity."""
    identity = {
        "instrument": str(item["instrument"]).strip().lower(),
        "spacecraft": str(item["spacecraft"]).strip().lower(),
        "mode": (item.get("mode") or "").strip().lower(),
    }
    return "omission:" + _sha256(identity)[:16]


def _omm_hash(omm_records: Sequence[Dict[str, Any]]) -> str:
    return _sha256(list(omm_records))


def _stage_orbits(stage: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Return the exact orbit inputs retained with a study."""
    return [
        {
            "norad_id": int(item["norad_id"]),
            "satellite": item["satellite"],
            "omm_epoch_utc": item["omm_epoch_utc"],
            "omm_age_hours": item["omm_age_hours"],
            "omm_mean_altitude_km": item["omm_mean_altitude_km"],
            "omm_hash": _omm_hash(item["omm_records"]),
            "omm_records": copy.deepcopy(item["omm_records"]),
        }
        for item in stage["satellites"]
    ]


def _snapshot_reference(
    *,
    setup_revision: str,
    configuration_digest: str,
    study_kind: str,
    draft_id: Optional[str] = None,
    result_id: Optional[str] = None,
) -> Dict[str, Any]:
    """Point at the full immutable setup without repeating it."""
    reference = {
        "retrieve_with": "get_study_setup",
        "study_kind": study_kind,
        "setup_revision": setup_revision,
        "configuration_digest": configuration_digest,
    }
    if draft_id:
        reference["draft_id"] = draft_id
    if result_id:
        reference["result_id"] = result_id
    return reference


def _compact_configuration(snapshot: Dict[str, Any]) -> Dict[str, Any]:
    """Keep consequential configuration fields and reference full evidence.

    The complete snapshot, including every evidence excerpt and rationale,
    remains in the temporary draft or result store and is returned by the
    study setup getter.
    """
    keys = (
        "schema_version",
        "configuration_id",
        "revision",
        "instrument",
        "spacecraft",
        "operating_mode",
        "channel",
        "geometry",
        "applicability",
        "source_revision",
        "tatc_mapping",
        "software",
    )
    compact = {key: snapshot[key] for key in keys if key in snapshot}
    compact["evidence"] = [
        {
            "evidence_id": evidence["evidence_id"],
            "authority": evidence["authority"],
            "title": evidence["title"],
            "url": evidence["url"],
            "document_revision": evidence["document_revision"],
            "locator": evidence["locator"],
            "supports": evidence["supports"],
        }
        for evidence in snapshot.get("evidence", [])
    ]
    compact["evidence_note"] = (
        "Full evidence excerpts and interpretations are retained in the "
        "temporary store. Retrieve them with get_study_setup."
    )
    return compact


def _summary_provenance(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return the small accepted-provenance record without the full snapshot."""
    provenance = payload["provenance"]
    return {
        key: provenance[key]
        for key in (
            "setup_revision",
            "accepted_setup_revision",
            "accepted_at_utc",
            "orbit",
            "software",
        )
        if key in provenance
    }


def _parse_window(stage: Dict[str, Any]) -> Tuple[datetime, datetime]:
    return (
        _parse_utc(stage["window_start_utc"], "window_start_utc"),
        _parse_utc(stage["window_end_utc_exclusive"], "window_end_utc_exclusive"),
    )


def _check_grid_size(
    cells: Sequence[Dict[str, Any]], long_window: bool
) -> None:
    if not long_window:
        if len(cells) > MAX_GRID_CELLS:
            raise ValueError(f"Grid must contain no more than {MAX_GRID_CELLS} cells")
        return
    if len(cells) > MAX_YEAR_GRID_CELLS:
        raise ValueError(
            f"Grid must contain no more than {MAX_YEAR_GRID_CELLS} cells for "
            "windows over 3 days"
        )
    if len(cells) * MAX_EVALUATED_CONFIGURATIONS > MAX_YEAR_CELL_CONFIGURATIONS:
        raise ValueError(
            f"Windows over 3 days allow at most {MAX_YEAR_CELL_CONFIGURATIONS} "
            f"cells times evaluated configurations; {len(cells)} cells x "
            f"{MAX_EVALUATED_CONFIGURATIONS} configuration is too many"
        )


def _resolve_applicability_assumptions(
    raw: Any,
    configuration_ids: Sequence[str],
    start: datetime,
    end: datetime,
) -> List[ApplicabilityAssumption]:
    """Validate the caller's explicitly recorded applicability extensions."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ValueError("applicability_assumptions must be a JSON list")
    if len(raw) > MAX_APPLICABILITY_ASSUMPTIONS:
        raise ValueError(
            f"At most {MAX_APPLICABILITY_ASSUMPTIONS} applicability assumptions "
            "are allowed"
        )
    known = set(configuration_ids)
    resolved: List[ApplicabilityAssumption] = []
    seen = set()
    for index, item in enumerate(raw):
        try:
            assumption = ApplicabilityAssumption.model_validate(item)
        except ValidationError as exc:
            raise ValueError(
                f"Applicability assumption {index + 1} rejected: "
                f"{_configuration_error(exc)}"
            ) from exc
        if assumption.configuration_id not in known:
            raise ValueError(
                f"Applicability assumption {index + 1} names configuration "
                f"{assumption.configuration_id!r}, which this study does not "
                "select"
            )
        if (
            assumption.end_utc_exclusive <= start
            or assumption.start_utc >= end
        ):
            raise ValueError(
                f"Applicability assumption {index + 1} for "
                f"{assumption.configuration_id!r} does not overlap the requested "
                "window"
            )
        key = (
            assumption.configuration_id,
            iso_utc(assumption.start_utc),
            iso_utc(assumption.end_utc_exclusive),
        )
        if key in seen:
            raise ValueError(
                f"Applicability assumption {index + 1} repeats the same "
                "configuration and interval"
            )
        seen.add(key)
        resolved.append(assumption)
    return resolved


def _assumptions_for(
    configuration_id: str, assumptions: Sequence[ApplicabilityAssumption]
) -> List[ApplicabilityAssumption]:
    return [
        assumption
        for assumption in assumptions
        if assumption.configuration_id == configuration_id
    ]


def _coverage_for_configuration(
    configuration: InstrumentConfiguration,
    assumptions: Sequence[ApplicabilityAssumption],
    start: datetime,
    end: datetime,
) -> Dict[str, Any]:
    return compute_coverage(
        configuration_id=configuration.configuration_id,
        established=configuration_established_intervals(configuration),
        assumptions=assumptions,
        start=start,
        end=end,
    )


def _validate_assumption_extends(
    configuration: InstrumentConfiguration,
    assumptions: Sequence[ApplicabilityAssumption],
    start: datetime,
    end: datetime,
) -> None:
    """Require each assumption to add accepted time inside the window."""
    established = configuration_established_intervals(configuration)
    for assumption in assumptions:
        addition = subtract_intervals([assumption.interval()], established)
        addition = [
            (max(start, left), min(end, right))
            for left, right in addition
            if max(start, left) < min(end, right)
        ]
        if not addition:
            raise ValueError(
                f"Applicability assumption for "
                f"{configuration.configuration_id!r} lies entirely inside the "
                "established applicability interval and adds no modeled time"
            )


def _require_modeled_overlap(
    coverage: Dict[str, Any],
    *,
    configuration_id: str,
    mixed: bool,
    label: str = "configuration",
) -> None:
    if coverage["modeled_intervals"]:
        return
    established = coverage["established_intervals"]
    established_text = ", ".join(
        f"[{row['start_utc']}, {row['end_utc_exclusive']})"
        for row in established
    ) or "none"
    if mixed:
        raise ValueError(
            f"Configuration {configuration_id!r} has no calculable overlap with "
            f"the requested window. Its established intervals are {established_text}. "
            "Record this configuration as an explicit omission with a reason, or "
            "provide an explicit applicability assumption the researcher accepts."
        )
    raise ValueError(
        f"Configuration {configuration_id!r} has no calculable overlap with the "
        f"requested window. Its established intervals are {established_text}. "
        "Choose a window inside an established interval, supply a different "
        "sourced configuration, or provide an explicit applicability assumption."
    )


def _applicability_warnings(coverage: Dict[str, Any]) -> List[str]:
    warnings = []
    if coverage["status"] == "partial":
        warnings.append(
            "This study is partial by date: unresolved intervals remain outside "
            "established applicability and outside accepted assumptions. Those "
            "intervals are unknown, not zero access."
        )
    if coverage["status"] == "complete_under_assumptions":
        warnings.append(
            "Part of this window is modeled only under researcher-accepted "
            "applicability assumptions, not independently established dates."
        )
    for assumption in coverage["assumptions"]:
        warnings.append(
            "Accepted applicability assumption for "
            f"{assumption['configuration_id']} from {assumption['start_utc']} to "
            f"{assumption['end_utc_exclusive']}: {assumption['rationale']}"
        )
    return warnings


def _consequential_payload(
    stage: Dict[str, Any],
    snapshot: Dict[str, Any],
    cells: Sequence[Dict[str, Any]],
    grid_rows: int,
    grid_columns: int,
    registry_selection: Optional[Dict[str, Any]] = None,
    study_kind: str = "conical",
    applicability: Optional[Dict[str, Any]] = None,
    orbit_direction: Optional[str] = None,
) -> Dict[str, Any]:
    satellite = stage["satellites"][0]
    start, end = _parse_window(stage)
    return {
        "study_kind": f"single_{study_kind}_configuration",
        "schema_version": snapshot["schema_version"],
        "accounting_method": (
            POINTED_ACCOUNTING_METHOD
            if study_kind == "pointed"
            else ACCOUNTING_METHOD
        ),
        "window_start_utc": iso_utc(start),
        "window_end_utc_exclusive": iso_utc(end),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid": {
            "rows": int(grid_rows),
            "columns": int(grid_columns),
            "cell_count": len(cells),
        },
        "satellite": {
            "name": str(satellite["satellite"]),
            "norad_id": int(satellite["norad_id"]),
            "omm_epoch_utc": satellite["omm_epoch_utc"],
            "omm_hash": _omm_hash(satellite["omm_records"]),
            "omm_mean_altitude_km": satellite["omm_mean_altitude_km"],
        },
        "configuration_digest": _sha256(snapshot),
        "configuration": snapshot,
        "registry_selection": registry_selection,
        "orbit_direction_filter": orbit_direction,
        "source_choices": source_choices_from_snapshot(snapshot),
        "approximation_ids": [
            approximation["approximation_id"]
            for approximation in snapshot["approximations"]
        ],
        "applicability": applicability
        or {
            "established_intervals": [
                {
                    "start_utc": snapshot["applicability"]["start_utc"],
                    "end_utc_exclusive": snapshot["applicability"][
                        "end_utc_exclusive"
                    ],
                }
            ],
            "modeled_intervals": [],
            "unresolved_intervals": [],
            "assumptions": [],
        },
        "software": snapshot["software"],
        "evaluated_configuration_count": MAX_EVALUATED_CONFIGURATIONS,
    }


def _setup_revision(
    stage: Dict[str, Any],
    snapshot: Dict[str, Any],
    cells: Sequence[Dict[str, Any]],
    grid_rows: int,
    grid_columns: int,
    registry_selection: Optional[Dict[str, Any]] = None,
    study_kind: str = "conical",
    applicability: Optional[Dict[str, Any]] = None,
    orbit_direction: Optional[str] = None,
) -> Tuple[str, Dict[str, Any]]:
    consequential = _consequential_payload(
        stage,
        snapshot,
        cells,
        grid_rows,
        grid_columns,
        registry_selection,
        study_kind,
        applicability,
        orbit_direction,
    )
    return "sha256:" + _sha256(consequential), consequential


def _configuration_error(exc: ValidationError) -> str:
    parts = []
    for error in exc.errors():
        location = ".".join(str(part) for part in error["loc"])
        parts.append(f"{location}: {error['msg']}" if location else error["msg"])
    return "; ".join(parts)


def _replay_configuration(configuration: Any) -> Any:
    """Return the claim-form input for a study-specific configuration."""
    if isinstance(configuration, (ConicalConfiguration, PointedConfiguration)):
        data = configuration.model_dump(mode="json")
        data.pop("evidence", None)
        data["source_claims"] = [
            claim.model_dump(mode="json")
            for claim in configuration.source_claims
        ]
        return data
    return copy.deepcopy(configuration)


def _load_configuration(configuration: Any, study_kind: str) -> InstrumentConfiguration:
    expected = PointedConfiguration if study_kind == "pointed" else ConicalConfiguration
    if isinstance(configuration, expected):
        return configuration
    if not isinstance(configuration, dict):
        if study_kind == "conical":
            raise ValueError(
                "configuration must be one conical configuration object; "
                "multi-instrument and multi-configuration studies are not supported "
                "in this increment"
            )
        raise ValueError(
            f"configuration must be one {study_kind} configuration object; "
            "multiple configured instruments are not supported in this increment"
        )
    try:
        return expected.model_validate(configuration)
    except ValidationError as exc:
        raise ValueError(f"Configuration rejected: {_configuration_error(exc)}") from exc


def _check_staged_spacecraft(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    study_kind: str,
) -> Dict[str, Any]:
    if len(stage["satellites"]) != 1:
        raise ValueError(
            f"{study_kind.capitalize()} studies support exactly one spacecraft "
            "in this increment. "
            "Start a new draft with one satellite identifier."
        )
    satellite = stage["satellites"][0]
    if int(satellite["norad_id"]) != int(configuration.spacecraft.norad_id):
        raise ValueError(
            "The configuration spacecraft "
            f"{configuration.spacecraft.name!r} (NORAD "
            f"{configuration.spacecraft.norad_id}) does not match the staged "
            f"satellite {satellite['satellite']!r} (NORAD {satellite['norad_id']}). "
            "Begin a new draft for the configured spacecraft."
        )
    stage_name = str(satellite["satellite"]).lower()
    names = [configuration.spacecraft.name, *configuration.spacecraft.aliases]
    if not any(name and name.lower() in stage_name for name in names):
        raise ValueError(
            f"Configuration spacecraft name {configuration.spacecraft.name!r} "
            f"and aliases {configuration.spacecraft.aliases!r} do not match the "
            f"orbit-provider name {satellite['satellite']!r}, even though the "
            "NORAD ID matches. Use the orbit-provider identity or add an alias "
            "before preparing the study."
        )
    return satellite


def _limits(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    long_window: bool,
    coverage: Optional[Dict[str, Any]] = None,
) -> List[str]:
    start, end = _parse_window(stage)
    coverage = coverage or {}
    applicability_limit = (
        "Configuration applicability status: "
        f"{coverage.get('status', 'unknown')}. Modeled intervals: "
        + (
            ", ".join(
                f"[{row['start_utc']}, {row['end_utc_exclusive']})"
                for row in coverage.get("modeled_intervals", [])
            )
            or "none"
        )
        + ". Unresolved intervals are unknown, not zero access."
    )
    limits = [
        *BASE_LIMITS,
        applicability_limit,
        f"Exactly one configuration and one spacecraft are evaluated in this increment; requested window length is {round((end - start).total_seconds() / 3600, 3)} hours.",
    ]
    if long_window:
        limits.extend(YEAR_LIMITS)
    return limits


def _direction_warning(direction: Optional[str]) -> List[str]:
    if not direction:
        return []
    return [
        f"Only {direction} passes are counted. Pass direction is derived from the "
        "TAT-C propagated latitude at each event epoch, not from an acquisition "
        "schedule. Events whose direction cannot be classified are excluded."
    ]


def _warnings(
    configuration: InstrumentConfiguration,
    proposal: Optional[bool] = False,
    registry_selection: Optional[Dict[str, Any]] = None,
) -> List[str]:
    warnings = configuration.warnings()
    registry_selection = registry_selection or {}
    if registry_selection.get("source") == "source_refresh_candidate":
        warnings.append(
            "This configuration is a source-refresh candidate supplied for this "
            "server session. A shared registry revision requires a reviewed "
            "repository change."
        )
    for check in registry_selection.get("source_change_notices", []):
        if check.get("status") == "geometry_changed":
            changes = ", ".join(
                f"{item['parameter']}: {item['previous_value']} -> {item['new_value']}"
                for item in check.get("geometry_changes", [])
            )
            warnings.append(
                f"An explicit source refresh reports changed geometry in revision "
                f"{check.get('new_revision')}: {changes}. Choose and accept one "
                "exact configuration revision for this study."
            )
        elif check.get("status") == "applicability_changed":
            changes = ", ".join(
                f"{item['parameter']}: {item['previous_value']} -> "
                f"{item['new_value']}"
                for item in check.get("applicability_changes", [])
            )
            warnings.append(
                "An explicit source refresh reports changed applicability in "
                f"revision {check.get('new_revision')}: {changes}. Choose and "
                "accept one exact configuration revision for this study."
            )
        elif check.get("status") == "documentation_changed":
            warnings.append(
                "An explicit source refresh reports a documentation change without "
                "a recorded geometry change. Review its source evidence before use."
            )
    for check in registry_selection.get("refresh_uncertainty", []):
        warnings.append(
            "An explicit source refresh failed; the current source state is unknown. "
            f"Failure: {check.get('failure_reason')}. The selected revision remains "
            "limited to its recorded applicability and evidence."
        )
    if proposal:
        warnings.append(
            "No calculation has run. The proposal is awaiting the researcher's "
            "acceptance of this setup revision."
        )
    return warnings


def _proposal_payload(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    snapshot: Dict[str, Any],
    cells: Sequence[Dict[str, Any]],
    grid_rows: int,
    grid_columns: int,
    setup_revision: str,
    consequential: Dict[str, Any],
    registry_selection: Optional[Dict[str, Any]] = None,
    study_kind: str = "conical",
    assumptions: Sequence[ApplicabilityAssumption] = (),
    coverage: Optional[Dict[str, Any]] = None,
    orbit_direction: Optional[str] = None,
) -> Dict[str, Any]:
    start, end = _parse_window(stage)
    long_window = end - start > SHORT_WINDOW_MAX
    coverage = coverage or consequential["applicability"]
    limits = _limits(stage, configuration, long_window, coverage)
    completeness = result_completeness(coverage["status"], False)
    warnings = _warnings(
        configuration, proposal=True, registry_selection=registry_selection
    )
    warnings.extend(_applicability_warnings(coverage))
    warnings.extend(_direction_warning(orbit_direction))
    consequential_settings = [
        {
            "setting": "window",
            "value": {
                "start_utc": iso_utc(start),
                "end_utc_exclusive": iso_utc(end),
            },
            "why": "Event membership and daily accounting depend on the exact UTC window.",
        },
        {
            "setting": "region",
            "value": [float(value) for value in stage["roi_bbox"]],
            "why": "Cell centers and geodesic cell areas are derived from the region.",
        },
        {
            "setting": "grid",
            "value": consequential["grid"],
            "why": "Cell centers, cell identities, and area accounting depend on the grid.",
        },
        {
            "setting": "satellite_orbit",
            "value": consequential["satellite"],
            "why": "The orbit epoch and element set change propagation and event times.",
        },
        {
            "setting": "configuration",
            "value": {
                "configuration_id": configuration.configuration_id,
                "revision": configuration.revision,
                "digest": consequential["configuration_digest"],
            },
            "why": "Geometry, frames, evidence, interpolations, and approximations define the study.",
        },
        {
            "setting": "source_choices",
            "value": consequential["source_choices"],
            "why": "The chosen sector, angle interpretation, and frame must be the accepted ones.",
        },
        {
            "setting": "approximations",
            "value": consequential["approximation_ids"],
            "why": "Accepted approximations remain attached to the result.",
        },
        {
            "setting": "applicability",
            "value": coverage,
            "why": "Established dates, accepted study assumptions, modeled intervals, and unresolved dates define what can be calculated.",
        },
        {
            "setting": "software",
            "value": consequential["software"],
            "why": "A TAT-C or Python change can change numerical results.",
        },
        {
            "setting": "orbit_direction_filter",
            "value": orbit_direction or "both",
            "why": "A one-sided pass filter changes which viewing events are counted.",
        },
    ]
    if registry_selection is not None:
        consequential_settings.append(
            {
                "setting": "registry_revision",
                "value": {
                    "configuration_id": registry_selection["configuration_id"],
                    "revision": registry_selection["revision"],
                    "source": registry_selection["source"],
                    "source_change_notices": registry_selection[
                        "source_change_notices"
                    ],
                    "refresh_uncertainty": registry_selection["refresh_uncertainty"],
                },
                "why": "The exact source revision and known source changes define the configuration accepted for this study.",
            }
        )
    return {
        "draft_id": stage.get("draft_id"),
        "status": "awaiting_acceptance",
        "setup_revision": setup_revision,
        "configuration_digest": consequential["configuration_digest"],
        "snapshot": _snapshot_reference(
            setup_revision=setup_revision,
            configuration_digest=consequential["configuration_digest"],
            study_kind=study_kind,
            draft_id=str(stage.get("draft_id") or ""),
        ),
        "satellite": stage["satellite"],
        "satellites": _public_satellites(stage),
        "instrument": configuration.instrument,
        "configuration_id": configuration.configuration_id,
        "configuration_revision": configuration.revision,
        "registry_selection": registry_selection,
        "configuration": _compact_configuration(snapshot),
        "orbit_direction_filter": orbit_direction,
        "window_start_utc": iso_utc(start),
        "window_end_utc_exclusive": iso_utc(end),
        "window_duration_hours": round((end - start).total_seconds() / 3600, 3),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid": {
            "rows": int(grid_rows),
            "columns": int(grid_columns),
            "cell_count": len(cells),
            "max_cell_axis_span_deg": round(
                max(
                    (
                        float(stage["roi_bbox"][2]) - float(stage["roi_bbox"][0])
                    )
                    / grid_columns,
                    (
                        float(stage["roi_bbox"][3]) - float(stage["roi_bbox"][1])
                    )
                    / grid_rows,
                ),
                6,
            ),
        },
        "consequential_settings": consequential_settings,
        "applicability": coverage,
        "applicability_status": coverage.get("status"),
        "completeness_status": completeness,
        "modeled_hours": coverage.get("modeled_hours", 0),
        "unresolved_hours": coverage.get("unresolved_hours", 0),
        "unresolved_dates": coverage.get("unresolved_intervals", []),
        "source_conflicts": snapshot["source_conflicts"],
        "approximations": snapshot["approximations"],
        "approximation_status": snapshot["approximation_status"],
        "geometry_checks": snapshot["geometry_checks"],
        "interpretation": snapshot["interpretation"],
        "warnings": warnings,
        "limits": limits,
        "evidence_note": EVIDENCE_NOTE,
        "acceptance": {
            "required": True,
            "setup_revision": setup_revision,
            "instruction": (
                "Present the chosen source options, approximations, warnings, "
                "region, grid, window, and the modeled and unresolved dates. "
                "If they accept, call the "
                f"{study_kind} finish tool with this exact setup revision and "
                "accept_setup=true. An accepted applicability assumption is "
                "part of this revision. Any change to a consequential setting "
                "requires a new preparation and acceptance. A partial-date "
                "result must be described as partial, not complete."
            ),
        },
        "next_step": (
            "Ask the researcher to accept this proposal. If accepted, call the "
            f"{study_kind} finish tool with draft_id, accepted_setup_revision set to "
            f"{setup_revision!r}, and accept_setup=true. Do not add legacy "
            f"geometry arguments to the {study_kind} finish call. Full evidence "
            "excerpts and rationales remain available through the study setup "
            "getter with this draft ID and setup revision."
        ),
    }


def _prepare_study(
    draft_id: Any,
    grid_rows: Any,
    grid_columns: Any,
    configuration: Any = None,
    configuration_id: Optional[str] = None,
    configuration_revision: Optional[str] = None,
    applicability_assumptions: Any = None,
    orbit_direction: Any = None,
    *,
    study_kind: str,
) -> Dict[str, Any]:
    """Resolve one sourced instrument configuration into a proposal."""
    orbit_direction = _validated_orbit_direction(orbit_direction)
    registry_selection = None
    if configuration_id is not None or configuration_revision is not None:
        if configuration is not None:
            raise ValueError(
                "Supply either a study-specific configuration or an exact registry "
                "configuration_id and configuration_revision, not both"
            )
        if configuration_id is None:
            raise ValueError(
                "configuration_id is required when selecting a registry revision"
            )
        resolved_configuration, registry_selection = resolve_instrument_configuration(
            configuration_id, configuration_revision
        )
        expected = PointedConfiguration if study_kind == "pointed" else ConicalConfiguration
        if not isinstance(resolved_configuration, expected):
            raise ValueError(
                f"Registry ID {configuration_id!r} does not identify a {study_kind} "
                "configuration. Choose an exact revision from the matching lookup."
            )
    else:
        if configuration is None:
            raise ValueError(
                "Supply a study-specific configuration or an exact registry "
                "configuration_id and configuration_revision"
            )
        resolved_configuration = _load_configuration(configuration, study_kind)
    stage = copy.deepcopy(_get_draft(draft_id))
    if stage.get("mixed_proposal"):
        raise ValueError(
            "This draft already has a mixed proposal. Use the mixed finish tool "
            "with its accepted setup revision, or start a new draft for a "
            "single-configuration study."
        )
    if stage.get("roi_bbox") is None:
        raise ValueError(
            f"This draft has no region yet. Call the region tool with four "
            f"separate numeric bounds before preparing a {study_kind} study"
        )
    _check_staged_spacecraft(stage, resolved_configuration, study_kind)
    start, end = _parse_window(stage)
    assumptions = _resolve_applicability_assumptions(
        applicability_assumptions,
        [resolved_configuration.configuration_id],
        start,
        end,
    )
    _validate_assumption_extends(resolved_configuration, assumptions, start, end)
    coverage = _coverage_for_configuration(
        resolved_configuration, assumptions, start, end
    )
    _require_modeled_overlap(
        coverage,
        configuration_id=resolved_configuration.configuration_id,
        mixed=False,
    )
    cells = _build_grid(stage["roi_bbox"], grid_rows, grid_columns)
    _check_grid_size(cells, end - start > SHORT_WINDOW_MAX)
    try:
        snapshot = resolved_snapshot(
            resolved_configuration, stage["satellites"][0]["omm_records"]
        )
    except ValueError:
        raise
    except Exception as exc:  # TAT-C object construction failures
        raise ValueError(
            f"Could not resolve the {study_kind} configuration: {exc}"
        ) from exc
    setup_revision, consequential = _setup_revision(
        stage,
        snapshot,
        cells,
        grid_rows,
        grid_columns,
        registry_selection,
        study_kind,
        coverage,
        orbit_direction,
    )
    proposal = _proposal_payload(
        stage,
        resolved_configuration,
        snapshot,
        cells,
        grid_rows,
        grid_columns,
        setup_revision,
        consequential,
        registry_selection,
        study_kind,
        assumptions,
        coverage,
        orbit_direction,
    )
    proposal["draft_id"] = str(draft_id).strip()
    proposal["snapshot"]["draft_id"] = proposal["draft_id"]
    _set_proposal(
        draft_id,
        study_kind,
        {
            "study_kind": study_kind,
            "setup_revision": setup_revision,
            "configuration_digest": consequential["configuration_digest"],
            "grid_rows": int(grid_rows),
            "grid_columns": int(grid_columns),
            "configuration": snapshot,
            "replay_configuration": (
                _replay_configuration(configuration)
                if registry_selection is None
                else None
            ),
            "registry_selection": registry_selection,
            "applicability_assumptions": [
                assumption.public() for assumption in assumptions
            ],
            "applicability": coverage,
            "orbit_direction_filter": orbit_direction,
            "consequential": consequential,
            "consequential_settings": proposal["consequential_settings"],
            "warnings": proposal["warnings"],
            "limits": proposal["limits"],
            "evidence_note": proposal["evidence_note"],
            "prepared_at_utc": iso_utc(_utcnow()),
        },
    )
    return proposal


def prepare_conical_study(
    draft_id: Any,
    grid_rows: Any,
    grid_columns: Any,
    configuration: Any = None,
    configuration_id: Optional[str] = None,
    configuration_revision: Optional[str] = None,
    applicability_assumptions: Any = None,
    orbit_direction: Any = None,
) -> Dict[str, Any]:
    """Resolve a sourced conical configuration into an acceptance proposal."""
    return _prepare_study(
        draft_id,
        grid_rows,
        grid_columns,
        configuration,
        configuration_id,
        configuration_revision,
        applicability_assumptions,
        orbit_direction,
        study_kind="conical",
    )


def prepare_pointed_study(
    draft_id: Any,
    grid_rows: Any,
    grid_columns: Any,
    configuration: Any = None,
    configuration_id: Optional[str] = None,
    configuration_revision: Optional[str] = None,
    applicability_assumptions: Any = None,
    orbit_direction: Any = None,
) -> Dict[str, Any]:
    """Resolve a sourced pointed configuration into an acceptance proposal."""
    return _prepare_study(
        draft_id,
        grid_rows,
        grid_columns,
        configuration,
        configuration_id,
        configuration_revision,
        applicability_assumptions,
        orbit_direction,
        study_kind="pointed",
    )


def _resolve_mixed_configuration(selection: Any) -> Tuple[
    InstrumentConfiguration, Optional[Dict[str, Any]], Optional[str]
]:
    if not isinstance(selection, dict):
        raise ValueError("Each mixed configuration must be an object")
    direction = _validated_orbit_direction(selection.get("orbit_direction"))
    if "configuration_id" in selection or "configuration_revision" in selection:
        if set(selection) - {"orbit_direction"} != {
            "configuration_id",
            "configuration_revision",
        }:
            raise ValueError(
                "A registry selection must contain only configuration_id, "
                "configuration_revision, and optional orbit_direction; do not "
                "combine it with a study-specific configuration."
            )
        if not selection.get("configuration_id") or not selection.get(
            "configuration_revision"
        ):
            raise ValueError(
                "Mixed registry selections require both configuration_id and "
                "configuration_revision. Choose an exact revision from lookup."
            )
        configuration, registry_selection = resolve_instrument_configuration(
            selection["configuration_id"], selection["configuration_revision"]
        )
        if not isinstance(configuration, (ConicalConfiguration, PointedConfiguration)):
            raise ValueError(
                f"Registry ID {selection['configuration_id']!r} is not a supported "
                "conical or pointed configuration."
            )
        return configuration, registry_selection, direction

    if set(selection) - {"orbit_direction"} != {"configuration"}:
        raise ValueError(
            "Each mixed configuration must be either an exact registry selection "
            "with configuration_id and configuration_revision, or a complete "
            "study-specific configuration under configuration. An optional "
            "orbit_direction may be added."
        )
    raw = selection["configuration"]
    if not isinstance(raw, dict):
        raise ValueError("A study-specific configuration must be an object")
    version = raw.get("schema_version")
    if isinstance(version, str) and version.startswith("conical-configuration-"):
        expected = ConicalConfiguration
    elif isinstance(version, str) and version.startswith("pointed-configuration-"):
        expected = PointedConfiguration
    else:
        raise ValueError(
            f"Unsupported mixed configuration schema_version {version!r}; use a "
            "claim-form conical or pointed configuration."
        )
    try:
        return expected.model_validate(raw), None, direction
    except ValidationError as exc:
        raise ValueError(
            f"Configuration rejected: {_configuration_error(exc)}"
        ) from exc


def _omission_warning(item: Dict[str, Any]) -> str:
    if item["status"] == "omitted":
        return (
            f"{item['instrument']} on {item['spacecraft']} is omitted "
            f"({item['reason_code']}): {item['reason']} Its access remains "
            "unknown; it is not a zero-event result."
        )
    return (
        f"{item['instrument']} on {item['spacecraft']} is awaiting "
        f"clarification: {item['question']}"
    )


def _resolve_omissions(
    configurations: Sequence[InstrumentConfiguration], omissions: Any
) -> List[Dict[str, Any]]:
    if omissions is None:
        return []
    if not isinstance(omissions, list):
        raise ValueError("omissions must be a JSON list of requested instruments")
    if len(omissions) > MAX_MIXED_CONFIGURATIONS:
        raise ValueError(
            f"A mixed study may record at most {MAX_MIXED_CONFIGURATIONS} "
            "omitted or unresolved instrument requests."
        )
    modeled = [
        (
            configuration.instrument.strip().lower(),
            [
                _normalized_name(name)
                for name in (
                    configuration.spacecraft.name,
                    *configuration.spacecraft.aliases,
                )
                if name
            ],
            getattr(configuration, "operating_mode", "").strip().lower(),
            int(configuration.spacecraft.norad_id),
        )
        for configuration in configurations
    ]
    resolved: List[Dict[str, Any]] = []
    seen: Dict[str, int] = {}
    for index, raw in enumerate(omissions):
        try:
            request = OmissionRequest.model_validate(raw)
        except ValidationError as exc:
            raise ValueError(
                f"Omission {index + 1} rejected: {_configuration_error(exc)}"
            ) from exc
        item = {
            "instrument": request.instrument,
            "spacecraft": request.spacecraft,
            "norad_id": request.norad_id,
            "mode": request.mode,
            "status": request.status,
            "reason_code": request.reason_code,
            "reason": request.reason,
            "question": request.question,
            "access_status": "unknown",
            "evidence": [
                evidence.model_dump(mode="json") for evidence in request.evidence
            ],
        }
        item["omission_id"] = _omission_id(item)
        previous = seen.get(item["omission_id"])
        if previous is not None:
            raise ValueError(
                f"Omission {index + 1} repeats the requested instrument from "
                f"omission {previous + 1} ({request.instrument!r} on "
                f"{request.spacecraft!r}). Record each requested instrument once."
            )
        seen[item["omission_id"]] = index
        requested_mode = (request.mode or "").strip().lower()
        duplicates_model = any(
            instrument == request.instrument.strip().lower()
            and (
                request.norad_id == norad_id
                or _normalized_name(request.spacecraft) in names
            )
            and (not requested_mode or requested_mode == mode)
            for instrument, names, mode, norad_id in modeled
        )
        if duplicates_model:
            raise ValueError(
                f"{request.instrument!r} on {request.spacecraft!r} is both a "
                "modeled configuration and an omission. Choose one status for "
                "each requested instrument and mode."
            )
        resolved.append(item)
    return resolved


def _normalized_name(value: str) -> str:
    """Normalize a spacecraft name for exact, case-insensitive comparison."""
    return " ".join(str(value).strip().casefold().split())


def _staged_aliases(name: str) -> set[str]:
    """Return a CelesTrak display name and its parenthetical aliases."""
    normalized = _normalized_name(name)
    aliases = {normalized}
    base, separator, qualifier = normalized.partition(" (")
    if separator and qualifier.endswith(")"):
        aliases.add(base)
        aliases.add(qualifier[:-1])
    return aliases


def _check_mixed_spacecraft(
    stage: Dict[str, Any],
    configurations: Sequence[InstrumentConfiguration],
    omissions: Sequence[Dict[str, Any]] = (),
) -> Dict[int, Dict[str, Any]]:
    staged_by_id = {int(item["norad_id"]): item for item in stage["satellites"]}
    staged_names = {
        norad_id: _staged_aliases(str(satellite["satellite"]))
        for norad_id, satellite in staged_by_id.items()
    }
    for configuration in configurations:
        norad_id = int(configuration.spacecraft.norad_id)
        if norad_id in staged_names:
            staged_names[norad_id].update(
                _normalized_name(name)
                for name in (
                    configuration.spacecraft.name,
                    *configuration.spacecraft.aliases,
                )
                if name
            )
    configured_ids = {int(item.spacecraft.norad_id) for item in configurations}
    if len(configured_ids) > MAX_MIXED_CONFIGURATIONS:
        raise ValueError(
            f"A mixed study may use at most {MAX_MIXED_CONFIGURATIONS} spacecraft."
        )
    modeled_identities = [
        (
            configuration.instrument.strip().lower(),
            int(configuration.spacecraft.norad_id),
            getattr(configuration, "operating_mode", "").strip().lower(),
        )
        for configuration in configurations
    ]
    resolved_omissions: List[Tuple[Dict[str, Any], set[int]]] = []
    missing = sorted(configured_ids - set(staged_by_id))
    covered_ids = set(configured_ids)
    for omission in omissions:
        requested_name = _normalized_name(omission["spacecraft"])
        matched_ids = {
            norad_id
            for norad_id, names in staged_names.items()
            if requested_name in names
        }
        if len(matched_ids) > 1:
            raise ValueError(
                f"Omission {omission['omission_id']!r} names spacecraft "
                f"{omission['spacecraft']!r}, which matches more than one staged "
                "spacecraft. Name one exact staged spacecraft."
            )
        omitted_norad = omission.get("norad_id")
        if omitted_norad is not None:
            if omitted_norad in staged_by_id:
                if matched_ids and omitted_norad not in matched_ids:
                    raise ValueError(
                        f"Omission {omission['omission_id']!r} names spacecraft "
                        f"{omission['spacecraft']!r}, which resolves to NORAD "
                        f"{', '.join(map(str, sorted(matched_ids)))}, but norad_id "
                        f"is {omitted_norad}. Correct the omission identity or use "
                        "a name that matches the staged NORAD."
                    )
                # A staged NORAD ID is the authoritative identity.
                covered_ids.add(omitted_norad)
                resolved_omissions.append((omission, {omitted_norad}))
                continue
            if matched_ids:
                raise ValueError(
                    f"Omission {omission['omission_id']!r} names NORAD "
                    f"{omitted_norad}, but staged spacecraft "
                    f"{', '.join(map(str, sorted(matched_ids)))} resolves from "
                    f"{omission['spacecraft']!r}. Correct the omission identity "
                    "or use the staged NORAD ID."
                )
        covered_ids.update(matched_ids)
        resolved_omissions.append((omission, set(matched_ids)))
    resolved_seen: List[Tuple[Dict[str, Any], str, str, int]] = []
    for omission, resolved_ids in resolved_omissions:
        instrument = omission["instrument"].strip().lower()
        mode = (omission.get("mode") or "").strip().lower()
        for norad_id in resolved_ids:
            for previous, previous_instrument, previous_mode, previous_norad in resolved_seen:
                if (
                    instrument == previous_instrument
                    and norad_id == previous_norad
                    and (not mode or not previous_mode or mode == previous_mode)
                ):
                    raise ValueError(
                        f"Omission {omission['omission_id']!r} repeats the requested "
                        f"instrument from omission {previous['omission_id']!r} "
                        f"({omission['instrument']!r} on NORAD {norad_id}). Record "
                        "each requested instrument once."
                    )
            resolved_seen.append((omission, instrument, mode, norad_id))
            if any(
                instrument == modeled_instrument
                and norad_id == modeled_norad
                and (not mode or mode == modeled_mode)
                for modeled_instrument, modeled_norad, modeled_mode in modeled_identities
            ):
                raise ValueError(
                    f"{omission['instrument']!r} on {omission['spacecraft']!r} is "
                    "both a modeled configuration and an omission after resolving "
                    "its spacecraft. Choose one status for each requested "
                    "instrument and mode."
                )
    uncovered = sorted(set(staged_by_id) - covered_ids)
    if missing or uncovered:
        details = []
        if missing:
            details.append("missing staged NORAD IDs " + ", ".join(map(str, missing)))
        if uncovered:
            details.append(
                "staged spacecraft without a selected configuration or recorded "
                "omission: "
                + ", ".join(
                    f"{staged_by_id[norad_id]['satellite']!r} (NORAD {norad_id})"
                    for norad_id in uncovered
                )
            )
        raise ValueError(
            "Every staged spacecraft must match a selected configuration or a "
            "recorded omission, and every selected configuration must match a "
            "staged spacecraft: "
            + "; ".join(details)
            + ". Use the exact staged name, a configuration alias on the same "
            "NORAD, or the omission norad_id. Begin a new draft with the exact "
            "spacecraft set."
        )
    for configuration in configurations:
        satellite = staged_by_id[int(configuration.spacecraft.norad_id)]
        stage_name = str(satellite["satellite"]).lower()
        names = [configuration.spacecraft.name, *configuration.spacecraft.aliases]
        if not any(name and name.lower() in stage_name for name in names):
            raise ValueError(
                f"Configuration {configuration.configuration_id!r} names spacecraft "
                f"{configuration.spacecraft.name!r} and aliases "
                f"{configuration.spacecraft.aliases!r}, but staged NORAD "
                f"{satellite['norad_id']} resolves to {satellite['satellite']!r}. "
                "Correct the identity or add a sourced alias."
            )
    return staged_by_id


def _mixed_consequential_payload(
    stage: Dict[str, Any],
    prepared_configurations: Sequence[Dict[str, Any]],
    grid_rows: int,
    grid_columns: int,
    cells: Sequence[Dict[str, Any]],
    omissions: Sequence[Dict[str, Any]] = (),
) -> Dict[str, Any]:
    start, end = _parse_window(stage)
    return {
        "study_kind": "mixed_instrument_configuration_study",
        "window_start_utc": iso_utc(start),
        "window_end_utc_exclusive": iso_utc(end),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid": {
            "rows": int(grid_rows),
            "columns": int(grid_columns),
            "cell_count": len(cells),
        },
        "satellites": [
            {
                "norad_id": int(item["norad_id"]),
                "satellite": item["satellite"],
                "omm_epoch_utc": item["omm_epoch_utc"],
                "omm_age_hours": item["omm_age_hours"],
                "omm_hash": _omm_hash(item["omm_records"]),
                "omm_mean_altitude_km": item["omm_mean_altitude_km"],
            }
            for item in stage["satellites"]
        ],
        "configurations": [
            {
                "configuration_id": item["configuration_id"],
                "configuration_revision": item["configuration_revision"],
                "configuration_digest": item["configuration_digest"],
                "registry_selection": item["registry_selection"],
                "source_choices": item["source_choices"],
                "applicability": item["applicability"],
                "applicability_status": item["applicability"]["status"],
                "orbit_direction_filter": item.get("orbit_direction_filter"),
                "tatc_mapping": item["configuration"]["tatc_mapping"],
            }
            for item in prepared_configurations
        ],
        "applicability_status": combined_coverage_status(
            [item["applicability"] for item in prepared_configurations]
        ),
        "applicability_assumptions": [
            assumption
            for item in prepared_configurations
            for assumption in item["applicability"].get("assumptions", [])
        ],
        "evaluated_configuration_count": len(prepared_configurations),
        "requested_configuration_count": len(prepared_configurations) + len(omissions),
        "omissions": [
            {
                "omission_id": item["omission_id"],
                "instrument": item["instrument"],
                "spacecraft": item["spacecraft"],
                "norad_id": item["norad_id"],
                "mode": item["mode"],
                "status": item["status"],
                "reason_code": item["reason_code"],
                "reason": item["reason"],
                "question": item["question"],
                "evidence": item["evidence"],
            }
            for item in omissions
        ],
        "spacecraft_count": len(stage["satellites"]),
        "software": [item["configuration"]["software"] for item in prepared_configurations],
    }


def _selection_label(selection: Any, index: int) -> str:
    """Name one configuration by position and, when available, exact ID."""
    identity = None
    if isinstance(selection, dict):
        identity = selection.get("configuration_id")
        inline = selection.get("configuration")
        if not identity and isinstance(inline, dict):
            identity = inline.get("configuration_id")
    label = f"Configuration {index + 1}"
    return f"{label} ({identity!r})" if identity else label


def prepare_mixed_study(
    draft_id: Any,
    grid_rows: Any,
    grid_columns: Any,
    configurations: Any,
    omissions: Any = None,
    applicability_assumptions: Any = None,
) -> Dict[str, Any]:
    """Resolve a bounded set of configurations and any requested omissions."""
    if not isinstance(configurations, list) or not configurations:
        if omissions:
            raise ValueError(
                "A partial proposal requires at least one calculable "
                "configuration. This request has no modeled configuration, and an "
                "all-unresolved study cannot produce a zero-coverage result. "
                "Resolve one requested instrument or supply a sourced configuration."
            )
        raise ValueError("configurations must contain between 1 and 6 selections")
    if len(configurations) > MAX_MIXED_CONFIGURATIONS:
        raise ValueError(
            f"A mixed study may evaluate at most {MAX_MIXED_CONFIGURATIONS} "
            "instrument configurations. Reduce the selection and prepare again."
        )

    resolved: List[
        Tuple[InstrumentConfiguration, Optional[Dict[str, Any]], Optional[str]]
    ] = []
    for index, selection in enumerate(configurations):
        try:
            resolved.append(_resolve_mixed_configuration(selection))
        except ValueError as exc:
            raise ValueError(
                f"{_selection_label(selection, index)} cannot be modeled: {exc} "
                "If the requested instrument cannot be modeled, record it as an "
                "omission with a reason and prepare again."
            ) from exc
    prepared_omissions = _resolve_omissions(
        [configuration for configuration, _, _ in resolved], omissions
    )
    identities: Dict[str, Tuple[str, str, int]] = {}
    for configuration, _registry, _direction in resolved:
        identity = (
            configuration.revision,
            configuration.instrument,
            int(configuration.spacecraft.norad_id),
        )
        previous = identities.get(configuration.configuration_id)
        if previous is not None:
            if previous == identity:
                raise ValueError(
                    f"Configuration {configuration.configuration_id!r} was selected "
                    "more than once. Remove the duplicate selection."
                )
            raise ValueError(
                f"Configuration ID {configuration.configuration_id!r} has "
                "inconsistent revisions or instrument identity in this study. "
                "Select one exact revision for each configuration ID."
            )
        identities[configuration.configuration_id] = identity

    stage = copy.deepcopy(_get_draft(draft_id))
    conflicting_kinds = [
        kind
        for kind in ("conical", "pointed")
        if stage.get(f"{kind}_proposal")
    ]
    if conflicting_kinds:
        raise ValueError(
            "This draft already has a single-configuration "
            f"{', '.join(conflicting_kinds)} proposal. Start a new draft for a "
            "mixed study so its acceptance applies to one workflow."
        )
    if stage.get("roi_bbox") is None:
        raise ValueError(
            "This draft has no region yet. Set the region before preparing a mixed study."
        )
    staged_by_id = _check_mixed_spacecraft(
        stage,
        [configuration for configuration, _, _ in resolved],
        prepared_omissions,
    )
    start, end = _parse_window(stage)
    assumptions = _resolve_applicability_assumptions(
        applicability_assumptions,
        [configuration.configuration_id for configuration, _, _ in resolved],
        start,
        end,
    )
    long_window = end - start > SHORT_WINDOW_MAX
    cells = _build_grid(stage["roi_bbox"], grid_rows, grid_columns)
    if not long_window and len(cells) > MAX_GRID_CELLS:
        raise ValueError(f"Grid must contain no more than {MAX_GRID_CELLS} cells")
    if long_window:
        if len(cells) > MAX_YEAR_GRID_CELLS:
            raise ValueError(
                f"Windows over 3 days allow at most {MAX_YEAR_GRID_CELLS} cells."
            )
        workload = len(cells) * len(resolved)
        if workload > MAX_YEAR_CELL_CONFIGURATIONS:
            raise ValueError(
                f"Windows over 3 days allow at most {MAX_YEAR_CELL_CONFIGURATIONS} "
                "cells times evaluated configurations; "
                f"{len(cells)} cells x {len(resolved)} configurations = "
                f"{workload}. Reduce the grid or configuration list."
            )

    prepared_configurations = []
    replay_configurations = {}
    for index, (
        configuration,
        registry_selection,
        direction_filter,
    ) in enumerate(resolved):
        selection = configurations[index]
        if registry_selection is None:
            replay_configurations[configuration.configuration_id] = (
                _replay_configuration(selection["configuration"])
            )
        configuration_assumptions = _assumptions_for(
            configuration.configuration_id, assumptions
        )
        _validate_assumption_extends(
            configuration, configuration_assumptions, start, end
        )
        coverage = _coverage_for_configuration(
            configuration, configuration_assumptions, start, end
        )
        _require_modeled_overlap(
            coverage,
            configuration_id=configuration.configuration_id,
            mixed=True,
        )
        satellite = staged_by_id[int(configuration.spacecraft.norad_id)]
        try:
            snapshot = resolved_snapshot(configuration, satellite["omm_records"])
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(
                f"Could not resolve configuration "
                f"{configuration.configuration_id!r} through TAT-C: {exc}"
            ) from exc
        satellite_snapshot = _public_satellites({"satellites": [satellite]})[0]
        satellite_snapshot["omm_hash"] = _omm_hash(satellite["omm_records"])
        prepared_configurations.append(
            {
                "configuration_id": configuration.configuration_id,
                "configuration_revision": configuration.revision,
                "instrument": configuration.instrument,
                "spacecraft": configuration.spacecraft.model_dump(mode="json"),
                "satellite": satellite_snapshot,
                "configuration": snapshot,
                "configuration_digest": _sha256(snapshot),
                "registry_selection": registry_selection,
                "source_choices": source_choices_from_snapshot(snapshot),
                "applicability": coverage,
                "orbit_direction_filter": direction_filter,
                "applicability_assumptions": [
                    assumption.public()
                    for assumption in configuration_assumptions
                ],
                "warnings": _warnings(
                    configuration, registry_selection=registry_selection
                )
                + _applicability_warnings(coverage)
                + _direction_warning(direction_filter),
            }
        )

    consequential = _mixed_consequential_payload(
        stage, prepared_configurations, grid_rows, grid_columns, cells, prepared_omissions
    )
    revision = "sha256:" + _sha256(consequential)
    omitted_items = [
        item for item in prepared_omissions if item["status"] == "omitted"
    ]
    awaiting_items = [
        item
        for item in prepared_omissions
        if item["status"] == "awaiting_clarification"
    ]
    completeness = result_completeness(
        combined_coverage_status(
            [item["applicability"] for item in prepared_configurations]
        ),
        bool(prepared_omissions),
    )
    applicability_status = combined_coverage_status(
        [item["applicability"] for item in prepared_configurations]
    )
    omission_warnings = [_omission_warning(item) for item in prepared_omissions]
    date_warnings = [
        warning
        for item in prepared_configurations
        for warning in _applicability_warnings(item["applicability"])
    ]
    limits = [
        *BASE_LIMITS,
        *(YEAR_LIMITS if long_window else []),
        f"This mixed study evaluates {len(prepared_configurations)} configurations "
        f"across {len(staged_by_id)} spacecraft.",
        f"At most {MAX_MIXED_CONFIGURATIONS} configurations and "
        f"{MAX_MIXED_CONFIGURATIONS} spacecraft are allowed.",
        (
            f"Windows up to 3 days allow at most {MAX_GRID_CELLS} cells."
            if not long_window
            else f"Windows over 3 days allow at most {MAX_YEAR_GRID_CELLS} cells and "
            f"{MAX_YEAR_CELL_CONFIGURATIONS} cells times configurations."
        ),
        f"No more than {MAX_YEAR_WORKERS} workers are used; each worker evaluates "
        "one configuration and cell at a time.",
    ]
    if omitted_items:
        limits.append(OMITTED_ACCESS_DEFINITION)
    proposal = {
        "status": "awaiting_acceptance",
        "draft_id": str(draft_id).strip(),
        "setup_revision": revision,
        "satellite": stage["satellite"],
        "satellites": _public_satellites(stage),
        "window_start_utc": iso_utc(start),
        "window_end_utc_exclusive": iso_utc(end),
        "window_duration_hours": round((end - start).total_seconds() / 3600, 3),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid": {
            **consequential["grid"],
            "max_cell_axis_span_deg": round(
                max(
                    (float(stage["roi_bbox"][2]) - float(stage["roi_bbox"][0]))
                    / int(grid_columns),
                    (float(stage["roi_bbox"][3]) - float(stage["roi_bbox"][1]))
                    / int(grid_rows),
                ),
                6,
            ),
        },
        "completeness_status": completeness,
        "applicability_status": applicability_status,
        "applicability": {
            "status": applicability_status,
            "configurations": [
                item["applicability"] for item in prepared_configurations
            ],
            "assumptions": [
                assumption.public() for assumption in assumptions
            ],
        },
        "applicability_assumptions": [
            assumption.public() for assumption in assumptions
        ],
        "unresolved_dates": [
            {
                "configuration_id": item["configuration_id"],
                **row,
            }
            for item in prepared_configurations
            for row in item["applicability"].get("unresolved_intervals", [])
        ],
        "evaluated_configuration_count": len(prepared_configurations),
        "requested_configuration_count": len(prepared_configurations)
        + len(prepared_omissions),
        "modeled_configuration_count": len(prepared_configurations),
        "omitted_configuration_count": len(omitted_items),
        "awaiting_clarification_count": len(awaiting_items),
        "spacecraft_count": len(staged_by_id),
        "configurations": prepared_configurations,
        "omissions": prepared_omissions,
        "omitted_configurations": omitted_items,
        "awaiting_clarification": awaiting_items,
        "consequential_settings": consequential,
        "warnings": [
            f"{item['configuration_id']}: {warning}"
            for item in prepared_configurations
            for warning in item["warnings"]
        ]
        + omission_warnings
        + date_warnings
        + ["No calculation has run; accept this exact setup revision to execute."],
        "limits": limits,
        "acceptance": {
            "required": True,
            "can_run": not awaiting_items,
            "setup_revision": revision,
            "accepted_omissions": [item["omission_id"] for item in omitted_items],
            "instruction": (
                (
                    "This proposal cannot run until every awaiting-clarification "
                    "item is resolved or re-prepared as an explicit omission. "
                    if awaiting_items
                    else ""
                )
                + "Present each modeled configuration, each omitted request and its "
                "reason, every unresolved question, the sources, illumination "
                "settings, assumptions, warnings, region, grid, and window. Run only "
                "after the researcher accepts this exact setup revision"
                + (
                    " and its exact omission scope."
                    if omitted_items
                    else "."
                )
                + (
                    " Resolve or explicitly omit every awaiting-clarification item "
                    "before running."
                    if awaiting_items
                    else ""
                )
            ),
        },
        "next_step": (
            "After acceptance, call the mixed finish tool with this draft_id and "
            "exact setup_revision."
            + (
                " Also pass accepted_omissions set to exactly the returned omission "
                "IDs."
                if omitted_items
                else ""
            )
            + (
                " Resolve the awaiting-clarification items first: either supply a "
                "calculable configuration or re-prepare as an explicit omission."
                if awaiting_items
                else ""
            )
            + " Do not add legacy geometry arguments."
        ),
    }
    _set_proposal(
        draft_id,
        "mixed",
        {
            "setup_revision": revision,
            "grid_rows": int(grid_rows),
            "grid_columns": int(grid_columns),
            "configurations": prepared_configurations,
            "replay_configurations": replay_configurations,
            "omissions": prepared_omissions,
            "consequential": consequential,
            "proposal": proposal,
            "prepared_at_utc": iso_utc(_utcnow()),
        },
    )
    return proposal


def _configuration_from_mixed_snapshot(snapshot: Dict[str, Any]) -> InstrumentConfiguration:
    if snapshot.get("schema_version") == SCHEMA_VERSION:
        return conical_configuration_from_snapshot(snapshot)
    if snapshot.get("schema_version") == POINTED_SCHEMA_VERSION:
        return pointed_configuration_from_snapshot(snapshot)
    raise ValueError(
        f"Unsupported mixed configuration schema_version "
        f"{snapshot.get('schema_version')!r}"
    )


def _cell_tasks(
    configuration: InstrumentConfiguration,
    omm_records: Sequence[Dict[str, Any]],
    cells: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
) -> List[Dict[str, Any]]:
    configuration_payload = configuration.portable()
    return [
        {
            "configuration": configuration_payload,
            "omm_records": omm_records,
            "cell_id": int(cell["id"]),
            "latitude": float(cell["center_lat"]),
            "longitude": float(cell["center_lon"]),
            "start": start,
            "end": end,
        }
        for cell in cells
    ]


def _mixed_tasks_for_cells(
    stage: Dict[str, Any],
    configurations: Sequence[Dict[str, Any]],
    cells: Sequence[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    staged_by_id = {int(item["norad_id"]): item for item in stage["satellites"]}
    tasks = []
    for item in configurations:
        configuration = _configuration_from_mixed_snapshot(item["configuration"])
        satellite = staged_by_id[int(configuration.spacecraft.norad_id)]
        for window_start, window_end in merge_intervals(
            [
                (parse_iso(row["start_utc"]), parse_iso(row["end_utc_exclusive"]))
                for row in item["applicability"]["modeled_intervals"]
            ]
        ):
            tasks.extend(
                _cell_tasks(
                    configuration,
                    satellite["omm_records"],
                    cells,
                    window_start,
                    window_end,
                )
            )
    return tasks


def _event_in_modeled_intervals(
    epoch: Any, modeled_intervals: Sequence[Dict[str, Any]]
) -> bool:
    when = epoch if isinstance(epoch, datetime) else _parse_utc(str(epoch), "epoch")
    return any(
        parse_iso(row["start_utc"]) <= when < parse_iso(row["end_utc_exclusive"])
        for row in modeled_intervals
    )


def _event_summary_counts(accounting: Dict[str, Any]) -> Dict[str, Any]:
    daily = accounting["daily"]
    metrics = accounting["metrics"]
    modeled_days = [
        row for row in daily if row.get("coverage_status") != "unmodeled"
    ]
    full_days = [
        row for row in modeled_days if row.get("coverage_status") == "full_day"
    ]
    return {
        "total_days": len(daily),
        "days_with_events": sum(
            1 for row in modeled_days if (row["event_count"] or 0) > 0
        ),
        "gap_days": sum(
            1 for row in full_days if (row["event_count"] or 0) == 0
        ),
        "partial_days": sum(
            1 for row in daily if row.get("coverage_status") == "partial_day"
        ),
        "unmodeled_days": len(daily) - len(modeled_days),
        "modeled_hours": metrics.get("modeled_hours", 0),
        "unresolved_hours": metrics.get("unresolved_hours", 0),
        "grid_cell_count": metrics["grid_cell_count"],
        "observed_cell_count": metrics["observed_cell_count"],
        "never_observed_cell_count": metrics["never_observed_cell_count"],
        "event_count": metrics["event_count"],
        "envelope_period_count": metrics["envelope_period_count"],
    }


def _mixed_result_payload(
    stage: Dict[str, Any],
    proposal: Dict[str, Any],
    cells: Sequence[Dict[str, Any]],
    raw_events: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
    accepted_at_utc: datetime,
) -> Dict[str, Any]:
    configuration_results: Dict[str, Dict[str, Any]] = {}
    configuration_summaries = []
    modeled_configurations = []
    accepted_choices = []
    all_warnings = []
    omitted_configurations = [
        item
        for item in proposal.get("omissions", [])
        if item["status"] == "omitted"
    ]
    awaiting_clarification = [
        item
        for item in proposal.get("omissions", [])
        if item["status"] == "awaiting_clarification"
    ]
    filtered_by_configuration: Dict[str, List[Dict[str, Any]]] = {}
    direction_counts_by_configuration: Dict[str, Dict[str, int]] = {}

    for item in proposal["configurations"]:
        configuration = _configuration_from_mixed_snapshot(item["configuration"])
        configuration_id = item["configuration_id"]
        config_raw_events = [
            event
            for event in raw_events
            if event["configuration_id"] == configuration_id
            and _event_in_modeled_intervals(
                event["epoch"], item["applicability"]["modeled_intervals"]
            )
        ]
        config_raw_events, direction_counts = _filter_events_by_direction(
            config_raw_events, item.get("orbit_direction_filter")
        )
        filtered_by_configuration[configuration_id] = config_raw_events
        direction_counts_by_configuration[configuration_id] = direction_counts
        normalized = normalize_events(
            config_raw_events,
            start,
            end,
        )
        contributor = {
            "configuration_id": configuration_id,
            "configuration_revision": configuration.revision,
            "instrument": configuration.instrument,
            "satellite": item["satellite"]["satellite"],
        }
        for event in normalized:
            event["contributor_configurations"] = [
                {
                    **contributor,
                    "envelope_start_utc": event["envelope_start_utc"],
                    "envelope_end_utc": event["envelope_end_utc"],
                    "envelope_duration_hours": event["envelope_duration_hours"],
                }
            ]
        accounting = summarize_events(
            cells,
            normalized,
            start,
            end,
            accounting_method=MIXED_CONFIGURATION_ACCOUNTING_METHOD,
            event_definition=(
                f"{EVENT_DEFINITION if isinstance(configuration, ConicalConfiguration) else POINTED_EVENT_DEFINITION} "
                f"Configuration {configuration_id!r}, revision {configuration.revision}."
            ),
            modeled_intervals=item["applicability"]["modeled_intervals"],
            unresolved_intervals=item["applicability"]["unresolved_intervals"],
        )
        counts = _event_summary_counts(accounting)
        result = {
            "configuration_id": configuration_id,
            "configuration_revision": configuration.revision,
            "instrument": configuration.instrument,
            "satellite": item["satellite"]["satellite"],
            "warnings": item["warnings"],
            "event_filter": _event_filter_payload(
                item.get("orbit_direction_filter"), direction_counts
            ),
            "summary_counts": counts,
            **accounting,
            "events": normalized,
        }
        configuration_results[configuration_id] = result
        configuration_summaries.append(
            {
                "configuration_id": configuration_id,
                "configuration_revision": configuration.revision,
                "instrument": configuration.instrument,
                "satellite": item["satellite"]["satellite"],
                "summary_counts": counts,
                "metrics": accounting["metrics"],
                "event_filter": _event_filter_payload(
                    item.get("orbit_direction_filter"), direction_counts
                ),
                "warnings": item["warnings"],
            }
        )
        modeled_configurations.append(
            {
                "configuration_id": configuration_id,
                "configuration_revision": configuration.revision,
                "instrument": configuration.instrument,
                "satellite": item["satellite"]["satellite"],
                "status": "modeled",
                "access_status": "modeled",
                "event_count": accounting["metrics"]["event_count"],
                "applicability": item["applicability"],
            }
        )
        accepted_choices.append(
            {
                "configuration_id": configuration_id,
                "configuration_revision": configuration.revision,
                "choices": item["source_choices"],
            }
        )
        all_warnings.extend(
            f"{configuration_id}: {warning}" for warning in item["warnings"]
        )

    all_warnings.extend(_omission_warning(item) for item in omitted_configurations)

    modeled_by_configuration = {
        item["configuration_id"]: item["applicability"]["modeled_intervals"]
        for item in proposal["configurations"]
    }
    unresolved_by_configuration = {
        item["configuration_id"]: item["applicability"]["unresolved_intervals"]
        for item in proposal["configurations"]
    }
    combined_raw_events = [
        event
        for item in proposal["configurations"]
        for event in filtered_by_configuration.get(item["configuration_id"], [])
    ]
    combined_events = normalize_mixed_events(combined_raw_events, start, end)
    combined = summarize_events(
        cells,
        combined_events,
        start,
        end,
        accounting_method=MIXED_ACCOUNTING_METHOD,
        event_definition=(
            "The exact-time union of valid TAT-C conical and pointed viewing epochs "
            "at each cell center. Simultaneous contributors are retained together; "
            "nearby epochs remain distinct."
        ),
        modeled_intervals_by_configuration=modeled_by_configuration,
        unresolved_intervals_by_configuration=unresolved_by_configuration,
    )
    combined["definitions"]["combined_daily_area"] = (
        "For each half-open UTC day, count the WGS84 geodesic area of the set union "
        "of cell IDs visited by any selected configuration. A cell contributes once."
    )
    combined["definitions"]["combined_contributors"] = (
        "Each combined event retains every configuration that contributed at the "
        "same cell and exact viewing epoch. Events at different epochs are not merged."
    )
    combined["definitions"]["envelope"] = (
        "For a combined event, the top-level envelope start, end, and duration "
        "describe the temporal hull across its contributor envelopes, not one TAT-C "
        "field-of-regard period. Each contributor_configurations entry retains its "
        "own TAT-C envelope interval and duration."
    )
    combined["definitions"]["envelope_period_count"] = (
        "Counts distinct contributor envelope intervals by configuration, cell, "
        "start, and end. It does not count a combined event hull as a TAT-C period."
    )

    if omitted_configurations:
        combined["definitions"]["omitted_access"] = OMITTED_ACCESS_DEFINITION
    combined_direction_counts = {
        "excluded_event_count": sum(
            counts["excluded_event_count"]
            for counts in direction_counts_by_configuration.values()
        ),
        "unclassified_event_count": sum(
            counts["unclassified_event_count"]
            for counts in direction_counts_by_configuration.values()
        ),
    }
    combined_direction = (
        "per_configuration"
        if any(item.get("orbit_direction_filter") for item in proposal["configurations"])
        else None
    )
    combined["event_filter"] = _event_filter_payload(
        combined_direction, combined_direction_counts
    )
    combined["event_filter"]["by_configuration"] = {
        item["configuration_id"]: _event_filter_payload(
            item.get("orbit_direction_filter"),
            direction_counts_by_configuration.get(item["configuration_id"], {}),
        )
        for item in proposal["configurations"]
    }
    combined_counts = _event_summary_counts(combined)
    start_utc, end_utc = iso_utc(start), iso_utc(end)
    long_window = end - start > SHORT_WINDOW_MAX
    limits = [
        *BASE_LIMITS,
        *(YEAR_LIMITS if long_window else []),
        f"The result evaluates {len(proposal['configurations'])} configurations "
        f"across {len(stage['satellites'])} spacecraft.",
        f"No more than {MAX_MIXED_CONFIGURATIONS} configurations or spacecraft "
        "are supported.",
        (
            f"Windows up to 3 days allow at most {MAX_GRID_CELLS} cells."
            if not long_window
            else f"Windows over 3 days allow at most {MAX_YEAR_GRID_CELLS} cells and "
            f"{MAX_YEAR_CELL_CONFIGURATIONS} cells times configurations."
        ),
        f"Execution uses one worker pool with at most {MAX_YEAR_WORKERS} workers; "
        "workers do not start nested pools.",
    ]
    if omitted_configurations:
        limits.append(OMITTED_ACCESS_DEFINITION)
    provenance = {
        "setup_revision": proposal["setup_revision"],
        "accepted_setup_revision": proposal["setup_revision"],
        "accepted_at_utc": iso_utc(accepted_at_utc),
        "setup_snapshot": {
            "configurations": [
                {
                    "configuration_id": item["configuration_id"],
                    "configuration_revision": item["configuration_revision"],
                    "configuration": item["configuration"],
                    "registry_selection": item["registry_selection"],
                    "source_choices": item["source_choices"],
                    "applicability": item["applicability"],
                    "applicability_assumptions": item.get(
                        "applicability_assumptions", []
                    ),
                    "orbit_direction_filter": item.get("orbit_direction_filter"),
                    "satellite": item["satellite"],
                }
                for item in proposal["configurations"]
            ],
            "omissions": copy.deepcopy(proposal.get("omissions", [])),
            "window": {"start_utc": start_utc, "end_utc_exclusive": end_utc},
            "region": [float(value) for value in stage["roi_bbox"]],
            "grid": proposal["consequential"]["grid"],
            "satellites": proposal["consequential"]["satellites"],
        },
        "accepted_choices": accepted_choices,
        "replay_configurations": copy.deepcopy(
            proposal.get("replay_configurations", {})
        ),
        "software": [
            {
                "configuration_id": item["configuration_id"],
                "configuration_revision": item["configuration_revision"],
                **item["configuration"]["software"],
                "server_build": server_build(),
            }
            for item in proposal["configurations"]
        ],
    }
    summary_counts = {
        **combined_counts,
        "configuration_count": len(proposal["configurations"]),
        "requested_configuration_count": len(proposal["configurations"])
        + len(omitted_configurations),
        "modeled_configuration_count": len(proposal["configurations"]),
        "omitted_configuration_count": len(omitted_configurations),
        "zero_event_configuration_count": sum(
            item["summary_counts"]["event_count"] == 0
            for item in configuration_summaries
        ),
        "spacecraft_count": len(stage["satellites"]),
    }
    coverage_status = combined_coverage_status(
        [item["applicability"] for item in proposal["configurations"]]
    )
    completeness = result_completeness(
        coverage_status, bool(omitted_configurations)
    )
    applicable_dates = {
        "start_utc": start_utc,
        "end_utc_exclusive": end_utc,
        "by_configuration": {
            item["configuration_id"]: item["applicability"]
            for item in proposal["configurations"]
        },
    }
    unresolved_dates = [
        {"configuration_id": item["configuration_id"], **row}
        for item in proposal["configurations"]
        for row in item["applicability"]["unresolved_intervals"]
    ]
    return {
        "result_kind": "mixed_study",
        "accounting_method": MIXED_ACCOUNTING_METHOD,
        "setup_revision": proposal["setup_revision"],
        "accepted_setup_revision": proposal["setup_revision"],
        "satellite": stage["satellite"],
        "satellites": _public_satellites(stage),
        "configuration_id": None,
        "configuration_revision": None,
        "configuration_summaries": configuration_summaries,
        "configuration_results": configuration_results,
        "window_start_utc": start_utc,
        "window_end_utc_exclusive": end_utc,
        "window_duration_hours": round((end - start).total_seconds() / 3600, 3),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid_shape": [proposal["grid_rows"], proposal["grid_columns"]],
        "total_roi_area_km2": combined["total_roi_area_km2"],
        "summary_counts": summary_counts,
        "completeness_status": completeness,
        "applicability_status": coverage_status,
        "applicability": {
            "status": coverage_status,
            "configurations": [
                {
                    "configuration_id": item["configuration_id"],
                    **item["applicability"],
                }
                for item in proposal["configurations"]
            ],
            "assumptions": [
                assumption
                for item in proposal["configurations"]
                for assumption in item["applicability"].get("assumptions", [])
            ],
        },
        "applicability_assumptions": [
            assumption
            for item in proposal["configurations"]
            for assumption in item["applicability"].get("assumptions", [])
        ],
        "event_filter": combined.get("event_filter"),
        "modeled_configurations": modeled_configurations,
        "omitted_configurations": omitted_configurations,
        "awaiting_clarification": awaiting_clarification,
        "applicable_dates": applicable_dates,
        "unresolved_dates": unresolved_dates,
        "consequential_settings": proposal["consequential"],
        "provenance": provenance,
        "orbits": _stage_orbits(stage),
        "warnings": all_warnings,
        "limits": limits,
        "definitions": combined["definitions"],
        "metrics": combined["metrics"],
        "daily": combined["daily"],
        "cells": combined["cells"],
        "event_spacing": combined["event_spacing"],
        "events": combined_events,
        "method": {
            "observation_source": (
                "TAT-C collect_observations runs once per selected configuration and "
                "grid-cell center with that configuration's geometry, orbit, and "
                "illumination settings."
            ),
            "combined_coverage": combined["definitions"]["combined_daily_area"],
            "event_spacing": combined["definitions"]["event_spacing"],
            "unavailable": combined["definitions"]["unavailable_metrics"],
        },
        "storage": _storage_note(),
        "evidence_note": EVIDENCE_NOTE,
    }


def _mixed_finish_provenance(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return accepted provenance without the replay-only configuration inputs."""
    return {
        key: value
        for key, value in payload["provenance"].items()
        if key != "replay_configurations"
    }


def _compact_mixed_summary(full: Dict[str, Any], result_id: str) -> Dict[str, Any]:
    return {
        "result_id": result_id,
        "result_kind": full["result_kind"],
        "accounting_method": full["accounting_method"],
        "setup_revision": full["setup_revision"],
        "accepted_setup_revision": full["accepted_setup_revision"],
        "satellite": full["satellite"],
        "satellites": full["satellites"],
        "window_start_utc": full["window_start_utc"],
        "window_end_utc_exclusive": full["window_end_utc_exclusive"],
        "window_duration_hours": full["window_duration_hours"],
        "roi_bbox": full["roi_bbox"],
        "grid_shape": full["grid_shape"],
        "total_roi_area_km2": full["total_roi_area_km2"],
        "summary_counts": full["summary_counts"],
        "completeness_status": full["completeness_status"],
        "applicability_status": full.get("applicability_status"),
        "applicability": full.get("applicability"),
        "applicability_assumptions": full.get("applicability_assumptions", []),
        "event_filter": full.get("event_filter"),
        "modeled_configurations": full["modeled_configurations"],
        "omitted_configurations": full["omitted_configurations"],
        "applicable_dates": full["applicable_dates"],
        "unresolved_dates": full["unresolved_dates"],
        "configuration_summaries": full["configuration_summaries"],
        "metrics": full["metrics"],
        "definitions": full["definitions"],
        "warnings": full["warnings"],
        "limits": full["limits"],
        "provenance": _mixed_finish_provenance(full),
        "storage": full["storage"],
        "evidence_note": full["evidence_note"],
        "fetch": (
            "Omit configuration_id to fetch the combined cell union. Pass one exact "
            "configuration_id to each mixed event, daily, cell, revisit, or spacing "
            "tool for that configuration's contribution. Results expire after 24 hours."
        ),
    }


def finish_mixed_study(
    draft_id: Any,
    accepted_setup_revision: Any,
    accept_setup: Any,
    accepted_omissions: Any = None,
    *,
    _max_workers: int = MAX_YEAR_WORKERS,
) -> Dict[str, Any]:
    """Run only the current accepted mixed-configuration proposal."""
    if not isinstance(accept_setup, bool):
        raise ValueError("accept_setup must be true or false")
    if not accept_setup:
        raise ValueError(
            "The mixed study must be explicitly accepted before calculation. "
            "Present the proposal and call again with accept_setup=true only after acceptance."
        )
    if not isinstance(accepted_setup_revision, str) or not accepted_setup_revision.strip():
        raise ValueError(
            "accepted_setup_revision must match the setup_revision returned by mixed preparation"
        )
    if accepted_omissions is not None:
        if not isinstance(accepted_omissions, list) or any(
            not isinstance(value, str) or not value.strip()
            for value in accepted_omissions
        ):
            raise ValueError(
                "accepted_omissions must be a list of omission IDs returned by "
                "mixed preparation"
            )
        accepted_omissions = [value.strip() for value in accepted_omissions]
    if (
        isinstance(_max_workers, bool)
        or not isinstance(_max_workers, int)
        or not 1 <= _max_workers <= MAX_YEAR_WORKERS
    ):
        raise ValueError(f"_max_workers must be an integer between 1 and {MAX_YEAR_WORKERS}")

    stage = copy.deepcopy(_get_draft(draft_id))
    conflicting_kinds = [
        kind
        for kind in ("conical", "pointed")
        if stage.get(f"{kind}_proposal")
    ]
    if conflicting_kinds:
        raise ValueError(
            "This draft also has a single-configuration "
            f"{', '.join(conflicting_kinds)} proposal. Use a separate draft for "
            "each accepted workflow."
        )
    proposal = stage.get("mixed_proposal")
    if not proposal:
        raise ValueError(
            "This draft has no prepared mixed proposal. Call mixed preparation with "
            "the region, grid, and exact configuration selections first."
        )
    if accepted_setup_revision.strip() != proposal["setup_revision"]:
        raise ValueError(
            "Accepted setup revision does not match the current mixed proposal. "
            "Prepare again and obtain acceptance of the updated setup. No calculation was run."
        )
    if stage.get("roi_bbox") is None:
        raise ValueError("This draft has no region; set the region before finishing")

    omissions = proposal.get("omissions", [])
    omitted_items = [item for item in omissions if item["status"] == "omitted"]
    awaiting_items = [
        item for item in omissions if item["status"] == "awaiting_clarification"
    ]
    if awaiting_items:
        raise ValueError(
            "This proposal still has requested instruments awaiting clarification: "
            + "; ".join(
                f"{item['omission_id']} ({item['instrument']} on "
                f"{item['spacecraft']}): {item['question']}"
                for item in awaiting_items
            )
            + ". Finish requires every requested instrument to be calculable or "
            "explicitly omitted. Resolve each question, then prepare again so the "
            "researcher can accept the updated scope. No calculation was run."
        )
    expected_omissions = [item["omission_id"] for item in omitted_items]
    if omitted_items:
        if accepted_omissions is None:
            raise ValueError(
                "This is a partial proposal. Finish requires explicit acceptance of "
                "its exact omission scope: pass accepted_omissions set to "
                f"{expected_omissions!r}. No calculation was run."
            )
        if sorted(accepted_omissions) != sorted(expected_omissions):
            raise ValueError(
                "accepted_omissions does not match this proposal's omission scope. "
                f"Expected {sorted(expected_omissions)!r}, received "
                f"{sorted(accepted_omissions)!r}. Prepare again if the scope "
                "changed, and accept the exact omissions listed. No calculation was run."
            )
    elif accepted_omissions:
        raise ValueError(
            "This proposal has no omitted instruments; omit accepted_omissions or "
            "pass an empty list. No calculation was run."
        )

    configurations = [
        _configuration_from_mixed_snapshot(item["configuration"])
        for item in proposal["configurations"]
    ]
    staged_by_id = _check_mixed_spacecraft(stage, configurations, omissions)
    start, end = _parse_window(stage)
    long_window = end - start > SHORT_WINDOW_MAX
    cells = _build_grid(stage["roi_bbox"], proposal["grid_rows"], proposal["grid_columns"])
    if not long_window and len(cells) > MAX_GRID_CELLS:
        raise ValueError(f"Grid must contain no more than {MAX_GRID_CELLS} cells")
    if long_window and (
        len(cells) > MAX_YEAR_GRID_CELLS
        or len(cells) * len(configurations) > MAX_YEAR_CELL_CONFIGURATIONS
    ):
        raise ValueError(
            f"Windows over 3 days allow at most {MAX_YEAR_GRID_CELLS} cells and "
            f"{MAX_YEAR_CELL_CONFIGURATIONS} cells times configurations."
        )
    if len(configurations) > MAX_MIXED_CONFIGURATIONS or len(staged_by_id) > MAX_MIXED_CONFIGURATIONS:
        raise ValueError("Mixed studies support at most six configurations and six spacecraft")
    for item, configuration in zip(proposal["configurations"], configurations):
        recorded_assumptions = [
            ApplicabilityAssumption.model_validate(raw)
            for raw in item.get("applicability_assumptions", [])
        ]
        current_coverage = _coverage_for_configuration(
            configuration, recorded_assumptions, start, end
        )
        if _canonical(current_coverage) != _canonical(item["applicability"]):
            raise ValueError(
                f"Configuration {item['configuration_id']!r} has changed "
                "applicability coverage since preparation. Prepare again and "
                "obtain a new acceptance. No calculation was run."
            )
        _require_modeled_overlap(
            current_coverage,
            configuration_id=item["configuration_id"],
            mixed=True,
        )

    for item in proposal["configurations"]:
        selected = item.get("registry_selection")
        if selected is None:
            continue
        _, current = resolve_instrument_configuration(
            selected["configuration_id"], selected["revision"]
        )
        material_keys = (
            "configuration_id",
            "revision",
            "source",
            "base_revision",
            "source_change_notices",
            "refresh_uncertainty",
            "shared_registry_update_required",
        )
        if _canonical({key: current.get(key) for key in material_keys}) != _canonical(
            {key: selected.get(key) for key in material_keys}
        ):
            raise ValueError(
                f"Configuration {item['configuration_id']!r} has new source-change "
                "information since preparation. Prepare again and obtain acceptance "
                "of the updated notice. No calculation was run."
            )

    current_consequential = _mixed_consequential_payload(
        stage,
        proposal["configurations"],
        proposal["grid_rows"],
        proposal["grid_columns"],
        cells,
        omissions,
    )
    current_revision = "sha256:" + _sha256(current_consequential)
    if current_revision != proposal["setup_revision"]:
        raise ValueError(
            "The prepared mixed setup is stale: a consequential draft setting "
            "changed after preparation. Prepare again and obtain a new acceptance. "
            "No calculation was run."
        )

    tasks = _mixed_tasks_for_cells(
        stage, proposal["configurations"], cells
    )
    work = sum(
        (
            parse_iso(row["end_utc_exclusive"])
            - parse_iso(row["start_utc"])
        ).total_seconds()
        for item in proposal["configurations"]
        for row in item["applicability"]["modeled_intervals"]
    ) * len(cells) / 86400
    try:
        raw_events = _collect_tasks(tasks, _max_workers, work)
    except Exception as exc:
        raise ValueError(
            f"Mixed calculation failed: {exc} No result was saved. The accepted "
            "setup still requires every modeled configuration. Prepare an updated "
            "proposal that explicitly omits or corrects the failed configuration, "
            "then obtain a new acceptance before running again."
        ) from exc
    try:
        full = _mixed_result_payload(
            stage, proposal, cells, raw_events, start, end, _utcnow()
        )
        result_id = _save_result(full)
    except Exception as exc:
        raise ValueError(
            f"Mixed result assembly failed after calculation: {exc} No result was "
            "saved. The accepted setup is unchanged, so retry the same finish call; "
            "if it fails again, report a server error."
        ) from exc
    return _compact_mixed_summary(full, result_id)


def _filter_events_by_direction(
    events: Sequence[Dict[str, Any]], direction: Optional[str]
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """Keep events on the requested pass direction and count what was removed."""
    if not direction:
        return list(events), {"excluded_event_count": 0, "unclassified_event_count": 0}
    kept: List[Dict[str, Any]] = []
    excluded = 0
    unclassified = 0
    for event in events:
        actual = str(event.get("orbit_direction", "unknown"))
        if actual == direction:
            kept.append(event)
        else:
            excluded += 1
            if actual == "unknown":
                unclassified += 1
    return kept, {
        "excluded_event_count": excluded,
        "unclassified_event_count": unclassified,
    }


def _event_filter_payload(
    direction: Optional[str], counts: Dict[str, int]
) -> Dict[str, Any]:
    return {
        "orbit_direction": direction or "both",
        "excluded_event_count": counts.get("excluded_event_count", 0),
        "unclassified_event_count": counts.get("unclassified_event_count", 0),
    }


def _tasks_for_cells(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    cells: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
) -> List[Dict[str, Any]]:
    omm_records = stage["satellites"][0]["omm_records"]
    return _cell_tasks(configuration, omm_records, cells, start, end)


def _collect_tasks(tasks: Sequence[Dict[str, Any]], max_workers: int, work: float) -> List[Dict[str, Any]]:
    if max_workers == 1 or len(tasks) == 1 or work < POOL_MIN_CELL_DAYS:
        frames = [collect_cell_events(task) for task in tasks]
    else:
        with ProcessPoolExecutor(
            max_workers=min(max_workers, len(tasks)),
            mp_context=multiprocessing.get_context("spawn"),
        ) as pool:
            frames = list(pool.map(collect_cell_events, tasks))
    return [event for frame in frames for event in frame]


def _public_events(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [
        {key: value for key, value in event.items() if not key.startswith("_")}
        for event in events
    ]


def _storage_note() -> Dict[str, Any]:
    return {
        "retention_hours": 24,
        "capacity_entries": 200,
        "restart_clears": True,
        "eviction": "least recently saved entries are removed when capacity is exceeded",
        "note": (
            "The result and its resolved configuration snapshot live together "
            "in the temporary in-memory store. There is no durable archive."
        ),
    }


def _result_payload(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    proposal: Dict[str, Any],
    cells: Sequence[Dict[str, Any]],
    events: Sequence[Dict[str, Any]],
    accounting: Dict[str, Any],
    accepted_setup_revision: str,
    accepted_at_utc: datetime,
    study_kind: str,
    accounting_method: str,
    coverage: Optional[Dict[str, Any]] = None,
    direction_counts: Optional[Dict[str, int]] = None,
) -> Dict[str, Any]:
    start, end = _parse_window(stage)
    snapshot = proposal["configuration"]
    long_window = end - start > SHORT_WINDOW_MAX
    public_events = _public_events(events)
    daily = accounting["daily"]
    coverage = coverage or proposal.get("applicability") or {
        "status": "complete",
        "modeled_intervals": [
            {
                "start_utc": iso_utc(start),
                "end_utc_exclusive": iso_utc(end),
                "basis": "established",
            }
        ],
        "unresolved_intervals": [],
        "assumptions": [],
    }
    completeness = result_completeness(coverage.get("status", "complete"), False)
    modeled_days = [
        row for row in daily if row.get("coverage_status") != "unmodeled"
    ]
    summary_counts = {
        "total_days": len(daily),
        "days_with_events": sum(
            1 for row in modeled_days if (row["event_count"] or 0) > 0
        ),
        "gap_days": sum(
            1
            for row in modeled_days
            if row.get("coverage_status") == "full_day"
            and (row["event_count"] or 0) == 0
        ),
        "unmodeled_days": len(daily) - len(modeled_days),
        "partial_days": sum(
            1 for row in daily if row.get("coverage_status") == "partial_day"
        ),
        "modeled_hours": accounting["metrics"].get("modeled_hours", 0),
        "unresolved_hours": accounting["metrics"].get("unresolved_hours", 0),
        "grid_cell_count": accounting["metrics"]["grid_cell_count"],
        "observed_cell_count": accounting["metrics"]["observed_cell_count"],
        "never_observed_cell_count": accounting["metrics"][
            "never_observed_cell_count"
        ],
        "event_count": accounting["metrics"]["event_count"],
        "envelope_period_count": accounting["metrics"]["envelope_period_count"],
    }
    result_kind = f"{study_kind}_study"
    provenance = {
        "setup_revision": accepted_setup_revision,
        "accepted_setup_revision": accepted_setup_revision,
        "accepted_at_utc": iso_utc(accepted_at_utc),
        "setup_snapshot": {
            "configuration": snapshot,
            "window": {
                "start_utc": iso_utc(start),
                "end_utc_exclusive": iso_utc(end),
            },
            "region": [float(value) for value in stage["roi_bbox"]],
            "grid": proposal["consequential"]["grid"],
            "satellite": proposal["consequential"]["satellite"],
            "source_choices": proposal["consequential"]["source_choices"],
            "registry_selection": proposal.get("registry_selection"),
            "approximation_ids": proposal["consequential"]["approximation_ids"],
            "applicability": proposal["consequential"]["applicability"],
            "applicability_assumptions": proposal.get(
                "applicability_assumptions", []
            ),
            "orbit_direction_filter": proposal.get("orbit_direction_filter"),
            "consequential_settings": proposal["consequential_settings"],
        },
        "accepted_choices": proposal["consequential"]["source_choices"],
        "replay_configuration": copy.deepcopy(
            proposal.get("replay_configuration")
        ),
        "software": {**snapshot["software"], "server_build": server_build()},
        "orbit": {
            "norad_id": stage["satellites"][0]["norad_id"],
            "satellite": stage["satellites"][0]["satellite"],
            "omm_epoch_utc": stage["satellites"][0]["omm_epoch_utc"],
            "omm_age_hours": stage["satellites"][0]["omm_age_hours"],
            "omm_mean_altitude_km": stage["satellites"][0]["omm_mean_altitude_km"],
            "omm_hash": _omm_hash(stage["satellites"][0]["omm_records"]),
        },
    }
    return {
        "result_kind": result_kind,
        "accounting_method": accounting_method,
        "setup_revision": accepted_setup_revision,
        "accepted_setup_revision": accepted_setup_revision,
        "configuration_digest": _sha256(snapshot),
        "satellite": stage["satellite"],
        "satellites": _public_satellites(stage),
        "instrument": configuration.instrument,
        "configuration_id": configuration.configuration_id,
        "configuration_revision": configuration.revision,
        "registry_selection": proposal.get("registry_selection"),
        "operating_mode": configuration.operating_mode,
        "channel": snapshot["channel"],
        "window_start_utc": iso_utc(start),
        "window_end_utc_exclusive": iso_utc(end),
        "window_duration_hours": round((end - start).total_seconds() / 3600, 3),
        "roi_bbox": [float(value) for value in stage["roi_bbox"]],
        "grid_shape": [proposal["grid_rows"], proposal["grid_columns"]],
        "total_roi_area_km2": accounting["total_roi_area_km2"],
        "summary_counts": summary_counts,
        "completeness_status": completeness,
        "applicability_status": coverage.get("status"),
        "applicability": coverage,
        "applicability_assumptions": coverage.get("assumptions", []),
        "event_filter": _event_filter_payload(
            proposal.get("orbit_direction_filter"), direction_counts or {}
        ),
        "modeled_configurations": [
            {
                "configuration_id": configuration.configuration_id,
                "configuration_revision": configuration.revision,
                "status": "modeled",
                "event_count": accounting["metrics"]["event_count"],
                "applicability": coverage,
            }
        ],
        "omitted_configurations": [],
        "applicable_dates": {
            "start_utc": iso_utc(start),
            "end_utc_exclusive": iso_utc(end),
            "modeled_start_utc": (
                coverage["modeled_intervals"][0]["start_utc"]
                if coverage.get("modeled_intervals")
                else None
            ),
            "modeled_end_utc_exclusive": (
                coverage["modeled_intervals"][-1]["end_utc_exclusive"]
                if coverage.get("modeled_intervals")
                else None
            ),
            "status": coverage.get("status"),
            "modeled_intervals": coverage.get("modeled_intervals", []),
            "established_intervals": coverage.get("established_intervals", []),
            "unresolved_intervals": coverage.get("unresolved_intervals", []),
        },
        "unresolved_dates": coverage.get("unresolved_intervals", []),
        "consequential_settings": proposal["consequential_settings"],
        "provenance": provenance,
        "orbits": _stage_orbits(stage),
        "evidence": snapshot["evidence"],
        "source_revision": snapshot["source_revision"],
        "source_conflicts": snapshot["source_conflicts"],
        "approximations": snapshot["approximations"],
        "approximation_status": snapshot["approximation_status"],
        "geometry_checks": snapshot["geometry_checks"],
        "interpretation": snapshot["interpretation"],
        "warnings": _warnings(
            configuration, registry_selection=proposal.get("registry_selection")
        )
        + _applicability_warnings(coverage)
        + _direction_warning(proposal.get("orbit_direction_filter")),
        "limits": _limits(stage, configuration, long_window, coverage),
        "definitions": accounting["definitions"],
        "metrics": accounting["metrics"],
        "daily": daily,
        "grid_cells": accounting["cells"],
        "event_spacing": accounting["event_spacing"],
        "events": public_events,
        "method": {
            "observation_source": (
                "TAT-C 3.6.0 collect_observations with one ConicalInstrument and "
                "one satellite attitude velocity frame per grid-cell center."
                if study_kind == "conical"
                else "TAT-C 3.6.0 collect_observations with one PointedInstrument "
                "using the accepted frame and attitude assumptions per grid-cell center."
            ),
            "event_source": (
                "One row per valid TAT-C viewing epoch; the row's field-of-regard "
                "start/end is retained only as envelope metadata."
            ),
            "spatial_approximation": (
                "Each whole grid cell's WGS84 geodesic area is classified using "
                "modeled events at its center only; this does not establish "
                "coverage of every point in the cell or ROI."
            ),
            "time_semantics": (
                "Half-open UTC window [start, end); a day counts a cell only when "
                "an event epoch falls in its half-open day interval."
            ),
            "event_spacing": (
                "Consecutive distinct viewing epochs at the same cell, in hours; "
                "null with fewer than two distinct events."
            ),
            "unavailable": (
                "No continuous viewing-duration or continuous uncovered-duration "
                "metric is derived from field-of-regard envelopes."
            ),
            "limits": _limits(stage, configuration, long_window),
        },
        "storage": _storage_note(),
        "evidence_note": EVIDENCE_NOTE,
    }


def _compact_summary(full: Dict[str, Any], result_id: str) -> Dict[str, Any]:
    return {
        "result_id": result_id,
        "result_kind": full["result_kind"],
        "accounting_method": full["accounting_method"],
        "setup_revision": full["setup_revision"],
        "configuration_digest": full["configuration_digest"],
        "snapshot": _snapshot_reference(
            setup_revision=full["setup_revision"],
            configuration_digest=full["configuration_digest"],
            study_kind=full["result_kind"].removesuffix("_study"),
            result_id=result_id,
        ),
        "satellite": full["satellite"],
        "instrument": full["instrument"],
        "configuration_id": full["configuration_id"],
        "configuration_revision": full["configuration_revision"],
        "registry_selection": full["registry_selection"],
        "operating_mode": full["operating_mode"],
        "channel": full["channel"],
        "window_start_utc": full["window_start_utc"],
        "window_end_utc_exclusive": full["window_end_utc_exclusive"],
        "window_duration_hours": full["window_duration_hours"],
        "roi_bbox": full["roi_bbox"],
        "grid_shape": full["grid_shape"],
        "total_roi_area_km2": full["total_roi_area_km2"],
        "summary_counts": full["summary_counts"],
        "completeness_status": full["completeness_status"],
        "applicability_status": full.get("applicability_status"),
        "applicability": full.get("applicability"),
        "applicability_assumptions": full.get("applicability_assumptions", []),
        "event_filter": full.get("event_filter"),
        "modeled_configurations": full["modeled_configurations"],
        "omitted_configurations": full["omitted_configurations"],
        "applicable_dates": full["applicable_dates"],
        "unresolved_dates": full["unresolved_dates"],
        "metrics": full["metrics"],
        "definitions": full["definitions"],
        "approximation_status": full["approximation_status"],
        "source_conflicts": full["source_conflicts"],
        "approximations": full["approximations"],
        "geometry_checks": full["geometry_checks"],
        "interpretation": full["interpretation"],
        "warnings": full["warnings"],
        "limits": full["limits"],
        "provenance": _summary_provenance(full),
        "accepted_choices": full["provenance"]["accepted_choices"],
        "storage": full["storage"],
        "evidence_note": full["evidence_note"],
        "fetch": (
            (
                "Use the viewing-event fetch tool for paged events, the daily fetch "
                "for half-open UTC daily areas, the cell fetch for GeoJSON cells and "
                "per-cell event counts, the revisit fetch for event-spacing metrics, "
                "and the event-spacing fetch for paged per-cell spacing values. "
            )
            if full["result_kind"] == "conical_study"
            else (
                "Use get_pointed_events, get_pointed_daily, get_pointed_cells, "
                "get_pointed_revisit and get_pointed_event_spacing to page through "
                "the saved pointed result. "
            )
        )
        + (
            "Use the study setup getter with this result ID and setup revision for "
            "the full accepted configuration, evidence excerpts, and rationales. "
            "Do not describe field-of-regard periods as continuous viewing. Results "
            "expire after 24 hours."
        ),
    }


def _finish_study(
    draft_id: Any,
    accepted_setup_revision: Any,
    accept_setup: Any,
    *,
    study_kind: str,
    _max_workers: int = MAX_YEAR_WORKERS,
) -> Dict[str, Any]:
    """Run only the current accepted proposal for one instrument family."""
    if not isinstance(accept_setup, bool):
        raise ValueError("accept_setup must be true or false")
    if accept_setup is not True:
        raise ValueError(
            f"The {study_kind} setup must be explicitly accepted before calculation. "
            "Present the proposal to the researcher and call again with "
            "accept_setup=true only after they accept it."
        )
    if (
        not isinstance(accepted_setup_revision, str)
        or not accepted_setup_revision.strip()
    ):
        raise ValueError(
            "accepted_setup_revision must be the setup_revision returned by the "
            f"{study_kind} preparation tool"
        )
    if (
        isinstance(_max_workers, bool)
        or not isinstance(_max_workers, int)
        or not 1 <= _max_workers <= MAX_YEAR_WORKERS
    ):
        raise ValueError(
            f"_max_workers must be an integer between 1 and {MAX_YEAR_WORKERS}"
        )
    # Freeze the accepted draft inputs before calculating. The store is shared
    # by concurrent tool calls, so later edits must not change the evidence
    # saved beside this result.
    stage = copy.deepcopy(_get_draft(draft_id))
    if stage.get("mixed_proposal"):
        raise ValueError(
            "This draft has a mixed proposal. Use finish_mixed_study with its "
            "accepted setup revision."
        )
    proposal = stage.get(f"{study_kind}_proposal")
    if not proposal:
        raise ValueError(
            f"This draft has no prepared {study_kind} proposal. Call the "
            f"{study_kind} preparation tool with the region, grid, and sourced configuration "
            "first."
        )
    proposed_revision = proposal["setup_revision"]
    accepted = accepted_setup_revision.strip()
    if accepted != proposed_revision:
        raise ValueError(
            f"Accepted setup revision {accepted!r} does not match the current "
            f"proposal {proposed_revision!r}. If any consequential setting "
            "changed, prepare the study again and obtain a new acceptance."
        )
    if proposal["configuration"]["schema_version"] == POINTED_SCHEMA_VERSION:
        configuration = pointed_configuration_from_snapshot(proposal["configuration"])
    elif proposal["configuration"]["schema_version"] == SCHEMA_VERSION:
        configuration = conical_configuration_from_snapshot(proposal["configuration"])
    else:
        raise ValueError("Prepared proposal has an unsupported configuration schema")
    expected = PointedConfiguration if study_kind == "pointed" else ConicalConfiguration
    if not isinstance(configuration, expected):
        raise ValueError("Prepared proposal does not match its instrument study kind")
    registry_selection = proposal.get("registry_selection")
    if registry_selection is not None:
        _, current_selection = resolve_instrument_configuration(
            registry_selection["configuration_id"], registry_selection["revision"]
        )
        material_keys = (
            "configuration_id",
            "revision",
            "source",
            "base_revision",
            "source_change_notices",
            "refresh_uncertainty",
            "shared_registry_update_required",
        )
        if _canonical(
            {key: current_selection.get(key) for key in material_keys}
        ) != _canonical(
            {key: registry_selection.get(key) for key in material_keys}
        ):
            raise ValueError(
                "The selected registry revision has new source-change information "
                "since preparation. Prepare again and obtain acceptance of the "
                "updated notice. No calculation was run."
            )
    if stage.get("roi_bbox") is None:
        raise ValueError("This draft has no region; set the region before finishing")
    start, end = _parse_window(stage)
    assumptions = [
        ApplicabilityAssumption.model_validate(raw)
        for raw in proposal.get("applicability_assumptions", [])
    ]
    coverage = _coverage_for_configuration(
        configuration, assumptions, start, end
    )
    recorded_coverage = proposal.get("applicability")
    if recorded_coverage is not None and _canonical(coverage) != _canonical(
        recorded_coverage
    ):
        raise ValueError(
            f"The prepared {study_kind} applicability coverage has changed. "
            "Prepare the study again and obtain a new acceptance. No calculation was run."
        )
    _require_modeled_overlap(
        coverage,
        configuration_id=configuration.configuration_id,
        mixed=False,
    )
    cells = _build_grid(
        stage["roi_bbox"], proposal["grid_rows"], proposal["grid_columns"]
    )
    _check_grid_size(cells, end - start > SHORT_WINDOW_MAX)
    direction_filter = proposal.get("orbit_direction_filter")
    current_revision, _ = _setup_revision(
        stage,
        proposal["configuration"],
        cells,
        proposal["grid_rows"],
        proposal["grid_columns"],
        registry_selection,
        study_kind,
        coverage,
        direction_filter,
    )
    if current_revision != proposed_revision:
        raise ValueError(
            f"The prepared {study_kind} setup is stale: a consequential draft setting "
            "(region, window, orbit, grid, configuration, or software version) "
            "changed after preparation. Prepare the study again and obtain a new "
            "acceptance. No calculation was run."
        )
    tasks = []
    cited_windows = merge_intervals(
        [
            (
                parse_iso(row["start_utc"]),
                parse_iso(row["end_utc_exclusive"]),
            )
            for row in coverage["modeled_intervals"]
        ]
    )
    for window_start, window_end in cited_windows:
        tasks.extend(
            _tasks_for_cells(
                stage, configuration, cells, window_start, window_end
            )
        )
    work = sum(
        (window_end - window_start).total_seconds()
        for window_start, window_end in cited_windows
    ) * len(cells) / 86400
    raw_events = _collect_tasks(tasks, _max_workers, work)
    accounting_method = (
        POINTED_ACCOUNTING_METHOD if study_kind == "pointed" else ACCOUNTING_METHOD
    )
    modeled_events = [
        event
        for event in raw_events
        if _event_in_modeled_intervals(
            event["epoch"], coverage["modeled_intervals"]
        )
    ]
    filtered_events, direction_counts = _filter_events_by_direction(
        modeled_events, direction_filter
    )
    events = normalize_events(filtered_events, start, end)
    accounting = summarize_events(
        cells,
        events,
        start,
        end,
        accounting_method=accounting_method,
        event_definition=(
            POINTED_EVENT_DEFINITION if study_kind == "pointed" else EVENT_DEFINITION
        ),
        modeled_intervals=coverage["modeled_intervals"],
        unresolved_intervals=coverage["unresolved_intervals"],
    )
    full = _result_payload(
        stage,
        configuration,
        proposal,
        cells,
        events,
        accounting,
        proposed_revision,
        _utcnow(),
        study_kind,
        accounting_method,
        coverage,
        direction_counts,
    )
    result_id = _save_result(full)
    return _compact_summary(full, result_id)


def finish_conical_study(
    draft_id: Any,
    accepted_setup_revision: Any,
    accept_setup: Any,
    *,
    _max_workers: int = MAX_YEAR_WORKERS,
) -> Dict[str, Any]:
    """Run only a fully accepted, current conical proposal."""
    return _finish_study(
        draft_id,
        accepted_setup_revision,
        accept_setup,
        study_kind="conical",
        _max_workers=_max_workers,
    )


def finish_pointed_study(
    draft_id: Any,
    accepted_setup_revision: Any,
    accept_setup: Any,
    *,
    _max_workers: int = MAX_YEAR_WORKERS,
) -> Dict[str, Any]:
    """Run only a fully accepted, current pointed proposal."""
    return _finish_study(
        draft_id,
        accepted_setup_revision,
        accept_setup,
        study_kind="pointed",
        _max_workers=_max_workers,
    )


def _study_payload(
    result_id: Any, expected_result_kind: str
) -> Tuple[str, Dict[str, Any]]:
    payload = _get_saved(result_id)
    if payload.get("result_kind") != expected_result_kind:
        if expected_result_kind == "conical_study":
            raise ValueError(
                "This result is a legacy interval-based access run, not a conical "
                "event study. Use the legacy daily, cell, and revisit fetches; "
                "there is no viewing-event table for it."
            )
        raise ValueError(
            f"This result is not a {expected_result_kind.replace('_', ' ')}. "
            "Use the fetch tools that match the saved result kind."
        )
    return str(result_id).strip(), payload


def _header(result_id: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "result_id": result_id,
        "result_kind": payload["result_kind"],
        "accounting_method": payload["accounting_method"],
        "setup_revision": payload["setup_revision"],
        "configuration_digest": payload["configuration_digest"],
        "snapshot": _snapshot_reference(
            setup_revision=payload["setup_revision"],
            configuration_digest=payload["configuration_digest"],
            study_kind=payload["result_kind"].removesuffix("_study"),
            result_id=result_id,
        ),
        "satellite": payload["satellite"],
        "instrument": payload["instrument"],
        "configuration_id": payload["configuration_id"],
        "configuration_revision": payload["configuration_revision"],
        "registry_selection": payload["registry_selection"],
        "window_start_utc": payload["window_start_utc"],
        "window_end_utc_exclusive": payload["window_end_utc_exclusive"],
        "provenance": _summary_provenance(payload),
        "accepted_choices": payload["provenance"]["accepted_choices"],
        "warnings": payload["warnings"],
        "limits": payload["limits"],
        "completeness_status": payload["completeness_status"],
        "applicability_status": payload.get("applicability_status"),
        "applicability": payload.get("applicability"),
        "applicability_assumptions": payload.get("applicability_assumptions", []),
        "event_filter": payload.get("event_filter"),
        "modeled_configurations": payload["modeled_configurations"],
        "omitted_configurations": payload["omitted_configurations"],
        "applicable_dates": payload["applicable_dates"],
        "unresolved_dates": payload["unresolved_dates"],
        "definitions": payload["definitions"],
        "interpretation": payload["interpretation"],
        "evidence_note": payload["evidence_note"],
    }


def get_conical_daily(
    result_id: Any,
    offset: Any = 0,
    limit: Any = 31,
    *,
    _expected_result_kind: str = "conical_study",
) -> Dict[str, Any]:
    _paginate([], offset, limit, "daily")
    result_id, payload = _study_payload(result_id, _expected_result_kind)
    page = _paginate(payload["daily"], offset, limit, "daily")
    return {
        **_header(result_id, payload),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_days": page["total"],
        "daily": page["items"],
    }


def get_conical_cells(
    result_id: Any,
    include: Any = "all",
    offset: Any = 0,
    limit: Any = 144,
    *,
    _expected_result_kind: str = "conical_study",
) -> Dict[str, Any]:
    _paginate([], offset, limit, "cell")
    if not isinstance(include, str) or include.strip().lower() not in (
        "all",
        "observed",
        "gaps",
    ):
        raise ValueError(
            "include must be one of all, observed, or gaps, " f"got {include!r}"
        )
    result_id, payload = _study_payload(result_id, _expected_result_kind)
    wanted = include.strip().lower()
    features = []
    for cell in payload["grid_cells"]:
        is_observed = cell["event_count"] > 0
        if (wanted == "observed" and not is_observed) or (
            wanted == "gaps" and is_observed
        ):
            continue
        properties = {
            "id": cell["id"],
            "area_km2": cell["area_km2"],
            "status": "observed" if is_observed else "gap",
            "event_count": cell["event_count"],
            "observed_day_count": cell["observed_day_count"],
            "mean_event_spacing_hours": cell["mean_event_spacing_hours"],
            "event_spacing_sample_count": cell["event_spacing_sample_count"],
            "first_event_utc": cell["first_event_utc"],
            "last_event_utc": cell["last_event_utc"],
            "contributors": cell["contributors"],
            "configuration_id": payload["configuration_id"],
            "configuration_revision": payload["configuration_revision"],
            "geometry_status": payload["approximation_status"],
            "geometry_warning": "; ".join(payload["warnings"][:3]),
        }
        features.append(
            {
                "type": "Feature",
                "properties": properties,
                "geometry": cell["geometry"],
            }
        )
    page = _paginate(features, offset, limit, "cell")
    return {
        **_header(result_id, payload),
        "include": wanted,
        "offset": page["offset"],
        "limit": page["limit"],
        "matched_cells": page["total"],
        "cell_count": len(page["items"]),
        "total_cells": len(payload["grid_cells"]),
        "geojson": {
            "type": "FeatureCollection",
            "metadata": {
                "configuration_id": payload["configuration_id"],
                "configuration_revision": payload["configuration_revision"],
                "setup_revision": payload["setup_revision"],
                "accounting_method": payload["accounting_method"],
                "interpretation": payload["interpretation"],
            },
            "features": page["items"],
        },
    }


def get_conical_revisit(
    result_id: Any, *, _expected_result_kind: str = "conical_study"
) -> Dict[str, Any]:
    result_id, payload = _study_payload(result_id, _expected_result_kind)
    return {
        **_header(result_id, payload),
        "instrument": payload["instrument"],
        "window_duration_hours": payload["window_duration_hours"],
        "event_spacing": payload["metrics"],
        "unavailable_metrics": {
            "continuous_viewing_duration": payload["definitions"][
                "unavailable_metrics"
            ],
            "continuous_uncovered_duration": payload["definitions"][
                "unavailable_metrics"
            ],
        },
        "fetch": (
            "Use the event-spacing fetch tool for paged per-cell spacing values "
            "and the viewing-event fetch tool for individual epochs."
        ),
    }


def get_conical_events(
    result_id: Any,
    offset: Any = 0,
    limit: Any = 100,
    *,
    _expected_result_kind: str = "conical_study",
) -> Dict[str, Any]:
    _paginate([], offset, limit, "event")
    result_id, payload = _study_payload(result_id, _expected_result_kind)
    page = _paginate(payload["events"], offset, limit, "event")
    return {
        **_header(result_id, payload),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_events": page["total"],
        "events": page["items"],
    }


def get_conical_event_spacing(
    result_id: Any,
    offset: Any = 0,
    limit: Any = 50,
    *,
    _expected_result_kind: str = "conical_study",
) -> Dict[str, Any]:
    _paginate([], offset, limit, "event_spacing")
    result_id, payload = _study_payload(result_id, _expected_result_kind)
    page = _paginate(payload["event_spacing"], offset, limit, "event_spacing")
    return {
        **_header(result_id, payload),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_cells": page["total"],
        "event_spacing": page["items"],
    }


def get_pointed_daily(result_id: Any, offset: Any = 0, limit: Any = 31) -> Dict[str, Any]:
    """Fetch half-open UTC-day accounting for a pointed result."""
    return get_conical_daily(
        result_id, offset, limit, _expected_result_kind="pointed_study"
    )


def get_pointed_cells(
    result_id: Any, include: Any = "all", offset: Any = 0, limit: Any = 144
) -> Dict[str, Any]:
    """Fetch paged GeoJSON cells for a pointed result."""
    return get_conical_cells(
        result_id,
        include,
        offset,
        limit,
        _expected_result_kind="pointed_study",
    )


def get_pointed_revisit(result_id: Any) -> Dict[str, Any]:
    """Fetch summary event-spacing metrics for a pointed result."""
    return get_conical_revisit(result_id, _expected_result_kind="pointed_study")


def get_pointed_events(
    result_id: Any, offset: Any = 0, limit: Any = 100
) -> Dict[str, Any]:
    """Fetch paged pointed-instrument viewing epochs."""
    return get_conical_events(
        result_id, offset, limit, _expected_result_kind="pointed_study"
    )


def get_pointed_event_spacing(
    result_id: Any, offset: Any = 0, limit: Any = 50
) -> Dict[str, Any]:
    """Fetch per-cell event-spacing values for a pointed result."""
    return get_conical_event_spacing(
        result_id, offset, limit, _expected_result_kind="pointed_study"
    )


def get_study_setup(
    draft_id: Any = None,
    result_id: Any = None,
    setup_revision: Any = None,
    study_kind: Any = None,
) -> Dict[str, Any]:
    """Return the full immutable setup snapshot for one draft or saved result.

    The setup getter reads only the temporary store. It never resolves the
    latest registry revision, so a saved result keeps the configuration,
    evidence, rationales, warnings, and limits that were accepted for it.
    Pass setup_revision to reject a stale or mismatched acceptance identity.
    """
    if (draft_id is None) == (result_id is None):
        raise ValueError("Supply exactly one of draft_id or result_id")
    if study_kind is not None and study_kind not in ("conical", "pointed", "mixed"):
        raise ValueError("study_kind must be conical, pointed, or mixed")
    revision_filter = None
    if setup_revision is not None:
        if not isinstance(setup_revision, str) or not setup_revision.strip():
            raise ValueError("setup_revision must be a non-empty revision string")
        revision_filter = setup_revision.strip()

    if draft_id is not None:
        stage = copy.deepcopy(_get_draft(draft_id))
        mixed = stage.get("mixed_proposal")
        if mixed is not None:
            if study_kind not in (None, "mixed"):
                raise ValueError(
                    "This draft has a mixed proposal, not a conical or pointed proposal"
                )
            revision = mixed["setup_revision"]
            if revision_filter is not None and revision_filter != revision:
                raise ValueError(
                    f"Setup revision {revision_filter!r} does not match the current "
                    f"mixed proposal {revision!r}. Prepare the study again if a "
                    "consequential setting changed"
                )
            proposal = mixed["proposal"]
            setup_snapshot = {
                "configurations": proposal["configurations"],
                "omissions": proposal["omissions"],
                "window": {
                    "start_utc": proposal["window_start_utc"],
                    "end_utc_exclusive": proposal["window_end_utc_exclusive"],
                },
                "region": proposal["roi_bbox"],
                "grid": proposal["grid"],
                "satellites": mixed["consequential"]["satellites"],
            }
            return {
                "draft_id": str(draft_id).strip(),
                "study_kind": "mixed",
                "result_kind": "mixed_study",
                "status": "awaiting_acceptance",
                "setup_revision": revision,
                "setup_snapshot": setup_snapshot,
                "warnings": proposal.get("warnings", []),
                "limits": proposal.get("limits", []),
                "evidence_note": proposal.get("evidence_note", EVIDENCE_NOTE),
                "storage": _storage_note(),
            }
        proposals = {
            kind: stage[f"{kind}_proposal"]
            for kind in ("conical", "pointed")
            if stage.get(f"{kind}_proposal")
        }
        if not proposals:
            raise ValueError(
                "This draft has no prepared conical or pointed proposal. "
                "Prepare a study first"
            )
        if study_kind is not None:
            if study_kind not in proposals:
                raise ValueError(
                    f"This draft has no prepared {study_kind} proposal. "
                    "Prepare that study kind first"
                )
            kind = study_kind
        elif len(proposals) == 1:
            kind = next(iter(proposals))
        else:
            raise ValueError(
                "This draft has both conical and pointed proposals. Pass "
                "study_kind to select the exact setup"
            )
        proposal = proposals[kind]
        revision = proposal["setup_revision"]
        if revision_filter is not None and revision_filter != revision:
            raise ValueError(
                f"Setup revision {revision_filter!r} does not match the current "
                f"{kind} proposal {revision!r}. Prepare the study again if a "
                "consequential setting changed"
            )
        consequential = proposal["consequential"]
        snapshot = proposal["configuration"]
        digest = proposal["configuration_digest"]
        setup_snapshot = {
            "configuration": snapshot,
            "window": {
                "start_utc": consequential["window_start_utc"],
                "end_utc_exclusive": consequential["window_end_utc_exclusive"],
            },
            "region": consequential["roi_bbox"],
            "grid": consequential["grid"],
            "satellite": consequential["satellite"],
            "source_choices": consequential["source_choices"],
            "registry_selection": proposal.get("registry_selection"),
            "approximation_ids": consequential["approximation_ids"],
            "applicability": consequential["applicability"],
            "applicability_assumptions": proposal.get(
                "applicability_assumptions", []
            ),
            "orbit_direction_filter": proposal.get("orbit_direction_filter"),
            "consequential_settings": proposal["consequential_settings"],
        }
        return {
            "draft_id": str(draft_id).strip(),
            "study_kind": kind,
            "result_kind": f"{kind}_study",
            "status": "awaiting_acceptance",
            "setup_revision": revision,
            "configuration_digest": digest,
            "setup_snapshot": setup_snapshot,
            "warnings": proposal.get("warnings", []),
            "limits": proposal.get("limits", []),
            "evidence_note": proposal.get("evidence_note", EVIDENCE_NOTE),
            "storage": _storage_note(),
        }

    payload = _get_saved(result_id)
    result_kind = payload.get("result_kind")
    if result_kind == "mixed_study":
        if study_kind not in (None, "mixed"):
            raise ValueError(f"Result {str(result_id).strip()!r} is a mixed study")
        revision = payload["setup_revision"]
        if revision_filter is not None and revision_filter != revision:
            raise ValueError(
                f"Setup revision {revision_filter!r} does not match result "
                f"{str(result_id).strip()!r} at {revision!r}. The saved setup is "
                "immutable; use its recorded revision"
            )
        return {
            "result_id": str(result_id).strip(),
            "study_kind": "mixed",
            "result_kind": result_kind,
            "status": "accepted",
            "setup_revision": revision,
            "setup_snapshot": copy.deepcopy(
                payload["provenance"]["setup_snapshot"]
            ),
            "warnings": payload["warnings"],
            "limits": payload["limits"],
            "evidence_note": payload["evidence_note"],
            "storage": payload["storage"],
        }
    if result_kind not in ("conical_study", "pointed_study"):
        raise ValueError(
            "This result is not a conical, pointed, or mixed study. The setup "
            "getter only returns instrument-study setups"
        )
    kind = result_kind.removesuffix("_study")
    if study_kind is not None and study_kind != kind:
        raise ValueError(
            f"Result {str(result_id).strip()!r} is a {kind} study, not "
            f"{study_kind}"
        )
    revision = payload["setup_revision"]
    if revision_filter is not None and revision_filter != revision:
        raise ValueError(
            f"Setup revision {revision_filter!r} does not match result "
            f"{str(result_id).strip()!r} at {revision!r}. The saved setup is "
            "immutable; use its recorded revision"
        )
    setup_snapshot = copy.deepcopy(payload["provenance"]["setup_snapshot"])
    digest = payload["configuration_digest"]
    return {
        "result_id": str(result_id).strip(),
        "study_kind": kind,
        "result_kind": result_kind,
        "status": "accepted",
        "setup_revision": revision,
        "configuration_digest": digest,
        "setup_snapshot": setup_snapshot,
        "warnings": payload["warnings"],
        "limits": payload["limits"],
        "evidence_note": payload["evidence_note"],
        "storage": payload["storage"],
    }


def _mixed_scope(
    result_id: Any, configuration_id: Any = None
) -> Tuple[str, Dict[str, Any], Dict[str, Any]]:
    payload = _get_saved(result_id)
    if payload.get("result_kind") != "mixed_study":
        raise ValueError("This result is not a mixed study; use the matching fetch tools")
    result_id = str(result_id).strip()
    if configuration_id is None:
        return result_id, payload, payload
    if not isinstance(configuration_id, str) or not configuration_id.strip():
        raise ValueError("configuration_id must be a non-empty mixed-study configuration ID")
    configuration_id = configuration_id.strip()
    selected = payload["configuration_results"].get(configuration_id)
    if selected is None:
        normalized = _normalized_name(configuration_id)
        omitted = next(
            (
                item
                for item in payload.get("omitted_configurations", [])
                if item["omission_id"] == configuration_id
                or normalized == _normalized_name(item["instrument"])
            ),
            None,
        )
        if omitted is not None:
            raise ValueError(
                f"Configuration {configuration_id!r} was omitted from this partial "
                f"study: {omitted['reason']} Its access is unknown and it has no "
                "events, cells, or spacing rows. Use the combined scope for the "
                "included configurations."
            )
        available = ", ".join(
            item["configuration_id"] for item in payload["modeled_configurations"]
        )
        omitted_names = ", ".join(
            f"{item['instrument']} on {item['spacecraft']} ({item['omission_id']})"
            for item in payload.get("omitted_configurations", [])
        )
        raise ValueError(
            f"Configuration {configuration_id!r} is not in this result. Choose one of: "
            f"{available}."
            + (f" Omitted: {omitted_names}." if omitted_names else "")
            + " Omit configuration_id for the combined union."
        )
    return result_id, payload, selected


def _compact_omission(item: Dict[str, Any]) -> Dict[str, Any]:
    """Keep an omission's identity and reason without repeating long excerpts."""
    evidence = item.get("evidence") or []
    return {
        "omission_id": item["omission_id"],
        "instrument": item["instrument"],
        "spacecraft": item["spacecraft"],
        "norad_id": item.get("norad_id"),
        "mode": item.get("mode"),
        "status": item["status"],
        "reason_code": item["reason_code"],
        "reason": item["reason"],
        "question": item.get("question"),
        "access_status": item["access_status"],
        "evidence": [
            {
                key: entry[key]
                for key in ("authority", "title", "url")
                if entry.get(key)
            }
            for entry in evidence
            if isinstance(entry, dict)
        ],
    }


def _mixed_fetch_provenance(payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return compact provenance references for repeated mixed-study fetches."""
    provenance = payload["provenance"]
    setup_snapshot = provenance["setup_snapshot"]
    configurations = []
    for item in setup_snapshot["configurations"]:
        configuration = item["configuration"]
        source_evidence = configuration["evidence"]
        registry_selection = item["registry_selection"]
        if registry_selection is not None:
            registry_selection = {
                key: registry_selection[key]
                for key in (
                    "source",
                    "configuration_id",
                    "revision",
                    "selection",
                    "current_source_status",
                    "base_revision",
                    "shared_registry_update_required",
                )
                if key in registry_selection
            }
            for name in (
                "source_change_checks",
                "source_change_notices",
                "refresh_uncertainty",
                "superseded_refresh_failures",
            ):
                registry_selection[name] = [
                    {
                        key: check[key]
                        for key in ("check_id", "kind", "status", "checked_at_utc")
                        if key in check
                    }
                    for check in item["registry_selection"].get(name, [])
                    if isinstance(check, dict)
                ]
        full_geometry = configuration["geometry"]
        configurations.append(
            {
                "configuration_id": item["configuration_id"],
                "configuration_revision": item["configuration_revision"],
                "instrument": configuration["instrument"],
                "configuration_sha256": _sha256(configuration),
                "source_revision_id": configuration["source_revision"]["revision_id"],
                "source_evidence": [
                    {"evidence_id": evidence["evidence_id"], "url": evidence["url"]}
                    for evidence in source_evidence
                ],
                "registry_selection": registry_selection,
                "source_choices": [
                    {key: choice[key] for key in ("conflict_id", "chosen_option_id")}
                    for choice in item["source_choices"]
                ],
                "applicability": item["applicability"],
                "applicability_assumptions": item.get(
                    "applicability_assumptions", []
                ),
                "geometry": {
                    "model_family": full_geometry["model_family"],
                    "illumination_requirement": full_geometry[
                        "illumination_requirement"
                    ],
                    "illumination_requirement_basis": full_geometry.get(
                        "illumination_requirement_basis"
                    ),
                    "illumination_requirement_note": full_geometry.get(
                        "illumination_requirement_note"
                    ),
                    "tatc_mapping": configuration["tatc_mapping"],
                },
                "spacecraft": item["satellite"],
            }
        )
    return {
        "setup_revision": provenance["setup_revision"],
        "accepted_setup_revision": provenance["accepted_setup_revision"],
        "accepted_at_utc": provenance["accepted_at_utc"],
        "setup_snapshot": {
            "configurations": configurations,
            "omissions": [
                _compact_omission(item)
                for item in setup_snapshot.get("omissions", [])
            ],
            "window": setup_snapshot["window"],
            "region": setup_snapshot["region"],
            "grid": setup_snapshot["grid"],
        },
        "software": provenance["software"],
    }


def _mixed_fetch_header(
    result_id: str,
    payload: Dict[str, Any],
    selected: Dict[str, Any],
    configuration_id: Any,
) -> Dict[str, Any]:
    is_combined = configuration_id is None
    warnings = (
        payload["warnings"]
        if is_combined
        else [
            f"{selected['configuration_id']}: {warning}"
            for warning in selected["warnings"]
        ]
    )
    definitions = dict(selected["definitions"])
    if payload["omitted_configurations"]:
        definitions["omitted_access"] = OMITTED_ACCESS_DEFINITION
    return {
        "result_id": result_id,
        "result_kind": payload["result_kind"],
        "scope": "combined" if is_combined else "configuration",
        "accounting_method": (
            MIXED_ACCOUNTING_METHOD
            if is_combined
            else MIXED_CONFIGURATION_ACCOUNTING_METHOD
        ),
        "configuration_id": None if is_combined else selected["configuration_id"],
        "configuration_revision": None if is_combined else selected["configuration_revision"],
        "setup_revision": payload["setup_revision"],
        "window_start_utc": payload["window_start_utc"],
        "window_end_utc_exclusive": payload["window_end_utc_exclusive"],
        "provenance": _mixed_fetch_provenance(payload),
        "warnings": warnings,
        "limits": payload["limits"],
        "completeness_status": payload["completeness_status"],
        "applicability_status": payload.get("applicability_status"),
        "applicability": payload.get("applicability"),
        "applicability_assumptions": payload.get("applicability_assumptions", []),
        "event_filter": (
            payload.get("event_filter")
            if is_combined
            else selected.get("event_filter")
        ),
        "modeled_configurations": payload["modeled_configurations"],
        "omitted_configurations": [
            _compact_omission(item)
            for item in payload["omitted_configurations"]
        ],
        "applicable_dates": payload["applicable_dates"],
        "unresolved_dates": payload["unresolved_dates"],
        "definitions": definitions,
        "summary_counts": selected["summary_counts"],
        "metrics": selected["metrics"],
        "evidence_note": payload["evidence_note"],
    }


def _paginate_mixed(
    items: Sequence[Any], offset: Any, limit: Any, name: str, maximum: int
) -> Dict[str, Any]:
    requested = _paginate([], offset, limit, name)
    offset_value = requested["offset"]
    limit_value = min(requested["limit"], maximum)
    return {
        "offset": offset_value,
        "limit": limit_value,
        "total": len(items),
        "items": list(items)[offset_value : offset_value + limit_value],
    }


def get_mixed_events(
    result_id: Any,
    configuration_id: Any = None,
    offset: Any = 0,
    limit: Any = 5,
) -> Dict[str, Any]:
    result_id, payload, selected = _mixed_scope(result_id, configuration_id)
    page = _paginate_mixed(
        selected["events"], offset, limit, "event", MAX_MIXED_EVENT_PAGE_SIZE
    )
    return {
        **_mixed_fetch_header(result_id, payload, selected, configuration_id),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_events": page["total"],
        "events": _public_events(page["items"]),
    }


def get_mixed_daily(
    result_id: Any,
    configuration_id: Any = None,
    offset: Any = 0,
    limit: Any = 31,
) -> Dict[str, Any]:
    result_id, payload, selected = _mixed_scope(result_id, configuration_id)
    page = _paginate(selected["daily"], offset, limit, "daily")
    return {
        **_mixed_fetch_header(result_id, payload, selected, configuration_id),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_days": page["total"],
        "daily": page["items"],
    }


def get_mixed_cells(
    result_id: Any,
    configuration_id: Any = None,
    include: Any = "all",
    offset: Any = 0,
    limit: Any = 2,
) -> Dict[str, Any]:
    if not isinstance(include, str) or include.strip().lower() not in ("all", "observed", "gaps"):
        raise ValueError("include must be one of all, observed, or gaps")
    result_id, payload, selected = _mixed_scope(result_id, configuration_id)
    wanted = include.strip().lower()
    features = []
    for cell in selected["cells"]:
        observed = cell["event_count"] > 0
        if (wanted == "observed" and not observed) or (wanted == "gaps" and observed):
            continue
        features.append(
            {
                "type": "Feature",
                "properties": {key: value for key, value in cell.items() if key != "geometry"},
                "geometry": cell["geometry"],
            }
        )
    page = _paginate_mixed(
        features, offset, limit, "cell", MAX_MIXED_CELL_PAGE_SIZE
    )
    header = _mixed_fetch_header(result_id, payload, selected, configuration_id)
    return {
        **header,
        "include": wanted,
        "offset": page["offset"],
        "limit": page["limit"],
        "matched_cells": page["total"],
        "cell_count": len(page["items"]),
        "total_cells": len(selected["cells"]),
        "geojson": {
            "type": "FeatureCollection",
            "metadata": {
                key: header[key]
                for key in (
                    "result_id",
                    "result_kind",
                    "scope",
                    "accounting_method",
                    "configuration_id",
                    "configuration_revision",
                    "setup_revision",
                    "window_start_utc",
                    "window_end_utc_exclusive",
                )
            },
            "features": page["items"],
        },
    }


def get_mixed_revisit(
    result_id: Any, configuration_id: Any = None
) -> Dict[str, Any]:
    result_id, payload, selected = _mixed_scope(result_id, configuration_id)
    return _mixed_fetch_header(result_id, payload, selected, configuration_id)


def get_mixed_event_spacing(
    result_id: Any,
    configuration_id: Any = None,
    offset: Any = 0,
    limit: Any = 5,
) -> Dict[str, Any]:
    result_id, payload, selected = _mixed_scope(result_id, configuration_id)
    page = _paginate_mixed(
        selected["event_spacing"],
        offset,
        limit,
        "event spacing",
        MAX_MIXED_SPACING_PAGE_SIZE,
    )
    return {
        **_mixed_fetch_header(result_id, payload, selected, configuration_id),
        "offset": page["offset"],
        "limit": page["limit"],
        "total_cells": page["total"],
        "event_spacing": page["items"],
    }
