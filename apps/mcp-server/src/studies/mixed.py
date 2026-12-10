from __future__ import annotations

import copy
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple

from pydantic import (
    ValidationError,
)

from src.instruments.applicability import (
    ApplicabilityAssumption,
    combined_coverage_status,
    merge_intervals,
    parse_iso,
    result_completeness,
)
from src.studies.accounting import (
    EVENT_DEFINITION,
    MIXED_ACCOUNTING_METHOD,
    MIXED_CONFIGURATION_ACCOUNTING_METHOD,
    POINTED_EVENT_DEFINITION,
    normalize_mixed_events,
    normalize_events,
    summarize_events,
)
from src.instruments.configuration_registry import resolve_instrument_configuration
from src.instruments.conical_config import (
    SCHEMA_VERSION,
    ConicalConfiguration,
    configuration_from_snapshot as conical_configuration_from_snapshot,
    iso_utc,
    source_choices_from_snapshot,
)
from src.instruments.instrument_tatc import resolved_snapshot
from src.instruments.pointed_config import (
    SCHEMA_VERSION as POINTED_SCHEMA_VERSION,
    PointedConfiguration,
    configuration_from_snapshot as pointed_configuration_from_snapshot,
)
from src.utils.software import server_build
from src.coverage.coverage_core import (
    MAX_GRID_CELLS,
    MAX_YEAR_CELL_CONFIGURATIONS,
    MAX_YEAR_GRID_CELLS,
    MAX_YEAR_WORKERS,
    SHORT_WINDOW_MAX,
    _build_grid,
    _public_satellites,
)
from src.results.result_store import (
    get_draft as _get_draft,
    get_result as _get_saved,
    paginate as _paginate,
    save_result as _save_result,
    set_draft_study_proposal as _set_proposal,
)





from src.studies.common import (
    BASE_LIMITS, EVIDENCE_NOTE, YEAR_LIMITS, InstrumentConfiguration,
    MAX_MIXED_CELL_PAGE_SIZE, MAX_MIXED_CONFIGURATIONS,
    MAX_MIXED_EVENT_PAGE_SIZE, MAX_MIXED_SPACING_PAGE_SIZE,
    OMITTED_ACCESS_DEFINITION, OmissionRequest,
    _applicability_warnings, _assumptions_for, _cell_tasks, _canonical,
    _collect_tasks, _configuration_error, _coverage_for_configuration,
    _direction_warning, _event_filter_payload, _event_in_modeled_intervals,
    _event_summary_counts, _filter_events_by_direction, _omission_id,
    _omm_hash, _parse_window, _public_events, _replay_configuration,
    _require_modeled_overlap, _resolve_applicability_assumptions, _sha256,
    _stage_orbits, _storage_note, _utcnow, _validate_assumption_extends,
    _validated_orbit_direction, _warnings,
)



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


def _configuration_from_mixed_snapshot(snapshot: Dict[str, Any]) -> InstrumentConfiguration:
    if snapshot.get("schema_version") == SCHEMA_VERSION:
        return conical_configuration_from_snapshot(snapshot)
    if snapshot.get("schema_version") == POINTED_SCHEMA_VERSION:
        return pointed_configuration_from_snapshot(snapshot)
    raise ValueError(
        f"Unsupported mixed configuration schema_version "
        f"{snapshot.get('schema_version')!r}"
    )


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
