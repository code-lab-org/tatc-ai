from __future__ import annotations

from typing import Any, Dict, Optional


from src.coverage.coverage_core import (
    MAX_YEAR_WORKERS,
)
from src.results.result_store import (
    paginate as _paginate,
)






from src.studies.single import _finish_study, _prepare_study

from src.studies.common import (
    _study_payload,
    _header,
)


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
