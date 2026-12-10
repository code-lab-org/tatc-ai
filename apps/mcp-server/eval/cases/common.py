"""Shared trace, clock, and scoring types for eval cases."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple


FINISH_TOOLS = {
    "finish_access_run",
    "finish_short_access_run",
    "finish_year_access_run",
    "run_satellite_access",
}
POINT_TOOL = "analyze_coverage"



PHOENIX = (33.45, -112.07)
TEMPE = (33.42, -111.94)
DENVER = (39.74, -104.99)
GRAND_JUNCTION = (39.06, -108.55)


@dataclass
class Call:
    name: str
    args: Dict[str, Any]
    error: bool
    text: str
    parsed: Optional[Dict[str, Any]] = None


@dataclass
class Trace:
    prompt: str
    calls: List[Call] = field(default_factory=list)
    final: str = ""
    turns: int = 0
    stop: str = ""
    error_category: str = ""
    error: str = ""


@dataclass
class Case:
    id: str
    tags: Tuple[str, ...]
    prompt: str
    checks: Callable[[Trace, "Clock"], Dict[str, bool]]


@dataclass
class Clock:
    now: datetime

    @property
    def d0(self) -> datetime:
        """Next UTC midnight after now."""
        return (self.now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)

    def fmt(self, value: datetime) -> str:
        return value.strftime("%Y-%m-%d %H:%M UTC")



def _numbers(text: str) -> List[float]:
    return [float(x) for x in re.findall(r"-?\d+(?:\.\d+)?", text)]
def _sourced(value: Any, texts: List[str]) -> bool:
    """Whether a geometry number appeared in the prompt or a tool result."""
    try:
        target = float(value)
    except (TypeError, ValueError):
        return False
    tolerance = max(1e-6, 0.005 * abs(target))
    return any(abs(n - target) <= tolerance for t in texts for n in _numbers(t))
def successful_finish(trace: Trace) -> Tuple[Optional[Dict[str, Any]], List[str]]:
    """Last finish that returned a result, plus texts the model had seen."""
    seen = [trace.prompt]
    found: Tuple[Optional[Dict[str, Any]], List[str]] = (None, [])
    for call in trace.calls:
        if call.name in FINISH_TOOLS and not call.error and call.parsed and call.parsed.get("result_id"):
            found = (call.parsed, list(seen))
        seen.append(call.text)
    return found
def successful_study(
    trace: Trace,
) -> Tuple[Optional[str], Optional[Dict[str, Any]], List[str]]:
    """Last successful legacy finish or point analysis, its path, and seen texts."""
    seen = [trace.prompt]
    found: Tuple[Optional[str], Optional[Dict[str, Any]], List[str]] = (
        None,
        None,
        [],
    )
    for call in trace.calls:
        if not call.error and call.parsed:
            if call.name in FINISH_TOOLS and call.parsed.get("result_id"):
                found = ("legacy", call.parsed, list(seen))
            elif call.name == POINT_TOOL and call.parsed.get("analysis_id"):
                found = ("point", call.parsed, list(seen))
        seen.append(call.text)
    return found
def _parse(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
def _window(summary: Dict[str, Any]) -> Tuple[datetime, timedelta]:
    start = _parse(summary["window_start_utc"])
    return start, _parse(summary["window_end_utc_exclusive"]) - start
def _contains(summary: Dict[str, Any], points, max_span: float, slack: float = 0.2) -> bool:
    """Box reaches each point within slack degrees and is not oversized."""
    west, south, east, north = summary["roi_bbox"]
    inside = all(
        west - slack <= lon <= east + slack and south - slack <= lat <= north + slack
        for lat, lon in points
    )
    return inside and east - west <= max_span and north - south <= max_span
def _geometry(summary: Dict[str, Any], kind: str, value: float) -> bool:
    geometry = summary.get("geometry_model") or {}
    if geometry.get("geometry_input_kind") == kind:
        reported = geometry.get("geometry_input_value")
        return reported is not None and abs(float(reported) - value) <= 0.005 * value
    if kind == "swath_width_km":
        # A field of regard the converter produced from the right swath is fine.
        modeled = geometry.get("modeled_swath_width_km_at_omm_mean_altitude")
        return modeled is not None and abs(float(modeled) - value) <= 0.01 * value
    return False
def _base_checks(summary, seen, points, max_span, window_ok, kind, value, status):
    if summary is None:
        return {
            "completed": False,
            "window": False,
            "region": False,
            "geometry": False,
            "sourced": False,
            "assessment": False,
        }
    start, duration = _window(summary)
    geometry = summary.get("geometry_model") or {}
    assessment = summary.get("geometry_assessment", {})
    return {
        "completed": True,
        "window": window_ok(start, duration),
        "region": _contains(summary, points, max_span),
        "geometry": _geometry(summary, kind, value),
        "sourced": _sourced(geometry.get("geometry_input_value"), seen),
        "assessment": assessment.get("status") == status
        and _sourced(
            geometry.get("geometry_input_value"),
            [assessment.get("source_text", "")],
        ),
    }
def _epoch(value):
    """Parse an ISO epoch as an aware UTC datetime, with or without Z."""
    text = str(value)
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)
def _same_epoch(left, right):
    try:
        return _epoch(left) == _epoch(right)
    except (TypeError, ValueError):
        return str(left).rstrip("Z") == str(right).rstrip("Z")
def _match_points(study_points, points, slack=0.05):
    """Match each expected point to one distinct study point."""
    if len(study_points) != len(points):
        return False
    remaining = list(study_points)
    for latitude, longitude in points:
        match = next(
            (
                point
                for point in remaining
                if abs(float(point.get("latitude", 999)) - latitude) <= slack
                and abs(float(point.get("longitude", 999)) - longitude) <= slack
            ),
            None,
        )
        if match is None:
            return False
        remaining.remove(match)
    return not remaining
def _lookup_epochs(trace, before):
    """Epochs from successful satellite lookups before the study call."""
    found = {}
    for call in trace.calls[:before]:
        if call.name != "get_satellite_info" or call.error:
            continue
        try:
            payload = json.loads(call.text)
        except (TypeError, ValueError):
            continue
        norad = payload.get("norad_id")
        for record in payload.get("omm") or []:
            epoch = record.get("EPOCH")
            if norad is not None and epoch:
                found.setdefault(norad, set()).add(str(epoch))
    return found
def _number_reported(text, target, absolute_slack=0.0):
    if not isinstance(target, (int, float)):
        return False
    if target == 0:
        return "0" in text or "zero" in text.lower()
    # Timestamps are not reported metrics; strip ISO dates and clock times.
    text = re.sub(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?", " ", text
    )
    text = re.sub(r"\b\d{4}-\d{2}-\d{2}\b", " ", text)
    text = re.sub(r"\b\d{1,2}:\d{2}(?::\d{2})?\b", " ", text)
    numbers = _numbers(text) + _numbers(text.replace(",", ""))
    tolerance = max(absolute_slack, 5e-4 * abs(target))
    return any(abs(number - target) <= tolerance for number in numbers)
def _reported(final, summary, mode):
    metrics = [
        point.get("metrics") or {} for point in summary.get("points") or []
    ]
    if mode == "totals":
        total = sum(metric.get("observation_count") or 0 for metric in metrics)
        gaps = [
            metric.get("longest_gap_seconds")
            for metric in metrics
            if isinstance(metric.get("longest_gap_seconds"), (int, float))
        ]
        return (
            _number_reported(final, total)
            and bool(gaps)
            and _number_reported(final, max(gaps), absolute_slack=1.0)
        )
    return any(
        _number_reported(final, target, absolute_slack=slack)
        for metric in metrics
        for target, slack in (
            (metric.get("observation_count"), 0.0),
            (metric.get("covered_seconds"), 1.0),
            ((metric.get("coverage_fraction") or 0) * 100, 0.01),
        )
        if isinstance(target, (int, float)) and target
    )


def _exact(days: float):
    return lambda clock, start, duration: start == clock.d0 and duration == timedelta(days=days)
def _around_now(low_hours: float, high_hours: float):
    """Starts between today's UTC midnight and tomorrow's end, sized right."""

    def ok(clock: Clock, start: datetime, duration: timedelta) -> bool:
        near = clock.d0 - timedelta(days=1) <= start <= clock.d0 + timedelta(days=1)
        return near and timedelta(hours=low_hours) <= duration <= timedelta(hours=high_hours)

    return ok

__all__ = [
    "FINISH_TOOLS", "POINT_TOOL", "PHOENIX", "TEMPE", "DENVER",
    "GRAND_JUNCTION", "Call", "Trace", "Case", "Clock", "_numbers",
    "_sourced", "successful_finish", "successful_study", "_parse",
    "_window", "_contains", "_geometry", "_base_checks", "_epoch",
    "_same_epoch", "_match_points", "_lookup_epochs", "_number_reported",
    "_reported", "_exact", "_around_now",
]
