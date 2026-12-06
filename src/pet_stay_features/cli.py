"""Command-line interface for pet_stay_features view evolution, fallback, and WAL ledger replay."""

from __future__ import annotations

import argparse
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from pet_stay_features.breed_oof_encoder.service import BreedOofEncoderService
from pet_stay_features.core.kennel_wal import (
    KennelWalStore,
    PetStayError,
    PetStayPolicy,
    load_pet_stay_policy,
)
from pet_stay_features.feature_assembly import FeatureAssemblyEntry
from pet_stay_features.kennel_slice_reader.contracts import KennelSlice
from pet_stay_features.kennel_slice_reader.service import KennelSliceReaderService
from pet_stay_features.late_ping_quarantine.service import LatePingQuarantineService
from pet_stay_features.new_host_fallback.service import NewHostFallbackService
from pet_stay_features.pet_feature_ledger.service import PetFeatureLedgerService
from pet_stay_features.snapshot_key_cache.service import SnapshotKeyCacheService
from pet_stay_features.view_version_bridge.contracts import FeatureBridgeMapping
from pet_stay_features.view_version_bridge.service import ViewVersionBridgeService


class PetStayEngine:
    """Wired seven-subpackage runtime for pet boarding feature view evolution and fallback."""

    def __init__(self, db_path: str | Path, policy_path: str | Path | None = None) -> None:
        self.policy: PetStayPolicy = load_pet_stay_policy(policy_path)
        self.wal = KennelWalStore(db_path)
        self.reader = KennelSliceReaderService(variance_eps=self.policy.welford_variance_eps)
        self.bridge = ViewVersionBridgeService(self.wal, namespace=self.policy.default_view_namespace)
        self.bridge.ensure_seed_view()
        self.quarantine = LatePingQuarantineService(self.policy)
        self.oof_encoder = BreedOofEncoderService(
            smoothing_m=self.policy.oof_smoothing_m,
            num_folds=self.policy.oof_num_folds,
        )
        self.fallback = NewHostFallbackService(self.policy)
        self.cache = SnapshotKeyCacheService(self.wal, self.bridge, self.policy)
        self.ledger = PetFeatureLedgerService(
            wal=self.wal,
            reader=self.reader,
            bridge=self.bridge,
            quarantine=self.quarantine,
            oof_encoder=self.oof_encoder,
            fallback=self.fallback,
            cache=self.cache,
            policy=self.policy,
        )
        self.feature_assembly = FeatureAssemblyEntry.from_engine(self)
        # Compatibility aliases for callers that name the entry differently.
        self.assembly_entry = self.feature_assembly
        self.feature_assembler = self.feature_assembly


def execute_demo_flow(engine: PetStayEngine) -> dict[str, Any]:
    """Run standard v1 -> v2 view promotion, cold-start fallback, cache invalidation, and replay."""
    wm = "2026-12-05T10:00:00Z"
    mature_host = KennelSlice(
        host_id="host-sh-001",
        city_code="SH",
        cage_tier="SUITE_L",
        breed_group="CORGI",
        vacant_cages=6,
        total_cages=18,
        response_sec=42.0,
        temp_c=23.5,
        humidity_pct=52.0,
        stay_count=48,
        booked_count=21,
        ping_ts="2026-12-05T09:58:10Z",
    )
    new_host = KennelSlice(
        host_id="host-sh-new-099",
        city_code="SH",
        cage_tier="STD_M",
        breed_group="POODLE",
        vacant_cages=4,
        total_cages=6,
        response_sec=35.0,
        temp_c=24.0,
        humidity_pct=50.0,
        stay_count=2,
        booked_count=1,
        ping_ts="2026-12-05T09:59:00Z",
    )
    p1 = engine.ledger.assemble_single(mature_host, watermark_utc=wm)
    p1_cached = engine.ledger.assemble_single(mature_host, watermark_utc=wm)
    p_cold = engine.ledger.assemble_single(new_host, watermark_utc=wm)

    v2 = engine.bridge.register_view(
        view_id="fv-kennel-v2",
        version_num=2,
        effective_from="2027-01-01T00:00:00Z",
        effective_until="2028-01-01T00:00:00Z",
        feature_fields=(
            "live_occupancy_rate",
            "response_sec_z",
            "breed_oof_score",
            "host_prior_rate",
            "calibrated_confidence",
        ),
        bridges=(
            FeatureBridgeMapping("vacancy_rate", "live_occupancy_rate", scale=1.0, offset=0.0, default_value=0.35),
        ),
        parent_view_id="fv-kennel-v1",
    )
    promo = engine.bridge.promote_view(v2.view_id, v2.lock_version, "Rollout v2 live_occupancy_rate view")
    p2 = engine.ledger.assemble_single(mature_host, watermark_utc=wm)
    replay_v1_exact = engine.ledger.replay_entry(p1.ledger_id, target_view_id="fv-kennel-v1")
    replay_v1_on_v2 = engine.ledger.replay_entry(p1.ledger_id)

    return {
        "scenario": "demo",
        "v1_packet": p1.to_dict(),
        "v1_cached_hit": p1_cached.cache_hit,
        "cold_start_packet": p_cold.to_dict(),
        "view_promotion": promo.to_dict(),
        "v2_packet_cache_invalidated": not p2.cache_hit,
        "v2_packet": p2.to_dict(),
        "replay_exact": replay_v1_exact.to_dict(),
        "replay_cross_view_drift": replay_v1_on_v2.to_dict(),
    }


def execute_degraded_flow(engine: PetStayEngine) -> dict[str, Any]:
    """Exercise degraded edge cases: window overlap, stale lock, late ping, OOD host, empty cage."""
    wm = "2026-12-05T10:00:00Z"
    overlap_error: dict[str, Any] = {}
    try:
        engine.bridge.register_view(
            view_id="fv-overlap-bad",
            version_num=2,
            effective_from="2026-06-01T00:00:00Z",
            effective_until="2026-12-31T00:00:00Z",
            feature_fields=("vacancy_rate",),
        )
    except PetStayError as exc:
        overlap_error = {"code": exc.code, "message": exc.message}

    stale_error: dict[str, Any] = {}
    try:
        engine.bridge.promote_view("fv-kennel-v1", expected_lock_version=99, reason="stale lock check")
    except PetStayError as exc:
        stale_error = {"code": exc.code, "message": exc.message}

    late_host = KennelSlice(
        host_id="host-late-77",
        city_code="BJ",
        cage_tier="STD_M",
        breed_group="SHIBA",
        vacant_cages=3,
        total_cages=10,
        response_sec=120.0,
        temp_c=22.0,
        humidity_pct=55.0,
        stay_count=14,
        booked_count=5,
        ping_ts="2026-12-05T09:10:00Z",
    )
    ood_empty_host = KennelSlice(
        host_id="host-ood-900",
        city_code="HZ",
        cage_tier="VIP_XL",
        breed_group="UNKNOWN_EXOTIC",
        vacant_cages=0,
        total_cages=0,
        response_sec=9800.0,
        temp_c=41.5,
        humidity_pct=94.0,
        stay_count=0,
        booked_count=0,
        ping_ts="2026-12-05T09:57:00Z",
    )
    late_pkt = engine.ledger.assemble_single(late_host, watermark_utc=wm)
    ood_pkt = engine.ledger.assemble_single(ood_empty_host, watermark_utc=wm)

    return {
        "scenario": "degraded",
        "window_overlap_error": overlap_error,
        "stale_lock_error": stale_error,
        "late_ping_packet": late_pkt.to_dict(),
        "ood_empty_packet": ood_pkt.to_dict(),
    }


def _add_host_slice_arguments(parser: argparse.ArgumentParser) -> None:
    """Add the shared single-host telemetry flags used by assemble subcommands."""
    parser.add_argument("--host-id", required=True)
    parser.add_argument("--city", default="SH")
    parser.add_argument("--tier", default="STD_M")
    parser.add_argument("--breed", default="CORGI")
    parser.add_argument("--vacant", type=int, default=4)
    parser.add_argument("--total", type=int, default=10)
    parser.add_argument("--stay-count", type=int, default=3)
    parser.add_argument("--booked-count", type=int, default=1)
    parser.add_argument("--watermark", default="2026-12-05T10:00:00Z")
    parser.add_argument("--ping-ts", default="2026-12-05T09:59:00Z")


def _slice_from_args(args: argparse.Namespace) -> KennelSlice:
    """Build a KennelSlice from the shared host CLI flags."""
    return KennelSlice(
        host_id=args.host_id,
        city_code=args.city,
        cage_tier=args.tier,
        breed_group=args.breed,
        vacant_cages=args.vacant,
        total_cages=args.total,
        response_sec=45.0,
        temp_c=23.0,
        humidity_pct=50.0,
        stay_count=args.stay_count,
        booked_count=args.booked_count,
        ping_ts=args.ping_ts,
    )


def build_cli_parser() -> argparse.ArgumentParser:
    """Create ArgumentParser for pet_stay_features CLI."""
    parser = argparse.ArgumentParser(prog="pet-stay-features", description="Pet boarding feature view and fallback CLI")
    parser.add_argument("--db", default=os.environ.get("PET_STAY_DB", ""), help="SQLite WAL path")
    parser.add_argument("--policy", default=os.environ.get("PET_STAY_POLICY", ""), help="Policy JSON path")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run standard view promotion, fallback, and replay demo")
    sub.add_parser("degraded", help="Run degraded overlap, stale lock, late ping, and OOD demo")

    asm = sub.add_parser("assemble", help="Assemble a ranking feature packet for a boarding host")
    _add_host_slice_arguments(asm)

    asm_at = sub.add_parser(
        "assemble-at",
        help="Business-time assembly entry: window-arbitrated view, source gates, lineage migration, ledger",
    )
    asm_at.add_argument(
        "--business-time",
        "--as-of",
        dest="business_time",
        default=None,
        help="Business moment UTC; the governing view is selected solely by its effective window",
    )
    asm_at.add_argument("--watermark", default=None, help="Telemetry watermark UTC (defaults to business time)")
    asm_at.add_argument(
        "--input-json",
        default=None,
        help="JSON request file with business_time_utc and a slice or slices batch",
    )
    asm_at.add_argument("--host-id", default=None)
    asm_at.add_argument("--city", default="SH")
    asm_at.add_argument("--tier", default="STD_M")
    asm_at.add_argument("--breed", default="CORGI")
    asm_at.add_argument("--vacant", type=int, default=4)
    asm_at.add_argument("--total", type=int, default=10)
    asm_at.add_argument("--stay-count", type=int, default=3)
    asm_at.add_argument("--booked-count", type=int, default=1)
    asm_at.add_argument("--ping-ts", default="2026-12-05T09:59:00Z")

    rpl = sub.add_parser("replay", help="Replay a recorded WAL feature ledger entry")
    rpl.add_argument("--ledger-id", required=True)
    rpl.add_argument("--view-id", default=None)
    return parser


def main(argv: list[str] | None = None) -> int:
    """Execute CLI subcommand and write structured JSON to stdout."""
    parser = build_cli_parser()
    args = parser.parse_args(argv)
    policy_path = args.policy or None
    if args.db:
        engine = PetStayEngine(args.db, policy_path=policy_path)
        return _run_subcommand(args, engine)
    with tempfile.TemporaryDirectory() as tmp:
        engine = PetStayEngine(Path(tmp) / "pet_stay_cli.sqlite3", policy_path=policy_path)
        return _run_subcommand(args, engine)


def _run_subcommand(args: argparse.Namespace, engine: PetStayEngine) -> int:
    if args.command == "demo":
        result = execute_demo_flow(engine)
    elif args.command == "degraded":
        result = execute_degraded_flow(engine)
    elif args.command == "assemble":
        slice_obj = _slice_from_args(args)
        result = engine.ledger.assemble_single(slice_obj, watermark_utc=args.watermark).to_dict()
    elif args.command == "assemble-at":
        result = _run_assemble_at(engine, args)
    elif args.command == "replay":
        result = engine.ledger.replay_entry(args.ledger_id, target_view_id=args.view_id).to_dict()
    else:
        raise SystemExit(2)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def _run_assemble_at(engine: PetStayEngine, args: argparse.Namespace) -> dict[str, Any]:
    """Execute the business-time assembly entry from CLI flags or a JSON request file."""
    entry = engine.feature_assembly
    if args.input_json:
        request_path = Path(args.input_json)
        request = json.loads(request_path.read_text(encoding="utf-8"))
        business_time = (
            args.business_time
            or request.get("business_time_utc")
            or request.get("business_time")
            or request.get("as_of_utc")
        )
        if not business_time:
            raise PetStayError(
                "INVALID_BUSINESS_TIME",
                "assemble-at requires --business-time or business_time_utc in the request file",
                {"input_json": str(request_path)},
            )
        watermark = args.watermark or request.get("watermark_utc") or request.get("watermark")
        slices = request.get("slices")
        if slices is None:
            slices = [request["slice"]] if "slice" in request else []
        outcome = entry.assemble_batch(
            slices,
            business_time_utc=str(business_time),
            watermark_utc=str(watermark) if watermark else None,
            target_view_id=request.get("target_view_id"),
        )
        return outcome.to_dict()

    business_time = args.business_time or args.watermark or "2026-12-05T10:00:00Z"
    if not args.host_id:
        raise PetStayError(
            "INVALID_REQUEST",
            "assemble-at without --input-json requires --host-id",
            {},
        )
    slice_obj = KennelSlice(
        host_id=args.host_id,
        city_code=args.city,
        cage_tier=args.tier,
        breed_group=args.breed,
        vacant_cages=args.vacant,
        total_cages=args.total,
        response_sec=45.0,
        temp_c=23.0,
        humidity_pct=50.0,
        stay_count=args.stay_count,
        booked_count=args.booked_count,
        ping_ts=args.ping_ts,
    )
    outcome = entry.assemble_one(
        slice_obj,
        business_time_utc=business_time,
        watermark_utc=args.watermark,
    )
    return outcome.to_dict()


if __name__ == "__main__":
    raise SystemExit(main())
