"""Service facade for config-bound feature snapshot caching and stale eviction."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from pet_stay_features.core.kennel_wal import KennelWalStore, PetStayPolicy
from pet_stay_features.snapshot_key_cache.contracts import (
    CacheLookupResult,
    LineageValidationResult,
    SnapshotKeySpec,
)
from pet_stay_features.snapshot_key_cache.digest_cache import (
    assert_acyclic_lineage,
    build_snapshot_key_spec,
    validate_feature_dag,
)
from pet_stay_features.view_version_bridge.service import ViewVersionBridgeService


class SnapshotKeyCacheService:
    """Stores and invalidates ranking feature snapshots keyed by active view & config digests."""

    def __init__(
        self,
        wal: KennelWalStore,
        bridge_service: ViewVersionBridgeService,
        policy: PetStayPolicy | None = None,
    ) -> None:
        self.wal = wal
        self.bridge_service = bridge_service
        self.policy = policy or PetStayPolicy()

    def verify_dag(self, dependencies: Mapping[str, Sequence[str]], raise_on_cycle: bool = True) -> LineageValidationResult:
        """Check feature computation DAG for directed cycles."""
        if raise_on_cycle:
            return assert_acyclic_lineage(dependencies)
        return validate_feature_dag(dependencies)

    def build_key(
        self,
        host_id: str,
        encoder_digest: str,
        input_payload: Mapping[str, Any],
        view_id: str | None = None,
    ) -> SnapshotKeySpec:
        """Construct SnapshotKeySpec bound to active (or specified) view version and policy."""
        if view_id is not None:
            views = {v.view_id: v for v in self.bridge_service.list_views()}
            view = views[view_id]
        else:
            view = self.bridge_service.get_active_view()
        return build_snapshot_key_spec(
            code_version=self.policy.code_version,
            view_id=view.view_id,
            view_version=view.version_num,
            schema_digest=view.schema_digest,
            encoder_digest=encoder_digest,
            policy_digest=self.policy.policy_digest(),
            host_id=host_id,
            input_payload=input_payload,
        )

    def lookup(
        self,
        host_id: str,
        encoder_digest: str,
        input_payload: Mapping[str, Any],
        view_id: str | None = None,
    ) -> CacheLookupResult:
        """Look up snapshot by full config-bound key; evict stale snapshots from old configs."""
        spec = self.build_key(
            host_id=host_id,
            encoder_digest=encoder_digest,
            input_payload=input_payload,
            view_id=view_id,
        )
        evicted = self.wal.invalidate_snapshots_for_other_digests(spec.config_digest)
        cached = self.wal.get_snapshot(spec.snapshot_key)
        if cached is not None:
            return CacheLookupResult(
                cache_hit=True,
                spec=spec,
                payload=json.loads(str(cached["payload_json"])),
                evicted_stale_count=evicted,
                reason="CACHE_HIT",
            )
        reason = "STALE_SNAPSHOT_EVICTED" if evicted > 0 else "CACHE_MISS"
        return CacheLookupResult(
            cache_hit=False,
            spec=spec,
            payload=None,
            evicted_stale_count=evicted,
            reason=reason,
        )

    def store(self, spec: SnapshotKeySpec, host_id: str, payload: Mapping[str, Any]) -> None:
        """Persist computed ranking packet payload under config-bound snapshot_key."""
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.wal.put_snapshot(
            cache_key=spec.snapshot_key,
            view_id=spec.view_id,
            host_id=host_id,
            config_digest=spec.config_digest,
            payload_json=json.dumps(dict(payload), ensure_ascii=False, sort_keys=True),
            created_at=now_iso,
        )
