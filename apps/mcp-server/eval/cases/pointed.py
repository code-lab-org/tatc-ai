"""Pointed-instrument eval cases."""

from __future__ import annotations

from datetime import timedelta
from typing import Dict, List

from .common import Case, Clock, FINISH_TOOLS, Trace, _contains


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


def build_cases(clock: Clock) -> List[Case]:
    return [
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
    ]
