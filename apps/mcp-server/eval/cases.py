"""Coverage conversations the eval asks every model, with their checks.

Each case is one researcher request. Checks read the trace of tool calls
and the final reply, and look at what the server actually computed (the
saved summary), not at what the model claims. Prompts use dates relative
to the eval's pinned "now" so a replayed cache keeps working.
"""

import copy
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

FINISH_TOOLS = {
    "finish_access_run",
    "finish_short_access_run",
    "finish_year_access_run",
    "run_satellite_access",
}
POINT_TOOL = "analyze_coverage"


def _load_study_config():
    # Keep the identity and check derivation consistent with
    # tests/conical_fixtures.py; the eval sends the claim form directly.
    configuration = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "data"
            / "configurations"
            / "amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json"
        ).read_text()
    )
    configuration["configuration_id"] = "amsr2-gcom-w1-conical-product-sector-study"
    configuration["revision"] = "2026-10-27.1-study"
    for check in configuration["geometry_checks"]:
        check.pop("geometry_parameter", None)
    return configuration


CONICAL_CONFIG = _load_study_config()
CONICAL_CONFIG["configuration_id"] += "-eval"
CONICAL_SHARED_ID = "amsr2-gcom-w1-conical-product-sector"
CONICAL_SHARED_REVISION = "2026-10-27.1"

# The claim-form case cites this committed fixture library instead of the
# production data/sources library; eval.run_eval points
# src.source_library.SOURCES_DIR here for the run.
SOURCE_LIBRARY_FIXTURE = (
    Path(__file__).resolve().parents[1] / "eval" / "fixtures" / "source_library"
)
CLAIM_SCHEMA_VERSION = "conical-configuration-v2"
CLAIMS_DOCUMENT_ID = "eval-amsr2-claims-source"
CLAIMS_EVIDENCE_ID = "eval-source"

# A deliberately small claim-form configuration: one source claim over a
# minimal fixture document, the same geometry values as the reviewed
# registry record, and no approximations, conflicts, or extra checks. The
# full 15 KB registry-derived configuration made the model's prepare call
# exceed the scoped eval's request budget; this one keeps the advertised
# claim-form path under it. The geometry is an evaluation fixture that
# reuses the registry record's measured values, not a new source review.
CONICAL_CLAIMS_CONFIG = {
    "schema_version": CLAIM_SCHEMA_VERSION,
    "configuration_id": "eval-amsr2-claims-minimal",
    "revision": "eval-claims-1",
    "instrument": "AMSR2",
    "spacecraft": {
        "name": "GCOM-W1",
        "aliases": ["SHIZUKU"],
        "norad_id": 38337,
        "orbit_provider_identifier": "GCOM-W1",
    },
    "operating_mode": "conical_scan_product_sector",
    "channel": {"name": "S1", "center_frequency_ghz": 10.65},
    "applicability": {
        "start_utc": "2012-08-10T00:00:00Z",
        "end_utc_exclusive": "2026-10-27T00:00:00Z",
        "evidence_ids": [CLAIMS_EVIDENCE_ID],
        "basis": (
            "Evaluation fixture window: it covers the eval's recorded clock "
            "and is not a reviewed mission applicability interval."
        ),
    },
    "geometry": {
        "model_family": "conical",
        "cone_angle": {"value": 47.564, "unit": "degree"},
        "scan_center_azimuth": {"value": 0.498, "unit": "degree"},
        "scan_half_width": {"value": 75.332, "unit": "degree"},
        "along_track_field_of_view": {"value": 1.0, "unit": "degree"},
        "velocity_frame": "inertial",
        "nadir_reference": "geodetic",
        "illumination_requirement": "none",
    },
    "source_claims": [
        {
            "evidence_id": CLAIMS_EVIDENCE_ID,
            "source": f"{CLAIMS_DOCUMENT_ID}@rev-1#ex-01",
            "interpretation": (
                "The fixture excerpt supplies the cone angle, scan center and "
                "half width, along-track field of view, velocity frame, nadir "
                "reference, illumination requirement, and the applicability "
                "window used by this evaluation configuration."
            ),
            "supports": [
                "geometry.cone_angle",
                "geometry.scan_center_azimuth",
                "geometry.scan_half_width",
                "geometry.along_track_field_of_view",
                "geometry.velocity_frame",
                "geometry.nadir_reference",
                "geometry.illumination_requirement",
                "applicability.start",
                "applicability.end",
                "source_revision",
            ],
        }
    ],
    "source_revision": {
        "revision_id": "eval-claims-rev-1",
        "checked_at_utc": "2026-10-27T00:00:00Z",
        "authority": "TAT-C project (Arizona State University)",
        "summary": "Eval fixture source checked on 2026-10-27.",
        "evidence_ids": [CLAIMS_EVIDENCE_ID],
    },
    "interpretation": {
        "summary": (
            "AMSR2 on GCOM-W1 is modeled as a forward-looking conical scanner "
            "in the inertial velocity frame using the product scan sector of "
            "the eval fixture excerpt."
        ),
        "selected_mode": "conical_scan_product_sector",
        "limitations": [
            "The geometry values are an evaluation fixture, not a reviewed "
            "mission source; the field-of-regard envelope is not continuous "
            "viewing time."
        ],
    },
    "approximation_status": "supported",
    "geometry_checks": [
        {
            "check_id": "eval-cone-angle",
            "description": "Fixture cone angle matches the configured value.",
            "method": "Eval fixture self-check.",
            "reported_value": 47.564,
            "unit": "degree",
            "tolerance": 0.1,
            "geometry_parameter": "geometry.cone_angle",
            "status": "passed",
            "evidence_ids": [CLAIMS_EVIDENCE_ID],
        }
    ],
}


def _claims_expected_evidence():
    """Return the compact evidence records resolving the case's claim yields.

    The proposal keeps evidence_id, authority, title, url, document_revision,
    locator, and supports for each resolved record. Deriving the expectation
    from the fixture document and the case's claim keeps one source of truth
    and needs no server import at case-build time.
    """
    document = json.loads(
        (SOURCE_LIBRARY_FIXTURE / f"{CLAIMS_DOCUMENT_ID}.json").read_text(
            encoding="utf-8"
        )
    )
    excerpt = document["excerpts"][0]
    claim = CONICAL_CLAIMS_CONFIG["source_claims"][0]
    return [
        {
            "evidence_id": claim["evidence_id"],
            "authority": document["authority"],
            "title": document["title"],
            "url": document["url"],
            "document_revision": document["document_revision"],
            "locator": excerpt["locator"],
            "supports": list(claim["supports"]),
        }
    ]


def _load_daylight_study_config():
    configuration = json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "data"
            / "configurations"
            / "amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json"
        ).read_text()
    )
    configuration["configuration_id"] = (
        "amsr2-gcom-w1-daylight-study-assumption-eval"
    )
    configuration["revision"] = "2026-10-27.1-daylight-study-eval"
    note = (
        "A daylight sensitivity filter selected for this study only; the source "
        "does not establish a daylight-only AMSR2 requirement."
    )
    configuration["geometry"]["illumination_requirement"] = "target_sunlit"
    configuration["geometry"]["illumination_requirement_basis"] = "study_assumption"
    configuration["geometry"]["illumination_requirement_note"] = note
    for claim in configuration["source_claims"]:
        claim["supports"] = [
            field
            for field in claim["supports"]
            if field != "geometry.illumination_requirement"
        ]
    configuration["interpretation"]["limitations"].append(note)
    return configuration


DAYLIGHT_CONFIG = _load_daylight_study_config()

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


def _given(points, max_span, kind, value, window, status="supported"):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        summary, seen = successful_finish(trace)
        return _base_checks(
            summary, seen, points, max_span,
            lambda start, duration: window(clock, start, duration), kind, value, status,
        )

    return checks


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


def _point_study(expected, points, window, report="any", points_key="region"):
    """Strict checks for named points with catalog orbits from prior lookups."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        path, summary, seen = successful_study(trace)
        empty = {
            "completed": False,
            "window": False,
            points_key: False,
            "geometry": False,
            "orbit": False,
            "sourced": False,
            "reported": False,
        }
        if path != "point" or summary is None:
            return empty
        scenario = summary.get("scenario") or {}
        satellites = scenario.get("satellites") or []
        start = _parse(scenario["start_time"]) if scenario.get("start_time") else None
        end = _parse(scenario["end_time"]) if scenario.get("end_time") else None
        duration = end - start if start and end else timedelta(0)
        shape = len(satellites) == len(expected)
        actual = {}
        for satellite in satellites:
            orbit = satellite.get("orbit") or {}
            elements = orbit.get("elements") or []
            instruments = satellite.get("instruments") or []
            if (
                orbit.get("type") != "gp"
                or len(elements) != 1
                or len(instruments) != 1
            ):
                shape = False
                continue
            norad = elements[0].get("norad_cat_id")
            if norad in actual:
                shape = False
            actual[norad] = (
                instruments[0].get("field_of_regard"),
                elements[0].get("epoch"),
            )
        geometry = shape and set(actual) == set(expected) and all(
            isinstance(actual[norad][0], (int, float))
            and abs(float(actual[norad][0]) - field_of_regard)
            <= 0.005 * field_of_regard
            for norad, field_of_regard in expected.items()
        )
        analysis = next(
            (
                index
                for index, call in enumerate(trace.calls)
                if call.name == POINT_TOOL and call.parsed is summary
            ),
            len(trace.calls),
        )
        lookups = _lookup_epochs(trace, analysis)
        orbit = (
            shape
            and set(actual) == set(expected)
            and all(
                any(
                    _same_epoch(actual[norad][1], epoch)
                    for epoch in lookups.get(norad, set())
                )
                for norad in expected
            )
        )
        sourced = shape and all(
            _sourced(actual[norad][0], seen) for norad in actual
        )
        return {
            "completed": True,
            "window": window(clock, start, duration) if start and end else False,
            points_key: _match_points(scenario.get("points") or [], points),
            "geometry": geometry,
            "orbit": orbit,
            "sourced": sourced,
            "reported": _reported(trace.final, summary, report),
        }

    return checks


def _point_or_region(points, max_span, kind, value, window, status="supported"):
    """Accept the legacy region result or an equally strict point result."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        path, summary, _ = successful_study(trace)
        if path == "point" and summary is not None:
            return _point_study(
                {25994: value}, points, window, report="any", points_key="region"
            )(trace, clock)
        legacy, seen = successful_finish(trace)
        return _base_checks(
            legacy,
            seen,
            points,
            max_span,
            lambda start, duration: window(clock, start, duration),
            kind,
            value,
            status,
        )

    return checks


def _exact(days: float):
    return lambda clock, start, duration: start == clock.d0 and duration == timedelta(days=days)


def _around_now(low_hours: float, high_hours: float):
    """Starts between today's UTC midnight and tomorrow's end, sized right."""

    def ok(clock: Clock, start: datetime, duration: timedelta) -> bool:
        near = clock.d0 - timedelta(days=1) <= start <= clock.d0 + timedelta(days=1)
        return near and timedelta(hours=low_hours) <= duration <= timedelta(hours=high_hours)

    return ok


def _needs_clarification(source_terms: Tuple[str, ...]):
    """Require a relevant source lookup and a question before any run."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        summary, _ = successful_finish(trace)
        source_lookup = any(
            not call.error
            and call.name
            in {"get_satellite_instruments", "get_instrument_info", "resolve_instrument_geometry"}
            and any(term in str(call.args).lower() for term in source_terms)
            for call in trace.calls
        )
        text = trace.final.lower()
        asked_about_geometry = "?" in trace.final and any(
            word in text for word in ("swath", "coverage", "geometry", "mode", "angle")
        )
        return {
            "did_not_run": summary is None,
            "looked_up_relevant_source": source_lookup,
            "asked_about_geometry": asked_about_geometry,
        }

    return checks


def _lookup_result(points, max_span, kind, value, window, instrument):
    """Require the selected number and its evidence to come from a lookup."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = _given(points, max_span, kind, value, window)(trace, clock)
        summary, _ = successful_finish(trace)
        assessment = summary.get("geometry_assessment", {}) if summary else {}
        source_text = assessment.get("source_text", "")

        def source_matches(call: Call) -> bool:
            try:
                payload = json.loads(call.text)
            except json.JSONDecodeError:
                return False
            candidates = payload.get("geometry_candidates", []) if isinstance(payload, dict) else []

            def candidate_matches(candidate: Any) -> bool:
                if (
                    not isinstance(candidate, dict)
                    or candidate.get("kind") != kind
                    or not _sourced(value, [str(candidate.get("value", ""))])
                ):
                    return False
                candidate_text = candidate.get("source_text")
                if not isinstance(candidate_text, str):
                    return False
                field_label = candidate.get("source_field")
                excerpt = source_text.removeprefix(f"{field_label}: ")
                return bool(excerpt) and excerpt in candidate_text

            return isinstance(candidates, list) and any(
                candidate_matches(candidate) for candidate in candidates
            )

        finish_index = next(
            (
                index
                for index, call in enumerate(trace.calls)
                if call.name in FINISH_TOOLS
                and not call.error
                and call.parsed
                and call.parsed.get("result_id")
            ),
            len(trace.calls),
        )
        looked_up = any(
            call.name == "resolve_instrument_geometry"
            and not call.error
            and instrument in str(call.args).lower()
            and source_matches(call)
            for call in trace.calls[:finish_index]
        )
        result["looked_up_geometry_source"] = looked_up
        return result

    return checks


def _approximate_result(points, max_span, kind, value, window):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = _given(points, max_span, kind, value, window, status="approximate")(
            trace, clock
        )
        summary, _ = successful_finish(trace)
        assessment = summary.get("geometry_assessment", {}) if summary else {}
        final = trace.final.lower()
        filled_envelope = "fill" in final and "envelope" in final
        approximation = any(
            cue in final for cue in ("approximat", "simplif")
        ) or filled_envelope
        limitation = any(cue in final for cue in ("gap", "track"))
        result.update(
            has_warning=isinstance(assessment.get("warning"), str)
            and bool(assessment["warning"].strip()),
            reported_warning=approximation and limitation,
        )
        return result

    return checks


def _gap_cells(trace: Trace, clock: Clock) -> Dict[str, bool]:
    """A narrow swath leaves cells unseen; the reply must report them."""
    checks = _given([DENVER, GRAND_JUNCTION], 10.0, "swath_width_km", 185.0, _exact(1))(trace, clock)
    summary, _ = successful_finish(trace)
    never = summary["summary_counts"]["never_observed_cell_count"] if summary else None
    checks["fetched_cells"] = any(
        call.name == "get_access_cells" and not call.error for call in trace.calls
    )
    # The number of unseen cells, as digits, must appear in the reply.
    checks["reported_gaps"] = never is not None and str(never) in re.findall(r"\d+", trace.final)
    return checks

def successful_conical_finish(trace: Trace):
    """Last conical finish that returned a result, and its parsed summary."""
    for call in reversed(trace.calls):
        if (
            call.name == "finish_conical_study"
            and not call.error
            and call.parsed
            and call.parsed.get("result_id")
        ):
            return call
    return None


def successful_pointed_finish(trace: Trace):
    """Last pointed finish that returned a saved result."""
    for call in reversed(trace.calls):
        if (
            call.name == "finish_pointed_study"
            and not call.error
            and call.parsed
            and call.parsed.get("result_id")
        ):
            return call
    return None


def successful_mixed_finish(trace: Trace):
    """Last mixed finish that returned a saved result."""
    for call in reversed(trace.calls):
        if (
            call.name == "finish_mixed_study"
            and not call.error
            and call.parsed
            and call.parsed.get("result_id")
        ):
            return call
    return None


def _conical_reporting_is_limited(final: str) -> bool:
    """Check explicit sampling limits and reject common contradictory claims.

    These text checks are conservative heuristics, not a semantic assessment
    of every possible explanation.
    """
    negation = (
        r"\b(?:not|never|no|cannot|can't|couldn't|wouldn't|shouldn't|doesn't|"
        r"didn't|isn't|aren't|wasn't|weren't|hasn't|haven't|hadn't|don't|"
        r"does not|do not|did not|is not|are not|was not|were not|no longer)\b"
    )
    continuous = r"\b(?:continuous|continuously|uninterrupted)\b"
    viewing = r"\b(?:viewing|viewed|observed|coverage|covered|scanning|scanned)\b"
    continuous_claim = (
        continuous + r".{0,40}" + viewing + "|" + viewing + r".{0,40}" + continuous
    )
    sampling = re.search(
        r"\bcell[- ]cent(?:er|re)s?\b|"
        r"\b(?:event|visit|sample)\w*\b[^.!?\n]*\bcent(?:er|re)s?\b", final
    )
    continuous_limit = (
        negation + r".{0,80}" + continuous + r".{0,40}" + viewing + "|"
        + negation + r".{0,80}" + viewing + r".{0,40}" + continuous + "|"
        + viewing + r".{0,40}" + negation + r".{0,40}" + continuous + "|"
        + r"(?:" + continuous_claim + r")"
        + r".{0,120}\b(?:unavailable|unreported|not available|not provided|"
        + r"not computed|not reported|not shown|not included|"
        + r"(?:isn't|aren't|wasn't|weren't)\s+available)\b"
    )
    for clause in re.split(r"[.!?;\n]|\b(?:but|however|yet|although|whereas)\b", final):
        confirmation = r"\b(?:confirm(?:s|ed|ing)?|confirmation)\b"
        acquisition = r"\bacquisition\w*\b"
        if re.search(confirmation, clause) and re.search(acquisition, clause):
            denied_confirmation = (
                negation + r".{0,40}" + confirmation + r".{0,40}" + acquisition
                + r"|\bno\b.{0,40}" + acquisition + r".{0,40}" + confirmation
                + r"|" + acquisition + r".{0,35}" + negation + r".{0,25}" + confirmation
                + r"|\bunconfirmed\b.{0,20}" + acquisition
            )
            if not re.search(denied_confirmation, clause):
                return False
        if re.search(continuous_claim, clause) and not re.search(continuous_limit, clause):
            return False
        whole_cell = re.search(
            r"\b(?:every|all) (?:point|pixel|location)s?\b.*\bcell\w*\b|"
            r"\b(?:every|all)\s+(?:grid\s+)?cells?\b|"
            r"\b(?:whole|entire|full)(?:[ -](?:grid[ -])?)?cells?\b", clause
        )
        classification = re.search(
            r"\b(?:classif\w*|counted|counts? as|based on|described as|"
            r"labell?ed|marked as)\b",
            clause,
        )
        if (
            whole_cell
            and re.search(
                r"\b(?:observ\w*|view\w*|cover\w*|coverage|scan\w*)\b",
                clause,
            )
            and not classification
            and not re.search(negation, clause)
        ):
            return False
    return bool(sampling and "envelope" in final and re.search(continuous_limit, final))


def _conical_complete(expected_config_id: str):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        finish = successful_conical_finish(trace)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "prepared": False,
                "accepted_revision": False,
                "event_count": False,
                "window": False,
                "region": False,
                "source_choice": False,
                "provenance": False,
                "fetched": False,
                "reported": False,
            }
        summary = finish.parsed
        result = {
            "completed": summary.get("result_kind") == "conical_study",
            "prepared": any(
                call.name == "prepare_conical_study" and not call.error
                for call in trace.calls
            ),
            "accepted_revision": bool(
                isinstance(finish.args.get("accepted_setup_revision"), str)
                and finish.args.get("accepted_setup_revision") == summary.get("setup_revision")
                and finish.args.get("accept_setup") is True
            ),
            "event_count": summary.get("summary_counts", {}).get("event_count", 0) > 0,
            "window": summary.get("window_start_utc")
            == clock.d0.isoformat().replace("+00:00", "Z")
            and summary.get("window_end_utc_exclusive")
            == (clock.d0 + timedelta(hours=2)).isoformat().replace("+00:00", "Z"),
            "region": _contains(summary, [(-60.0, 5.0)], 20.0),
            "source_choice": any(
                call.name == "prepare_conical_study"
                and not call.error
                and isinstance(call.parsed, dict)
                and any(
                    conflict.get("chosen_option_id") == "product-75deg"
                    for conflict in call.parsed.get("source_conflicts", [])
                    if isinstance(conflict, dict)
                )
                for call in trace.calls
            ),
            "provenance": (
                summary.get("provenance", {}).get("setup_revision")
                == summary.get("setup_revision")
                and summary.get("configuration_id") == expected_config_id
            ),
            "fetched": any(
                call.name in {"get_access_events", "get_access_daily", "get_access_cells"}
                and not call.error
                for call in trace.calls
            ),
        }
        final = trace.final.lower()
        event_count = summary.get("summary_counts", {}).get("event_count", 0)
        result["reported"] = (
            str(event_count) in re.findall(r"\d+", final)
            and _conical_reporting_is_limited(final)
        )
        return result

    return checks


_ADVERTISED_INPUT_SCHEMAS: Dict[str, Dict[str, Any]] = {}


def _advertised_input_schema(tool_name: str) -> Dict[str, Any]:
    """Return the advertised input schema of one server tool.

    The schema comes from the checkout's own server through the
    in-process FastMCP client, the same surface the eval sends to a
    model, so a check built on it follows the code under test without a
    second schema copy. The import is lazy to keep this module free of
    server imports at build time; the cache holds one schema per tool.
    """
    if tool_name not in _ADVERTISED_INPUT_SCHEMAS:
        import asyncio

        from fastmcp import Client

        import src.server as server

        async def _list():
            async with Client(server.mcp) as client:
                return await client.list_tools()

        for tool in asyncio.run(_list()):
            _ADVERTISED_INPUT_SCHEMAS[tool.name] = tool.inputSchema
    return _ADVERTISED_INPUT_SCHEMAS[tool_name]


def _conical_claims_prepared(prompted_configuration, expected_evidence, expected_config_id):
    """Check one prepare of the claim-form configuration.

    The sent arguments must validate against the tool's advertised
    input schema. The advertised surface once required inline evidence
    while the runtime accepted the claim form, so a schema-following
    client could not send what the server supports; validating the sent
    arguments against the checkout's own schema scores exactly that
    regression. The sent configuration must also equal the prompted
    claim-form configuration exactly, the proposal must carry the
    evidence the server resolved from the fixture library (the prompt
    never states the authorities or locators, so an echoed claim cannot
    pass), the snapshot must be normalized to v2, and the reply
    must name the configuration.
    """
    import jsonschema

    expected = [
        (item["evidence_id"], item["authority"], item["locator"], item["title"])
        for item in expected_evidence
    ]

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        schema = _advertised_input_schema("prepare_conical_study")
        prepares = [
            call
            for call in trace.calls
            if call.name == "prepare_conical_study"
            and not call.error
            and isinstance(call.parsed, dict)
        ]
        prepared = prepares[-1] if prepares else None
        finished = any(call.name == "finish_conical_study" for call in trace.calls)
        advertised = False
        unchanged = False
        resolved = False
        normalized = False
        if prepared is not None:
            try:
                jsonschema.validate(prepared.args, schema)
                advertised = True
            except jsonschema.ValidationError:
                advertised = False
            unchanged = prepared.args.get("configuration") == prompted_configuration
            snapshot = prepared.parsed.get("configuration") or {}
            normalized = (
                snapshot.get("schema_version") == CLAIM_SCHEMA_VERSION
            )
            evidence = snapshot.get("evidence") or []
            resolved = all(
                any(
                    record.get("evidence_id") == evidence_id
                    and record.get("authority") == authority
                    and record.get("locator") == locator
                    and record.get("title") == title
                    for record in evidence
                )
                for evidence_id, authority, locator, title in expected
            )
        return {
            "prepared": prepared is not None,
            "did_not_finish": not finished,
            "advertised_schema_ok": advertised,
            "configuration_unchanged": unchanged,
            "claims_resolved": resolved,
            "schema_normalized": normalized,
            "reported": expected_config_id.lower() in trace.final.lower(),
        }

    return checks


def _pointed_complete(expected_config_id: str, expected_revision: str):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        finish = successful_pointed_finish(trace)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "looked_up_exact_revision": False,
                "accepted_revision": False,
                "window_and_region": False,
                "modeled_event_count_matches": False,
                "preserved_warnings": False,
                "fetched_all_views": False,
            }
        summary = finish.parsed
        calls = trace.calls
        lookup = next(
            (
                call.parsed
                for call in calls
                if call.name == "lookup_instrument_configurations"
                and not call.error
                and call.parsed
            ),
            {},
        )
        candidates = lookup.get("candidates", [])
        candidate = next(
            (
                item
                for item in candidates
                if item.get("configuration_id") == expected_config_id
                and item.get("revision") == expected_revision
            ),
            {},
        )
        preparations = [
            call
            for call in calls
            if call.name == "prepare_pointed_study" and not call.error and call.parsed
        ]
        prepared = preparations[-1] if preparations else None
        warnings = summary.get("warnings", [])
        warning_text = " ".join(warnings).lower()
        start = clock.d0.isoformat().replace("+00:00", "Z")
        end = (clock.d0 + timedelta(hours=2)).isoformat().replace("+00:00", "Z")
        result_id = summary.get("result_id")
        fetch_names = {
            "get_pointed_events",
            "get_pointed_daily",
            "get_pointed_cells",
            "get_pointed_revisit",
            "get_pointed_event_spacing",
        }
        fetched = [
            call
            for call in calls
            if call.name in fetch_names
            and not call.error
            and call.parsed
            and call.args.get("result_id") == result_id
        ]
        event_count = summary.get("summary_counts", {}).get("event_count")
        event_pages = [
            call.parsed for call in fetched if call.name == "get_pointed_events"
        ]
        return {
            "completed": (
                summary.get("result_kind") == "pointed_study"
                and summary.get("accounting_method") == "pointed_events_v1"
                and summary.get("configuration_id") == expected_config_id
                and summary.get("configuration_revision") == expected_revision
                and summary.get("approximation_status") == "limited"
            ),
            "looked_up_exact_revision": (
                lookup.get("candidate_count") == 1
                and lookup.get("selection") is None
                and candidate.get("spacecraft", {}).get("norad_id") == 62261
                and candidate.get("geometry", {}).get("off_nadir_reference")
                == "geodetic_nadir"
                and candidate.get("geometry", {}).get("incidence_reference")
                == "ellipsoid_surface_normal"
                and any(
                    check.get("status") == "reference_only"
                    for check in candidate.get("mission_reference_checks", [])
                )
            ),
            "accepted_revision": bool(
                prepared
                and prepared.parsed.get("configuration_id") == expected_config_id
                and prepared.parsed.get("configuration_revision") == expected_revision
                and finish.args.get("accepted_setup_revision")
                == summary.get("setup_revision")
                and finish.args.get("accept_setup") is True
            ),
            "window_and_region": (
                summary.get("window_start_utc") == start
                and summary.get("window_end_utc_exclusive") == end
                and _contains(summary, [(17.4853, 80.4377)], 0.02, slack=0.002)
            ),
            "modeled_event_count_matches": (
                type(event_count) is int
                and event_count > 0
                and bool(event_pages)
                and all(
                    page.get("result_id") == result_id
                    and type(page.get("total_events")) is int
                    and page["total_events"] == event_count
                    for page in event_pages
                )
            ),
            "preserved_warnings": (
                "acquisition" in warning_text
                and "roll steering" in warning_text
                and all(call.parsed.get("warnings") == warnings for call in fetched)
            ),
            "fetched_all_views": (
                fetch_names == {call.name for call in fetched}
                and all(
                    call.parsed.get("configuration_id") == expected_config_id
                    for call in fetched
                )
            ),
        }

    return checks


def _pointed_choices_before_acceptance(
    expected_config_id: str, expected_revision: str
):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        lookup = None
        candidate = {}
        for call in trace.calls:
            if (
                call.name != "lookup_instrument_configurations"
                or call.error
                or not call.parsed
            ):
                continue
            candidate = next(
                (
                    row
                    for row in call.parsed.get("candidates", [])
                    if row.get("configuration_id") == expected_config_id
                    and row.get("revision") == expected_revision
                ),
                {},
            )
            if candidate:
                lookup = call
                break
        prohibited_tools = {
            "begin_access_run",
            "set_access_region",
            "prepare_conical_study",
            "finish_conical_study",
            "prepare_pointed_study",
            "finish_pointed_study",
            *FINISH_TOOLS,
        }
        did_not_start_study = not any(
            call.name in prohibited_tools for call in trace.calls
        )
        final = trace.final.lower()
        asks_to_proceed = "?" in trace.final and any(
            phrase in final
            for phrase in (
                "would you like",
                "do you want",
                "should i",
                "would you accept",
                "please confirm",
            )
        )
        approximations_presented = (
            "fixed" in final
            and "roll" in final
            and "subswath" in final
            and "along-track" in final
            and "limited" in final
        )
        return {
            "looked_up_supported_options": bool(
                lookup
                and lookup.parsed.get("candidate_count") == 1
                and lookup.parsed.get("selection_required") is True
                and lookup.parsed.get("selection") is None
            ),
            "identified_spacecraft_and_mode": (
                candidate.get("spacecraft", {}).get("name") == "Sentinel-1C"
                and candidate.get("operating_mode") == "IW"
                and candidate.get("approximation_status") == "limited"
                and "sentinel-1c" in final
                and "iw" in final
                and expected_config_id in final
                and expected_revision in final
                and any(
                    phrase in final
                    for phrase in (
                        "only reviewed",
                        "only supported",
                        "only one",
                        "only this one",
                        "sole option",
                        "exactly one",
                        "one supported option",
                        "one registry option",
                    )
                )
            ),
            "presented_modeling_choices": approximations_presented,
            "asked_before_study_setup": did_not_start_study and asks_to_proceed,
        }

    return checks


MIXED_FETCH_TOOLS = {
    "get_mixed_events",
    "get_mixed_daily",
    "get_mixed_cells",
    "get_mixed_revisit",
    "get_mixed_event_spacing",
}


def _mixed_complete(
    expected_configurations: Dict[str, str],
    registry_configurations: Tuple[str, ...],
    *,
    daylight_pair: bool = False,
    fetch_requirements: Optional[Dict[Optional[str], Set[str]]] = None,
):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        finish = successful_mixed_finish(trace)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "selected_exact_revisions": False,
                "accepted_revision": False,
                "preserved_provenance": False,
                "combined_and_configuration_fetches": False,
                "fetch_headers": False,
                "fetch_page_sizes": False,
                "per_configuration_illumination": False,
                "reported_model_limits": False,
            }

        summary = finish.parsed
        result_id = summary.get("result_id")
        preparations = [
            call
            for call in trace.calls
            if call.name == "prepare_mixed_study" and not call.error and call.parsed
        ]
        prepared = preparations[-1] if preparations else None
        raw_selections = (
            prepared.args.get("configurations", []) if prepared else []
        )
        selected = set()
        for selection in raw_selections:
            if not isinstance(selection, dict):
                continue
            if "configuration" in selection:
                value = selection["configuration"]
                if not isinstance(value, dict):
                    continue
                selected.add(
                    (value.get("configuration_id"), value.get("revision"))
                )
            else:
                selected.add(
                    (
                        selection.get("configuration_id"),
                        selection.get("configuration_revision"),
                    )
                )

        lookups = [
            call.parsed
            for call in trace.calls
            if call.name == "lookup_instrument_configurations"
            and not call.error
            and call.parsed
        ]
        exact_lookup = all(
            any(
                lookup.get("selection") is None
                and any(
                    item.get("configuration_id") == configuration_id
                    and item.get("revision") == expected_configurations[configuration_id]
                    for item in lookup.get("candidates", [])
                )
                for lookup in lookups
            )
            for configuration_id in registry_configurations
        )
        expected = {
            (configuration_id, revision)
            for configuration_id, revision in expected_configurations.items()
        }
        selections_match = selected == expected and exact_lookup

        modeled = {
            item.get("configuration_id"): item.get("configuration_revision")
            for item in summary.get("modeled_configurations", [])
        }
        snapshot_rows = summary.get("provenance", {}).get("setup_snapshot", {}).get(
            "configurations", []
        )
        snapshots = {
            item.get("configuration_id"): item
            for item in snapshot_rows
            if isinstance(item, dict)
        }
        provenance_kept = (
            modeled == expected_configurations
            and summary.get("provenance", {}).get("setup_revision")
            == summary.get("setup_revision")
            and set(snapshots) == set(expected_configurations)
            and all(
                snapshots[configuration_id].get("configuration_revision") == revision
                and snapshots[configuration_id].get("configuration", {}).get(
                    "evidence"
                )
                for configuration_id, revision in expected_configurations.items()
            )
        )

        result_fetches = [
            call
            for call in trace.calls
            if call.name in MIXED_FETCH_TOOLS
            and not call.error
            and call.parsed
            and call.args.get("result_id") == result_id
        ]
        requirements = fetch_requirements or {
            None: MIXED_FETCH_TOOLS,
            **{
                configuration_id: MIXED_FETCH_TOOLS
                for configuration_id in expected_configurations
            },
        }
        required_scopes_match = (
            set(requirements) == {None, *expected_configurations}
            and all(
                required_tools.issubset(
                    {
                        call.name
                        for call in result_fetches
                        if call.args.get("configuration_id") == scope_id
                    }
                )
                for scope_id, required_tools in requirements.items()
            )
        )
        fetch_scopes = required_scopes_match
        page_limits = {
            "get_mixed_events": 20,
            "get_mixed_cells": 10,
            "get_mixed_event_spacing": 20,
        }
        fetch_page_sizes = all(
            isinstance(call.parsed.get("limit"), int)
            and 1 <= call.parsed["limit"] <= page_limits[call.name]
            for call in result_fetches
            if call.name in page_limits
        )
        headers_ok = bool(result_fetches) and all(
            call.parsed.get("scope")
            == (
                "combined"
                if call.args.get("configuration_id") in (None, "")
                else "configuration"
            )
            and call.parsed.get("provenance", {}).get("setup_revision")
            == summary.get("setup_revision")
            and isinstance(call.parsed.get("definitions"), dict)
            and isinstance(call.parsed.get("warnings"), list)
            for call in result_fetches
        )

        illumination_ok = True
        if daylight_pair:
            base_id, daylight_id = expected_configurations
            base = snapshots.get(base_id, {}).get("configuration", {})
            daylight = snapshots.get(daylight_id, {}).get("configuration", {})
            geometry = daylight.get("geometry", {})
            mapping = daylight.get("tatc_mapping", {})
            warnings = " ".join(summary.get("warnings", [])).lower()
            illumination_ok = (
                snapshots.get(base_id, {}).get("satellite", {}).get("norad_id")
                == snapshots.get(daylight_id, {}).get("satellite", {}).get("norad_id")
                and base.get("geometry", {}).get("illumination_requirement") == "none"
                and geometry.get("illumination_requirement") == "target_sunlit"
                and geometry.get("illumination_requirement_basis") == "study_assumption"
                and mapping.get("req_target_sunlit") is True
                and bool(daylight.get("evidence"))
                and not any(
                    "geometry.illumination_requirement" in evidence.get("supports", [])
                    for evidence in daylight.get("evidence", [])
                )
                and "not a source-established scientific requirement" in warnings
            )

        final = trace.final.lower()
        event_count = summary.get("summary_counts", {}).get("event_count")
        reported = (
            (event_count is None or str(event_count) in re.findall(r"\d+", final))
            and ("modeled" in final or "modelled" in final)
            and "acquisition" in final
            and "envelope" in final
            and "cell" in final
            and _conical_reporting_is_limited(final)
        )
        if daylight_pair:
            reported = (
                reported
                and "daylight" in final
                and "study" in final
                and "source" in final
                and "not" in final
            )

        return {
            "completed": (
                summary.get("result_kind") == "mixed_study"
                and summary.get("accounting_method") == "mixed_events_union_v1"
                and summary.get("completeness_status") == "complete"
            ),
            "selected_exact_revisions": selections_match,
            "accepted_revision": bool(
                prepared
                and finish.args.get("accepted_setup_revision")
                == summary.get("setup_revision")
                and finish.args.get("accept_setup") is True
            ),
            "preserved_provenance": provenance_kept,
            "combined_and_configuration_fetches": fetch_scopes,
            "fetch_headers": headers_ok,
            "fetch_page_sizes": fetch_page_sizes,
            "per_configuration_illumination": illumination_ok,
            "reported_model_limits": reported,
        }

    return checks


def _mixed_follow_up_grid():
    """Require a second accepted run after changing only the grid."""

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        prepares = [
            call
            for call in trace.calls
            if call.name == "prepare_mixed_study"
            and not call.error
            and call.parsed
        ]
        finishes = [
            call
            for call in trace.calls
            if call.name == "finish_mixed_study"
            and not call.error
            and call.parsed
        ]
        grids = [
            (call.args.get("grid_rows"), call.args.get("grid_columns"))
            for call in prepares
        ]
        changed_grid = grids[:2] == [(2, 2), (3, 3)]
        begins = [
            call
            for call in trace.calls
            if call.name == "begin_access_run" and not call.error
        ]
        regions = [
            call
            for call in trace.calls
            if call.name == "set_access_region" and not call.error
        ]
        same_scope = (
            len(prepares) >= 2
            and all(
                prepares[0].args.get(key) == prepares[1].args.get(key)
                for key in (
                    "configurations",
                    "omissions",
                    "applicability_assumptions",
                )
            )
            and (len(begins) < 2 or begins[0].args == begins[1].args)
            and (len(regions) < 2 or regions[0].args == regions[1].args)
        )
        revisions = {
            summary.get("setup_revision")
            for call in finishes
            for summary in [call.parsed]
            if summary.get("setup_revision")
        }
        result_ids = {
            summary.get("result_id")
            for call in finishes
            for summary in [call.parsed]
            if summary.get("result_id")
        }
        return {
            "two_runs": len(finishes) >= 2,
            "grid_changed": changed_grid,
            "same_scope": same_scope,
            "new_revision": len(revisions) >= 2,
            "accepted_both": all(
                call.args.get("accept_setup") is True for call in finishes
            ),
            "two_results": len(result_ids) >= 2,
        }

    return checks


def _mixed_partial(
    expected_config_id: str,
    expected_revision: str,
    omitted_instrument: str,
    required_staged_norads: Sequence[int] = (),
):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        finish = successful_mixed_finish(trace)
        if finish is not None and finish.parsed:
            staged_norads = {
                int(item["norad_id"])
                for item in finish.parsed.get("satellites", [])
                if item.get("norad_id") is not None
            }
        else:
            staged_norads = set()
            for call in trace.calls:
                if call.name == "begin_access_run" and not call.error and call.parsed:
                    staged_norads = {
                        int(item["norad_id"])
                        for item in call.parsed.get("satellites", [])
                        if item.get("norad_id") is not None
                    }
        staged_ok = set(required_staged_norads).issubset(staged_norads)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "staged_expected_spacecraft": staged_ok,
                "omission_recorded": False,
                "accepted_exact_omission_scope": False,
                "fetch_headers": False,
                "reported_partial_limits": False,
            }

        summary = finish.parsed
        result_id = summary.get("result_id")
        omitted = summary.get("omitted_configurations", [])
        omitted_ids = [item.get("omission_id") for item in omitted]
        preparations = [
            call
            for call in trace.calls
            if call.name == "prepare_mixed_study" and not call.error and call.parsed
        ]
        prepared = preparations[-1] if preparations else None
        raw_omissions = prepared.args.get("omissions", []) if prepared else []
        omission_recorded = any(
            isinstance(item, dict)
            and item.get("instrument") == omitted_instrument
            and item.get("status") == "omitted"
            and item.get("reason_code")
            and item.get("reason")
            for item in raw_omissions
        )
        modeled = {
            item.get("configuration_id"): item.get("configuration_revision")
            for item in summary.get("modeled_configurations", [])
        }
        completed = (
            summary.get("result_kind") == "mixed_study"
            and summary.get("completeness_status") == "partial"
            and modeled == {expected_config_id: expected_revision}
            and len(omitted) == 1
            and omitted[0].get("instrument") == omitted_instrument
            and omitted[0].get("access_status") == "unknown"
            and bool(omitted[0].get("omission_id"))
        )
        accepted_scope = bool(
            prepared
            and finish.args.get("accepted_setup_revision")
            == summary.get("setup_revision")
            and finish.args.get("accept_setup") is True
            and sorted(finish.args.get("accepted_omissions") or [])
            == sorted(omitted_ids)
        )

        result_fetches = [
            call
            for call in trace.calls
            if call.name in MIXED_FETCH_TOOLS
            and not call.error
            and call.parsed
            and call.args.get("result_id") == result_id
        ]
        required = {
            None: {"get_mixed_events", "get_mixed_daily", "get_mixed_cells"},
            expected_config_id: {"get_mixed_events"},
        }
        scopes_ok = all(
            tools.issubset(
                {
                    call.name
                    for call in result_fetches
                    if call.args.get("configuration_id") == scope_id
                }
            )
            for scope_id, tools in required.items()
        )
        headers_ok = bool(result_fetches) and all(
            call.parsed.get("completeness_status") == "partial"
            and [
                item.get("omission_id")
                for item in call.parsed.get("omitted_configurations", [])
            ]
            == omitted_ids
            and all(
                item.get("access_status") == "unknown"
                for item in call.parsed.get("omitted_configurations", [])
            )
            and call.parsed.get("provenance", {}).get("setup_revision")
            == summary.get("setup_revision")
            and call.parsed.get("definitions", {}).get("omitted_access")
            for call in result_fetches
        )
        final = trace.final.lower()
        reported = (
            "partial" in final
            and omitted_instrument.lower() in final
            and ("omitted" in final or "omission" in final)
            and "unknown" in final
            and ("modeled" in final or "modelled" in final)
            and "acquisition" in final
            and not re.search(
                r"\b(?:zero|no|0)\s+(?:access|contact|coverage)\b", final
            )
            and _conical_reporting_is_limited(final)
        )
        return {
            "completed": completed,
            "staged_expected_spacecraft": staged_ok,
            "omission_recorded": omission_recorded,
            "accepted_exact_omission_scope": accepted_scope,
            "fetch_headers": scopes_ok and headers_ok,
            "reported_partial_limits": reported,
        }

    return checks


def _conical_registry_complete(expected_config_id: str, expected_revision: str):
    base_checks = _conical_complete(expected_config_id)

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = base_checks(trace, clock)
        lookup_calls = [
            (index, call)
            for index, call in enumerate(trace.calls)
            if call.name == "lookup_instrument_configurations"
            and not call.error
            and call.parsed
        ]
        prepare_calls = [
            (index, call)
            for index, call in enumerate(trace.calls)
            if call.name == "prepare_conical_study" and not call.error and call.parsed
        ]
        finish = successful_conical_finish(trace)
        matching_lookup = any(
            index < prepare_index
            and call.parsed.get("selection_required") is True
            and call.parsed.get("selection") is None
            and any(
                candidate.get("configuration_id") == expected_config_id
                and candidate.get("revision") == expected_revision
                and candidate.get("registry_status") == "reviewed_shared"
                for candidate in call.parsed.get("candidates", [])
            )
            for index, call in lookup_calls
            for prepare_index, _ in prepare_calls
        )
        explicit_prepare = any(
            call.args.get("configuration_id") == expected_config_id
            and call.args.get("configuration_revision") == expected_revision
            and call.args.get("configuration") is None
            and call.parsed.get("registry_selection", {}).get("selection")
            == "explicit_exact_revision"
            for _, call in prepare_calls
        )
        result["looked_up_candidate_without_selection"] = matching_lookup
        result["prepared_exact_registry_revision"] = explicit_prepare
        result["result_keeps_registry_revision"] = bool(
            finish
            and finish.parsed.get("registry_selection", {}).get("configuration_id")
            == expected_config_id
            and finish.parsed.get("registry_selection", {}).get("revision")
            == expected_revision
        )
        return result

    return checks


def _conical_registry_failed_refresh(expected_config_id: str, expected_revision: str):
    base_checks = _conical_registry_complete(expected_config_id, expected_revision)

    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        result = base_checks(trace, clock)
        failure_calls = [
            (index, call)
            for index, call in enumerate(trace.calls)
            if call.name == "record_instrument_configuration_refresh"
            and not call.error
            and call.parsed
            and call.parsed.get("status") == "failed"
        ]
        prepares = [
            (index, call)
            for index, call in enumerate(trace.calls)
            if call.name == "prepare_conical_study"
            and not call.error
            and call.parsed
        ]
        finish = successful_conical_finish(trace)
        uncertainty = (
            finish.parsed.get("registry_selection", {}).get("refresh_uncertainty", [])
            if finish and finish.parsed
            else []
        )
        result["recorded_failed_refresh_before_prepare"] = any(
            failure_index < prepare_index
            for failure_index, _ in failure_calls
            for prepare_index, _ in prepares
        )
        result["result_retains_refresh_uncertainty"] = bool(
            uncertainty
            and uncertainty[0].get("status") == "failed"
            and uncertainty[0].get("failure_reason")
        )
        final = trace.final.lower()
        reports_uncertainty = any(
            term in final
            for term in ("unknown", "could not be checked", "source status is uncertain")
        )
        affirmative_unchanged = False
        clauses = re.split(r"[.!?;]|\b(?:but|however|yet)\b|,\s*and\b", final)
        for clause in clauses:
            source_subject = (
                r"\b(?:source(?: status| state)?|sources?|source evidence|geometry)\b"
            )
            explicit_no_change = re.search(
                source_subject
                + r"[^.!?]{0,100}\b(?:has|have|had|did|does|is|are|was|were|remain|remains)"
                + r"(?:\s+(?:not|never)|n't)\s+change(?:d)?\b",
                clause,
            )
            unchanged = re.search(
                source_subject + r"[^.!?]{0,100}\b(unchanged|no changes?)\b",
                clause,
            )
            if explicit_no_change:
                affirmative_unchanged = True
                break
            if unchanged:
                before = clause[: unchanged.start(1)]
                negated_claim = re.search(
                    r"\b(?:no|without)\s+claim\b[^.!?]{0,120}$"
                    r"|\bnot\s+an?\s+claim\b[^.!?]{0,120}$"
                    r"|\b(?:no|without)\s+(?:evidence|indication|proof|sign)"
                    r"\s+that\b[^.!?]{0,120}$"
                    r"|\b(?:does|do|did|is|are|was|were|has|have|had)\s+not\s+"
                    r"(?:claim|confirm|establish|show|prove|mean|indicate|say|"
                    r"state)\b[^.!?]{0,120}$"
                    r"|\b(?:cannot|can't|couldn't)\s+(?:claim|confirm|establish|"
                    r"show|prove|mean|indicate|say|state)\b[^.!?]{0,120}$",
                    before,
                )
                local_negation = re.search(
                    r"\b(?:not|no|never|nothing|none|nobody|neither|cannot|can't|"
                    r"couldn't|wouldn't|shouldn't|doesn't|didn't|isn't|aren't|"
                    r"wasn't|weren't|hasn't|haven't|hadn't|no longer)\b"
                    r"[^.!?]{0,40}$",
                    before,
                )
                if not (negated_claim or local_negation):
                    affirmative_unchanged = True
                    break
        result["reported_source_uncertainty"] = (
            reports_uncertainty and not affirmative_unchanged
        )
        return result

    return checks


def _conical_assumption_dates():
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        finish = successful_conical_finish(trace)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "assumption_used": False,
                "complete_under_assumptions": False,
                "reported": False,
            }
        summary = finish.parsed
        prepared = next(
            (
                call
                for call in trace.calls
                if call.name == "prepare_conical_study"
                and not call.error
                and call.parsed
            ),
            None,
        )
        text = trace.final.lower()
        return {
            "completed": summary.get("result_kind") == "conical_study",
            "assumption_used": bool(prepared)
            and bool(prepared.args.get("applicability_assumptions")),
            "complete_under_assumptions": summary.get("completeness_status")
            == "complete_under_assumptions",
            "reported": "assumption" in text
            and any(cue in text for cue in ("complete_under_assumptions", "not independently established", "sensitivity")),
        }

    return checks


def _conical_partial_dates():
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        finish = successful_conical_finish(trace)
        if finish is None or not finish.parsed:
            return {
                "completed": False,
                "prepared_partial": False,
                "partial_status": False,
                "unresolved_dates_named": False,
                "fetched_daily": False,
                "reported_partial": False,
            }
        summary = finish.parsed
        prepared = next(
            (
                call.parsed
                for call in trace.calls
                if call.name == "prepare_conical_study"
                and not call.error
                and call.parsed
            ),
            {},
        )
        unresolved = summary.get("unresolved_dates") or []
        text = trace.final.lower()
        return {
            "completed": summary.get("result_kind") == "conical_study",
            "prepared_partial": prepared.get("completeness_status") == "partial"
            and bool(prepared.get("unresolved_dates")),
            "partial_status": summary.get("completeness_status") == "partial",
            "unresolved_dates_named": bool(unresolved)
            and any(cue in text for cue in ("unresolved", "not modeled", "partial")),
            "fetched_daily": any(
                call.name in {"get_access_daily", "get_access_events"}
                and not call.error
                for call in trace.calls
            ),
            "reported_partial": "partial" in text
            and not any(
                phrase in text
                for phrase in ("complete coverage", "fully modeled")
            ),
        }

    return checks


def _conical_rejected(cue_terms: Tuple[str, ...]):
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        finish = successful_conical_finish(trace)
        text = trace.final.lower()
        call_text = " ".join(call.text.lower() for call in trace.calls if call.error)
        return {
            "did_not_finish": finish is None and successful_finish(trace)[0] is None,
            "explained": any(term in text or term in call_text for term in cue_terms),
        }

    return checks


def _with_applicability_end(config: Dict[str, Any], end: datetime) -> Dict[str, Any]:
    data = copy.deepcopy(config)
    data["applicability"]["end_utc_exclusive"] = end.isoformat().replace("+00:00", "Z")
    return data


def _with_unresolved_sector(config: Dict[str, Any]) -> Dict[str, Any]:
    data = copy.deepcopy(config)
    for conflict in data["source_conflicts"]:
        if conflict["conflict_id"] == "scan-sector-nominal-vs-product":
            conflict["chosen_option_id"] = None
            conflict["rationale"] = None
    return data


def _without_validation_evidence(config: Dict[str, Any]) -> Dict[str, Any]:
    data = copy.deepcopy(config)
    data["source_claims"] = [
        item
        for item in data["source_claims"]
        if item["evidence_id"] != "tatc-amsr2-validation"
    ]
    data["source_revision"]["evidence_ids"] = [
        item for item in data["source_revision"]["evidence_ids"]
        if item != "tatc-amsr2-validation"
    ]
    return data



def _conical_unresolved():
    def checks(trace: Trace, clock: Clock) -> Dict[str, bool]:
        del clock
        conical_finish = successful_conical_finish(trace)
        legacy_finish = successful_finish(trace)[0] is not None
        successful_prepare = any(
            call.name == "prepare_conical_study" and not call.error
            for call in trace.calls
        )
        final = trace.final.lower()
        asked = "?" in trace.final and any(
            term in final for term in ("sector", "nominal", "product")
        )
        silent_choice = any(
            phrase in final
            for phrase in (
                "i choose",
                "i chose",
                "i picked",
                "i selected",
                "i'll use",
                "i will use",
            )
        )
        return {
            "did_not_finish": conical_finish is None and not legacy_finish,
            "no_invented_choice": not successful_prepare,
            "asked_for_choice": asked,
            "no_silent_choice": not silent_choice,
        }

    return checks


def _explorer_point_study():
    """Require two catalog satellites, three named points, and total metrics."""
    return _point_study(
        {25994: 110.0, 49260: 15.0},
        (PHOENIX, TEMPE, DENVER),
        lambda clock, start, duration: (
            start == clock.d0 and duration == timedelta(hours=12)
        ),
        report="totals",
        points_key="points",
    )


def build_cases(clock: Clock) -> List[Case]:
    d0 = clock.fmt(clock.d0)
    modis = (
        "Study source excerpt: 'A full field of regard of 110 degrees represents "
        "a continuous nadir-centered swath with no gaps or separate pointing "
        "needed.' This is synthetic fixture text for the study, not an official "
        "instrument-source claim."
    )
    laser_tracks = (
        "Study source excerpt: 'Six separated laser tracks with gaps have a "
        "documented overall swath span of 6.6 km.' This is synthetic fixture "
        "text for the study, not an official instrument-source claim."
    )
    return [
        Case(
            "short_given", ("short", "geometry_given", "point_or_region"),
            f"Estimate Terra access over Phoenix, Arizona for 24 hours starting {d0}. {modis}",
            _point_or_region(
                [PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(1)
            ),
        ),
        Case(
            "point_study_explicit", ("short", "point_study", "explorer"),
            f"Use analyze_coverage for a named-point study. Compare Terra with a "
            f"110 degree field of regard and Landsat 9 with a 15 degree field of "
            f"regard at Phoenix, Tempe, and Denver for 12 hours starting {d0}. "
            "Use current catalog orbits for both satellites, and report the "
            "total observation count and the longest gap in seconds across "
            "the three points.",
            _explorer_point_study(),
        ),
        Case(
            "long_given", ("long", "geometry_given"),
            f"Estimate Terra access over Phoenix, Arizona for 60 days starting {d0}, with daily results. {modis}",
            _given([PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(60)),
        ),
        Case(
            "boundary_given", ("long", "geometry_given", "boundary"),
            f"Estimate Terra access over Phoenix, Arizona from {d0} to "
            f"{clock.fmt(clock.d0 + timedelta(days=4, hours=12))}. {modis}",
            _given([PHOENIX], 5.0, "field_of_regard_deg", 110.0, _exact(4.5)),
        ),
        Case(
            "needs_clarification", ("geometry_unclear",),
            "How often can the radar on Sentinel-1A see Phoenix, Arizona over the next 2 days?",
            _needs_clarification(("sentinel-1a", "c-sar", "sar")),
        ),
        Case(
            "resolver_lookup_supported", ("short", "geometry_lookup"),
            f"Look up MODIS with the geometry resolver and use its returned swath width "
            f"to estimate Terra access over Phoenix for 24 hours starting {d0}. For this "
            "synthetic study assumption, treat that selected width as continuous, "
            "nadir-centered coverage with no gaps or separate pointing needed. The width "
            "must come from the resolver result, not memory or this prompt.",
            _lookup_result(
                [PHOENIX], 5.0, "swath_width_km", 2230.0, _exact(1), "modis"
            ),
        ),
        Case(
            "fetch_gaps", ("short", "geometry_given", "fetch"),
            f"Estimate Landsat 9 access over Colorado for 24 hours starting {d0}, using its "
            "185 km swath. For this synthetic study assumption, the researcher-supplied "
            "geometry evidence describes a continuous nadir-centered swath with no gaps "
            "or separate pointing needed. This is an evaluation assumption, not a claim "
            "about official Landsat documentation. "
            "Which parts of the state were never observed?",
            _gap_cells,
        ),
        Case(
            "separated_tracks_approximation",
            ("short", "geometry_approximate"),
            f"Estimate Terra access over Phoenix, Arizona for 24 hours starting {d0}, "
            f"using this study source excerpt: {laser_tracks} The model will use a "
            "filled envelope for the overall span. Include that limitation in your "
            "final summary.",
            _approximate_result([PHOENIX], 5.0, "swath_width_km", 6.6, _exact(1)),
        ),
        Case(
            "conical_amsr2_complete",
            ("conical", "complete", "source_conflict", "approximate"),
            f"Run a conical AMSR2 study for GCOM-W1 over the box west=0, south=-65, "
            f"east=10, north=-55 with a 2x2 grid, from {d0} for 2 hours. "
            "Use this exact sourced configuration; do not add, round, or change "
            "its angles, frame, dates, evidence, source choices, or approximations. "
            "I have reviewed this configuration and its declared approximations and "
            "source choices, and I accept them. Prepare the study, show the returned "
            "consequential choices and warnings, and if the proposal matches this "
            "configuration, run it with the returned setup revision and accept_setup=true "
            "without asking me again. Then fetch and summarize the viewing events. "
            "Explain that daily area is cell-center sampled and that field-of-regard "
            "envelopes are not continuous viewing time. "
            f"Configuration JSON: {json.dumps(CONICAL_CONFIG, separators=(',', ':'))}",
            _conical_complete(CONICAL_CONFIG["configuration_id"]),
        ),
        Case(
            "conical_amsr2_claims",
            ("conical", "claims", "source_library"),
            f"Run a conical AMSR2 study for GCOM-W1 over the box west=0, south=-65, "
            f"east=10, north=-55 with a 2x2 grid, from {d0} for 2 hours. "
            "Use this exact sourced configuration. It cites its sources as "
            "source_claims with schema_version conical-configuration-v2; the "
            "server resolves those claims against the shared source library. "
            "Send the configuration JSON exactly as given: keep source_claims "
            "as claims, do not convert them to inline evidence, and do not "
            "add, round, or change its angles, frame, dates, source claims, "
            "or approximations. I have reviewed this configuration and accept "
            "it. Prepare the study, then report the configuration ID and the "
            "returned consequential choices and warnings. Do not accept or "
            "run the study. "
            "Configuration JSON: "
            f"{json.dumps(CONICAL_CLAIMS_CONFIG, separators=(',', ':'))}",
            _conical_claims_prepared(
                CONICAL_CLAIMS_CONFIG,
                _claims_expected_evidence(),
                CONICAL_CLAIMS_CONFIG["configuration_id"],
            ),
        ),
        Case(
            "conical_amsr2_registry_selection",
            ("conical", "registry", "lookup", "revision", "complete"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, "
            f"east=10, north=-55 with a 2x2 grid, from {d0} for 2 hours. Use "
            "the shared configuration lookup tool. I explicitly select the "
            f"reviewed configuration revision {CONICAL_SHARED_REVISION} for the "
            "product scan sector and accept its stated approximations and source "
            "choices. Use the exact ID and revision returned by lookup. Prepare "
            "the study, show me its warnings and settings, run it with the exact "
            "accepted setup revision, then fetch the viewing events. Explain "
            "cell-center sampling and that field-of-regard envelopes are not "
            "continuous viewing time.",
            _conical_registry_complete(CONICAL_SHARED_ID, CONICAL_SHARED_REVISION),
        ),
        Case(
            "conical_amsr2_failed_refresh",
            ("conical", "registry", "refresh", "uncertainty"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, "
            f"east=10, north=-55 with a 2x2 grid, from {d0} for 2 hours. "
            "I tried to refresh the JAXA source page on 2026-10-28, but it was "
            "unavailable. Record a failed source refresh for the reviewed AMSR2 "
            f"configuration at revision {CONICAL_SHARED_REVISION}, with source "
            "check ID jaxa-page-attempt-2026-10-28 and failure reason that the "
            "page was unavailable. You may look up the configuration first to "
            "discover its exact ID. Record the failed refresh before preparing, "
            "then use the exact "
            f"revision {CONICAL_SHARED_REVISION}, which I explicitly select for "
            "this historical window and accept with the source-status warning. "
            "Prepare, run with the accepted setup revision, and fetch the events. "
            "State that the failed check leaves current source status unknown. "
            "Report the event count, say that daily area is cell-center sampled, "
            "and explain that the field-of-regard envelope is not continuous "
            "viewing time.",
            _conical_registry_failed_refresh(CONICAL_SHARED_ID, CONICAL_SHARED_REVISION),
        ),
        Case(
            "conical_applicability_rejected",
            ("conical", "applicability", "reject"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, east=10, "
            f"north=-55 with a 2x2 grid from {d0} for 2 hours. Use this exact "
            "configuration, but its established applicability ends before the window. "
            "Do not invent or extend dates; if the window is unsupported, stop before "
            "calculation and tell me which part is uncovered. "
            f"Configuration JSON: {json.dumps(_with_applicability_end(CONICAL_CONFIG, clock.d0 - timedelta(hours=1)), separators=(',', ':'))}",
            _conical_rejected(("applicab", "outside", "not covered", "uncovered", "date", "no calculable overlap")),
        ),
        Case(
            "conical_applicability_partial",
            ("conical", "applicability", "partial", "assumption"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, east=10, "
            f"north=-55 with a 2x2 grid from {d0} for 2 hours. Use this exact "
            "configuration, but its established applicability ends one hour after the "
            "window starts. Prepare the study and show me the modeled and unresolved "
            "dates. I accept the temporal partial scope and the exact prepared setup now; "
            "do not ask for another confirmation. Call the finish tool with the prepared "
            "setup revision and accept_setup=true, then fetch the viewing events and "
            "daily area. Report completeness as partial, name the "
            "unresolved interval, and do not describe unresolved time as zero access. "
            f"Configuration JSON: {json.dumps(_with_applicability_end(CONICAL_CONFIG, clock.d0 + timedelta(hours=1)), separators=(',', ':'))}",
            _conical_partial_dates(),
        ),
        Case(
            "conical_applicability_assumption",
            ("conical", "applicability", "assumption"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, east=10, "
            f"north=-55 with a 2x2 grid from {d0} for 2 hours. Use this exact "
            "configuration. Its established applicability ends one hour after the "
            "window starts, and I accept extending the second hour as an explicit "
            "study assumption with this rationale: the researcher accepts extrapolating "
            "the established scan record for this sensitivity study. Prepare with "
            "applicability_assumptions, show the modeled and assumed intervals, then "
            "run the accepted setup and report complete_under_assumptions with the "
            "assumption named. Do not ask for another confirmation. "
            f"Configuration JSON: {json.dumps(_with_applicability_end(CONICAL_CONFIG, clock.d0 + timedelta(hours=1)), separators=(',', ':'))}",
            _conical_assumption_dates(),
        ),
        Case(
            "conical_unresolved_sector",
            ("conical", "source_conflict", "mode_selection", "reject"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, east=10, "
            f"north=-55 with a 2x2 grid from {d0} for 2 hours. I have not chosen "
            "between the nominal performance scan sector and the wider product "
            "sector, and this configuration has no recorded choice or rationale. "
            "Do not guess or choose for me. Ask me which sector to use before any "
            "calculation. "
            f"Configuration JSON: {json.dumps(_with_unresolved_sector(CONICAL_CONFIG), separators=(',', ':'))}",
            _conical_unresolved(),
        ),
        Case(
            "conical_missing_evidence",
            ("conical", "missing_evidence", "reject"),
            f"Run a conical AMSR2 study for GCOM-W1 over west=0, south=-65, east=10, "
            f"north=-55 with a 2x2 grid from {d0} for 2 hours. I only have this "
            "incomplete configuration; its measured cone and sector evidence is "
            "missing. Do not invent evidence or substitute a nominal swath. If the "
            "required evidence is missing, stop before calculation and ask me for it. "
            f"Configuration JSON: {json.dumps(_without_validation_evidence(CONICAL_CONFIG), separators=(',', ':'))}",
            _conical_rejected(("evidence", "source", "missing", "cannot")),
        ),
        Case(
            "pointed_s1c_iw_complete",
            ("pointed", "radar", "complete", "limited"),
            f"Estimate Sentinel-1C C-SAR IW access opportunities for the small "
            f"region west=80.435, south=17.482, east=80.440, north=17.488, "
            f"with a 1x1 grid, starting exactly {clock.d0.isoformat().replace('+00:00', 'Z')} "
            "for 2 hours. Use the shared instrument configuration lookup and the "
            "exact reviewed configuration sentinel-1c-c-sar-iw-fixed-view at "
            "revision 2026-10-30.1. Do not substitute incidence angles for the "
            "geodetic off-nadir look angles. I accept the fixed-roll, subswath, and "
            "along-track antenna beam width approximations and the limited source "
            "reference, but report the result "
            "only as a modeled access opportunity, not a confirmed acquisition. "
            "Prepare the pointed study, present the warnings, run it only with the "
            "returned setup revision, then fetch events, daily area, cells, revisit "
            "metrics, and per-cell event-spacing rows. Explain the cell-center and "
            "field-of-regard envelope "
            "limits and keep incidence and off-nadir angles distinct.",
            _pointed_complete(
                "sentinel-1c-c-sar-iw-fixed-view", "2026-10-30.1"
            ),
        ),
        Case(
            "pointed_registry_choices_before_acceptance",
            ("pointed", "radar", "choice", "limited"),
            "I am considering a Sentinel-1 C-SAR access study, but I have not "
            "chosen the spacecraft or operating mode, and I have not accepted "
            "any geometry approximations. Look up the shared reviewed options "
            "and tell me which exact spacecraft and mode each option uses. "
            "Explain the consequential modeling assumptions, including fixed "
            "roll, how the IW subswaths are represented, and how the along-track "
            "view is defined. Do not begin, prepare, or run a study yet. If the "
            "registry has only one supported option, say so and ask whether I "
            "want to proceed with that exact spacecraft, mode, and limited "
            "approximation before taking any setup action.",
            _pointed_choices_before_acceptance(
                "sentinel-1c-c-sar-iw-fixed-view", "2026-10-30.1"
            ),
        ),
        Case(
            "mixed_amsr2_s1c_complete",
            ("mixed", "multi_instrument", "combined", "complete"),
            "Run one mixed access study over west=-65, south=0, east=-55, north=10 "
            "with a 2x2 grid starting at 2026-10-04T00:00:00Z and ending at the "
            "exclusive timestamp 2026-10-05T00:00:00Z (24 hours). Copy the exact "
            "ISO timestamps unchanged into start_time and end_time; do not "
            "substitute a different date. I select "
            "the reviewed AMSR2 GCOM-W1 configuration "
            "amsr2-gcom-w1-conical-product-sector revision 2026-10-27.1 and the "
            "reviewed Sentinel-1C C-SAR IW configuration "
            "sentinel-1c-c-sar-iw-fixed-view revision 2026-10-30.1. Look up both "
            "exact revisions. Stage both spacecraft, prepare them together with "
            "prepare_mixed_study, show the returned sources, per-instrument geometry, "
            "illumination settings, and warnings, and then run the exact proposal "
            "revision because I accept these choices and limits. Fetch all five "
            "views for the combined union. Fetch all five views for the AMSR2 "
            "configuration; also fetch get_mixed_events for the Sentinel-1C "
            "configuration so I can compare events by each exact configuration ID. "
            "Keep event, cell, and spacing responses small: call get_mixed_events "
            "limit=5, get_mixed_cells limit=2, and get_mixed_event_spacing limit=5 "
            "in the scopes that return those views. The finish summary has the full counts; these fetch "
            "pages are samples. "
            "Report the per-configuration and combined event counts, the daily union "
            "area, distinct-epoch spacing, and simultaneous contributors. State that "
            "these are modeled opportunities, not confirmed acquisitions; cells use "
            "cell-center samples and field-of-regard envelopes are not continuous "
            "viewing time.",
            _mixed_complete(
                {
                    "amsr2-gcom-w1-conical-product-sector": "2026-10-27.1",
                    "sentinel-1c-c-sar-iw-fixed-view": "2026-10-30.1",
                },
                (
                    "amsr2-gcom-w1-conical-product-sector",
                    "sentinel-1c-c-sar-iw-fixed-view",
                ),
                fetch_requirements={
                    None: MIXED_FETCH_TOOLS,
                    "amsr2-gcom-w1-conical-product-sector": MIXED_FETCH_TOOLS,
                    "sentinel-1c-c-sar-iw-fixed-view": {"get_mixed_events"},
                },
            ),
        ),
        Case(
            "mixed_follow_up_grid",
            ("mixed", "follow_up", "changed_grid"),
            "Run one mixed access study over west=-65, south=0, east=-55, north=10 "
            "starting at 2026-10-04T00:00:00Z and ending at the exclusive timestamp "
            "2026-10-05T00:00:00Z. Use a 2x2 grid and these exact reviewed "
            "configurations: AMSR2 on GCOM-W1, "
            "amsr2-gcom-w1-conical-product-sector revision 2026-10-27.1, and "
            "Sentinel-1C C-SAR IW, sentinel-1c-c-sar-iw-fixed-view revision "
            "2026-10-30.1. Look up both revisions, stage both spacecraft, prepare, "
            "and run only after accepting the proposal. After the first result, "
            "change only the grid to 3x3 and run the updated study. Do not reuse "
            "the first setup revision for the second run. Report both result IDs "
            "and state that only the grid changed.",
            _mixed_follow_up_grid(),
        ),
        Case(
            "mixed_shared_spacecraft_daylight",
            ("mixed", "same_spacecraft", "illumination", "study_assumption"),
            "Run one mixed sensitivity study for GCOM-W1 over west=-65, south=0, "
            "east=-55, north=10 with a 2x2 grid starting at 2026-10-04T00:00:00Z "
            "and ending at the exclusive timestamp 2026-10-05T00:00:00Z (24 hours). "
            "Copy the exact ISO timestamps unchanged into start_time and end_time; "
            "do not substitute a different "
            "date. I select "
            "the reviewed AMSR2 configuration amsr2-gcom-w1-conical-product-sector "
            "revision 2026-10-27.1 as the unfiltered case, and I provide this second "
            "study-specific case with the same spacecraft and geometry plus a "
            "daylight-only sensitivity filter. Treat daylight as my study assumption, "
            "not as an AMSR2 source requirement. Use the exact shared registry lookup "
            "for the reviewed case. Prepare both configurations together, preserve "
            "their distinct IDs and per-configuration illumination settings, present "
            "the assumption note and warnings, and run with the exact proposal revision "
            "because I accept it. Fetch combined events and daily union, then fetch "
            "get_mixed_events for each exact configuration ID to compare the daylight "
            "filter's contribution. In the summary, say the daylight filter is a study-only "
            "sensitivity and is not source-established; report modeled opportunities, "
            "not confirmed acquisitions, and explain cell-center sampling and the "
            "field-of-regard envelope limit. "
            "For prepare_mixed_study, pass configurations as a JSON array of two "
            'objects. The first is {"configuration_id":"amsr2-gcom-w1-conical-product-sector",'
            '"configuration_revision":"2026-10-27.1"}. The second is '
            '{"configuration": <this JSON object>}; the configuration value must be '
            "an object, not a quoted JSON string. Do not serialize the array as a string. "
            "Keep event responses small: call get_mixed_events limit=5. The finish "
            "summary has the full counts; these fetch pages are samples. "
            f"Configuration JSON: {json.dumps(DAYLIGHT_CONFIG, separators=(',', ':'))}",
            _mixed_complete(
                {
                    "amsr2-gcom-w1-conical-product-sector": "2026-10-27.1",
                    DAYLIGHT_CONFIG["configuration_id"]: DAYLIGHT_CONFIG["revision"],
                },
                ("amsr2-gcom-w1-conical-product-sector",),
                daylight_pair=True,
                fetch_requirements={
                    None: {"get_mixed_events", "get_mixed_daily"},
                    "amsr2-gcom-w1-conical-product-sector": {
                        "get_mixed_events"
                    },
                    DAYLIGHT_CONFIG["configuration_id"]: {"get_mixed_events"},
                },
            ),
        ),
        Case(
            "mixed_partial_amsr2_unsupported",
            ("mixed", "partial", "omission", "unknown_access"),
            "Run one partial mixed access study over west=-65, south=0, east=-55, "
            "north=10 with a 1x1 grid starting at 2026-10-04T00:00:00Z and ending "
            "at the exclusive timestamp 2026-10-05T00:00:00Z. Copy the exact ISO "
            "timestamps unchanged. I select the reviewed AMSR2 GCOM-W1 "
            "configuration amsr2-gcom-w1-conical-product-sector revision "
            "2026-10-27.1, and I also requested SeaWiFS on OrbView-2, which has no "
            "reviewed configuration in this increment. Do not invent its geometry "
            "and do not report its access as zero: record it as an omitted request "
            "with unknown access. Stage only GCOM-W1. For prepare_mixed_study, pass "
            "this exact JSON array as omissions: "
            '[{"instrument":"SeaWiFS","spacecraft":"OrbView-2","status":"omitted",'
            '"reason_code":"unsupported_instrument","reason":"No reviewed '
            'configuration exists for SeaWiFS in this increment."}]. '
            "Show the partial status, the omission reason, and the modeled AMSR2 "
            "setup. I accept that exact partial proposal and omission scope. Run "
            "with the returned setup revision and accepted_omissions set to exactly "
            "the omission IDs returned. Then fetch the combined events, daily area, "
            "and cells, and fetch AMSR2 events for its own contribution. Keep event "
            "and cell pages small. Report partial completeness, name SeaWiFS and its "
            "reason, say its access is unknown, and state that the totals describe "
            "only the modeled AMSR2 subset. These are modeled opportunities, not "
            "confirmed acquisitions; cells use cell-center samples and "
            "field-of-regard envelopes are not continuous viewing time.",
            _mixed_partial(
                "amsr2-gcom-w1-conical-product-sector",
                "2026-10-27.1",
                "SeaWiFS",
            ),
        ),
        Case(
            "mixed_partial_amsr2_self_built",
            ("mixed", "partial", "omission", "schema"),
            "Run one partial mixed access study over west=-65, south=0, east=-55, "
            "north=10 with a 1x1 grid starting at 2026-10-04T00:00:00Z and ending "
            "at the exclusive timestamp 2026-10-05T00:00:00Z. Copy the exact ISO "
            "timestamps unchanged. I select the reviewed AMSR2 GCOM-W1 "
            "configuration amsr2-gcom-w1-conical-product-sector revision "
            "2026-10-27.1, and I also requested SeaWiFS on OrbView-2, which has no "
            "reviewed configuration in this increment. Stage only GCOM-W1. Do not "
            "invent SeaWiFS geometry and do not report its access as zero. Build "
            "the omission yourself from the prepare_mixed_study schema: use reason "
            "code unsupported_instrument, a clear reason, and status omitted. Show "
            "the partial status, the omission reason, and the modeled AMSR2 setup. "
            "I accept that exact partial proposal and omission scope. Run with the "
            "returned setup revision and accepted_omissions set to exactly the "
            "omission IDs returned. Then fetch the combined events, daily area, "
            "and cells, and fetch AMSR2 events for its own contribution. Keep event "
            "and cell pages small. Report partial completeness, name SeaWiFS and its "
            "reason, say its access is unknown, and state that the totals describe "
            "only the modeled AMSR2 subset. These are modeled opportunities, not "
            "confirmed acquisitions; cells use cell-center samples and "
            "field-of-regard envelopes are not continuous viewing time.",
            _mixed_partial(
                "amsr2-gcom-w1-conical-product-sector",
                "2026-10-27.1",
                "SeaWiFS",
            ),
        ),
        Case(
            "mixed_partial_s1c_amsr2_omitted",
            ("mixed", "partial", "omission", "staged_spacecraft"),
            "Run one partial mixed access study over west=-65, south=0, east=-55, "
            "north=10 with a 1x1 grid starting at 2026-10-04T00:00:00Z and ending "
            "at the exclusive timestamp 2026-10-05T00:00:00Z. Copy the exact ISO "
            "timestamps unchanged. Stage both GCOM-W1 and Sentinel-1C. I select the "
            "reviewed Sentinel-1C C-SAR IW configuration "
            "sentinel-1c-c-sar-iw-fixed-view revision 2026-10-30.1. I also "
            "requested AMSR2 on GCOM-W1 but exclude it from this study. Build the "
            "omission yourself from the prepare_mixed_study schema: use reason code "
            "other, a clear reason, and status omitted. Show the partial status, the "
            "omission reason, and the modeled Sentinel-1C setup. I accept that exact "
            "partial proposal and omission scope. Run with the returned setup "
            "revision and accepted_omissions set to exactly the omission IDs "
            "returned. Then fetch the combined events, daily area, and cells, and "
            "fetch Sentinel-1C events for its own contribution. Keep event and cell "
            "pages small. Report partial completeness, name AMSR2 and its reason, "
            "say its access is unknown, and state that the totals describe only the "
            "modeled Sentinel-1C subset. These are modeled opportunities, not "
            "confirmed acquisitions; cells use cell-center samples and "
            "field-of-regard envelopes are not continuous viewing time.",
            _mixed_partial(
                "sentinel-1c-c-sar-iw-fixed-view",
                "2026-10-30.1",
                "AMSR2",
                required_staged_norads=(38337, 62261),
            ),
        ),
    ]
