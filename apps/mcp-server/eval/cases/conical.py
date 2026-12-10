"""Conical study eval cases."""

from __future__ import annotations

import copy
import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Tuple

from .common import Case, Clock, Trace, _contains, successful_finish


def _load_study_config():
    # Keep the identity and check derivation consistent with
    # tests/helpers/conical_fixtures.py; the eval sends the claim form directly.
    configuration = json.loads(
        (
            Path(__file__).resolve().parents[2]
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
# src.instruments.source_library.SOURCES_DIR here for the run.
SOURCE_LIBRARY_FIXTURE = (
    Path(__file__).resolve().parents[2] / "eval" / "fixtures" / "source_library"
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


def build_cases(clock: Clock) -> List[Case]:
    d0 = clock.fmt(clock.d0)
    return [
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
    ]
