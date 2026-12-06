"""Data contracts for real-time kennel occupancy slices and Welford statistics."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class KennelSlice:
    """Single kennel boarding host telemetry snapshot with optional batch padding flag."""

    host_id: str
    city_code: str
    cage_tier: str
    breed_group: str
    vacant_cages: int
    total_cages: int
    response_sec: float
    temp_c: float
    humidity_pct: float
    stay_count: int
    booked_count: int
    ping_ts: str
    is_pad: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WelfordStats:
    """Running single-pass Welford mean/M2 statistics for a single feature dimension."""

    feature_name: str
    count: int
    mean: float
    m2: float
    variance: float
    std: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class NormalizedSlice:
    """Validated and standardized host feature payload preserving batch invariance."""

    host_id: str
    city_code: str
    cage_tier: str
    breed_group: str
    vacancy_rate: float
    raw_booking_rate: float
    response_sec: float
    temp_c: float
    humidity_pct: float
    stay_count: int
    booked_count: int
    ping_ts: str
    z_features: dict[str, float]
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["diagnostics"] = list(self.diagnostics)
        return payload


@dataclass(frozen=True)
class TelemetrySliceBatch:
    """Batch normalization outcome excluding padded rows from active statistics."""

    active_slices: tuple[NormalizedSlice, ...]
    padded_count: int
    welford_stats: dict[str, WelfordStats]
    diagnostics: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_slices": [item.to_dict() for item in self.active_slices],
            "padded_count": self.padded_count,
            "welford_stats": {k: v.to_dict() for k, v in self.welford_stats.items()},
            "diagnostics": list(self.diagnostics),
        }
