"""Service facade for feature view registration, CAS promotion, and cross-generation bridging."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Mapping, Sequence

from pet_stay_features.core.kennel_wal import KennelWalStore, PetStayError, parse_utc_timestamp
from pet_stay_features.view_version_bridge.bridge_registry import (
    apply_feature_bridges,
    apply_lineage_bridges,
    check_half_open_overlap,
    compute_schema_digest,
    detect_lineage_cycle,
    row_to_view_contract,
    select_view_at_business_time,
)
from pet_stay_features.view_version_bridge.contracts import (
    BridgeApplicationReport,
    ChainBridgeReport,
    FeatureBridgeMapping,
    FeatureViewContract,
    ViewPromotionReceipt,
    WindowOverlapDiagnostic,
)

DEFAULT_V1_FIELDS: tuple[str, ...] = (
    "vacancy_rate",
    "response_sec_z",
    "temp_c_z",
    "humidity_pct_z",
    "breed_oof_score",
    "host_prior_rate",
)


class ViewVersionBridgeService:
    """Manages feature view lifecycle, half-open UTC intervals, and schema migration bridges."""

    def __init__(self, wal: KennelWalStore, namespace: str = "kennel_ranker") -> None:
        self.wal = wal
        self.namespace = namespace

    def ensure_seed_view(self) -> FeatureViewContract:
        """Seed v1 active feature view if the namespace is empty."""
        active = self.wal.get_active_view(self.namespace)
        if active is not None:
            return row_to_view_contract(active)
        existing = self.wal.list_views(self.namespace)
        if existing:
            return row_to_view_contract(existing[-1])
        seed = self.register_view(
            view_id="fv-kennel-v1",
            version_num=1,
            effective_from="2026-01-01T00:00:00Z",
            effective_until="2027-01-01T00:00:00Z",
            feature_fields=DEFAULT_V1_FIELDS,
            bridges=(),
            parent_view_id=None,
        )
        self.promote_view(seed.view_id, seed.lock_version, "Initial seed activation")
        return self.get_active_view()

    def list_views(self, namespace: str | None = None) -> list[FeatureViewContract]:
        """Return all registered feature views in the namespace."""
        ns = namespace or self.namespace
        return [row_to_view_contract(r) for r in self.wal.list_views(ns)]

    def get_active_view(self, namespace: str | None = None) -> FeatureViewContract:
        """Return the active FeatureViewContract or raise VIEW_NOT_ACTIVE."""
        ns = namespace or self.namespace
        row = self.wal.get_active_view(ns)
        if row is None:
            raise PetStayError("VIEW_NOT_ACTIVE", f"No ACTIVE feature view in namespace {ns}", {"namespace": ns})
        return row_to_view_contract(row)

    def inspect_window_overlaps(
        self,
        candidate_view_id: str,
        effective_from: str,
        effective_until: str,
        namespace: str | None = None,
    ) -> list[WindowOverlapDiagnostic]:
        """Check whether [effective_from, effective_until) overlaps existing views in namespace."""
        existing = self.list_views(namespace or self.namespace)
        return check_half_open_overlap(candidate_view_id, effective_from, effective_until, existing)

    def register_view(
        self,
        view_id: str,
        version_num: int,
        effective_from: str,
        effective_until: str,
        feature_fields: Sequence[str],
        bridges: Sequence[FeatureBridgeMapping] = (),
        parent_view_id: str | None = None,
        namespace: str | None = None,
        allow_window_overlap: bool = False,
    ) -> FeatureViewContract:
        """Register a new STAGED feature view after checking half-open windows and lineage DAG."""
        ns = namespace or self.namespace
        existing = self.list_views(ns)
        overlaps = check_half_open_overlap(view_id, effective_from, effective_until, existing)
        if overlaps and not allow_window_overlap:
            raise PetStayError(
                "VIEW_WINDOW_OVERLAP",
                f"Half-open window [{effective_from}, {effective_until}) overlaps existing view {overlaps[0].conflicting_view_id}",
                {"overlaps": [o.to_dict() for o in overlaps]},
            )
        parent_map = {v.view_id: v.parent_view_id for v in existing}
        cycle = detect_lineage_cycle(view_id, parent_view_id, parent_map)
        if cycle is not None:
            raise PetStayError(
                "LINEAGE_CYCLE_DETECTED",
                f"Feature view lineage cycle detected: {' -> '.join(cycle)}",
                {"cycle": cycle},
            )
        digest = compute_schema_digest(feature_fields, bridges, parent_view_id)
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        record = {
            "view_id": view_id,
            "namespace": ns,
            "version_num": int(version_num),
            "status": "STAGED",
            "lock_version": 1,
            "effective_from": effective_from,
            "effective_until": effective_until,
            "schema_json": json.dumps(list(feature_fields), ensure_ascii=False),
            "bridges_json": json.dumps([b.to_dict() for b in bridges], ensure_ascii=False),
            "schema_digest": digest,
            "parent_view_id": parent_view_id,
            "created_at": now_iso,
        }
        self.wal.insert_view(record)
        return row_to_view_contract(record)

    def promote_view(self, view_id: str, expected_lock_version: int, reason: str = "") -> ViewPromotionReceipt:
        """Promote a registered feature view to ACTIVE using CAS optimistic locking."""
        prior = self.wal.get_view(view_id)
        prev_status = str(prior["status"]) if prior is not None else "UNKNOWN"
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        updated = self.wal.promote_view_cas(view_id, expected_lock_version, reason or "Scheduled rollout", now_iso)
        return ViewPromotionReceipt(
            view_id=view_id,
            namespace=str(updated["namespace"]),
            previous_status=prev_status,
            new_status=str(updated["status"]),
            lock_version_before=expected_lock_version,
            lock_version_after=int(updated["lock_version"]),
            schema_digest=str(updated["schema_digest"]),
            reason=reason or "Scheduled rollout",
        )

    def resolve_view_at(self, query_ts: str, namespace: str | None = None) -> FeatureViewContract:
        """Resolve which feature view governs query_ts using half-open [effective_from, effective_until)."""
        ns = namespace or self.namespace
        target = parse_utc_timestamp(query_ts)
        matches = []
        for view in self.list_views(ns):
            start = parse_utc_timestamp(view.effective_from)
            end = parse_utc_timestamp(view.effective_until)
            if start <= target < end:
                matches.append(view)
        if not matches:
            return self.get_active_view(ns)
        active_matches = [m for m in matches if m.status == "ACTIVE"]
        if active_matches:
            return active_matches[-1]
        return sorted(matches, key=lambda v: v.version_num)[-1]

    def select_view_at(
        self,
        business_time_utc: str,
        namespace: str | None = None,
    ) -> FeatureViewContract | None:
        """Strict business-time arbitration by effective window only.

        Returns ``None`` when no legacy/active/scheduled view window covers the business
        moment. Callers must treat that as unservable and must NOT fall back to the
        currently ACTIVE view.
        """
        ns = namespace or self.namespace
        return select_view_at_business_time(business_time_utc, self.list_views(ns))

    def bridge_features(
        self,
        raw_features: Mapping[str, float],
        target_view: FeatureViewContract | None = None,
    ) -> BridgeApplicationReport:
        """Bridge legacy or partial feature inputs into the target feature view contract."""
        contract = target_view or self.get_active_view()
        return apply_feature_bridges(contract, raw_features)

    def bridge_along_lineage(
        self,
        raw_features: Mapping[str, float],
        target_view: FeatureViewContract | None = None,
        namespace: str | None = None,
    ) -> ChainBridgeReport:
        """Walk the full parent-view chain and apply each generation affine stage in order."""
        contract = target_view or self.get_active_view(namespace)
        views_by_id = {view.view_id: view for view in self.list_views(contract.namespace)}
        return apply_lineage_bridges(raw_features, contract, views_by_id)
