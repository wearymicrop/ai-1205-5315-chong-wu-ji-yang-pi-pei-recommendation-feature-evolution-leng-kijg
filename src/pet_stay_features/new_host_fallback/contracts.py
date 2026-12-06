"""Data contracts for cold-start hierarchical shrinkage and calibrated OOD rejection."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class HierarchicalPriorTable:
    """City x cage-tier hierarchical empirical priors for cold-start boarding hosts."""

    city_tier_priors: dict[str, float]
    city_priors: dict[str, float]
    default_prior: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class ColdStartFallbackResult:
    """Cold-start blended prior, temperature-calibrated confidence, and OOD verdict."""

    host_id: str
    is_cold_start: bool
    credibility_weight: float
    hierarchical_prior: float
    shrunk_booking_rate: float
    calibrated_confidence: float
    free_energy: float
    ood_rejected: bool
    fallback_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["fallback_reasons"] = list(self.fallback_reasons)
        return payload
