"""Data contracts for late watermark quarantine, sensor plausibility, and OOD host isolation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class SensorBoundRule:
    """Physical plausibility limits for boarding kennel telemetry sensors."""

    metric_name: str
    min_value: float
    max_value: float
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class QuarantineDecision:
    """Per-host quarantine evaluation result with distance, lag, and reason codes."""

    host_id: str
    status: str
    allow_serving: bool
    lag_seconds: float
    effective_lag_limit_sec: int
    mahalanobis_distance: float
    sensor_violations: tuple[str, ...] = field(default_factory=tuple)
    reason_codes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["sensor_violations"] = list(self.sensor_violations)
        payload["reason_codes"] = list(self.reason_codes)
        return payload


@dataclass(frozen=True)
class QuarantineSummary:
    """Batch-level summary of accepted and quarantined boarding hosts."""

    decisions: tuple[QuarantineDecision, ...]
    healthy_count: int
    quarantined_count: int
    empty_bucket_count: int
    late_count: int
    ood_count: int
    max_mahalanobis: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "decisions": [d.to_dict() for d in self.decisions],
            "healthy_count": self.healthy_count,
            "quarantined_count": self.quarantined_count,
            "empty_bucket_count": self.empty_bucket_count,
            "late_count": self.late_count,
            "ood_count": self.ood_count,
            "max_mahalanobis": self.max_mahalanobis,
        }
