"""Contracts for the business-time pet boarding feature assembly entry.

The entry arbitrates feature views by the business moment, enforces per-household
source gates, runs the existing ranking pipeline with lineage-aware field migration,
and returns either recommendable packets or explicit per-host rejections.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from pet_stay_features.pet_feature_ledger.contracts import RankingFeaturePacket
from pet_stay_features.view_version_bridge.contracts import FeatureViewContract

# Top-level entry statuses.
ASSEMBLY_SERVABLE = "SERVABLE"
ASSEMBLY_UNSERVABLE = "UNSERVABLE"

# Machine-readable reason codes surfaced by the assembly entry.
REASON_NO_EFFECTIVE_VIEW = "NO_EFFECTIVE_VIEW"
REASON_MISSING_REQUIRED_SOURCE = "MISSING_REQUIRED_SOURCE_FEATURE"
REASON_VACANCY_OUT_OF_RANGE = "VACANCY_RATE_OUT_OF_RANGE"
REASON_INVALID_SOURCE = "INVALID_SOURCE_FEATURE"
REASON_VIEW_LINEAGE_BROKEN = "VIEW_LINEAGE_BROKEN"

# View arbitration modes.
RESOLVE_WINDOW = "WINDOW_ARBITRATION"
RESOLVE_PINNED = "PINNED"


@dataclass(frozen=True)
class ViewResolution:
    """Result of selecting the governing view at a business moment."""

    business_time_utc: str
    namespace: str
    mode: str
    servable: bool
    view: FeatureViewContract | None
    reason_code: str | None = None
    candidate_windows: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_time_utc": self.business_time_utc,
            "namespace": self.namespace,
            "mode": self.mode,
            "servable": self.servable,
            "reason_code": self.reason_code,
            "view": self.view.to_dict() if self.view is not None else None,
            "candidate_windows": list(self.candidate_windows),
        }


@dataclass(frozen=True)
class HostRejection:
    """A single household rejected before scoring; the rest of the batch is unaffected."""

    host_id: str
    reason_code: str
    message: str
    business_time_utc: str
    missing_fields: tuple[str, ...] = field(default_factory=tuple)
    observed: dict[str, Any] = field(default_factory=dict)
    audit_id: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["missing_fields"] = list(self.missing_fields)
        return payload


@dataclass(frozen=True)
class FeatureAssemblyResult:
    """Batch (or single-host) outcome of the business-time assembly entry."""

    business_time_utc: str
    namespace: str
    status: str
    view_resolution: ViewResolution
    packets: tuple[RankingFeaturePacket, ...]
    rejections: tuple[HostRejection, ...]
    total_entries: int
    padded_skipped: int = 0
    cache_hits: int = 0
    quarantined_count: int = 0
    audit_ids: tuple[str, ...] = field(default_factory=tuple)

    @property
    def servable(self) -> bool:
        """True when a governing view was found and the entry ran."""
        return self.status == ASSEMBLY_SERVABLE

    @property
    def recommendable_packets(self) -> tuple[RankingFeaturePacket, ...]:
        """Packets that passed every serving gate (quarantine/OOD included)."""
        return tuple(packet for packet in self.packets if packet.allow_serving)

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_time_utc": self.business_time_utc,
            "namespace": self.namespace,
            "status": self.status,
            "servable": self.servable,
            "view_resolution": self.view_resolution.to_dict(),
            "packets": [packet.to_dict() for packet in self.packets],
            "rejections": [rejection.to_dict() for rejection in self.rejections],
            "recommendable_count": len(self.recommendable_packets),
            "total_entries": self.total_entries,
            "padded_skipped": self.padded_skipped,
            "cache_hits": self.cache_hits,
            "quarantined_count": self.quarantined_count,
            "audit_ids": list(self.audit_ids),
        }


@dataclass(frozen=True)
class SingleFeatureAssemblyResult:
    """Convenience outcome for one household through the assembly entry."""

    business_time_utc: str
    view_resolution: ViewResolution
    packet: RankingFeaturePacket | None = None
    rejection: HostRejection | None = None
    audit_id: str | None = None

    @property
    def assembled(self) -> bool:
        return self.packet is not None

    @property
    def recommendable(self) -> bool:
        return self.packet is not None and self.packet.allow_serving

    def to_dict(self) -> dict[str, Any]:
        return {
            "business_time_utc": self.business_time_utc,
            "status": ASSEMBLY_SERVABLE if self.view_resolution.servable else ASSEMBLY_UNSERVABLE,
            "view_resolution": self.view_resolution.to_dict(),
            "packet": self.packet.to_dict() if self.packet is not None else None,
            "rejection": self.rejection.to_dict() if self.rejection is not None else None,
            "assembled": self.assembled,
            "recommendable": self.recommendable,
            "audit_id": self.audit_id,
        }


@dataclass(frozen=True)
class AssemblyRequest:
    """Declarative request accepted by :class:`FeatureAssemblyEntry.assemble_request`."""

    business_time_utc: str
    slices: tuple[Any, ...] = ()
    watermark_utc: str | None = None
    target_view_id: str | None = None
    record_wal: bool = True
    record_audit: bool = True

    @classmethod
    def from_mapping(cls, payload: Mapping[str, Any]) -> "AssemblyRequest":
        """Build a request from a JSON-style mapping (supports ``slice``/``slices``)."""
        business_time = str(
            payload.get("business_time_utc")
            or payload.get("business_time")
            or payload.get("as_of_utc")
            or payload.get("as_of")
            or ""
        )
        slices = payload.get("slices")
        if slices is None:
            slices = [payload["slice"]] if "slice" in payload else []
        return cls(
            business_time_utc=business_time,
            slices=tuple(slices),
            watermark_utc=payload.get("watermark_utc") or payload.get("watermark"),
            target_view_id=payload.get("target_view_id"),
            record_wal=bool(payload.get("record_wal", True)),
            record_audit=bool(payload.get("record_audit", True)),
        )
