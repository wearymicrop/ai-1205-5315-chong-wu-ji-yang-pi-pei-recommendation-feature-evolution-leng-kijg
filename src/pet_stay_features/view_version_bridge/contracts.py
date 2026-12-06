"""Contracts for feature view evolution, half-open UTC intervals, and field bridges."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class FeatureBridgeMapping:
    """Deterministic transformation mapping a legacy view field into a target view field."""

    source_field: str
    target_field: str
    scale: float = 1.0
    offset: float = 0.0
    default_value: float = 0.0
    required: bool = True

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class FeatureViewContract:
    """Versioned online feature view specification with half-open UTC validity bounds."""

    view_id: str
    namespace: str
    version_num: int
    status: str
    lock_version: int
    effective_from: str
    effective_until: str
    feature_fields: tuple[str, ...]
    bridges: tuple[FeatureBridgeMapping, ...]
    schema_digest: str
    parent_view_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["feature_fields"] = list(self.feature_fields)
        payload["bridges"] = [b.to_dict() for b in self.bridges]
        return payload


@dataclass(frozen=True)
class WindowOverlapDiagnostic:
    """Diagnostic payload when two feature views share an overlapping half-open interval."""

    candidate_view_id: str
    conflicting_view_id: str
    overlap_start: str
    overlap_end: str
    reason_code: str = "VIEW_WINDOW_OVERLAP"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ViewPromotionReceipt:
    """Audit receipt returned upon optimistic lock view promotion."""

    view_id: str
    namespace: str
    previous_status: str
    new_status: str
    lock_version_before: int
    lock_version_after: int
    schema_digest: str
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class BridgeApplicationReport:
    """Outcome of bridging a host feature dictionary onto a target view contract."""

    target_view_id: str
    target_version: int
    schema_digest: str
    bridged_features: dict[str, float]
    applied_rules: tuple[str, ...] = field(default_factory=tuple)
    missing_fields_filled: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["applied_rules"] = list(self.applied_rules)
        payload["missing_fields_filled"] = list(self.missing_fields_filled)
        return payload


@dataclass(frozen=True)
class ChainBridgeReport:
    """Outcome of walking the full view lineage and applying each stage affine transform in order.

    Duck-types ``BridgeApplicationReport`` so the packet assembler can consume it directly,
    while additionally carrying the traversed lineage path and per-stage transform trace
    required for replay and migration auditing.
    """

    target_view_id: str
    target_version: int
    schema_digest: str
    bridged_features: dict[str, float]
    applied_rules: tuple[str, ...] = field(default_factory=tuple)
    missing_fields_filled: tuple[str, ...] = field(default_factory=tuple)
    lineage_path: tuple[str, ...] = field(default_factory=tuple)
    stage_trace: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["applied_rules"] = list(self.applied_rules)
        payload["missing_fields_filled"] = list(self.missing_fields_filled)
        payload["lineage_path"] = list(self.lineage_path)
        payload["stage_trace"] = list(self.stage_trace)
        return payload
