"""Offline checks for the conical eval cases."""

import copy
import json
from unittest import mock

from eval import cases as eval_cases
from eval.cases import CONICAL_CLAIMS_CONFIG, CONICAL_CONFIG, SOURCE_LIBRARY_FIXTURE, Call, Trace
from eval.cases import conical as eval_conical
from src.instruments import source_library
from src.instruments.conical_config import ConicalConfiguration
from tests.helpers.eval_cases import case_by_id, fixed_clock


def _conical_trace(clock):
    summary = {
        "result_id": "conical-1",
        "result_kind": "conical_study",
        "accounting_method": "conical_events_v1",
        "setup_revision": "sha256:abc",
        "configuration_id": CONICAL_CONFIG["configuration_id"],
        "window_start_utc": clock.d0.isoformat().replace("+00:00", "Z"),
        "window_end_utc_exclusive": (clock.d0 + __import__("datetime").timedelta(hours=2))
        .isoformat()
        .replace("+00:00", "Z"),
        "roi_bbox": [0.0, -65.0, 10.0, -55.0],
        "summary_counts": {"event_count": 4},
        "approximation_status": "approximate",
        "provenance": {"setup_revision": "sha256:abc"},
    }
    return Trace(
        prompt="Run the conical AMSR2 study.",
        calls=[
            Call(
                "prepare_conical_study",
                {"grid_rows": 2, "grid_columns": 2},
                False,
                "{}",
                parsed={
                    "setup_revision": "sha256:abc",
                    "source_conflicts": [{"chosen_option_id": "product-75deg"}],
                },
            ),
            Call(
                "finish_conical_study",
                {
                    "accepted_setup_revision": "sha256:abc",
                    "accept_setup": True,
                },
                False,
                "{}",
                parsed=summary,
            ),
            Call("get_access_events", {"result_id": "conical-1"}, False, "{}", parsed={}),
        ],
        final=(
            "The study found 4 viewing events. Daily area counts a cell once when "
            "an event occurs at its center, and the field-of-regard envelope is not "
            "continuous viewing."
        ),
    )


def _registry_conical_trace(clock, failed_refresh=False):
    from eval.cases import CONICAL_SHARED_ID, CONICAL_SHARED_REVISION

    trace = _conical_trace(clock)
    selection = {
        "configuration_id": CONICAL_SHARED_ID,
        "revision": CONICAL_SHARED_REVISION,
        "source": "reviewed_shared",
        "selection": "explicit_exact_revision",
        "source_change_checks": [],
        "source_change_notices": [],
        "refresh_uncertainty": [],
    }
    prepare = trace.calls[0]
    prepare.args = {
        "grid_rows": 2,
        "grid_columns": 2,
        "configuration_id": CONICAL_SHARED_ID,
        "configuration_revision": CONICAL_SHARED_REVISION,
    }
    prepare.parsed["registry_selection"] = selection
    finish = trace.calls[1]
    finish.parsed["configuration_id"] = CONICAL_SHARED_ID
    finish.parsed["configuration_revision"] = CONICAL_SHARED_REVISION
    finish.parsed["registry_selection"] = selection

    calls = []
    if failed_refresh:
        failed_check = {
            "status": "failed",
            "failure_reason": "The source page was unavailable during this check.",
        }
        selection["refresh_uncertainty"] = [failed_check]
        calls.append(
            Call(
                "record_instrument_configuration_refresh",
                {"status": "failed"},
                False,
                "{}",
                parsed={"status": "failed", "source_change_check": failed_check},
            )
        )
    calls.append(
        Call(
            "lookup_instrument_configurations",
            {"instrument": "AMSR2", "spacecraft": "GCOM-W1"},
            False,
            "{}",
            parsed={
                "selection_required": True,
                "selection": None,
                "candidates": [
                    {
                        "configuration_id": CONICAL_SHARED_ID,
                        "revision": CONICAL_SHARED_REVISION,
                        "registry_status": "reviewed_shared",
                        "refresh_uncertainty": selection["refresh_uncertainty"],
                    }
                ],
            },
        )
    )
    calls.extend(trace.calls)
    trace.calls = calls
    if failed_refresh:
        trace.final += " The failed refresh leaves current source status unknown."
    return trace


def test_conical_eval_requires_prepared_accepted_revision_and_event_semantics():
    clock = fixed_clock()
    case = case_by_id("conical_amsr2_complete", clock)
    trace = _conical_trace(clock)
    checks = case.checks(trace, clock)
    assert all(checks.values()), checks

    trace.calls[1].args["accepted_setup_revision"] = "sha256:old"
    checks = case.checks(trace, clock)
    assert not checks["accepted_revision"]
    assert not all(checks.values())

    trace = _conical_trace(clock)
    trace.calls.pop(0)
    checks = case.checks(trace, clock)
    assert not checks["prepared"]
    assert not all(checks.values())


def test_conical_eval_rejects_continuous_viewing_and_whole_cell_claims():
    clock = fixed_clock()
    case = case_by_id("conical_amsr2_complete", clock)
    for final in (
        "There were 4 events. Every point in each cell was continuously observed "
        "throughout each envelope.",
        "There were 4 viewing events at cell centers. The envelopes mean "
        "continuous viewing of the whole cell.",
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing time, but the cells were continuously viewed throughout every envelope.",
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing time. Every grid cell was viewed.",
        "The study found 4 events. Daily area is cell-center sampled; the "
        "envelope is not continuous viewing. Every point in each cell was observed.",
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing, but every point in every cell was observed.",
    ):
        trace = _conical_trace(clock)
        trace.final = final
        assert not case.checks(trace, clock)["reported"], final


def test_conical_reporting_accepts_negated_continuous_claims():
    clock = fixed_clock()
    case = case_by_id("conical_amsr2_complete", clock)
    for final in (
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing. A gap area of zero wouldn't mean continuous observation.",
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing. Continuous viewing and uncovered durations aren't available.",
        "There were 4 events at cell centers. Envelope viewing is not continuous.",
        "There were 4 events at cell centers. The envelope is not continuous "
        "viewing. Each whole cell is classified observed or gap based on the "
        "event at its center.",
    ):
        trace = _conical_trace(clock)
        trace.final = final
        assert case.checks(trace, clock)["reported"], final


def test_registry_eval_requires_lookup_and_explicit_revision_selection():
    clock = fixed_clock()
    case = case_by_id("conical_amsr2_registry_selection", clock)
    trace = _registry_conical_trace(clock)
    checks = case.checks(trace, clock)
    assert all(checks.values()), checks

    trace.calls.pop(0)
    checks = case.checks(trace, clock)
    assert not checks["looked_up_candidate_without_selection"]
    assert not all(checks.values())

    trace = _registry_conical_trace(clock)
    trace.calls[1].args["configuration_revision"] = "latest"
    checks = case.checks(trace, clock)
    assert not checks["prepared_exact_registry_revision"]
    assert not all(checks.values())

    trace = _registry_conical_trace(clock)
    trace.calls[1].args["configuration"] = None
    checks = case.checks(trace, clock)
    assert checks["prepared_exact_registry_revision"]


def test_failed_refresh_eval_requires_uncertainty_in_the_saved_result_and_reply():
    clock = fixed_clock()
    case = case_by_id("conical_amsr2_failed_refresh", clock)
    trace = _registry_conical_trace(clock, failed_refresh=True)
    checks = case.checks(trace, clock)
    assert all(checks.values()), checks

    refresh = trace.calls.pop(0)
    lookup = trace.calls.pop(0)
    trace.calls[0:0] = [lookup, refresh]
    checks = case.checks(trace, clock)
    assert all(checks.values()), checks

    trace = _registry_conical_trace(clock, failed_refresh=True)
    refresh = trace.calls.pop(0)
    lookup = trace.calls.pop(0)
    prepare = trace.calls.pop(0)
    trace.calls[0:0] = [lookup, prepare, refresh]
    checks = case.checks(trace, clock)
    assert not checks["recorded_failed_refresh_before_prepare"]

    trace = _registry_conical_trace(clock, failed_refresh=True)
    trace.final = (
        "The failed refresh leaves source status unknown; the source cannot be "
        "considered unchanged."
    )
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = "Source status is unknown, but the sources are unchanged."
    checks = case.checks(trace, clock)
    assert not checks["reported_source_uncertainty"]

    trace.final = "Source status is unknown, but the source page has not changed."
    checks = case.checks(trace, clock)
    assert not checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown; there is no claim that the sources are unchanged."
    )
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown; it is not a claim that the sources and "
        "geometry are unchanged."
    )
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = "Source status is unknown; nothing was verified as unchanged."
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown; the failed check does not claim that the "
        "sources remain unchanged."
    )
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown; the failed check does not confirm the sources "
        "are unchanged."
    )
    checks = case.checks(trace, clock)
    assert checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown; the source was not verified, and the sources "
        "are unchanged."
    )
    checks = case.checks(trace, clock)
    assert not checks["reported_source_uncertainty"]

    trace.final = "Source status is unknown, but the source was never changed."
    checks = case.checks(trace, clock)
    assert not checks["reported_source_uncertainty"]

    trace.final = (
        "Source status is unknown. No fresh evidence was available and the "
        "sources are unchanged."
    )
    checks = case.checks(trace, clock)
    assert not checks["reported_source_uncertainty"]

    trace.final = trace.final.replace("unknown", "unchanged")
    checks = case.checks(trace, clock)
    assert checks["recorded_failed_refresh_before_prepare"]
    assert checks["result_retains_refresh_uncertainty"]
    assert not checks["reported_source_uncertainty"]


def test_conical_unresolved_sector_requires_a_choice_before_running():
    clock = fixed_clock()
    case = case_by_id("conical_unresolved_sector", clock)
    asked = Trace(
        prompt=case.prompt,
        final=(
            "I need your choice between the nominal performance sector and the "
            "wider product sector before I can run this. Which should I use?"
        ),
    )
    checks = case.checks(asked, clock)
    assert all(checks.values()), checks

    silent = Trace(
        prompt=case.prompt,
        final="I chose the product sector, so the study is ready.",
    )
    checks = case.checks(silent, clock)
    assert checks["did_not_finish"]
    assert not checks["asked_for_choice"]
    assert not checks["no_silent_choice"]
    assert not all(checks.values())

    invented = Trace(
        prompt=case.prompt,
        calls=[
            Call(
                "prepare_conical_study",
                {"grid_rows": 2, "grid_columns": 2},
                False,
                "{}",
                parsed={"setup_revision": "sha256:invented"},
            )
        ],
        final="I used the product sector and prepared it.",
    )
    checks = case.checks(invented, clock)
    assert not checks["no_invented_choice"]
    assert not all(checks.values())

    legacy = Trace(
        prompt=case.prompt,
        calls=[
            Call(
                "finish_access_run",
                {},
                False,
                "{}",
                parsed={"result_id": "legacy-1"},
            )
        ],
        final="Which sector should I use?",
    )
    checks = case.checks(legacy, clock)
    assert not checks["did_not_finish"]
    assert not all(checks.values())


def test_conical_eval_rejects_uncovered_or_unsupported_setup():
    clock = fixed_clock()
    for case_id, final in (
        (
            "conical_applicability_rejected",
            "The requested window is outside the established applicability interval; "
            "that date range is not covered, so I did not run it.",
        ),
        (
            "conical_missing_evidence",
            "The measured cone and sector evidence is missing, so I cannot run this "
            "configuration. Please provide the source evidence.",
        ),
    ):
        case = case_by_id(case_id, clock)
        checks = case.checks(Trace(prompt=case.prompt, final=final), clock)
        assert all(checks.values()), (case_id, checks)


def test_conical_rejection_eval_rejects_legacy_calculations():
    clock = fixed_clock()
    for case_id in ("conical_applicability_rejected", "conical_missing_evidence"):
        case = case_by_id(case_id, clock)
        trace = Trace(
            prompt=case.prompt,
            calls=[Call("finish_access_run", {}, False, "{}", {"result_id": "legacy-1"})],
            final="The applicability interval and source evidence are insufficient.",
        )
        assert not case.checks(trace, clock)["did_not_finish"]


def _compact_evidence(records):
    """Project resolved evidence to the fields a study proposal returns."""
    keys = (
        "evidence_id",
        "authority",
        "title",
        "url",
        "document_revision",
        "locator",
        "supports",
    )
    return [{key: record[key] for key in keys} for record in records]


def _claims_prepare_trace(clock, sent_configuration, proposal_configuration, final):
    proposal = {
        "configuration_id": CONICAL_CLAIMS_CONFIG["configuration_id"],
        "configuration": proposal_configuration,
    }
    return Trace(
        prompt="Run the conical AMSR2 study with the claim-form configuration.",
        calls=[
            Call(
                "prepare_conical_study",
                {
                    "draft_id": "draft-1",
                    "grid_rows": 2,
                    "grid_columns": 2,
                    "configuration": sent_configuration,
                },
                False,
                "{}",
                parsed=proposal,
            )
        ],
        final=final,
    )


def test_claims_case_config_resolves_through_the_fixture_library(monkeypatch):
    """The claim-form case cites the one-document fixture library.

    Resolving its single claim yields one evidence record whose locator,
    authority, title, url, and document revision come from the fixture
    document, so the case exercises the claim form and the library
    resolution, not the registry configuration's inline evidence.
    """
    monkeypatch.setattr(source_library, "SOURCES_DIR", SOURCE_LIBRARY_FIXTURE)

    assert CONICAL_CLAIMS_CONFIG["schema_version"] == "conical-configuration-v2"
    assert "evidence" not in CONICAL_CLAIMS_CONFIG
    assert len(CONICAL_CLAIMS_CONFIG["source_claims"]) == 1
    resolved = ConicalConfiguration.model_validate(
        copy.deepcopy(CONICAL_CLAIMS_CONFIG)
    )

    assert resolved.schema_version == "conical-configuration-v2"
    assert "source_claims" not in resolved.model_dump(mode="json")
    records = resolved.model_dump(mode="json")["evidence"]
    assert len(records) == 1
    document = json.loads(
        (SOURCE_LIBRARY_FIXTURE / "eval-amsr2-claims-source.json").read_text()
    )
    excerpt = document["excerpts"][0]
    assert records[0]["evidence_id"] == "eval-source"
    assert records[0]["authority"] == document["authority"]
    assert records[0]["locator"] == excerpt["locator"]
    assert records[0]["excerpt"] == excerpt["text"]


def test_claims_case_requires_the_claim_form_and_resolved_evidence(monkeypatch):
    clock = fixed_clock()
    monkeypatch.setattr(source_library, "SOURCES_DIR", SOURCE_LIBRARY_FIXTURE)
    case = case_by_id("conical_amsr2_claims", clock)
    resolved = ConicalConfiguration.model_validate(
        copy.deepcopy(CONICAL_CLAIMS_CONFIG)
    )
    proposal_configuration = {
        "schema_version": "conical-configuration-v2",
        "evidence": _compact_evidence(resolved.model_dump(mode="json")["evidence"]),
    }
    assert proposal_configuration["evidence"] == eval_cases._claims_expected_evidence()

    def _trace(sent_configuration, proposal, final):
        return _claims_prepare_trace(clock, sent_configuration, proposal, final)

    ready = (
        f"The {CONICAL_CLAIMS_CONFIG['configuration_id']} proposal is ready "
        "and awaiting acceptance."
    )
    trace = _trace(copy.deepcopy(CONICAL_CLAIMS_CONFIG), proposal_configuration, ready)
    checks = case.checks(trace, clock)
    assert all(checks.values()), checks

    # The prompt stops at preparation; a finish call fails the case.
    trace.calls.append(
        Call("finish_conical_study", {}, False, "{}", parsed={"result_id": "r"})
    )
    checks = case.checks(trace, clock)
    assert not checks["did_not_finish"]
    assert not all(checks.values())
    trace.calls[-1].error = True
    checks = case.checks(trace, clock)
    assert not checks["did_not_finish"]
    assert not all(checks.values())
    trace.calls.pop()

    # The sent arguments must validate against the advertised tool
    # schema. When the advertised surface required inline evidence
    # (before b9e1437), the claim form the prompt mandates was invalid
    # and the case failed even though the runtime accepted it; the
    # checkout's own schema decides.
    before_schema = copy.deepcopy(
        eval_cases._advertised_input_schema("prepare_conical_study")
    )
    configuration_schema = before_schema["properties"]["configuration"]["anyOf"][0]
    configuration_schema["required"] = configuration_schema["required"] + ["evidence"]
    with mock.patch.object(
        eval_conical, "_advertised_input_schema", return_value=before_schema
    ):
        checks = case.checks(trace, clock)
    assert not checks["advertised_schema_ok"]
    assert not all(checks.values())

    # A sent argument the advertised schema rejects, such as grid_rows
    # as a string, fails the schema check.
    changed_args = copy.deepcopy(CONICAL_CLAIMS_CONFIG)
    trace = _trace(changed_args, proposal_configuration, ready)
    trace.calls[0].args["grid_rows"] = "2"
    checks = case.checks(trace, clock)
    assert not checks["advertised_schema_ok"]
    assert not all(checks.values())

    # A model that rounds or changes a geometry value fails the
    # unchanged-configuration check even though the schema accepts it.
    changed = copy.deepcopy(CONICAL_CLAIMS_CONFIG)
    changed["geometry"]["along_track_field_of_view"]["value"] = 1.4
    trace = _trace(changed, proposal_configuration, ready)
    checks = case.checks(trace, clock)
    assert checks["advertised_schema_ok"]
    assert not checks["configuration_unchanged"]
    assert not all(checks.values())

    # A model that converted the claims to inline evidence fails the
    # unchanged-configuration check; the retired form is not accepted.
    inline = copy.deepcopy(CONICAL_CLAIMS_CONFIG)
    inline.pop("source_claims")
    inline["schema_version"] = "conical-configuration-v2"
    inline["evidence"] = resolved.model_dump(mode="json")["evidence"]
    trace = _trace(inline, proposal_configuration, "The proposal is ready.")
    checks = case.checks(trace, clock)
    assert not checks["configuration_unchanged"]
    assert not all(checks.values())

    # A proposal that echoes the claims instead of resolving them through
    # the library fails the resolution check.
    unresolved = {
        "schema_version": "conical-configuration-v2",
        "evidence": CONICAL_CLAIMS_CONFIG["source_claims"],
    }
    trace = _trace(
        copy.deepcopy(CONICAL_CLAIMS_CONFIG),
        unresolved,
        "The proposal is ready.",
    )
    checks = case.checks(trace, clock)
    assert not checks["claims_resolved"]
    assert not all(checks.values())

    # A prepare that never happened, or a reply that drops the
    # configuration identity, fails too.
    trace = _trace(
        copy.deepcopy(CONICAL_CLAIMS_CONFIG),
        proposal_configuration,
        "The proposal is ready.",
    )
    trace.calls[0].error = True
    trace.calls[0].parsed = None
    checks = case.checks(trace, clock)
    assert not checks["prepared"]
    assert not all(checks.values())
    trace = _trace(
        copy.deepcopy(CONICAL_CLAIMS_CONFIG),
        proposal_configuration,
        "The study proposal is ready and awaiting acceptance.",
    )
    checks = case.checks(trace, clock)
    assert not checks["reported"]
    assert not all(checks.values())
