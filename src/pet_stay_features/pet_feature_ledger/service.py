"""Service facade assembling ranking feature packets and persisting WAL audit ledger."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from pet_stay_features.breed_oof_encoder.service import BreedOofEncoderService
from pet_stay_features.core.kennel_wal import KennelWalStore, PetStayError, PetStayPolicy, stable_json_digest
from pet_stay_features.kennel_slice_reader.contracts import KennelSlice
from pet_stay_features.kennel_slice_reader.service import KennelSliceReaderService
from pet_stay_features.late_ping_quarantine.service import LatePingQuarantineService
from pet_stay_features.new_host_fallback.service import NewHostFallbackService
from pet_stay_features.pet_feature_ledger.audit_reconciler import (
    assemble_packet_dict,
    build_raw_feature_map,
    compute_replay_audit,
)
from pet_stay_features.pet_feature_ledger.contracts import (
    BatchAssemblyReport,
    LedgerReplayAudit,
    RankingFeaturePacket,
)
from pet_stay_features.snapshot_key_cache.service import SnapshotKeyCacheService
from pet_stay_features.view_version_bridge.contracts import FeatureViewContract
from pet_stay_features.view_version_bridge.service import ViewVersionBridgeService

DEFAULT_PIPELINE_DAG: dict[str, tuple[str, ...]] = {
    "kennel_slice_reader": (),
    "view_version_bridge": (),
    "late_ping_quarantine": ("kennel_slice_reader",),
    "breed_oof_encoder": ("kennel_slice_reader", "view_version_bridge"),
    "new_host_fallback": ("kennel_slice_reader", "late_ping_quarantine", "breed_oof_encoder"),
    "snapshot_key_cache": ("view_version_bridge", "breed_oof_encoder"),
    "pet_feature_ledger": (
        "kennel_slice_reader",
        "view_version_bridge",
        "late_ping_quarantine",
        "breed_oof_encoder",
        "new_host_fallback",
        "snapshot_key_cache",
    ),
}


class PetFeatureLedgerService:
    """Assembles, caches, persists, and replays pet boarding ranking feature packets."""

    def __init__(
        self,
        wal: KennelWalStore,
        reader: KennelSliceReaderService,
        bridge: ViewVersionBridgeService,
        quarantine: LatePingQuarantineService,
        oof_encoder: BreedOofEncoderService,
        fallback: NewHostFallbackService,
        cache: SnapshotKeyCacheService,
        policy: PetStayPolicy | None = None,
    ) -> None:
        self.wal = wal
        self.reader = reader
        self.bridge = bridge
        self.quarantine = quarantine
        self.oof_encoder = oof_encoder
        self.fallback = fallback
        self.cache = cache
        self.policy = policy or PetStayPolicy()

    def assemble_single(
        self,
        raw_slice: KennelSlice | Mapping[str, Any],
        watermark_utc: str,
        target_view_id: str | None = None,
        record_wal: bool = True,
        *,
        view_contract: FeatureViewContract | None = None,
        business_time_utc: str | None = None,
        chain_bridge: bool = False,
    ) -> RankingFeaturePacket:
        """Run full DAG pipeline for one host slice, consulting snapshot cache and WAL ledger.

        ``view_contract`` pins the view already arbitrated at the business moment by the
        assembly entry; when omitted the legacy ACTIVE-view resolution is used. With
        ``chain_bridge=True`` fields are migrated through the full intermediate-view
        lineage instead of a single target-stage projection.
        """
        self.cache.verify_dag(DEFAULT_PIPELINE_DAG, raise_on_cycle=True)
        norm = self.reader.parse_single(raw_slice)
        if view_contract is not None:
            view = view_contract
        elif target_view_id is not None:
            view = self._resolve_view(target_view_id)
        elif business_time_utc is not None:
            # Direct business-time call without a pre-arbitrated view: strict window
            # selection only; never fall back to the ACTIVE view.
            view = self.bridge.select_view_at(business_time_utc)
            if view is None:
                raise PetStayError(
                    "NO_EFFECTIVE_VIEW",
                    (
                        f"No legacy/active/scheduled view effective window covers business "
                        f"moment {business_time_utc}; returning unservable instead of borrowing "
                        "the ACTIVE view"
                    ),
                    {"business_time_utc": business_time_utc},
                )
        else:
            view = self._resolve_view(None)
        cache_input = {
            "slice": norm.to_dict(),
            "watermark_utc": watermark_utc,
        }
        probe = self.cache.lookup(
            host_id=norm.host_id,
            encoder_digest=self.oof_encoder.artifact.encoder_digest,
            input_payload=cache_input,
            view_id=view.view_id,
        )
        ledger_id = f"lgr-{uuid.uuid4().hex[:12]}"
        if probe.cache_hit and probe.payload is not None:
            cached_payload = dict(probe.payload)
            packet = RankingFeaturePacket(
                ledger_id=ledger_id,
                host_id=str(cached_payload["host_id"]),
                view_id=str(cached_payload["view_id"]),
                view_version=int(cached_payload["view_version"]),
                schema_digest=str(cached_payload["schema_digest"]),
                config_digest=probe.spec.config_digest,
                snapshot_key=probe.spec.snapshot_key,
                cache_hit=True,
                quarantine_status=str(cached_payload["quarantine_status"]),
                allow_serving=bool(cached_payload["allow_serving"]),
                is_cold_start=bool(cached_payload["is_cold_start"]),
                ood_rejected=bool(cached_payload["ood_rejected"]),
                bridged_features={k: float(v) for k, v in cached_payload["bridged_features"].items()},
                ranking_score_hint=float(cached_payload["ranking_score_hint"]),
                diagnostics=tuple(cached_payload.get("diagnostics", [])),
            )
        else:
            q_decision = self.quarantine.assess_host(norm, watermark_utc=watermark_utc)
            breed_res = self.oof_encoder.encode_slice(norm)
            fb_res = self.fallback.fallback_single(norm, breed_res, q_decision)
            raw_feats = build_raw_feature_map(norm, breed_res, fb_res)
            if chain_bridge:
                bridge_report = self.bridge.bridge_along_lineage(raw_feats, target_view=view)
            else:
                bridge_report = self.bridge.bridge_features(raw_feats, target_view=view)
            packet = assemble_packet_dict(
                ledger_id=ledger_id,
                norm_slice=norm,
                quarantine=q_decision,
                fallback=fb_res,
                bridge_report=bridge_report,
                config_digest=probe.spec.config_digest,
                snapshot_key=probe.spec.snapshot_key,
                cache_hit=False,
            )
            self.cache.store(probe.spec, norm.host_id, packet.to_dict())

        if record_wal:
            self._persist_packet(
                packet,
                raw_slice,
                watermark_utc,
                business_time_utc=business_time_utc,
                chain_bridge=chain_bridge,
            )
        return packet

    def assemble_batch(
        self,
        raw_slices: Sequence[KennelSlice | Mapping[str, Any]],
        watermark_utc: str,
        target_view_id: str | None = None,
        record_wal: bool = True,
    ) -> BatchAssemblyReport:
        """Assemble ranking packets for a batch while filtering padded rows identically to batch=1."""
        parsed_batch = self.reader.parse_batch(raw_slices)
        packets: list[RankingFeaturePacket] = []
        for raw_entry in raw_slices:
            coerced = raw_entry if isinstance(raw_entry, KennelSlice) else None
            is_pad = coerced.is_pad if coerced is not None else bool(raw_entry.get("is_pad", False))
            host_id = coerced.host_id if coerced is not None else str(raw_entry.get("host_id", "")).strip()
            if is_pad or not host_id:
                continue
            packets.append(
                self.assemble_single(
                    raw_entry,
                    watermark_utc=watermark_utc,
                    target_view_id=target_view_id,
                    record_wal=record_wal,
                )
            )
        cache_hits = sum(1 for p in packets if p.cache_hit)
        quarantined = sum(1 for p in packets if p.quarantine_status != "HEALTHY")
        return BatchAssemblyReport(
            packets=tuple(packets),
            padded_skipped=parsed_batch.padded_count,
            cache_hits=cache_hits,
            quarantined_count=quarantined,
        )

    def _business_time_entry(self) -> Any:
        """Lazily build the business-time assembly entry (avoids a package import cycle)."""
        from pet_stay_features.feature_assembly.service import FeatureAssemblyEntry

        return FeatureAssemblyEntry(self, self.bridge, self.wal, policy=self.policy)

    def assemble_at_business_time(
        self,
        raw_slice: KennelSlice | Mapping[str, Any],
        business_time_utc: str,
        watermark_utc: str | None = None,
        target_view_id: str | None = None,
        record_wal: bool = True,
    ) -> Any:
        """Delegate a single-host business-time assembly to the feature_assembly entry."""
        return self._business_time_entry().assemble_one(
            raw_slice,
            business_time_utc=business_time_utc,
            watermark_utc=watermark_utc,
            target_view_id=target_view_id,
            record_wal=record_wal,
        )

    def assemble_batch_at_business_time(
        self,
        raw_slices: Sequence[KennelSlice | Mapping[str, Any]],
        business_time_utc: str,
        watermark_utc: str | None = None,
        target_view_id: str | None = None,
        record_wal: bool = True,
    ) -> Any:
        """Delegate a batch business-time assembly to the feature_assembly entry."""
        return self._business_time_entry().assemble_batch(
            raw_slices,
            business_time_utc=business_time_utc,
            watermark_utc=watermark_utc,
            target_view_id=target_view_id,
            record_wal=record_wal,
        )

    def replay_entry(self, ledger_id: str, target_view_id: str | None = None) -> LedgerReplayAudit:
        """Replay a stored WAL ledger record against target_view_id (or current active view).

        Records produced by the business-time assembly entry carry ``assembly_bridge=lineage``
        and ``business_time_utc``; they are replayed with the same strict lineage walk and
        the originally recorded view pinned unless an explicit override is supplied.
        """
        row = self.wal.get_ledger_entry(ledger_id)
        if row is None:
            raise PetStayError("LEDGER_NOT_FOUND", f"Unknown ledger_id: {ledger_id}", {"ledger_id": ledger_id})
        payload = json.loads(str(row["packet_json"]))
        input_snapshot = payload["raw_input"]
        watermark_utc = str(payload["watermark_utc"])
        lineage_mode = str(payload.get("assembly_bridge", "single")) == "lineage"
        if lineage_mode:
            pinned_view_id = target_view_id or str(row["view_id"])
            replayed = self.assemble_single(
                input_snapshot,
                watermark_utc=watermark_utc,
                record_wal=False,
                view_contract=self._resolve_view(pinned_view_id),
                business_time_utc=str(payload.get("business_time_utc") or watermark_utc),
                chain_bridge=True,
            )
        else:
            replayed = self.assemble_single(
                input_snapshot,
                watermark_utc=watermark_utc,
                target_view_id=target_view_id,
                record_wal=False,
            )
        return compute_replay_audit(row, replayed)

    def recent_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """Return recent ledger summaries from SQLite WAL."""
        rows = self.wal.list_ledger_entries(limit=limit)
        summaries: list[dict[str, Any]] = []
        for row in rows:
            parsed = json.loads(str(row["packet_json"]))
            summaries.append(
                {
                    "ledger_id": row["ledger_id"],
                    "host_id": row["host_id"],
                    "view_id": row["view_id"],
                    "view_version": row["view_version"],
                    "snapshot_key": row["snapshot_key"],
                    "quarantine_status": row["quarantine_status"],
                    "ranking_score_hint": parsed.get("ranking_score_hint"),
                    "recorded_at": row["recorded_at"],
                }
            )
        return summaries

    def _resolve_view(self, target_view_id: str | None) -> FeatureViewContract:
        if target_view_id is None:
            return self.bridge.get_active_view()
        for view in self.bridge.list_views():
            if view.view_id == target_view_id:
                return view
        raise PetStayError("VIEW_NOT_FOUND", f"Unknown feature view: {target_view_id}", {"view_id": target_view_id})

    def _persist_packet(
        self,
        packet: RankingFeaturePacket,
        raw_slice: KennelSlice | Mapping[str, Any],
        watermark_utc: str,
        *,
        business_time_utc: str | None = None,
        chain_bridge: bool = False,
    ) -> None:
        raw_dict = raw_slice.to_dict() if isinstance(raw_slice, KennelSlice) else dict(raw_slice)
        envelope = packet.to_dict()
        envelope["raw_input"] = raw_dict
        envelope["watermark_utc"] = watermark_utc
        if business_time_utc is not None:
            envelope["business_time_utc"] = business_time_utc
        if chain_bridge:
            envelope["assembly_bridge"] = "lineage"
        now_iso = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
        self.wal.append_ledger_entry(
            {
                "ledger_id": packet.ledger_id,
                "host_id": packet.host_id,
                "view_id": packet.view_id,
                "view_version": packet.view_version,
                "config_digest": packet.config_digest,
                "snapshot_key": packet.snapshot_key,
                "quarantine_status": packet.quarantine_status,
                "packet_json": json.dumps(envelope, ensure_ascii=False, sort_keys=True),
                "packet_digest": stable_json_digest(packet.bridged_features),
                "recorded_at": now_iso,
            }
        )
