"""Business-time feature assembly entry for pet boarding ranking.

This is the single orchestration entry that:

1. arbitrates the governing feature view **at the business moment** using only the
   half-open effective windows of legacy / active / scheduled views (never borrowing
   the ACTIVE view when no window matches);
2. validates required source features and the vacancy-rate bounds per household,
   rejecting only the offending host without zero-fill scoring;
3. runs the existing slice -> OOF -> cold-start -> lineage-bridge -> cache -> WAL
   ledger pipeline for every accepted household, applying intermediate-view scale
   and offset stages sequentially;
4. records batch decisions and per-host rejections in the assembly audit ledger so
   the run is replayable alongside the feature packet ledger.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any, Mapping, Sequence

from pet_stay_features.core.kennel_wal import (
    KennelWalStore,
    PetStayError,
    PetStayPolicy,
    parse_utc_timestamp,
)
from pet_stay_features.feature_assembly.contracts import (
    ASSEMBLY_SERVABLE,
    ASSEMBLY_UNSERVABLE,
    AssemblyRequest,
    FeatureAssemblyResult,
    HostRejection,
    REASON_INVALID_SOURCE,
    REASON_MISSING_REQUIRED_SOURCE,
    REASON_NO_EFFECTIVE_VIEW,
    RESOLVE_PINNED,
    RESOLVE_WINDOW,
    SingleFeatureAssemblyResult,
    ViewResolution,
)
from pet_stay_features.feature_assembly.validation import (
    DEFAULT_REQUIRED_SOURCE_FIELDS,
    validate_source_slice,
)
from pet_stay_features.kennel_slice_reader.contracts import KennelSlice
from pet_stay_features.pet_feature_ledger.service import PetFeatureLedgerService
from pet_stay_features.view_version_bridge.contracts import FeatureViewContract
from pet_stay_features.view_version_bridge.service import ViewVersionBridgeService


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class FeatureAssemblyEntry:
    """Business-time entry producing replayable fine-ranking feature packages."""

    def __init__(
        self,
        ledger: PetFeatureLedgerService,
        bridge: ViewVersionBridgeService,
        wal: KennelWalStore,
        policy: PetStayPolicy | None = None,
        required_source_fields: Sequence[str] = DEFAULT_REQUIRED_SOURCE_FIELDS,
    ) -> None:
        self.ledger = ledger
        self.bridge = bridge
        self.wal = wal
        self.policy = policy or PetStayPolicy()
        self.required_source_fields: tuple[str, ...] = tuple(required_source_fields)

    @classmethod
    def from_engine(cls, engine: Any) -> "FeatureAssemblyEntry":
        """Wire the entry from a configured :class:`PetStayEngine`."""
        return cls(
            ledger=engine.ledger,
            bridge=engine.bridge,
            wal=engine.wal,
            policy=getattr(engine, "policy", None),
        )

    # ------------------------------------------------------------------ view arbitration

    def resolve_view(
        self,
        business_time_utc: str,
        namespace: str | None = None,
        target_view_id: str | None = None,
    ) -> ViewResolution:
        """Resolve the view governing ``business_time_utc`` by effective window only."""
        if business_time_utc is None or not str(business_time_utc).strip():
            raise PetStayError(
                "INVALID_BUSINESS_TIME",
                "business_time_utc is required for business-time view arbitration",
                {"business_time_utc": business_time_utc},
            )
        try:
            business_dt = parse_utc_timestamp(str(business_time_utc))
        except (ValueError, TypeError) as exc:
            raise PetStayError(
                "INVALID_BUSINESS_TIME",
                f"Unparseable business_time_utc {business_time_utc!r}: {exc}",
                {"business_time_utc": business_time_utc},
            ) from exc

        ns = namespace or self.bridge.namespace
        views = self.bridge.list_views(ns)
        candidate_windows: list[dict[str, Any]] = []
        for view in views:
            start = parse_utc_timestamp(view.effective_from)
            end = parse_utc_timestamp(view.effective_until)
            candidate_windows.append(
                {
                    "view_id": view.view_id,
                    "version_num": view.version_num,
                    "status": view.status,
                    "parent_view_id": view.parent_view_id,
                    "effective_from": view.effective_from,
                    "effective_until": view.effective_until,
                    "in_window": start <= business_dt < end,
                }
            )

        if target_view_id is not None:
            selected: FeatureViewContract | None = next(
                (view for view in views if view.view_id == target_view_id),
                None,
            )
            if selected is None:
                raise PetStayError(
                    "VIEW_NOT_FOUND",
                    f"Unknown feature view: {target_view_id}",
                    {"view_id": target_view_id, "namespace": ns},
                )
            return ViewResolution(
                business_time_utc=str(business_time_utc),
                namespace=ns,
                mode=RESOLVE_PINNED,
                servable=True,
                view=selected,
                reason_code=None,
                candidate_windows=tuple(candidate_windows),
            )

        selected = self.bridge.select_view_at(str(business_time_utc), ns)
        if selected is None:
            return ViewResolution(
                business_time_utc=str(business_time_utc),
                namespace=ns,
                mode=RESOLVE_WINDOW,
                servable=False,
                view=None,
                reason_code=REASON_NO_EFFECTIVE_VIEW,
                candidate_windows=tuple(candidate_windows),
            )
        return ViewResolution(
            business_time_utc=str(business_time_utc),
            namespace=ns,
            mode=RESOLVE_WINDOW,
            servable=True,
            view=selected,
            reason_code=None,
            candidate_windows=tuple(candidate_windows),
        )

    # ------------------------------------------------------------------ audit ledger

    def _write_audit(
        self,
        *,
        business_time_utc: str,
        namespace: str,
        scope: str,
        outcome: str,
        view_id: str | None,
        host_id: str | None,
        reason_code: str | None,
        detail: Mapping[str, Any],
    ) -> str:
        audit_id = f"asm-{uuid.uuid4().hex[:12]}"
        self.wal.append_assembly_audit(
            {
                "audit_id": audit_id,
                "business_time_utc": business_time_utc,
                "namespace": namespace,
                "scope": scope,
                "outcome": outcome,
                "view_id": view_id,
                "host_id": host_id,
                "reason_code": reason_code,
                "detail_json": json.dumps(dict(detail), ensure_ascii=False, sort_keys=True),
                "created_at": _utc_now_iso(),
            }
        )
        return audit_id

    def recent_audit_events(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent assembly entry audit decisions for replay/inspection."""
        return self.wal.list_assembly_audit(limit=limit)

    # ------------------------------------------------------------------ batch entry

    def assemble_batch(
        self,
        slices: Sequence[KennelSlice | Mapping[str, Any]],
        business_time_utc: str,
        watermark_utc: str | None = None,
        target_view_id: str | None = None,
        record_wal: bool = True,
        record_audit: bool = True,
        required_source_fields: Sequence[str] | None = None,
    ) -> FeatureAssemblyResult:
        """Assemble business-time ranking packages for a batch with per-host isolation."""
        resolution = self.resolve_view(
            business_time_utc,
            target_view_id=target_view_id,
        )
        audit_ids: list[str] = []
        batch_audit_id: str | None = None
        if record_audit:
            batch_audit_id = self._write_audit(
                business_time_utc=resolution.business_time_utc,
                namespace=resolution.namespace,
                scope="BATCH",
                outcome=ASSEMBLY_SERVABLE if resolution.servable else ASSEMBLY_UNSERVABLE,
                view_id=resolution.view.view_id if resolution.view is not None else None,
                host_id=None,
                reason_code=resolution.reason_code,
                detail={
                    "total_entries": len(slices),
                    "mode": resolution.mode,
                    "candidate_windows": list(resolution.candidate_windows),
                },
            )
            audit_ids.append(batch_audit_id)

        if not resolution.servable or resolution.view is None:
            # No governing view at the business moment: return unservable and never
            # borrow the ACTIVE view or score against another generation.
            return FeatureAssemblyResult(
                business_time_utc=resolution.business_time_utc,
                namespace=resolution.namespace,
                status=ASSEMBLY_UNSERVABLE,
                view_resolution=resolution,
                packets=(),
                rejections=(),
                total_entries=len(slices),
                audit_ids=tuple(audit_ids),
            )

        effective_watermark = watermark_utc or resolution.business_time_utc
        required_fields = tuple(required_source_fields or self.required_source_fields)
        packets: list[Any] = []
        rejections: list[HostRejection] = []
        padded_skipped = 0
        cache_hits = 0
        quarantined_count = 0

        for entry in slices:
            coerced = entry if isinstance(entry, KennelSlice) else None
            if coerced is not None:
                is_pad = coerced.is_pad
                host_id = coerced.host_id
            elif isinstance(entry, Mapping):
                is_pad = bool(entry.get("is_pad", False))
                host_id = str(entry.get("host_id", "")).strip()
            else:
                is_pad = False
                host_id = ""

            if is_pad:
                padded_skipped += 1
                continue

            issue = validate_source_slice(
                entry,
                vacancy_rate_min=self.policy.vacancy_rate_min,
                vacancy_rate_max=self.policy.vacancy_rate_max,
                required_fields=required_fields,
            )
            if issue is not None:
                rejection = self._build_rejection(
                    host_id=host_id or str(issue.observed.get("host_id", "")).strip(),
                    issue=issue,
                    business_time_utc=resolution.business_time_utc,
                    view_id=resolution.view.view_id,
                    audit=record_audit,
                    audit_ids=audit_ids,
                )
                rejections.append(rejection)
                continue

            try:
                packet = self.ledger.assemble_single(
                    entry,
                    watermark_utc=effective_watermark,
                    view_contract=resolution.view,
                    record_wal=record_wal,
                    business_time_utc=resolution.business_time_utc,
                    chain_bridge=True,
                )
            except PetStayError as exc:
                rejection = self._build_error_rejection(
                    host_id=host_id,
                    reason_code=exc.code if exc.code in {
                        REASON_MISSING_REQUIRED_SOURCE,
                        REASON_INVALID_SOURCE,
                        "VIEW_LINEAGE_BROKEN",
                    } else REASON_INVALID_SOURCE,
                    message=f"{exc.code}: {exc.message}",
                    business_time_utc=resolution.business_time_utc,
                    view_id=resolution.view.view_id,
                    audit=record_audit,
                    audit_ids=audit_ids,
                )
                rejections.append(rejection)
                continue
            except (ValueError, TypeError, KeyError) as exc:  # malformed per-host payload
                rejection = self._build_error_rejection(
                    host_id=host_id,
                    reason_code=REASON_INVALID_SOURCE,
                    message=f"{type(exc).__name__}: {exc}",
                    business_time_utc=resolution.business_time_utc,
                    view_id=resolution.view.view_id,
                    audit=record_audit,
                    audit_ids=audit_ids,
                )
                rejections.append(rejection)
                continue

            packets.append(packet)
            cache_hits += int(packet.cache_hit)
            if packet.quarantine_status != "HEALTHY":
                quarantined_count += 1

        return FeatureAssemblyResult(
            business_time_utc=resolution.business_time_utc,
            namespace=resolution.namespace,
            status=ASSEMBLY_SERVABLE,
            view_resolution=resolution,
            packets=tuple(packets),
            rejections=tuple(rejections),
            total_entries=len(slices),
            padded_skipped=padded_skipped,
            cache_hits=cache_hits,
            quarantined_count=quarantined_count,
            audit_ids=tuple(audit_ids),
        )

    # ------------------------------------------------------------------ flexible entry verb

    def assemble(
        self,
        request_or_slices: AssemblyRequest | Mapping[str, Any] | KennelSlice | Sequence[Any] | None = None,
        business_time_utc: str | None = None,
        *,
        slices: Sequence[Any] | None = None,
        watermark_utc: str | None = None,
        target_view_id: str | None = None,
        record_wal: bool = True,
        record_audit: bool = True,
        **time_aliases: Any,
    ) -> FeatureAssemblyResult:
        """Primary entry verb accepting a request, one household, or a batch sequence.

        Call styles supported::

            entry.assemble(batch_list, business_time_utc="2027-06-01T00:00:00Z")
            entry.assemble(single_slice_dict, as_of_utc=...)
            entry.assemble({"business_time_utc": ..., "slices": [...]})
            entry.assemble(AssemblyRequest(...))
        """
        if isinstance(request_or_slices, AssemblyRequest):
            return self.assemble_request(request_or_slices)
        if isinstance(request_or_slices, Mapping) and (
            "business_time_utc" in request_or_slices
            or "business_time" in request_or_slices
            or "as_of_utc" in request_or_slices
            or "as_of" in request_or_slices
        ) and ("slices" in request_or_slices or "slice" in request_or_slices):
            return self.assemble_request(request_or_slices)

        business_time = (
            business_time_utc
            or time_aliases.get("business_time")
            or time_aliases.get("as_of_utc")
            or time_aliases.get("as_of")
        )
        if not business_time:
            raise PetStayError(
                "INVALID_BUSINESS_TIME",
                "assemble requires business_time_utc (or business_time/as_of_utc)",
                {},
            )

        if slices is not None:
            slice_sequence: Sequence[Any] = list(slices)
        elif request_or_slices is None:
            slice_sequence = ()
        elif isinstance(request_or_slices, (KennelSlice, Mapping)):
            # A single household telemetry record (dict or KennelSlice), not a batch.
            slice_sequence = [request_or_slices]
        elif isinstance(request_or_slices, Sequence) and not isinstance(
            request_or_slices, (str, bytes, bytearray)
        ):
            slice_sequence = list(request_or_slices)
        else:
            raise PetStayError(
                "INVALID_REQUEST",
                f"Unsupported slices argument type: {type(request_or_slices).__name__}",
                {},
            )

        return self.assemble_batch(
            slice_sequence,
            business_time_utc=str(business_time),
            watermark_utc=watermark_utc,
            target_view_id=target_view_id,
            record_wal=record_wal,
            record_audit=record_audit,
        )

    # Batch-oriented aliases.
    assemble_feature_packages = assemble_batch
    assemble_batch_packages = assemble_batch

    def assemble_request(self, request: AssemblyRequest | Mapping[str, Any]) -> FeatureAssemblyResult:
        """Run the entry from an :class:`AssemblyRequest` or JSON-style mapping."""
        req = request if isinstance(request, AssemblyRequest) else AssemblyRequest.from_mapping(request)
        if not req.business_time_utc:
            raise PetStayError(
                "INVALID_BUSINESS_TIME",
                "request must include business_time_utc (or as_of_utc)",
                {},
            )
        return self.assemble_batch(
            list(req.slices),
            business_time_utc=req.business_time_utc,
            watermark_utc=req.watermark_utc,
            target_view_id=req.target_view_id,
            record_wal=req.record_wal,
            record_audit=req.record_audit,
        )

    def assemble_one(
        self,
        slice_obj: KennelSlice | Mapping[str, Any],
        business_time_utc: str,
        watermark_utc: str | None = None,
        target_view_id: str | None = None,
        record_wal: bool = True,
        record_audit: bool = True,
    ) -> SingleFeatureAssemblyResult:
        """Assemble one household and return a packet or an explicit rejection."""
        result = self.assemble_batch(
            [slice_obj],
            business_time_utc=business_time_utc,
            watermark_utc=watermark_utc,
            target_view_id=target_view_id,
            record_wal=record_wal,
            record_audit=record_audit,
        )
        if result.status == ASSEMBLY_UNSERVABLE:
            return SingleFeatureAssemblyResult(
                business_time_utc=result.business_time_utc,
                view_resolution=result.view_resolution,
                packet=None,
                rejection=None,
                audit_id=result.audit_ids[0] if result.audit_ids else None,
            )
        if result.rejections:
            rejection = result.rejections[0]
            return SingleFeatureAssemblyResult(
                business_time_utc=result.business_time_utc,
                view_resolution=result.view_resolution,
                packet=None,
                rejection=rejection,
                audit_id=rejection.audit_id or (result.audit_ids[0] if result.audit_ids else None),
            )
        packet = result.packets[0]
        return SingleFeatureAssemblyResult(
            business_time_utc=result.business_time_utc,
            view_resolution=result.view_resolution,
            packet=packet,
            rejection=None,
            audit_id=result.audit_ids[0] if result.audit_ids else None,
        )

    # Alias matching the ledger service naming used across the codebase.
    assemble_single = assemble_one
    assemble_packet = assemble_one
    assemble_feature_packet = assemble_one
    assemble_feature_package = assemble_one

    def replay_ledger(self, ledger_id: str) -> Any:
        """Replay a business-time ledger record through the same lineage-aware path."""
        return self.ledger.replay_entry(ledger_id)

    replay = replay_ledger

    # ------------------------------------------------------------------ helpers

    def _build_rejection(
        self,
        *,
        host_id: str,
        issue: Any,
        business_time_utc: str,
        view_id: str,
        audit: bool,
        audit_ids: list[str],
    ) -> HostRejection:
        audit_id: str | None = None
        if audit:
            audit_id = self._write_audit(
                business_time_utc=business_time_utc,
                namespace=self.bridge.namespace,
                scope="HOST",
                outcome="REJECTED",
                view_id=view_id,
                host_id=host_id or None,
                reason_code=issue.reason_code,
                detail=issue.to_rejection_kwargs(),
            )
            audit_ids.append(audit_id)
        return HostRejection(
            host_id=host_id,
            reason_code=issue.reason_code,
            message=issue.message,
            business_time_utc=business_time_utc,
            missing_fields=tuple(issue.missing_fields),
            observed=dict(issue.observed),
            audit_id=audit_id,
        )

    def _build_error_rejection(
        self,
        *,
        host_id: str,
        reason_code: str,
        message: str,
        business_time_utc: str,
        view_id: str,
        audit: bool,
        audit_ids: list[str],
    ) -> HostRejection:
        audit_id: str | None = None
        if audit:
            audit_id = self._write_audit(
                business_time_utc=business_time_utc,
                namespace=self.bridge.namespace,
                scope="HOST",
                outcome="REJECTED",
                view_id=view_id,
                host_id=host_id or None,
                reason_code=reason_code,
                detail={"message": message},
            )
            audit_ids.append(audit_id)
        return HostRejection(
            host_id=host_id,
            reason_code=reason_code,
            message=message,
            business_time_utc=business_time_utc,
            audit_id=audit_id,
        )


# Convenience alias for callers that prefer a service-style class name.
FeatureAssemblyService = FeatureAssemblyEntry


def build_feature_assembly_entry(
    db_path: str,
    policy_path: str | None = None,
) -> FeatureAssemblyEntry:
    """Build a fully wired entry against a SQLite WAL database (lazy CLI import)."""
    from pet_stay_features.cli import PetStayEngine

    engine = PetStayEngine(db_path, policy_path=policy_path)
    return engine.feature_assembly


def assemble_feature_package(
    db_path: str,
    slice_obj: KennelSlice | Mapping[str, Any],
    business_time_utc: str,
    policy_path: str | None = None,
    **kwargs: Any,
) -> SingleFeatureAssemblyResult:
    """One-shot helper: open the engine and assemble a single business-time package."""
    entry = build_feature_assembly_entry(db_path, policy_path)
    return entry.assemble_one(slice_obj, business_time_utc, **kwargs)


def assemble_feature_packages(
    db_path: str,
    slices: Sequence[KennelSlice | Mapping[str, Any]],
    business_time_utc: str,
    policy_path: str | None = None,
    **kwargs: Any,
) -> FeatureAssemblyResult:
    """One-shot helper: open the engine and assemble a business-time batch with per-host gates."""
    entry = build_feature_assembly_entry(db_path, policy_path)
    return entry.assemble_batch(slices, business_time_utc, **kwargs)
