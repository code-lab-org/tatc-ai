"""Report which reviewed configurations cite each source-library document.

A configuration cites an excerpt through ``source_claims``. This check reads
the reviewed registry manifests and any explicitly named study-specific
configuration files, validates each record with the same claim-form resolver
the server uses, and reports the configurations and evidence IDs that depend
on each document revision. A dangling claim fails the check; an uncited
document is reported without failing.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.instruments import source_library  # noqa: E402
from src.instruments.conical_config import SCHEMA_VERSION as CONICAL_SCHEMA_VERSION  # noqa: E402
from src.instruments.pointed_config import SCHEMA_VERSION as POINTED_SCHEMA_VERSION  # noqa: E402
from src.instruments.source_library import (  # noqa: E402
    SourceClaim,
    load_source_library,
    parse_reference,
    resolve_claims,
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


def _registry_configuration_paths(
    data_dir: Path, *, allow_absent: bool = False
) -> tuple[List[Path], int]:
    """Return configuration files named by both registry manifests.

    Both manifests are required whenever either one is present. A tree with
    neither manifest is allowed only when the caller supplies explicit
    study-specific configuration paths.
    """
    paths: List[Path] = []
    present: List[str] = []
    missing: List[str] = []
    for name in REGISTRY_FILES:
        if (data_dir / name).exists():
            present.append(name)
        else:
            missing.append(name)
    if missing:
        if allow_absent and not present:
            return paths, 0
        if not present:
            raise SourceCitationError(
                f"No registry manifest found under {data_dir}; pass --data-dir or "
                "name study-specific files with --configuration"
            )
        raise SourceCitationError(
            f"Missing registry manifest {missing[0]!r} under {data_dir}; the "
            "citation check reads both registry manifests"
        )
    for name in present:
        manifest = json.loads((data_dir / name).read_text(encoding="utf-8"))
        for entry in manifest.get("entries", []):
            paths.append(data_dir / entry["configuration_path"])
    return paths, len(present)


def _supported_version(
    configuration: Dict[str, Any], identifier: str, revision: str
) -> str:
    """Return the claim-form version that matches a record's family."""
    version = configuration.get("schema_version")
    if isinstance(version, str) and version.startswith("conical-configuration-"):
        return CONICAL_SCHEMA_VERSION
    if isinstance(version, str) and version.startswith("pointed-configuration-"):
        return POINTED_SCHEMA_VERSION
    raise SourceCitationError(
        f"Configuration {identifier!r} revision {revision!r} has unsupported "
        f"schema_version {version!r}; cite each source with source_claims "
        "using 'document_id@revision#excerpt_id'"
    )


def _validate_configuration(
    configuration: Dict[str, Any],
) -> List[SourceClaim]:
    """Validate one record through the shared claim-form resolver."""
    identifier = configuration.get("configuration_id") or "<unknown>"
    revision = configuration.get("revision") or "<unknown>"
    supported = _supported_version(configuration, identifier, revision)
    try:
        resolved = resolve_claims(configuration, schema_version=supported)
    except ValueError as exc:
        raise SourceCitationError(str(exc)) from exc
    return list(resolved["source_claims"])


def check_source_citations(
    data_dir: Path | str = DEFAULT_DATA_DIR,
    sources_dir: Path | str = DEFAULT_SOURCES_DIR,
    configuration_paths: Sequence[Path | str] = (),
) -> Dict[str, Any]:
    """Return each library document and the configurations citing it.

    Reads every registry-recorded configuration plus the explicitly named
    files. Raises SourceCitationError when a record is not claim-form or a
    claim names a document, revision, or excerpt that does not exist.
    Documents with no citations are returned in ``uncited_documents`` and do
    not fail the check.
    """
    data_root = Path(data_dir)
    source_root = Path(sources_dir)
    paths, _ = _registry_configuration_paths(
        data_root, allow_absent=bool(configuration_paths)
    )
    paths.extend(Path(path) for path in configuration_paths)

    previous_sources_dir = source_library.SOURCES_DIR
    source_library.SOURCES_DIR = source_root
    try:
        library = load_source_library(source_root)
        cited: Dict[tuple[str, str], Dict[tuple[str, str], List[str]]] = {}
        for path in paths:
            try:
                configuration = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise SourceCitationError(
                    f"Cannot read configuration {path}: {exc}"
                ) from exc
            if not isinstance(configuration, dict):
                raise SourceCitationError(
                    f"Configuration {path} must be a JSON object"
                )
            identifier = configuration.get("configuration_id") or "<unknown>"
            revision = configuration.get("revision") or "<unknown>"
            for claim in _validate_configuration(configuration):
                document_id, document_revision, _ = parse_reference(claim.source)
                try:
                    library.resolve(claim)
                except ValueError as exc:
                    raise SourceCitationError(
                        f"Configuration {identifier!r} revision {revision!r} "
                        f"claim {claim.evidence_id!r} cannot resolve "
                        f"{claim.source!r}: {exc}"
                    ) from exc
                citations = cited.setdefault(
                    (document_id, document_revision), {}
                )
                citations.setdefault((identifier, revision), []).append(
                    claim.evidence_id
                )
    finally:
        source_library.SOURCES_DIR = previous_sources_dir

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
    parser.add_argument(
        "--configuration",
        type=Path,
        action="append",
        default=[],
        help=(
            "Study-specific configuration file to check in addition to the "
            "registry. Repeat for more than one file."
        ),
    )
    args = parser.parse_args(argv)
    try:
        report = check_source_citations(
            args.data_dir, args.sources_dir, args.configuration
        )
    except SourceCitationError as exc:
        print(f"FAILED: {exc}", file=sys.stderr)
        return 1
    _print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
