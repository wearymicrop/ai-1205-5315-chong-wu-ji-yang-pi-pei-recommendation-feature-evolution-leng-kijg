"""Data contracts for ranking feature packets and cross-version replay audit."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class RankingFeaturePacket:
    """Final assembled feature vector packet delivered to pet boarding rankers."""

    ledger_id: str
    host_id: str
    view_id: str
    view_version: int
    schema_digest: str
    config_digest: str
    snapshot_key: str
    cache_hit: bool
    quarantine_status: str
    allow_serving: bool
    is_cold_start: bool
    ood_rejected: bool
    bridged_features: dict[str, float]
    ranking_score_hint: float
    diagnostics: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["diagnostics"] = list(self.diagnostics)
        return payload


@dataclass(frozen=True)
class BatchAssemblyReport:
    """Batch ranking packet assembly summary preserving padding mask counts."""

    packets: tuple[RankingFeaturePacket, ...]
    padded_skipped: int
    cache_hits: int
    quarantined_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "packets": [p.to_dict() for p in self.packets],
            "padded_skipped": self.padded_skipped,
            "cache_hits": self.cache_hits,
            "quarantined_count": self.quarantined_count,
        }


@dataclass(frozen=True)
class LedgerReplayAudit:
    """Replay verification comparing recorded feature packet against current/target view."""

    ledger_id: str
    host_id: str
    recorded_view_id: str
    replayed_view_id: str
    recorded_digest: str
    replayed_digest: str
    digest_match: bool
    feature_max_abs_diff: float
    drift_status: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
