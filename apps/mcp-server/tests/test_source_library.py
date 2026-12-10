"""Source library resolution and its failure modes."""

import asyncio
import copy
import json
from pathlib import Path
from types import MappingProxyType

import jsonschema
import pytest
from fastmcp import Client

from src import configuration_registry, server as server_module, source_library
from src.conical_config import SCHEMA_VERSION as CONICAL_SCHEMA_VERSION
from src.conical_config import ConicalConfiguration, SourceEvidence
from src.conical_study import _load_configuration, _resolve_mixed_configuration
from src.pointed_config import SCHEMA_VERSION as POINTED_SCHEMA_VERSION
from src.pointed_config import PointedConfiguration
from src.source_library import load_source_library

DATA = Path(__file__).resolve().parents[1] / "data"
CONFIGURATIONS = DATA / "configurations"
AMSR2 = CONFIGURATIONS / "amsr2-gcom-w1-conical-product-sector-2026-10-27.1.json"
SENTINEL = CONFIGURATIONS / "sentinel-1c-c-sar-iw-fixed-view-2026-10-30.1.json"


def _synthetic_conical():
    """A small inline-evidence record independent of the reviewed files."""
    return {
        "schema_version": "conical-configuration-v1",
        "configuration_id": "synthetic-conical-inline",
        "revision": "fixture-1",
        "instrument": "AMSR2",
        "spacecraft": {
            "name": "GCOM-W1",
            "aliases": [],
            "norad_id": 38337,
            "orbit_provider": "celestrak",
            "orbit_provider_identifier": "GCOM-W1",
        },
        "operating_mode": "conical_scan_product_sector",
        "channel": {"name": "S1", "center_frequency_ghz": 10.65},
        "applicability": {
            "start_utc": "2012-08-10T00:00:00Z",
            "end_utc_exclusive": "2026-10-27T00:00:00Z",
            "evidence_ids": ["synthetic-scan", "synthetic-operations"],
            "basis": "Synthetic record for inline-versus-claims tests.",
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
        "evidence": [
            {
                "evidence_id": "synthetic-scan",
                "authority": "Synthetic test source",
                "title": "Synthetic conical scan",
                "url": "https://example.invalid/synthetic-scan",
                "document_revision": "fixture-1",
                "locator": "scan geometry",
                "excerpt": "The synthetic record supplies the conical scan geometry.",
                "retrieved_at_utc": "2026-10-27T00:00:00Z",
                "interpretation": "Synthetic geometry evidence for claim tests.",
                "supports": [
                    "geometry.cone_angle",
                    "geometry.scan_center_azimuth",
                    "geometry.scan_half_width",
                    "geometry.along_track_field_of_view",
                    "geometry.velocity_frame",
                    "geometry.nadir_reference",
                    "geometry.illumination_requirement",
                ],
            },
            {
                "evidence_id": "synthetic-operations",
                "authority": "Synthetic test source",
                "title": "Synthetic operations window",
                "url": "https://example.invalid/synthetic-operations",
                "document_revision": "fixture-1",
                "locator": "operations window",
                "excerpt": "The synthetic record supplies the applicability window.",
                "retrieved_at_utc": "2026-10-27T00:00:00Z",
                "interpretation": "Synthetic applicability evidence for claim tests.",
                "supports": ["applicability.start", "applicability.end"],
            },
        ],
        "source_revision": {
            "revision_id": "synthetic-fixture-1",
            "checked_at_utc": "2026-10-27T00:00:00Z",
            "authority": "Synthetic test source",
            "summary": "Synthetic record for inline-versus-claims tests.",
            "evidence_ids": ["synthetic-scan", "synthetic-operations"],
        },
        "interpretation": {
            "summary": "Synthetic conical record used only by source-library tests.",
            "selected_mode": "conical_scan_product_sector",
            "limitations": ["Synthetic fixture values are not a source review."],
        },
        "approximation_status": "supported",
        "geometry_checks": [
            {
                "check_id": "synthetic-cone-angle",
                "description": "Synthetic cone-angle check.",
                "method": "Synthetic fixture.",
                "reported_value": 47.564,
                "unit": "degree",
                "tolerance": 0.1,
                "geometry_parameter": "geometry.cone_angle",
                "status": "passed",
                "evidence_ids": ["synthetic-scan"],
            }
        ],
    }


def _synthetic_pointed():
    """A pointed inline-evidence record with synthetic sources.

    Geometry follows the reviewed Sentinel-1C values, but every source text is
    replaced so inline-versus-claims tests do not depend on the reviewed
    library documents.
    """
    record = PointedConfiguration.model_validate_json(
        SENTINEL.read_text(encoding="utf-8")
    ).portable()
    record["configuration_id"] = "synthetic-pointed-inline"
    record["revision"] = "fixture-1"
    record["evidence"] = [
        {
            "evidence_id": item["evidence_id"],
            "authority": "Synthetic test source",
            "title": f"Synthetic pointed source {index}",
            "url": f"https://example.invalid/synthetic-pointed-{index}",
            "document_revision": "fixture-1",
            "locator": f"synthetic locator {index}",
            "excerpt": f"The synthetic record supplies pointed evidence {index}.",
            "retrieved_at_utc": "2026-10-30T00:00:00Z",
            "interpretation": f"Synthetic interpretation {index} for claim tests.",
            "supports": item["supports"],
        }
        for index, item in enumerate(record["evidence"], start=1)
    ]
    return record


def _group_key(item):
    return (
        item["authority"],
        item["title"],
        item["url"],
        item["document_revision"],
        item["retrieved_at_utc"],
    )


def _write_library(evidence, root, prefix="doc"):
    """Split a record's evidence into documents plus claims, keeping order."""
    document_ids = {}
    for item in evidence:
        document_ids.setdefault(
            _group_key(item), f"{prefix}-{len(document_ids) + 1}"
        )

    excerpts = {key: [] for key in document_ids}
    claims = []
    for item in evidence:
        key = _group_key(item)
        excerpt_id = f"ex-{len(excerpts[key]) + 1:02d}"
        excerpts[key].append(
            {
                "excerpt_id": excerpt_id,
                "locator": item["locator"],
                "text": item["excerpt"],
            }
        )
        claims.append(
            {
                "evidence_id": item["evidence_id"],
                "source": f"{document_ids[key]}@rev-1#{excerpt_id}",
                "interpretation": item["interpretation"],
                "supports": item["supports"],
            }
        )

    for index, (key, items) in enumerate(excerpts.items(), start=1):
        authority, title, url, document_revision, retrieved_at = key
        document = {
            "schema_version": source_library.SCHEMA_VERSION,
            "document_id": f"{prefix}-{index}",
            "revision": "rev-1",
            "authority": authority,
            "title": title,
            "url": url,
            "document_revision": document_revision,
            "retrieved_at_utc": retrieved_at,
            "excerpts": items,
        }
        (Path(root) / f"{prefix}-{index}.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
    return claims


def _claims_record(raw, root, schema_version, prefix="doc"):
    raw = copy.deepcopy(raw)
    expected = copy.deepcopy(raw)
    raw["source_claims"] = _write_library(raw.pop("evidence"), root, prefix)
    raw["schema_version"] = schema_version
    return raw, expected


def _call(name, arguments):
    async def run():
        async with Client(server_module.mcp) as client:
            return await client.call_tool(name, arguments, raise_on_error=False)

    result = asyncio.run(run())
    text = "\n".join(getattr(part, "text", "") for part in result.content)
    payload = None
    if not result.is_error:
        try:
            payload = json.loads(text)
        except ValueError:
            payload = None
    return result.is_error, text, payload


@pytest.mark.parametrize(
    "record,model,schema_version",
    [
        (_synthetic_conical(), ConicalConfiguration, CONICAL_SCHEMA_VERSION),
        (_synthetic_pointed(), PointedConfiguration, POINTED_SCHEMA_VERSION),
    ],
)
def test_claims_resolve_to_the_same_evidence(
    record, model, schema_version, tmp_path, monkeypatch
):
    raw, inline = _claims_record(record, tmp_path, schema_version)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    expected = [
        SourceEvidence.model_validate(item) for item in inline["evidence"]
    ]

    resolved = model.model_validate(raw)

    assert resolved.evidence == expected
    assert resolved.schema_version == schema_version
    assert "source_claims" not in resolved.model_dump(mode="json")


def test_inline_evidence_is_rejected_even_with_claims(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["evidence"] = _synthetic_conical()["evidence"]

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert raw["revision"] in message
    assert "inline evidence, which is retired" in message
    assert "document_id@revision#excerpt_id" in message


def test_schema_version_requires_claims():
    raw = _synthetic_conical()
    raw["schema_version"] = CONICAL_SCHEMA_VERSION
    raw.pop("evidence")

    with pytest.raises(ValueError, match="no usable source_claims"):
        ConicalConfiguration.model_validate(raw)


def test_v1_schema_version_is_rejected(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["schema_version"] = "conical-configuration-v1"

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert raw["revision"] in message
    assert "only 'conical-configuration-v2' is supported" in message
    assert "document_id@revision#excerpt_id" in message


def test_missing_document_revision_names_the_claim(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["source_claims"][0]["source"] = "missing@rev-1#ex-01"

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert raw["revision"] in message
    assert raw["source_claims"][0]["evidence_id"] in message
    assert raw["source_claims"][0]["source"] in message
    assert "missing@rev-1" in message


def test_missing_excerpt_names_the_reference(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["source_claims"][0]["source"] = "doc-1@rev-1#ex-99"

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert raw["revision"] in message
    assert raw["source_claims"][0]["evidence_id"] in message
    assert raw["source_claims"][0]["source"] in message
    assert "ex-99" in message


def test_malformed_reference_is_rejected(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["source_claims"][0]["source"] = "doc-1#ex-01"

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert raw["revision"] in message
    assert raw["source_claims"][0]["evidence_id"] in message
    assert "doc-1#ex-01" in message
    assert "document_id@revision#excerpt_id" in message


def test_duplicate_excerpt_id_is_rejected(tmp_path):
    document = {
        "schema_version": source_library.SCHEMA_VERSION,
        "document_id": "doc-1",
        "revision": "rev-1",
        "authority": "Test",
        "title": "Test source",
        "url": "https://example.invalid/source",
        "document_revision": "rev-1",
        "retrieved_at_utc": "2026-10-27T00:00:00Z",
        "excerpts": [
            {"excerpt_id": "ex-01", "locator": "a", "text": "first"},
            {"excerpt_id": "ex-01", "locator": "b", "text": "second"},
        ],
    }
    (tmp_path / "doc-1.json").write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError) as error:
        load_source_library(tmp_path)

    message = str(error.value)
    assert "repeats an excerpt_id" in message
    assert "ex-01" in message


def test_duplicate_document_revision_across_files_is_rejected(tmp_path):
    document = {
        "schema_version": source_library.SCHEMA_VERSION,
        "document_id": "doc-1",
        "revision": "rev-1",
        "authority": "Test",
        "title": "Test source",
        "url": "https://example.invalid/source",
        "document_revision": "rev-1",
        "retrieved_at_utc": "2026-10-27T00:00:00Z",
        "excerpts": [{"excerpt_id": "ex-01", "locator": "a", "text": "first"}],
    }
    for name in ("one.json", "two.json"):
        (tmp_path / name).write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="repeats document"):
        load_source_library(tmp_path)


def test_library_file_outside_the_root_is_rejected(tmp_path):
    outside = tmp_path / "outside.md"
    outside.write_text("not json", encoding="utf-8")
    root = tmp_path / "sources"
    root.mkdir()
    (root / "link.json").symlink_to(outside)

    with pytest.raises(ValueError, match="resolves outside the source library"):
        load_source_library(root)


def test_malformed_library_file_names_the_record(tmp_path, monkeypatch):
    (tmp_path / "bad.json").write_text("{", encoding="utf-8")
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)

    with pytest.raises(ValueError) as error:
        ConicalConfiguration.model_validate(raw)

    message = str(error.value)
    assert raw["configuration_id"] in message
    assert "cannot read the source library" in message
    assert raw["source_claims"][0]["source"] in message


def test_explicit_null_claims_with_inline_evidence_is_rejected():
    raw = _synthetic_conical()
    raw["source_claims"] = None

    with pytest.raises(ValueError, match="inline evidence, which is retired"):
        ConicalConfiguration.model_validate(raw)


def test_library_root_symlink_loop_is_reported(tmp_path):
    root = tmp_path / "loop"
    root.symlink_to(root)

    with pytest.raises(ValueError, match="source library root"):
        load_source_library(root)


def test_mapping_input_is_normalized(tmp_path, monkeypatch):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    raw["evidence"] = copy.deepcopy(_synthetic_conical()["evidence"])

    with pytest.raises(ValueError, match="inline evidence, which is retired"):
        ConicalConfiguration.model_validate(MappingProxyType(raw))


def test_symlink_loop_is_reported_as_a_library_error(tmp_path):
    (tmp_path / "a.json").symlink_to(tmp_path / "b.json")
    (tmp_path / "b.json").symlink_to(tmp_path / "a.json")

    with pytest.raises(ValueError, match="Cannot (resolve|read) source document"):
        load_source_library(tmp_path)


def test_identifiers_reject_reference_separators(tmp_path):
    document = {
        "schema_version": source_library.SCHEMA_VERSION,
        "document_id": "doc@1",
        "revision": "rev-1",
        "authority": "Test",
        "title": "Test source",
        "url": "https://example.invalid/source",
        "document_revision": "rev-1",
        "retrieved_at_utc": "2026-10-27T00:00:00Z",
        "excerpts": [{"excerpt_id": "ex-01", "locator": "a", "text": "first"}],
    }
    (tmp_path / "doc.json").write_text(json.dumps(document), encoding="utf-8")

    with pytest.raises(ValueError, match="must not contain"):
        load_source_library(tmp_path)


def test_study_specific_configuration_accepts_claims(tmp_path, monkeypatch):
    raw, inline = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    expected = [
        SourceEvidence.model_validate(item) for item in inline["evidence"]
    ]

    configuration = _load_configuration(raw, "conical")

    assert configuration.evidence == expected


def test_prepare_conical_study_accepts_claims_at_the_tool_boundary(
    tmp_path, monkeypatch
):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)

    error, text, _ = _call(
        "prepare_conical_study",
        {
            "draft_id": "missing-draft",
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": raw,
        },
    )

    assert error
    assert "source_claims" not in text
    assert "draft" in text.lower()


def test_prepare_pointed_study_accepts_claims_at_the_tool_boundary(
    tmp_path, monkeypatch
):
    raw, _ = _claims_record(_synthetic_pointed(), tmp_path, POINTED_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)

    error, text, _ = _call(
        "prepare_pointed_study",
        {
            "draft_id": "missing-draft",
            "grid_rows": 2,
            "grid_columns": 2,
            "configuration": raw,
        },
    )

    assert error
    assert "source_claims" not in text
    assert "draft" in text.lower()


@pytest.mark.parametrize(
    "record,model,schema_version",
    [
        (_synthetic_conical(), ConicalConfiguration, CONICAL_SCHEMA_VERSION),
        (_synthetic_pointed(), PointedConfiguration, POINTED_SCHEMA_VERSION),
    ],
)
def test_advertised_schema_accepts_only_claims(
    record, model, schema_version, tmp_path, monkeypatch
):
    raw, inline = _claims_record(record, tmp_path, schema_version)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    schema = model.model_json_schema()

    assert "evidence" not in schema["properties"]
    assert "source_claims" in schema["properties"]
    jsonschema.validate(raw, schema)
    with pytest.raises(jsonschema.ValidationError):
        jsonschema.validate(inline, schema)


def test_mixed_dispatch_accepts_the_claim_form(tmp_path, monkeypatch):
    raw, inline = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)
    expected = [
        SourceEvidence.model_validate(item) for item in inline["evidence"]
    ]

    configuration, selection, direction = _resolve_mixed_configuration(
        {"configuration": raw}
    )

    assert configuration.evidence == expected
    assert selection is None
    assert direction is None


def test_prepare_mixed_study_accepts_claims_at_the_tool_boundary(
    tmp_path, monkeypatch
):
    raw, _ = _claims_record(_synthetic_conical(), tmp_path, CONICAL_SCHEMA_VERSION)
    monkeypatch.setattr(source_library, "SOURCES_DIR", tmp_path)

    error, text, _ = _call(
        "prepare_mixed_study",
        {
            "draft_id": "missing-draft",
            "grid_rows": 2,
            "grid_columns": 2,
            "configurations": [{"configuration": raw}],
        },
    )

    assert error
    assert "Unsupported mixed configuration schema_version" not in text
    assert "source_claims" not in text


def _registry_tree(root, configuration, manifest):
    (root / "configurations").mkdir(parents=True)
    (root / "configurations" / "amsr2.json").write_text(
        json.dumps(configuration), encoding="utf-8"
    )
    (root / "instrument_configuration_registry.json").write_text(
        json.dumps(manifest), encoding="utf-8"
    )
    (root / "pointed_instrument_configuration_registry.json").write_text(
        json.dumps(
            {
                "schema_version": "pointed-instrument-configuration-registry-v1",
                "entries": [],
            }
        ),
        encoding="utf-8",
    )


def _lookup(monkeypatch, data_dir, sources, configuration_id):
    monkeypatch.setattr(source_library, "SOURCES_DIR", sources)
    monkeypatch.setattr(configuration_registry, "DATA_DIR", data_dir)
    monkeypatch.setattr(
        configuration_registry,
        "REGISTRY_PATH",
        data_dir / "instrument_configuration_registry.json",
    )
    monkeypatch.setattr(
        configuration_registry,
        "POINTED_REGISTRY_PATH",
        data_dir / "pointed_instrument_configuration_registry.json",
    )
    configuration_registry.clear_refresh_state()
    error, text, payload = _call(
        "lookup_instrument_configurations",
        {"configuration_id": configuration_id},
    )
    configuration_registry.clear_refresh_state()
    assert not error, text
    return payload["candidates"][0]


def test_lookup_keeps_the_full_response_for_a_claims_record(tmp_path, monkeypatch):
    claims = json.loads(AMSR2.read_text(encoding="utf-8"))
    resolved = ConicalConfiguration.model_validate(claims)
    manifest = json.loads(
        (DATA / "instrument_configuration_registry.json").read_text(encoding="utf-8")
    )
    manifest["entries"][0]["configuration_path"] = "configurations/amsr2.json"

    claims_dir = tmp_path / "claims"
    _registry_tree(claims_dir, claims, manifest)

    candidate = _lookup(
        monkeypatch,
        claims_dir,
        DATA / "sources",
        claims["configuration_id"],
    )

    assert candidate["evidence"] == [
        item.model_dump(mode="json") for item in resolved.evidence
    ]
    assert candidate["configuration_id"] == claims["configuration_id"]
    assert candidate["revision"] == claims["revision"]
    assert candidate["registry_status"] == "reviewed_shared"


def test_reviewed_records_resolve_their_source_evidence():
    raw_conical = json.loads(AMSR2.read_text(encoding="utf-8"))
    raw_pointed = json.loads(SENTINEL.read_text(encoding="utf-8"))
    first = ConicalConfiguration.model_validate(raw_conical)
    second = PointedConfiguration.model_validate(raw_pointed)

    assert raw_conical["schema_version"] == CONICAL_SCHEMA_VERSION
    assert "evidence" not in raw_conical
    assert len(raw_conical["source_claims"]) == 11
    assert len(first.evidence) == 11
    assert first.evidence[0].title == "Conical Scanner Validation: AMSR2"
    assert raw_pointed["schema_version"] == POINTED_SCHEMA_VERSION
    assert "evidence" not in raw_pointed
    assert len(raw_pointed["source_claims"]) == 4
    assert len(second.evidence) == 4
    assert second.evidence[0].title == "Side-Looking SAR Validation: Sentinel-1C"
    assert second.evidence[1].title == "Sentinel-1 Product Definition"
