"""Typed, sourced settings for shared and study-specific conical configurations.

The model keeps source meaning separate from the TAT-C mapping: every angle
carries its unit, every geometry parameter is backed by an evidence excerpt,
and source conflicts retain the option that was chosen and why. Registry data
stays separate from generic tool logic, and study-specific settings remain
available without automatic promotion.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from datetime import datetime, timezone
from typing import Any, Dict, List, Literal, Optional, Sequence

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    ValidationInfo,
    field_validator,
    model_validator,
)
from pydantic.json_schema import GetJsonSchemaHandler, JsonSchemaValue, SkipJsonSchema
from pydantic_core import CoreSchema

from .source_library import (
    RESOLVED_CONFIGURATION_CONTEXT,
    SourceClaim,
    require_claim_schema,
    resolve_claims,
)

SCHEMA_VERSION = "conical-configuration-v2"
GeometryParameter = Literal[
    "geometry.cone_angle",
    "geometry.scan_center_azimuth",
    "geometry.scan_half_width",
    "geometry.along_track_field_of_view",
    "geometry.beam_width",
    "geometry.scan_sample_spacing",
]
REQUIRED_GEOMETRY_SUPPORT = (
    "geometry.cone_angle",
    "geometry.scan_center_azimuth",
    "geometry.scan_half_width",
    "geometry.along_track_field_of_view",
    "geometry.velocity_frame",
    "geometry.nadir_reference",
    "geometry.illumination_requirement",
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


class GeometryCheck(_StrictModel):
    """A reported geometry or mission-reference check, with its scope."""

    check_id: str = Field(min_length=1)
    description: str = Field(min_length=1)
    method: str = Field(min_length=1)
    reported_value: Optional[float] = None
    unit: Optional[str] = None
    tolerance: Optional[float] = None
    geometry_parameter: Optional[GeometryParameter] = None
    status: Literal["passed", "limited", "failed"]
    evidence_ids: List[str] = Field(min_length=1)


class ConicalGeometry(_StrictModel):
    """Typed conical scan geometry in degrees and stated reference frames."""

    model_family: str
    cone_angle: Angle
    scan_center_azimuth: Angle
    scan_half_width: Angle
    along_track_field_of_view: Angle
    velocity_frame: Literal["inertial", "earth_fixed"]
    nadir_reference: Literal["geodetic", "geocentric"]
    illumination_requirement: Literal["none", "target_sunlit"]
    illumination_requirement_basis: Optional[
        Literal["source_evidence", "study_assumption"]
    ] = None
    illumination_requirement_note: Optional[str] = None
    beam_width: Optional[Angle] = None
    scan_sample_spacing: Optional[Angle] = None

    @model_validator(mode="after")
    def _check_values(self) -> "ConicalGeometry":
        if self.model_family != "conical":
            raise ValueError(
                "unsupported geometry model family "
                f"{self.model_family!r}; this increment supports only 'conical'"
            )
        if not 0 < self.cone_angle.value < 90:
            raise ValueError("cone_angle must be greater than 0 and less than 90 degrees")
        if not -180 <= self.scan_center_azimuth.value <= 180:
            raise ValueError("scan_center_azimuth must be within [-180, 180] degrees")
        if not 0 < self.scan_half_width.value <= 180:
            raise ValueError("scan_half_width must be greater than 0 and at most 180 degrees")
        if not 0 < self.along_track_field_of_view.value < 180:
            raise ValueError(
                "along_track_field_of_view must be greater than 0 and less than "
                "180 degrees"
            )
        if self.beam_width is not None and not 0 < self.beam_width.value < 90:
            raise ValueError("beam_width must be greater than 0 and less than 90 degrees")
        if self.scan_sample_spacing is not None and not (
            0 < self.scan_sample_spacing.value <= 180
        ):
            raise ValueError("scan_sample_spacing must be greater than 0 and at most 180 degrees")
        return self


class ConicalConfiguration(_StrictModel):
    """One complete, sourced conical configuration."""

    schema_version: Literal[SCHEMA_VERSION]
    configuration_id: str = Field(min_length=1)
    revision: str = Field(min_length=1)
    instrument: str = Field(min_length=1)
    spacecraft: SpacecraftIdentity
    operating_mode: str = Field(min_length=1)
    channel: ChannelIdentity
    applicability: ApplicabilityInterval
    additional_applicability: List[ApplicabilityInterval] = Field(
        default_factory=list,
        max_length=12,
        description=(
            "Additional established UTC validity intervals for the same "
            "configuration revision. Keep disjoint intervals as separate "
            "records instead of filling the gaps between them."
        ),
    )
    geometry: ConicalGeometry
    evidence: SkipJsonSchema[List[SourceEvidence]] = Field(default_factory=list)
    source_claims: List[SourceClaim] = Field(
        default_factory=list,
        exclude=True,
        description=(
            "Sourced claims for this configuration. Each source is "
            "'document_id@revision#excerpt_id' in the shared source library."
        ),
    )
    source_revision: SourceRevision
    interpretation: Interpretation
    approximation_status: Literal["supported", "approximate", "limited"]
    approximations: List[Approximation] = Field(default_factory=list)
    source_conflicts: List[SourceConflict] = Field(default_factory=list)
    geometry_checks: List[GeometryCheck] = Field(default_factory=list)

    @classmethod
    def __get_pydantic_json_schema__(
        cls, core_schema: CoreSchema, handler: GetJsonSchemaHandler
    ) -> JsonSchemaValue:
        return require_claim_schema(handler(core_schema))

    @model_validator(mode="before")
    @classmethod
    def _resolve_claims(cls, data: Any, info: ValidationInfo) -> Any:
        if (info.context or {}).get("resolved_configuration"):
            return data
        return resolve_claims(data, schema_version=SCHEMA_VERSION)

    @model_validator(mode="before")
    @classmethod
    def _reject_lists(cls, data: Any) -> Any:
        if isinstance(data, (list, tuple)):
            raise ValueError(
                "exactly one conical configuration is supported in this "
                "increment; multi-instrument and multi-configuration studies "
                "are not yet supported"
            )
        return data

    @model_validator(mode="after")
    def _check_references(self) -> "ConicalConfiguration":
        if not self.evidence:
            raise ValueError("configuration requires resolved source_claims")
        evidence_ids = [item.evidence_id for item in self.evidence]
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("evidence contains duplicate evidence_id values")
        known = set(evidence_ids)

        referenced: List[str] = list(self.applicability.evidence_ids)
        for interval in self.additional_applicability:
            referenced += list(interval.evidence_ids)
        referenced += list(self.source_revision.evidence_ids)
        for collection in (
            self.approximations,
            self.geometry_checks,
        ):
            for item in collection:
                referenced += list(item.evidence_ids)
        for conflict in self.source_conflicts:
            for option in conflict.options:
                referenced += list(option.evidence_ids)
        missing = sorted(set(referenced) - known)
        if missing:
            raise ValueError(
                "configuration references unknown evidence_id values: "
                + ", ".join(missing)
            )

        supported: set[str] = set()
        for item in self.evidence:
            supported.update(item.supports)
        required_support = set(REQUIRED_GEOMETRY_SUPPORT)
        if (
            self.geometry.illumination_requirement == "target_sunlit"
            and self.geometry.illumination_requirement_basis == "study_assumption"
        ):
            required_support.discard("geometry.illumination_requirement")
        missing_support = sorted(required_support - supported)
        if self.geometry.beam_width is not None:
            missing_support += (
                ["geometry.beam_width"]
                if "geometry.beam_width" not in supported
                else []
            )
        if self.geometry.scan_sample_spacing is not None:
            missing_support += (
                ["geometry.scan_sample_spacing"]
                if "geometry.scan_sample_spacing" not in supported
                else []
            )
        if missing_support:
            raise ValueError(
                "missing source evidence for: " + ", ".join(missing_support)
            )

        intervals = [
            (self.applicability.start_utc, self.applicability.end_utc_exclusive),
            *(
                (interval.start_utc, interval.end_utc_exclusive)
                for interval in self.additional_applicability
            ),
        ]
        ordered = sorted(intervals, key=lambda row: _utc(row[0]))
        for previous, current in zip(ordered, ordered[1:]):
            if _utc(current[0]) < _utc(previous[1]):
                raise ValueError(
                    "applicability intervals must not overlap; keep disjoint "
                    "intervals as separate records instead of filling or "
                    "duplicating established time"
                )

        _illumination_warning(
            self.geometry.illumination_requirement,
            self.geometry.illumination_requirement_basis,
            self.geometry.illumination_requirement_note,
            source_supported=(
                "geometry.illumination_requirement" in supported
            ),
        )

        if self.approximations and self.approximation_status == "supported":
            raise ValueError(
                "a configuration with declared approximations must use "
                "approximation_status 'approximate' or 'limited', not 'supported'"
            )
        if self.approximation_status == "approximate" and not self.approximations:
            raise ValueError(
                "approximation_status 'approximate' requires at least one "
                "documented approximation"
            )
        if self.interpretation.selected_mode != self.operating_mode:
            raise ValueError(
                "interpretation.selected_mode must match operating_mode "
                f"({self.interpretation.selected_mode!r} != {self.operating_mode!r})"
            )
        if not self.geometry_checks:
            raise ValueError(
                "at least one reported geometry check is required; a citation "
                "or interpretation alone does not establish a mapping check"
            )
        if any(check.status == "failed" for check in self.geometry_checks):
            raise ValueError(
                "a reported geometry check failed; the configuration cannot be "
                "accepted for calculation"
            )

        geometry_values = {
            "geometry.cone_angle": self.geometry.cone_angle,
            "geometry.scan_center_azimuth": self.geometry.scan_center_azimuth,
            "geometry.scan_half_width": self.geometry.scan_half_width,
            "geometry.along_track_field_of_view": (
                self.geometry.along_track_field_of_view
            ),
            "geometry.beam_width": self.geometry.beam_width,
            "geometry.scan_sample_spacing": self.geometry.scan_sample_spacing,
        }
        for check in self.geometry_checks:
            if check.geometry_parameter is None:
                continue
            angle = geometry_values[check.geometry_parameter]
            if angle is None:
                raise ValueError(
                    f"geometry check {check.check_id!r} binds to "
                    f"{check.geometry_parameter!r}, which is not present in this "
                    "configuration"
                )
            reported_unit = _ANGLE_UNITS.get((check.unit or "").strip().lower())
            if check.reported_value is None or reported_unit != angle.unit:
                raise ValueError(
                    f"geometry check {check.check_id!r} must report a value in "
                    f"{angle.unit!r} for {check.geometry_parameter!r}"
                )
            tolerance = (
                check.tolerance if check.tolerance is not None else 1e-6
            )
            if not math.isclose(
                check.reported_value,
                angle.value,
                rel_tol=0,
                abs_tol=tolerance,
            ):
                raise ValueError(
                    f"geometry check {check.check_id!r} reports "
                    f"{check.reported_value} {check.unit} for "
                    f"{check.geometry_parameter!r}, but the configuration uses "
                    f"{angle.value} {angle.unit}"
                )

        for conflict in self.source_conflicts:
            choice = conflict.chosen
            if choice.incidence_angle_deg is not None and choice.cone_angle_deg is None:
                raise ValueError(
                    f"source conflict {conflict.conflict_id!r} selects a ground "
                    "incidence angle without an explicit sourced cone_angle_deg "
                    "mapping; incidence and cone angles are not interchangeable"
                )
            if choice.incidence_angle_deg is not None and not any(
                item.evidence_id in choice.evidence_ids
                and "geometry.cone_angle" in item.supports
                for item in self.evidence
            ):
                raise ValueError(
                    f"source conflict {conflict.conflict_id!r} must link its "
                    "cone mapping to evidence supporting geometry.cone_angle"
                )
            checks = (
                ("cone_angle_deg", self.geometry.cone_angle.value),
                ("scan_center_azimuth_deg", self.geometry.scan_center_azimuth.value),
                ("scan_half_width_deg", self.geometry.scan_half_width.value),
                (
                    "along_track_field_of_view_deg",
                    self.geometry.along_track_field_of_view.value,
                ),
            )
            for field, actual in checks:
                expected = getattr(choice, field)
                if expected is not None and not math.isclose(
                    float(expected), float(actual), rel_tol=0, abs_tol=1e-6
                ):
                    raise ValueError(
                        f"source conflict {conflict.conflict_id!r} chose "
                        f"{choice.option_id!r} with {field}={expected}, but the "
                        f"geometry uses {actual}; do not combine values from "
                        "different options"
                    )
            if (
                choice.velocity_frame is not None
                and choice.velocity_frame != self.geometry.velocity_frame
            ):
                raise ValueError(
                    f"source conflict {conflict.conflict_id!r} chose velocity "
                    f"frame {choice.velocity_frame!r}, but the geometry uses "
                    f"{self.geometry.velocity_frame!r}"
                )
        return self

    def warnings(self) -> List[str]:
        """Return warnings that must stay with proposals and fetch responses."""
        warnings = [
            "Modeled viewing epochs are not confirmation of an actual "
            "instrument acquisition or usable data product.",
            "Events are sampled at grid-cell centers; an observed cell does not "
            "mean every point in the cell or region was viewed.",
            "The established applicability interval ends at "
            f"{iso_utc(self.applicability.end_utc_exclusive)}; dates after that "
            "are not established for this configuration.",
        ]
        for item in self.approximations:
            warnings.append(f"Approximation {item.approximation_id}: {item.description}")
        illumination_warning = _illumination_warning(
            self.geometry.illumination_requirement,
            self.geometry.illumination_requirement_basis,
            self.geometry.illumination_requirement_note,
            source_supported=any(
                "geometry.illumination_requirement" in item.supports
                for item in self.evidence
            ),
        )
        if illumination_warning:
            warnings.append(illumination_warning)
        for conflict in self.source_conflicts:
            warnings.append(
                f"Source conflict {conflict.conflict_id} resolved to "
                f"{conflict.chosen_option_id}: {conflict.rationale}"
            )
        return [warning for warning in warnings if warning]

    def portable(self) -> Dict[str, Any]:
        """Return the normalized JSON-safe configuration."""
        return self.model_dump(mode="json")

def source_choices_from_snapshot(snapshot: Dict[str, Any]) -> List[Dict[str, str]]:
    """Return the chosen source options in a stored configuration snapshot."""
    return [
        {
            "conflict_id": conflict["conflict_id"],
            "chosen_option_id": str(conflict["chosen_option_id"]),
            "rationale": str(conflict["rationale"]),
        }
        for conflict in snapshot.get("source_conflicts", [])
    ]


def configuration_from_snapshot(snapshot: Dict[str, Any]) -> ConicalConfiguration:
    """Rebuild a configuration from a stored resolved snapshot.

    The snapshot adds TAT-C-derived fields that are not part of the configuration
    input; drop those before revalidation.
    """
    data = {
        key: value
        for key, value in snapshot.items()
        if key not in ("tatc_mapping", "software")
    }
    return ConicalConfiguration.model_validate(
        data, context=RESOLVED_CONFIGURATION_CONTEXT
    )
