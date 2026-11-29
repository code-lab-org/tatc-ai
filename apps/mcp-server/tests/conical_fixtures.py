"""Shared reviewed AMSR2 configuration and derived study-specific fixture."""

import json
from pathlib import Path

from src.conical_config import ConicalConfiguration

SHARED_CONFIG_PATH = (
    Path(__file__).resolve().parents[1]
    / "data"
    / "configurations"
    / "amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json"
)


def load_shared_config():
    configuration = json.loads(SHARED_CONFIG_PATH.read_text())
    if "source_claims" not in configuration:
        return configuration
    resolved = ConicalConfiguration.model_validate(configuration)
    inline = {}
    for key, value in configuration.items():
        if key == "source_claims":
            inline["evidence"] = [
                evidence.model_dump(mode="json") for evidence in resolved.evidence
            ]
        else:
            inline[key] = value
    inline["schema_version"] = resolved.schema_version
    return inline


def load_study_config():
    # Eval uses the same derivation in eval/cases.py without importing test code.
    configuration = load_shared_config()
    configuration["configuration_id"] = "amsr2-gcom-w1-conical-product-sector-study"
    configuration["revision"] = "2026-10-27.1-study"
    for check in configuration["geometry_checks"]:
        check.pop("geometry_parameter", None)
    return configuration
