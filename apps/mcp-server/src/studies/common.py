"""Shared request, validation, proposal, and result helpers for instrument studies."""

from __future__ import annotations

import copy
import hashlib
import json
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence, Tuple, Union

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from src.coverage.coverage_core import (
    MAX_GRID_CELLS, MAX_YEAR_CELL_CONFIGURATIONS, MAX_YEAR_GRID_CELLS,
    SHORT_WINDOW_MAX, _parse_utc, _public_satellites,
)
from src.instruments.applicability import (
    ApplicabilityAssumption, compute_coverage,
    configuration_established_intervals, parse_iso,
    result_completeness, subtract_intervals,
)
from src.instruments.conical_config import (
    ConicalConfiguration,
    iso_utc, source_choices_from_snapshot,
)
from src.instruments.instrument_tatc import collect_cell_events
from src.instruments.pointed_config import (
    PointedConfiguration,
)
from src.results.result_store import (
    get_result as _get_saved,
)
from src.studies.accounting import (
    ACCOUNTING_METHOD, POINTED_ACCOUNTING_METHOD,
)
from src.utils.software import server_build

InstrumentConfiguration = Union[ConicalConfiguration, PointedConfiguration]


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




MAX_EVALUATED_CONFIGURATIONS = 1


MAX_MIXED_CONFIGURATIONS = 6


MAX_MIXED_EVENT_PAGE_SIZE = 20


MAX_MIXED_CELL_PAGE_SIZE = 10


MAX_MIXED_SPACING_PAGE_SIZE = 20


MAX_APPLICABILITY_ASSUMPTIONS = 24


POOL_MIN_CELL_DAYS = 100


OMITTED_ACCESS_DEFINITION = (
    "A requested configuration recorded as omitted has unknown access. It "
    "contributes no events, cells, or area and is not a modeled zero. A modeled "
    "configuration with zero valid events is a modeled zero over its established "
    "applicability interval."
)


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


def _event_in_modeled_intervals(
    epoch: Any, modeled_intervals: Sequence[Dict[str, Any]]
) -> bool:
    when = epoch if isinstance(epoch, datetime) else _parse_utc(str(epoch), "epoch")
    return any(
        parse_iso(row["start_utc"]) <= when < parse_iso(row["end_utc_exclusive"])
        for row in modeled_intervals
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


def _tasks_for_cells(
    stage: Dict[str, Any],
    configuration: InstrumentConfiguration,
    cells: Sequence[Dict[str, Any]],
    start: datetime,
    end: datetime,
) -> List[Dict[str, Any]]:
    omm_records = stage["satellites"][0]["omm_records"]
    return _cell_tasks(configuration, omm_records, cells, start, end)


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
