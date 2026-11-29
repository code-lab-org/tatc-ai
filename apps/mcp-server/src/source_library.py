"""Read reviewed source documents and resolve configuration citations.

A source document is one immutable record of a source at one revision. It
carries the document metadata once and the excerpts taken from it. A
configuration cites an excerpt by document ID, revision, and excerpt ID, and
keeps its own interpretation of what that excerpt supports.

Resolution happens inside the configuration's before-validator, so the rest of
the server continues to consume the existing evidence shape.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    field_validator,
    model_validator,
)

SCHEMA_VERSION = "source-library-v1"
DATA_DIR = Path(__file__).resolve().parents[1] / "data"
SOURCES_DIR = DATA_DIR / "sources"

_REFERENCE = re.compile(
    r"^(?P<document_id>[^@#]+)@(?P<revision>[^@#]+)#(?P<excerpt_id>[^@#]+)$"
)


def parse_reference(reference: str) -> tuple[str, str, str]:
    """Split a claim reference into its document, revision, and excerpt IDs."""
    match = _REFERENCE.fullmatch(reference)
    if match is None:
        raise ValueError(
            "source must be 'document_id@revision#excerpt_id', "
            f"got {reference!r}"
        )
    return (
        match.group("document_id"),
        match.group("revision"),
        match.group("excerpt_id"),
    )


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


def _check_identifier(value: str) -> str:
    if "@" in value or "#" in value:
        raise ValueError("identifiers must not contain '@' or '#'")
    return value


class SourceExcerpt(_StrictModel):
    """One short passage copied from a document, with a locator."""

    excerpt_id: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    text: str = Field(min_length=1)

    @field_validator("excerpt_id")
    @classmethod
    def _check_excerpt_id(cls, value: str) -> str:
        return _check_identifier(value)


class SourceDocument(_StrictModel):
    """One document at one revision, with the excerpts taken from it."""

    schema_version: Literal[SCHEMA_VERSION] = SCHEMA_VERSION
    document_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    authority: str = Field(min_length=1)
    title: str = Field(min_length=1)
    url: str = Field(min_length=1)
    document_revision: str = Field(min_length=1)
    retrieved_at_utc: AwareDatetime
    excerpts: List[SourceExcerpt] = Field(min_length=1)

    @field_validator("document_id", "revision")
    @classmethod
    def _check_document_identifier(cls, value: str) -> str:
        return _check_identifier(value)

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("document url must be an http(s) URL")
        return value

    @model_validator(mode="after")
    def _check_excerpt_ids(self) -> "SourceDocument":
        ids = [item.excerpt_id for item in self.excerpts]
        duplicates = sorted({value for value in ids if ids.count(value) > 1})
        if duplicates:
            raise ValueError(
                f"document {self.document_id!r} revision {self.revision!r} "
                "repeats an excerpt_id: "
                + ", ".join(repr(value) for value in duplicates)
            )
        return self


class SourceClaim(_StrictModel):
    """A configuration's use of one excerpt."""

    evidence_id: str = Field(min_length=1)
    source: str = Field(
        min_length=1,
        description=(
            "Reference to a library excerpt: "
            "'document_id@revision#excerpt_id'."
        ),
    )
    interpretation: str = Field(min_length=1)
    supports: List[str] = Field(default_factory=list)

    @field_validator("source")
    @classmethod
    def _check_reference(cls, value: str) -> str:
        parse_reference(value)
        return value


@dataclass(frozen=True)
class SourceLibrary:
    """Documents keyed by document ID and revision."""

    documents: Dict[tuple[str, str], SourceDocument]

    def resolve(self, claim: SourceClaim) -> Dict[str, Any]:
        document_id, revision, excerpt_id = parse_reference(claim.source)
        key = (document_id, revision)
        document = self.documents.get(key)
        if document is None:
            raise ValueError(
                f"no document revision {key[0]!r}@{key[1]!r} exists in the source library"
            )
        excerpt = next(
            (item for item in document.excerpts if item.excerpt_id == excerpt_id),
            None,
        )
        if excerpt is None:
            raise ValueError(
                f"document {key[0]!r} revision {key[1]!r} has no excerpt "
                f"{excerpt_id!r}"
            )
        return {
            "evidence_id": claim.evidence_id,
            "authority": document.authority,
            "title": document.title,
            "url": document.url,
            "document_revision": document.document_revision,
            "locator": excerpt.locator,
            "excerpt": excerpt.text,
            "retrieved_at_utc": document.retrieved_at_utc,
            "interpretation": claim.interpretation,
            "supports": list(claim.supports),
        }


def load_source_library(root: Path | None = None) -> SourceLibrary:
    """Read every document revision under the source library root."""
    source_root = SOURCES_DIR if root is None else Path(root)
    documents: Dict[tuple[str, str], SourceDocument] = {}
    try:
        source_root.stat()
    except FileNotFoundError:
        return SourceLibrary(documents=documents)
    except OSError as exc:
        raise ValueError(
            f"Cannot read source library root {source_root}: {exc}"
        ) from exc
    try:
        resolved_root = source_root.resolve()
    except (OSError, RuntimeError) as exc:
        raise ValueError(
            f"Cannot resolve source library root {source_root}: {exc}"
        ) from exc
    try:
        paths = sorted(source_root.rglob("*.json"))
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Cannot list source library {source_root}: {exc}") from exc
    for path in paths:
        try:
            resolved_path = path.resolve()
        except (OSError, RuntimeError) as exc:
            raise ValueError(
                f"Cannot resolve source document {path}: {exc}"
            ) from exc
        if not resolved_path.is_relative_to(resolved_root):
            raise ValueError(
                f"Source document {path} resolves outside the source library"
            )
        try:
            text = resolved_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Cannot read source document {path}: {exc}") from exc
        try:
            document = SourceDocument.model_validate_json(text)
        except ValidationError as exc:
            raise ValueError(f"Invalid source document {path}: {exc}") from exc
        key = (document.document_id, document.revision)
        if key in documents:
            raise ValueError(
                "Source library repeats document "
                f"{key[0]!r} revision {key[1]!r}"
            )
        documents[key] = document
    return SourceLibrary(documents=documents)


def resolve_claims(
    data: Any,
    *,
    schema_version: str,
) -> Any:
    """Replace a configuration's source claims with resolved evidence records.

    Inline evidence is retired. Every reviewed or study-specific configuration
    must cite the source library through ``source_claims``.
    """
    if not isinstance(data, Mapping):
        return data
    data = dict(data)
    identifier = data.get("configuration_id") or "<unknown>"
    revision = data.get("revision") or "<unknown>"
    if "evidence" in data:
        raise ValueError(
            f"Configuration {identifier!r} revision {revision!r} carries inline "
            "evidence, which is retired; cite each source with source_claims "
            "using 'document_id@revision#excerpt_id'"
        )
    version = data.get("schema_version")
    if version != schema_version:
        raise ValueError(
            f"Configuration {identifier!r} revision {revision!r} uses "
            f"schema_version {version!r}; only {schema_version!r} is supported. "
            "Cite each source with source_claims using "
            "'document_id@revision#excerpt_id'"
        )
    claims = data.get("source_claims")
    if not isinstance(claims, list) or not claims:
        raise ValueError(
            f"Configuration {identifier!r} revision {revision!r} has no usable "
            "source_claims; cite each source with source_claims using "
            "'document_id@revision#excerpt_id'"
        )
    parsed: List[SourceClaim] = []
    for raw_claim in claims:
        evidence_id = (
            raw_claim.get("evidence_id")
            if isinstance(raw_claim, Mapping)
            else None
        )
        source = (
            raw_claim.get("source") if isinstance(raw_claim, Mapping) else None
        )
        try:
            parsed.append(SourceClaim.model_validate(raw_claim))
        except ValidationError as exc:
            raise ValueError(
                f"Configuration {identifier!r} revision {revision!r} has an "
                f"invalid source claim (evidence_id {evidence_id!r}, "
                f"source {source!r}): {exc}"
            ) from exc
    references = ", ".join(claim.source for claim in parsed)
    try:
        library = load_source_library()
    except ValueError as exc:
        raise ValueError(
            f"Configuration {identifier!r} revision {revision!r} cannot read "
            f"the source library for {references}: {exc}"
        ) from exc
    resolved: List[Dict[str, Any]] = []
    for claim in parsed:
        try:
            resolved.append(library.resolve(claim))
        except ValueError as exc:
            raise ValueError(
                f"Configuration {identifier!r} revision {revision!r} claim "
                f"{claim.evidence_id!r} cannot resolve {claim.source!r}: {exc}"
            ) from exc
    resolved_data = dict(data)
    resolved_data["source_claims"] = parsed
    resolved_data["evidence"] = resolved
    return resolved_data


RESOLVED_CONFIGURATION_CONTEXT = {"resolved_configuration": True}


def require_claim_schema(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Mark ``source_claims`` required in a configuration's JSON schema.

    The field keeps a default so a resolved snapshot without library pointers
    can be revalidated, but the published input schema must require claims.
    """
    required = schema.setdefault("required", [])
    if "source_claims" not in required:
        required.append("source_claims")
    claims = schema.get("properties", {}).get("source_claims")
    if isinstance(claims, dict):
        claims["minItems"] = 1
    return schema
