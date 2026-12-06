"""Contracts for deterministic snapshot cache keys and DAG lineage validation."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


@dataclass(frozen=True)
class SnapshotKeySpec:
    """Composite hash specification binding code, view, schema, encoder, and policy digests."""

    code_version: str
    view_id: str
    view_version: int
    schema_digest: str
    encoder_digest: str
    policy_digest: str
    config_digest: str
    snapshot_key: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CacheLookupResult:
    """Snapshot cache probe result with explicit cache hit/eviction metadata."""

    cache_hit: bool
    spec: SnapshotKeySpec
    payload: dict[str, Any] | None = None
    evicted_stale_count: int = 0
    reason: str = "CACHE_MISS"

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hit": self.cache_hit,
            "spec": self.spec.to_dict(),
            "payload": self.payload,
            "evicted_stale_count": self.evicted_stale_count,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class LineageValidationResult:
    """DAG cycle verification outcome over feature computation stage dependencies."""

    acyclic: bool
    topological_order: tuple[str, ...] = field(default_factory=tuple)
    cycle_path: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "acyclic": self.acyclic,
            "topological_order": list(self.topological_order),
            "cycle_path": list(self.cycle_path),
        }
