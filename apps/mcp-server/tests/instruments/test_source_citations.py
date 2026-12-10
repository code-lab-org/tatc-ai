"""The maintainer citation check: dangling references fail, uncited is reported."""

import importlib.util
import json
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[2]
    / "scripts"
    / "check_source_citations.py"
)
SPEC = importlib.util.spec_from_file_location("check_source_citations", SCRIPT)
checker = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(checker)

DATA = Path(__file__).resolve().parents[2] / "data"


def _document(document_id, revision="rev-1", excerpt_id="ex-01"):
    return {
        "schema_version": "source-library-v1",
        "document_id": document_id,
        "revision": revision,
        "authority": "Test authority",
        "title": f"Test document {document_id}",
        "url": f"https://example.invalid/{document_id}",
        "document_revision": "test-1",
        "retrieved_at_utc": "2026-10-27T00:00:00Z",
        "excerpts": [
            {"excerpt_id": excerpt_id, "locator": "test", "text": "Test text."}
        ],
    }


def _configuration(configuration_id="test-config", source="doc-1@rev-1#ex-01"):
    return {
        "schema_version": "conical-configuration-v2",
        "configuration_id": configuration_id,
        "revision": "fixture-1",
        "source_claims": [
            {
                "evidence_id": "test-evidence",
                "source": source,
                "interpretation": "Test interpretation.",
                "supports": ["geometry.cone_angle"],
            }
        ],
    }


def _write_tree(tmp_path, documents, configurations):
    data = tmp_path / "data"
    sources = tmp_path / "sources"
    (data / "configurations").mkdir(parents=True)
    sources.mkdir()
    for index, document in enumerate(documents):
        (sources / f"doc-{index}.json").write_text(
            json.dumps(document), encoding="utf-8"
        )
    entries = []
    for index, configuration in enumerate(configurations):
        name = f"configuration-{index}.json"
        (data / "configurations" / name).write_text(
            json.dumps(configuration), encoding="utf-8"
        )
        entries.append(
            {
                "instrument_type": (
                    "pointed"
                    if configuration.get("schema_version", "").startswith("pointed-")
                    else "conical"
                ),
                "configuration_path": f"configurations/{name}",
                "registry_status": "reviewed_shared",
                "source_change_checks": [],
            }
        )
    (data / "instrument_configuration_registry.json").write_text(
        json.dumps(
            {
                "schema_version": "instrument-configuration-registry-v2",
                "entries": entries,
            }
        ),
        encoding="utf-8",
    )
    return data, sources


def test_reviewed_registry_lists_every_document_with_citations():
    report = checker.check_source_citations(DATA, DATA / "sources")

    documents = {
        (row["document_id"], row["revision"]): row
        for row in report["documents"]
    }
    expected_documents = {
        (doc["document_id"], doc["revision"])
        for path in sorted((DATA / "sources").glob("*.json"))
        for doc in [json.loads(path.read_text(encoding="utf-8"))]
    }
    assert expected_documents
    assert set(documents) == expected_documents
    assert report["uncited_documents"] == []
    validation = documents[("tatc-amsr2-validation", "3.6.0")]
    assert validation["citations"] == [
        {
            "configuration_id": "amsr2-gcom-w1-conical-product-sector",
            "revision": "2026-10-27.1",
            "evidence_ids": [
                "tatc-amsr2-validation",
                "tatc-amsr2-nadir-reference",
                "tatc-amsr2-along-track-view",
                "tatc-amsr2-geometry-check",
                "tatc-amsr2-observations",
                "tatc-amsr2-orbit-residual",
                "tatc-amsr2-channel-geometry",
            ],
        }
    ]
    pointed = documents[("tatc-s1c-iw-validation", "3.6.0")]
    assert pointed["citations"] == [
        {
            "configuration_id": "sentinel-1c-c-sar-iw-fixed-view",
            "revision": "2026-10-30.1",
            "evidence_ids": ["tatc-s1c-iw-validation"],
        }
    ]


@pytest.mark.parametrize(
    ("source", "message"),
    [
        ("missing@rev-1#ex-01", "no document revision"),
        ("doc-1@rev-1#missing", "has no excerpt"),
    ],
)
def test_dangling_claim_fails_and_names_the_reference(tmp_path, source, message):
    data, sources = _write_tree(
        tmp_path, [_document("doc-1")], [_configuration(source=source)]
    )

    with pytest.raises(checker.SourceCitationError) as error:
        checker.check_source_citations(data, sources)

    text = str(error.value)
    assert "test-config" in text
    assert "fixture-1" in text
    assert source in text
    assert message in text


def test_uncited_document_is_reported_without_failing(tmp_path, capsys):
    data, sources = _write_tree(
        tmp_path,
        [_document("doc-1"), _document("doc-2")],
        [_configuration()],
    )

    report = checker.check_source_citations(data, sources)

    assert [row["document_id"] for row in report["uncited_documents"]] == ["doc-2"]
    cited = next(
        row for row in report["documents"] if row["document_id"] == "doc-1"
    )
    assert cited["citations"][0]["configuration_id"] == "test-config"

    assert checker.main(["--data-dir", str(data), "--sources-dir", str(sources)]) == 0
    output = capsys.readouterr()
    assert "UNCITED doc-2@rev-1" in output.out
    assert "test-config@fixture-1: test-evidence" in output.out


def test_registered_inline_configuration_fails(tmp_path):
    inline = _configuration()
    inline.pop("source_claims")
    inline["evidence"] = [
        {
            "evidence_id": "test-evidence",
            "authority": "Test authority",
            "title": "Test document",
            "url": "https://example.invalid/doc-1",
            "document_revision": "test-1",
            "locator": "test",
            "excerpt": "Test text.",
            "retrieved_at_utc": "2026-10-27T00:00:00Z",
            "interpretation": "Test interpretation.",
            "supports": ["geometry.cone_angle"],
        }
    ]
    data, sources = _write_tree(tmp_path, [_document("doc-1")], [inline])

    with pytest.raises(checker.SourceCitationError) as error:
        checker.check_source_citations(data, sources)

    text = str(error.value)
    assert "test-config" in text
    assert "fixture-1" in text
    assert "inline evidence" in text
    assert "source_claims" in text


def test_missing_data_dir_fails(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()

    with pytest.raises(checker.SourceCitationError, match="No registry manifest"):
        checker.check_source_citations(tmp_path / "missing", sources)


def test_missing_registry_manifest_fails(tmp_path):
    data, sources = _write_tree(tmp_path, [_document("doc-1")], [_configuration()])
    (data / "instrument_configuration_registry.json").unlink()

    with pytest.raises(checker.SourceCitationError, match="No registry manifest"):
        checker.check_source_citations(data, sources)


def test_study_specific_configuration_is_checked(tmp_path):
    data, sources = _write_tree(tmp_path, [_document("doc-1")], [])
    study = tmp_path / "study.json"
    study.write_text(
        json.dumps(_configuration(source="missing@rev-1#ex-01")),
        encoding="utf-8",
    )

    with pytest.raises(checker.SourceCitationError) as error:
        checker.check_source_citations(data, sources, [study])

    assert "test-config" in str(error.value)
    assert "missing@rev-1#ex-01" in str(error.value)


def test_explicit_configuration_without_a_registry(tmp_path):
    sources = tmp_path / "sources"
    sources.mkdir()
    (sources / "doc-1.json").write_text(
        json.dumps(_document("doc-1")), encoding="utf-8"
    )
    study = tmp_path / "study.json"
    study.write_text(json.dumps(_configuration()), encoding="utf-8")

    report = checker.check_source_citations(
        tmp_path / "missing-data", sources, [study]
    )

    assert report["documents"][0]["document_id"] == "doc-1"
    assert report["documents"][0]["citations"][0]["configuration_id"] == (
        "test-config"
    )
    assert report["uncited_documents"] == []


def test_cli_exit_status_is_nonzero_for_a_dangling_claim(tmp_path, capsys):
    data, sources = _write_tree(
        tmp_path,
        [_document("doc-1")],
        [_configuration(source="missing@rev-1#ex-01")],
    )

    status = checker.main(["--data-dir", str(data), "--sources-dir", str(sources)])

    assert status == 1
    output = capsys.readouterr()
    assert "FAILED:" in output.err
    assert "missing@rev-1#ex-01" in output.err

def test_registry_manifest_requires_v2_schema(tmp_path):
    data, sources = _write_tree(tmp_path, [_document("doc-1")], [_configuration()])
    manifest = data / "instrument_configuration_registry.json"
    manifest.write_text(
        manifest.read_text(encoding="utf-8").replace(
            "instrument-configuration-registry-v2",
            "instrument-configuration-registry-v1",
        ),
        encoding="utf-8",
    )

    with pytest.raises(checker.SourceCitationError, match="Unsupported registry schema_version"):
        checker.check_source_citations(data, sources)
