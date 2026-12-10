"""Eval cases: coverage, conical, pointed, and mixed study conversations."""

from __future__ import annotations

from typing import List

from .common import Call, Case, Clock, Trace
from .conical import (
    CONICAL_CLAIMS_CONFIG,
    CONICAL_CONFIG,
    CONICAL_SHARED_ID,
    CONICAL_SHARED_REVISION,
    SOURCE_LIBRARY_FIXTURE,
    _advertised_input_schema,
    _claims_expected_evidence,
    build_cases as _conical_cases,
)
from .coverage import build_cases as _coverage_cases
from .mixed import _mixed_complete, build_cases as _mixed_cases
from .pointed import build_cases as _pointed_cases

__all__ = [
    "build_cases",
    "Case",
    "Call",
    "Trace",
    "Clock",
    "CONICAL_CLAIMS_CONFIG",
    "CONICAL_CONFIG",
    "CONICAL_SHARED_ID",
    "CONICAL_SHARED_REVISION",
    "SOURCE_LIBRARY_FIXTURE",
    "_advertised_input_schema",
    "_claims_expected_evidence",
    "_mixed_complete",
]


def build_cases(clock: Clock) -> List[Case]:
    return [
        *_coverage_cases(clock),
        *_conical_cases(clock),
        *_pointed_cases(clock),
        *_mixed_cases(clock),
    ]
