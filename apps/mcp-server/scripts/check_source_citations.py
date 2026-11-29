"""Report which reviewed configurations cite each source-library document.

A configuration cites an excerpt through ``source_claims``. This check reads
the reviewed registry manifests and configuration files, resolves every claim
against the source library, and reports the configurations and evidence IDs
that depend on each document revision. A dangling claim fails the check; an
uncited document is reported without failing.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.source_library import (  # noqa: E402
    SourceClaim,
    load_source_library,
    parse_reference,
)

SERVER_DIR = Path(__file__).resolve().parents[1]
DEFAULT_DATA_DIR = SERVER_DIR / "data"
DEFAULT_SOURCES_DIR = DEFAULT_DATA_DIR / "sources"
REGISTRY_FILES = (
    "instrument_configuration_registry.json",
    "pointed_instrument_configuration_registry.json",
)


class SourceCitationError(ValueError):
    """A configuration claim does not resolve against the source library."""


def _registry_configurations(data_dir: Path) -> List[Dict[str, Any]]:
    configurations: List[Dict[str, Any]] = []
    for name in REGISTRY_FILES:
        path = data_dir / name
        if not path.exists():
            continue
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for entry in manifest.get("entries", []):
            configuration_path = data_dir / entry["configuration_path"]
            configurations.append(
                json.loads(configuration_path.read_text(encoding="utf-8"))
            )
    return configurations


def check_source_citations(
    data_dir: Path | str = DEFAULT_DATA_DIR,
    sources_dir: Path | str = DEFAULT_SOURCES_DIR,
) -> Dict[str, Any]:
    """Return each library document and the reviewed configurations citing it.

    Raises SourceCitationError when a claim names a document, revision, or
    excerpt that does not exist. Documents with no citations are returned in
    ``uncited_documents`` and do not fail the check.
    """
    library = load_source_library(Path(sources_dir))
    cited: Dict[tuple[str, str], Dict[tuple[str, str], List[str]]] = {}
    for configuration in _registry_configurations(Path(data_dir)):
        identifier = configuration.get("configuration_id") or "<unknown>"
        revision = configuration.get("revision") or "<unknown>"
        for raw_claim in configuration.get("source_claims", []):
            try:
                claim = SourceClaim.model_validate(raw_claim)
                document_id, document_revision, _ = parse_reference(claim.source)
            except ValueError as exc:
                raise SourceCitationError(
                    f"Configuration {identifier!r} revision {revision!r} has an "
                    f"invalid source claim: {exc}"
                ) from exc
            try:
                library.resolve(claim)
            except ValueError as exc:
                raise SourceCitationError(
                    f"Configuration {identifier!r} revision {revision!r} claim "
                    f"{claim.evidence_id!r} cannot resolve {claim.source!r}: {exc}"
                ) from exc
            citations = cited.setdefault((document_id, document_revision), {})
            citations.setdefault((identifier, revision), []).append(
                claim.evidence_id
            )

    documents = []
    uncited = []
    for (document_id, revision), document in sorted(library.documents.items()):
        citations = cited.get((document_id, revision), {})
        row = {
            "document_id": document_id,
            "revision": revision,
            "citations": [
                {
                    "configuration_id": identifier,
                    "revision": configuration_revision,
                    "evidence_ids": evidence_ids,
                }
                for (identifier, configuration_revision), evidence_ids in sorted(
                    citations.items()
                )
            ],
        }
        documents.append(row)
        if not citations:
            uncited.append({"document_id": document_id, "revision": revision})
    return {"documents": documents, "uncited_documents": uncited}


def _print_report(report: Dict[str, Any]) -> None:
    for document in report["documents"]:
        print(f"{document['document_id']}@{document['revision']}")
        for citation in document["citations"]:
            evidence_ids = ", ".join(citation["evidence_ids"])
            print(
                f"  {citation['configuration_id']}@{citation['revision']}: "
                f"{evidence_ids}"
            )
    for document in report["uncited_documents"]:
        print(f"UNCITED {document['document_id']}@{document['revision']}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA_DIR)
    parser.add_argument("--sources-dir", type=Path, default=DEFAULT_SOURCES_DIR)
    args = parser.parse_args(argv)
    try:
        report = check_source_citations(args.data_dir, args.sources_dir)
    except SourceCitationError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
