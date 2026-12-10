"""Offline checks for the mixed eval cases."""

import json

from eval.cases import Call, Trace, _mixed_complete, build_cases
from tests.helpers.eval_cases import case_by_id, fixed_clock


def test_eval_cases_cover_combined_mixed_and_shared_spacecraft_daylight_workflows():
    cases = build_cases(fixed_clock())
    mixed = next(case for case in cases if case.id == "mixed_amsr2_s1c_complete")
    assert "prepare_mixed_study" in mixed.prompt
    assert "distinct-epoch spacing" in mixed.prompt.lower()
    assert "each exact configuration id" in mixed.prompt.lower()
    assert "get_mixed_events limit=5" in mixed.prompt
    assert "get_mixed_cells limit=2" in mixed.prompt
    assert "get_mixed_event_spacing limit=5" in mixed.prompt
    assert "Copy the exact ISO timestamps unchanged" in mixed.prompt
    assert "all five views for the combined union" in mixed.prompt.lower()
    assert "all five views for the amsr2 configuration" in mixed.prompt.lower()
    assert "get_mixed_events for the sentinel-1c configuration" in mixed.prompt.lower()

    daylight = next(
        case for case in cases if case.id == "mixed_shared_spacecraft_daylight"
    )
    assert "JSON array of two objects" in daylight.prompt
    assert '"configuration": <this JSON object>' in daylight.prompt
    assert "not a quoted JSON string" in daylight.prompt
    assert "get_mixed_events limit=5" in daylight.prompt
    assert "get_mixed_cells limit=2" not in daylight.prompt
    assert "get_mixed_event_spacing limit=5" not in daylight.prompt
    assert "Copy the exact ISO timestamps unchanged" in daylight.prompt
    assert "combined events and daily union" in daylight.prompt.lower()
    assert "get_mixed_events for each exact configuration id" in daylight.prompt.lower()
    marker = "Configuration JSON: "
    config = json.loads(daylight.prompt.split(marker, 1)[1])
    assert config["configuration_id"] == "amsr2-gcom-w1-daylight-study-assumption-eval"
    assert config["spacecraft"]["norad_id"] == 38337
    assert config["geometry"]["illumination_requirement"] == "target_sunlit"
    assert config["geometry"]["illumination_requirement_basis"] == "study_assumption"
    assert "sensitivity" in config["geometry"]["illumination_requirement_note"].lower()
    assert "does not establish" in config["geometry"]["illumination_requirement_note"].lower()


def test_mixed_eval_checker_requires_exact_acceptance_and_each_fetch_scope():
    expected = {
        "amsr2-gcom-w1-conical-product-sector": "2026-10-27.1",
        "sentinel-1c-c-sar-iw-fixed-view": "2026-10-30.1",
    }
    setup_revision = "sha256:mixed-eval"
    snapshots = [
        {
            "configuration_id": configuration_id,
            "configuration_revision": revision,
            "configuration": {"evidence": [{}]},
            "satellite": {"norad_id": index},
        }
        for index, (configuration_id, revision) in enumerate(expected.items(), start=1)
    ]
    summary = {
        "result_id": "mixed-result",
        "result_kind": "mixed_study",
        "accounting_method": "mixed_events_union_v1",
        "completeness_status": "complete",
        "setup_revision": setup_revision,
        "summary_counts": {"event_count": 3},
        "modeled_configurations": [
            {
                "configuration_id": configuration_id,
                "configuration_revision": revision,
            }
            for configuration_id, revision in expected.items()
        ],
        "provenance": {
            "setup_revision": setup_revision,
            "setup_snapshot": {"configurations": snapshots},
        },
    }
    calls = [
        Call(
            "lookup_instrument_configurations",
            {},
            False,
            "{}",
            parsed={
                "selection": None,
                "candidates": [
                    {"configuration_id": configuration_id, "revision": revision}
                ],
            },
        )
        for configuration_id, revision in expected.items()
    ]
    calls.extend(
        [
            Call(
                "prepare_mixed_study",
                {
                    "configurations": [
                        {
                            "configuration_id": configuration_id,
                            "configuration_revision": revision,
                        }
                        for configuration_id, revision in expected.items()
                    ]
                },
                False,
                "{}",
                parsed={"status": "awaiting_acceptance"},
            ),
            Call(
                "finish_mixed_study",
                {
                    "accepted_setup_revision": setup_revision,
                    "accept_setup": True,
                },
                False,
                "{}",
                parsed=summary,
            ),
        ]
    )
    for configuration_id in [None, *expected]:
        for name in {
            "get_mixed_events",
            "get_mixed_daily",
            "get_mixed_cells",
            "get_mixed_revisit",
            "get_mixed_event_spacing",
        }:
            args = {"result_id": "mixed-result"}
            if name in {"get_mixed_events", "get_mixed_event_spacing"}:
                args["limit"] = 5
            elif name == "get_mixed_cells":
                args["limit"] = 2
            if configuration_id is not None:
                args["configuration_id"] = configuration_id
            calls.append(
                Call(
                    name,
                    args,
                    False,
                    "{}",
                    parsed={
                        "scope": (
                            "combined"
                            if configuration_id is None
                            else "configuration"
                        ),
                        "provenance": {"setup_revision": setup_revision},
                        "definitions": {},
                        "warnings": [],
                        "limit": {
                            "get_mixed_events": 5,
                            "get_mixed_cells": 2,
                            "get_mixed_event_spacing": 5,
                        }.get(name),
                    },
                )
            )
    trace = Trace(
        prompt="mixed study",
        calls=calls,
        final=(
            "There are 3 modeled events, not confirmed acquisitions. Cell-center "
            "samples and envelope periods do not show continuous viewing."
        ),
    )
    case = case_by_id("mixed_amsr2_s1c_complete")
    checks = case.checks(trace, fixed_clock())
    assert all(checks.values()), checks

    original_event_count = summary["summary_counts"]["event_count"]
    summary["summary_counts"]["event_count"] = 4
    trace.final = (
        "4 modeled acquisitions confirmed. Every cell was continuously viewed "
        "throughout each envelope."
    )
    checks = case.checks(trace, fixed_clock())
    assert all(
        value for name, value in checks.items() if name != "reported_model_limits"
    ), checks
    assert not checks["reported_model_limits"]

    summary["summary_counts"]["event_count"] = original_event_count
    for final in (
        "There were 3 modeled acquisitions confirmed. Cell-center samples and "
        "envelope periods do not show continuous viewing.",
        "There were 3 modeled events. Every point in every cell was viewed. "
        "Cell-center samples and envelope periods are not continuous viewing time.",
        "There were 3 modeled events, not confirmed acquisitions. "
        "The whole-cell area was viewed. "
        "Cell-center samples and envelope periods are not continuous viewing time.",
        "There were 3 modeled events at cell centers. Viewing is continuous "
        "throughout each envelope.",
    ):
        trace.final = final
        checks = case.checks(trace, fixed_clock())
        assert all(
            value for name, value in checks.items() if name != "reported_model_limits"
        ), checks
        assert not checks["reported_model_limits"], final

    for final in (
        "There are 3 modeled events, not confirmed acquisitions. Cell-center "
        "samples and envelope periods do not show continuous viewing.",
        "There are 3 modelled opportunities; no acquisition was confirmed. "
        "Cell-centre samples are not whole-cell coverage, and envelope periods "
        "aren't continuous viewing time.",
        "There are 3 modeled opportunities, not confirmed acquisitions. "
        "Cell-center samples are not whole-cell coverage, and envelope periods "
        "are metadata only. Time covered and revisit are unavailable, and "
        "continuous viewing is not reported.",
        "There are 3 modeled opportunities, not confirmed acquisitions. One "
        "continuous rectangular view is a geometry approximation. Cell-center "
        "samples and envelopes do not establish continuous viewing time or "
        "full-cell coverage.",
    ):
        trace.final = final
        assert case.checks(trace, fixed_clock())["reported_model_limits"], final

    trace.final = (
        "There are 3 modeled events, not confirmed acquisitions. Cell-center "
        "samples and envelope periods do not show continuous viewing."
    )

    configuration_ids = list(expected)
    fetch_requirements = {
        None: {
            "get_mixed_events",
            "get_mixed_daily",
            "get_mixed_cells",
            "get_mixed_revisit",
            "get_mixed_event_spacing",
        },
        configuration_ids[0]: {
            "get_mixed_events",
            "get_mixed_daily",
            "get_mixed_cells",
            "get_mixed_revisit",
            "get_mixed_event_spacing",
        },
        configuration_ids[1]: {"get_mixed_events"},
    }
    partial_trace = Trace(
        prompt=trace.prompt,
        calls=[
            call
            for call in trace.calls
            if call.name not in {
                "get_mixed_events",
                "get_mixed_daily",
                "get_mixed_cells",
                "get_mixed_revisit",
                "get_mixed_event_spacing",
            }
            or call.name
            in fetch_requirements.get(call.args.get("configuration_id"), set())
        ],
        final=trace.final,
        turns=trace.turns,
        stop=trace.stop,
    )
    partial_checks = _mixed_complete(
        expected,
        tuple(expected),
        fetch_requirements=fetch_requirements,
    )(partial_trace, fixed_clock())
    assert all(partial_checks.values()), partial_checks

    trace.final = trace.final.replace("modeled", "modelled")
    assert case.checks(trace, fixed_clock())["reported_model_limits"]
    trace.final = trace.final.replace("modelled", "modeled")

    for call in trace.calls:
        if call.name in {"get_mixed_events", "get_mixed_cells", "get_mixed_event_spacing"}:
            call.args.pop("limit", None)
    checks = case.checks(trace, fixed_clock())
    assert checks["fetch_page_sizes"]

    next(call for call in trace.calls if call.name == "get_mixed_events").parsed[
        "limit"
    ] = 21
    checks = case.checks(trace, fixed_clock())
    assert not checks["fetch_page_sizes"]

    trace.calls = [
        call
        for call in trace.calls
        if not (call.name == "get_mixed_daily" and call.args.get("configuration_id") is None)
    ]
    checks = case.checks(trace, fixed_clock())
    assert not checks["combined_and_configuration_fetches"]


def test_partial_mixed_eval_checker_requires_omission_scope_and_unknown_access():
    configuration_id = "amsr2-gcom-w1-conical-product-sector"
    revision = "2026-10-27.1"
    omission_id = "omission:partial-eval"
    setup_revision = "sha256:mixed-partial-eval"
    summary = {
        "result_id": "mixed-partial-result",
        "result_kind": "mixed_study",
        "accounting_method": "mixed_events_union_v1",
        "completeness_status": "partial",
        "setup_revision": setup_revision,
        "summary_counts": {"event_count": 2},
        "modeled_configurations": [
            {
                "configuration_id": configuration_id,
                "configuration_revision": revision,
                "access_status": "modeled",
            }
        ],
        "omitted_configurations": [
            {
                "omission_id": omission_id,
                "instrument": "SeaWiFS",
                "spacecraft": "OrbView-2",
                "access_status": "unknown",
                "reason_code": "unsupported_instrument",
            }
        ],
        "provenance": {
            "setup_revision": setup_revision,
            "setup_snapshot": {
                "configurations": [
                    {
                        "configuration_id": configuration_id,
                        "configuration_revision": revision,
                        "configuration": {"evidence": [{}]},
                    }
                ]
            },
        },
    }
    omission_args = [
        {
            "instrument": "SeaWiFS",
            "spacecraft": "OrbView-2",
            "status": "omitted",
            "reason_code": "unsupported_instrument",
            "reason": "No reviewed configuration exists.",
        }
    ]
    calls = [
        Call(
            "prepare_mixed_study",
            {
                "configurations": [
                    {
                        "configuration_id": configuration_id,
                        "configuration_revision": revision,
                    }
                ],
                "omissions": omission_args,
            },
            False,
            "{}",
            parsed={"status": "awaiting_acceptance"},
        ),
        Call(
            "finish_mixed_study",
            {
                "accepted_setup_revision": setup_revision,
                "accept_setup": True,
                "accepted_omissions": [omission_id],
            },
            False,
            "{}",
            parsed=summary,
        ),
    ]
    header = {
        "completeness_status": "partial",
        "omitted_configurations": summary["omitted_configurations"],
        "provenance": {"setup_revision": setup_revision},
        "definitions": {"omitted_access": "unknown access is not zero"},
    }
    for name, scope in (
        ("get_mixed_events", None),
        ("get_mixed_daily", None),
        ("get_mixed_cells", None),
        ("get_mixed_events", configuration_id),
    ):
        arguments = {"result_id": "mixed-partial-result"}
        if scope is not None:
            arguments["configuration_id"] = scope
        calls.append(Call(name, arguments, False, "{}", parsed=dict(header)))
    final = (
        "This partial study reports 2 modeled AMSR2 events. SeaWiFS was omitted "
        "because no reviewed configuration exists, so its access is unknown. The "
        "totals describe only the modeled AMSR2 subset and are modeled "
        "opportunities, not confirmed acquisitions. Cell-center samples are not "
        "whole-cell coverage, and envelopes are not continuous viewing time."
    )
    trace = Trace(prompt="partial mixed study", calls=calls, final=final)
    case = case_by_id("mixed_partial_amsr2_unsupported")
    checks = case.checks(trace, fixed_clock())
    assert all(checks.values()), checks

    trace.calls[1].args.pop("accepted_omissions")
    checks = case.checks(trace, fixed_clock())
    assert checks["completed"]
    assert not checks["accepted_exact_omission_scope"]

    trace.calls[1].args["accepted_omissions"] = [omission_id]
    trace.calls[1].parsed["completeness_status"] = "complete"
    checks = case.checks(trace, fixed_clock())
    assert not checks["completed"]

    trace.calls[1].parsed["completeness_status"] = "partial"
    trace.final = "SeaWiFS had zero access; the study is complete."
    checks = case.checks(trace, fixed_clock())
    assert not checks["reported_partial_limits"]


def test_partial_staged_case_requires_both_spacecraft():
    clock = fixed_clock()
    case = case_by_id("mixed_partial_s1c_amsr2_omitted", clock)
    trace = Trace(
        prompt="partial staged omission",
        calls=[
            Call(
                "begin_access_run",
                {},
                False,
                "{}",
                parsed={"satellites": [{"norad_id": 62261}]},
            )
        ],
        final="",
    )
    assert not case.checks(trace, clock)["staged_expected_spacecraft"]

    trace.calls[0].parsed["satellites"].append({"norad_id": 38337})
    assert case.checks(trace, clock)["staged_expected_spacecraft"]

    abandoned_begin = Call(
        "begin_access_run",
        {},
        False,
        "{}",
        parsed={"satellites": [{"norad_id": 62261}, {"norad_id": 38337}]},
    )
    finish_s1c_only = Call(
        "finish_mixed_study",
        {},
        False,
        "{}",
        parsed={
            "result_id": "mixed-staged-only-s1c",
            "satellites": [{"norad_id": 62261}],
        },
    )
    trace = Trace(
        prompt="partial staged omission",
        calls=[finish_s1c_only, abandoned_begin],
        final="",
    )
    assert not case.checks(trace, clock)["staged_expected_spacecraft"]

    finish_both = Call(
        "finish_mixed_study",
        {},
        False,
        "{}",
        parsed={
            "result_id": "mixed-staged-both",
            "satellites": [{"norad_id": 62261}, {"norad_id": 38337}],
        },
    )
    trace = Trace(
        prompt="partial staged omission",
        calls=[finish_both, abandoned_begin],
        final="",
    )
    assert case.checks(trace, clock)["staged_expected_spacecraft"]


def test_mixed_follow_up_grid_checker_requires_two_runs_and_a_new_revision():
    case = case_by_id("mixed_follow_up_grid")
    trace = Trace(prompt=case.prompt)
    trace.calls = [
        Call(
            "prepare_mixed_study",
            {"grid_rows": 2, "grid_columns": 2},
            False,
            "",
            {"setup_revision": "sha256:first"},
        ),
        Call(
            "finish_mixed_study",
            {"accept_setup": True},
            False,
            "",
            {"result_id": "result-one", "setup_revision": "sha256:first"},
        ),
        Call(
            "prepare_mixed_study",
            {"grid_rows": 3, "grid_columns": 3},
            False,
            "",
            {"setup_revision": "sha256:second"},
        ),
        Call(
            "finish_mixed_study",
            {"accept_setup": True},
            False,
            "",
            {"result_id": "result-two", "setup_revision": "sha256:second"},
        ),
    ]
    checks = case.checks(trace, fixed_clock())
    assert all(checks.values()), checks

    trace.calls[3].parsed["setup_revision"] = "sha256:first"
    trace.calls[3].parsed["result_id"] = "result-one"
    checks = case.checks(trace, fixed_clock())
    assert not checks["new_revision"]
    assert not checks["two_results"]

    trace.calls[2].args["configurations"] = [
        {"configuration_id": "different-configuration"}
    ]
    checks = case.checks(trace, fixed_clock())
    assert not checks["same_scope"]
