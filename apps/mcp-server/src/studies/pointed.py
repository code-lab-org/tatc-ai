from __future__ import annotations

from typing import Any, Dict, Optional


from src.coverage.coverage_core import (
    MAX_YEAR_WORKERS,
)






from src.studies.single import _finish_study, _prepare_study
from src.studies.conical import (
    get_conical_cells, get_conical_daily, get_conical_event_spacing,
    get_conical_events, get_conical_revisit,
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
