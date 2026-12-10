"""Shared evidence-backed configuration types for conical and pointed instruments."""

from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, List, Literal, Optional

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

_ANGLE_UNITS = {
    "deg": "degree",
    "degree": "degree",
    "degrees": "degree",
    "°": "degree",
}


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("time must include a UTC offset")
    return value.astimezone(timezone.utc)

def iso_utc(value: datetime) -> str:
    """Return an ISO-8601 UTC string with a Z suffix."""
    return _utc(value).isoformat().replace("+00:00", "Z")

def _illumination_warning(
    requirement: str,
    basis: Optional[str],
    note: Optional[str],
    *,
    source_supported: bool,
) -> Optional[str]:
    """Validate a target-sunlit setting and describe its accepted basis."""
    if requirement != "target_sunlit":
        return None
    if basis is None:
        raise ValueError(
            "target_sunlit requires illumination_requirement_basis set to "
            "source_evidence or study_assumption"
        )
    if basis == "source_evidence" and not source_supported:
        raise ValueError(
            "a source-based target_sunlit setting requires evidence for "
            "geometry.illumination_requirement"
        )
    if basis == "study_assumption":
        if source_supported:
            raise ValueError(
                "a study assumption cannot be source-supported for "
                "geometry.illumination_requirement"
            )
        if not (note or "").strip():
            raise ValueError(
                "a study-assumption target_sunlit setting requires an "
                "illumination_requirement_note"
            )
        return (
            "A study-specific target-sunlit filter is applied as an explicit "
            "assumption, not a source-established scientific requirement: "
            f"{note}"
        )
    return (
        "TAT-C applies the source-backed target-sunlit requirement "
        "recorded in this configuration."
    )

class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False, str_strip_whitespace=True)

class Angle(_StrictModel):
    """A finite angle with an explicit unit."""

    value: float
    unit: str

    @field_validator("unit")
    @classmethod
    def _check_unit(cls, value: str) -> str:
        normalized = _ANGLE_UNITS.get(value.strip().lower())
        if normalized is None:
            raise ValueError(
                "angle unit must be degrees (accepted: degree, degrees, deg, °), "
                f"got {value!r}"
            )
        return normalized

    @field_validator("value", mode="before")
    @classmethod
    def _reject_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("angle value must be a number, not a boolean")
        return value

    @field_validator("value")
    @classmethod
    def _check_finite(cls, value: float) -> float:
        if not math.isfinite(value):
            raise ValueError("angle value must be finite")
        return value

class SpacecraftIdentity(_StrictModel):
    """Spacecraft identity and its orbit-provider lookup."""

    name: str = Field(min_length=1)
    aliases: List[str] = Field(default_factory=list)
    norad_id: int = Field(gt=0)
    orbit_provider: Literal["celestrak"] = "celestrak"
    orbit_provider_identifier: str = Field(min_length=1)

class ChannelIdentity(_StrictModel):
    """Channel or band whose geometry the configuration describes."""

    name: str = Field(min_length=1)
    center_frequency_ghz: float = Field(gt=0)

    @field_validator("center_frequency_ghz", mode="before")
    @classmethod
    def _reject_bool(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("center_frequency_ghz must be a number, not a boolean")
        return value
    polarization: Optional[str] = None
    notes: Optional[str] = None

class ApplicabilityInterval(_StrictModel):
    """Established UTC interval in which the configuration applies."""

    start_utc: AwareDatetime
    end_utc_exclusive: AwareDatetime
    evidence_ids: List[str] = Field(min_length=1)
    basis: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_order(self) -> "ApplicabilityInterval":
        if _utc(self.start_utc) >= _utc(self.end_utc_exclusive):
            raise ValueError("applicability start_utc must precede end_utc_exclusive")
        return self

class SourceEvidence(_StrictModel):
    """A sourced excerpt that may support fields or remain as background."""

    evidence_id: str = Field(min_length=1)
    authority: str = Field(min_length=1)
    title: str = Field(min_length=1)
    url: str = Field(min_length=1)
    document_revision: str = Field(min_length=1)
    locator: str = Field(min_length=1)
    excerpt: str = Field(min_length=1)
    retrieved_at_utc: AwareDatetime
    interpretation: str = Field(min_length=1)
    supports: List[str] = Field(
        default_factory=list,
        description="Fields directly supported by this excerpt; empty retains context only.",
    )

    @field_validator("url")
    @classmethod
    def _check_url(cls, value: str) -> str:
        if not value.startswith(("https://", "http://")):
            raise ValueError("evidence url must be an http(s) URL")
        return value

class SourceRevision(_StrictModel):
    """Revision of the source set checked for this configuration."""

    revision_id: str = Field(min_length=1)
    checked_at_utc: AwareDatetime
    authority: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    evidence_ids: List[str] = Field(min_length=1)

class Interpretation(_StrictModel):
    """The assistant's reading of the sources and its stated limits."""

    summary: str = Field(min_length=1)
    selected_mode: str = Field(min_length=1)
    limitations: List[str] = Field(min_length=1)

class Approximation(_StrictModel):
    """A declared simplification that remains attached to the result."""

    approximation_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    affected_parameters: List[str] = Field(min_length=1)
    impact: str = Field(min_length=1)
    evidence_ids: List[str] = Field(min_length=1)

class ConflictOption(_StrictModel):
    """One documented option in a source conflict.

    Optional numeric fields let the server check that the selected option is
    the one the geometry actually uses, rather than a label pasted beside
    another sector's widths.
    """

    option_id: str = Field(min_length=1)
    summary: str = Field(min_length=1)
    evidence_ids: List[str] = Field(min_length=1)
    cone_angle_deg: Optional[float] = None
    scan_center_azimuth_deg: Optional[float] = None
    scan_half_width_deg: Optional[float] = None
    along_track_field_of_view_deg: Optional[float] = None
    velocity_frame: Optional[Literal["inertial", "earth_fixed"]] = None
    incidence_angle_deg: Optional[float] = None
    swath_width_km: Optional[float] = None

class SourceConflict(_StrictModel):
    """A source disagreement and the researcher's selected option."""

    conflict_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    options: List[ConflictOption] = Field(min_length=2)
    chosen_option_id: Optional[str] = None
    rationale: Optional[str] = None

    @model_validator(mode="after")
    def _check_choice(self) -> "SourceConflict":
        ids = [option.option_id for option in self.options]
        if len(ids) != len(set(ids)):
            raise ValueError(f"source conflict {self.conflict_id!r} repeats an option_id")
        if self.chosen_option_id is None:
            raise ValueError(
                f"source conflict {self.conflict_id!r} is unresolved; record "
                "chosen_option_id and rationale before calculation"
            )
        if self.chosen_option_id not in ids:
            raise ValueError(
                f"source conflict {self.conflict_id!r} chooses unknown option "
                f"{self.chosen_option_id!r}"
            )
        if self.rationale is None or not self.rationale.strip():
            raise ValueError(
                f"source conflict {self.conflict_id!r} needs a rationale for its choice"
            )
        return self

    @property
    def chosen(self) -> ConflictOption:
        return next(
            option for option in self.options if option.option_id == self.chosen_option_id
        )
