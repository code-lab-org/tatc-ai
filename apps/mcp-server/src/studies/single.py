from __future__ import annotations

import copy
from typing import Any, Dict, Optional


from src.instruments.applicability import (
    ApplicabilityAssumption,
    merge_intervals,
    parse_iso,
)
from src.studies.accounting import (
    ACCOUNTING_METHOD,
    EVENT_DEFINITION,
    POINTED_ACCOUNTING_METHOD,
    POINTED_EVENT_DEFINITION,
    normalize_events,
    summarize_events,
)
from src.instruments.configuration_registry import resolve_instrument_configuration
from src.instruments.conical_config import (
    SCHEMA_VERSION,
    ConicalConfiguration,
    configuration_from_snapshot as conical_configuration_from_snapshot,
    iso_utc,
)
from src.instruments.instrument_tatc import resolved_snapshot
from src.instruments.pointed_config import (
    SCHEMA_VERSION as POINTED_SCHEMA_VERSION,
    PointedConfiguration,
    configuration_from_snapshot as pointed_configuration_from_snapshot,
)
from src.coverage.coverage_core import (
    MAX_YEAR_WORKERS,
    SHORT_WINDOW_MAX,
    _build_grid,
)
from src.results.result_store import (
    get_draft as _get_draft,
    get_result as _get_saved,
    save_result as _save_result,
    set_draft_study_proposal as _set_proposal,
)






from src.studies.common import (
    EVIDENCE_NOTE,
    _utcnow,
    _validated_orbit_direction,
    _canonical,
    _parse_window,
    _check_grid_size,
    _resolve_applicability_assumptions,
    _coverage_for_configuration,
    _validate_assumption_extends,
    _require_modeled_overlap,
    _setup_revision,
    _replay_configuration,
    _load_configuration,
    _check_staged_spacecraft,
    _proposal_payload,
    _event_in_modeled_intervals,
    _tasks_for_cells,
    _filter_events_by_direction,
    _collect_tasks,
    _storage_note,
    _result_payload,
    _compact_summary,
)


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
