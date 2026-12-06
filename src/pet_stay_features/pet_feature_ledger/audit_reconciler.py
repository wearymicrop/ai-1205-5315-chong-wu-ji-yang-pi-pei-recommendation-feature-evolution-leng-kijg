"""Feature packet scoring hint, WAL ledger serialization, and drift replay auditor."""

from __future__ import annotations

import json
from typing import Any, Mapping

from pet_stay_features.breed_oof_encoder.contracts import BreedEncodingResult
from pet_stay_features.core.kennel_wal import stable_json_digest
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice
from pet_stay_features.late_ping_quarantine.contracts import QuarantineDecision
from pet_stay_features.new_host_fallback.contracts import ColdStartFallbackResult
from pet_stay_features.pet_feature_ledger.contracts import (
    LedgerReplayAudit,
    RankingFeaturePacket,
)
from pet_stay_features.view_version_bridge.contracts import BridgeApplicationReport


def build_raw_feature_map(
    norm_slice: NormalizedSlice,
    breed_res: BreedEncodingResult,
    fallback: ColdStartFallbackResult,
) -> dict[str, float]:
    """Build canonical raw feature dictionary before cross-generation view bridging."""
    return {
        "vacancy_rate": round(norm_slice.vacancy_rate, 6),
        "response_sec_z": round(norm_slice.z_features.get("response_sec", 0.0), 6),
        "temp_c_z": round(norm_slice.z_features.get("temp_c", 0.0), 6),
        "humidity_pct_z": round(norm_slice.z_features.get("humidity_pct", 0.0), 6),
        "breed_oof_score": round(breed_res.breed_oof_score, 6),
        "host_prior_rate": round(fallback.shrunk_booking_rate, 6),
        "calibrated_confidence": round(fallback.calibrated_confidence, 6),
        "credibility_weight": round(fallback.credibility_weight, 6),
    }


def compute_ranking_score_hint(
    bridged: Mapping[str, float],
    fallback: ColdStartFallbackResult,
    quarantine: QuarantineDecision,
) -> float:
    """Compute deterministic pre-ranker feature utility hint with quarantine suppression."""
    if not quarantine.allow_serving or fallback.ood_rejected:
        return 0.0
    occ = float(bridged.get("vacancy_rate", bridged.get("live_occupancy_rate", 0.0)))
    prior = float(bridged.get("host_prior_rate", fallback.shrunk_booking_rate))
    breed = float(bridged.get("breed_oof_score", 0.4))
    score = 0.45 * prior + 0.30 * breed + 0.25 * occ
    return round(max(0.0, min(1.0, score)), 6)


def assemble_packet_dict(
    ledger_id: str,
    norm_slice: NormalizedSlice,
    quarantine: QuarantineDecision,
    fallback: ColdStartFallbackResult,
    bridge_report: BridgeApplicationReport,
    config_digest: str,
    snapshot_key: str,
    cache_hit: bool,
) -> RankingFeaturePacket:
    """Construct RankingFeaturePacket from subpackage outputs."""
    diags: list[str] = []
    for item in (
        *norm_slice.diagnostics,
        *quarantine.reason_codes,
        *fallback.fallback_reasons,
        *bridge_report.applied_rules,
    ):
        if item not in diags:
            diags.append(item)

    score_hint = compute_ranking_score_hint(bridge_report.bridged_features, fallback, quarantine)
    return RankingFeaturePacket(
        ledger_id=ledger_id,
        host_id=norm_slice.host_id,
        view_id=bridge_report.target_view_id,
        view_version=bridge_report.target_version,
        schema_digest=bridge_report.schema_digest,
        config_digest=config_digest,
        snapshot_key=snapshot_key,
        cache_hit=cache_hit,
        quarantine_status=quarantine.status,
        allow_serving=quarantine.allow_serving and not fallback.ood_rejected,
        is_cold_start=fallback.is_cold_start,
        ood_rejected=fallback.ood_rejected,
        bridged_features={k: round(float(v), 6) for k, v in bridge_report.bridged_features.items()},
        ranking_score_hint=score_hint,
        diagnostics=tuple(diags),
    )


def compute_replay_audit(
    recorded_row: Mapping[str, Any],
    replayed_packet: RankingFeaturePacket,
) -> LedgerReplayAudit:
    """Compare stored WAL ledger packet against replayed packet for drift detection."""
    recorded_payload = json.loads(str(recorded_row["packet_json"]))
    recorded_feats: dict[str, float] = recorded_payload.get("bridged_features", {})
    replayed_feats = replayed_packet.bridged_features

    all_keys = set(recorded_feats.keys()) | set(replayed_feats.keys())
    max_diff = 0.0
    for key in all_keys:
        diff = abs(float(recorded_feats.get(key, 0.0)) - float(replayed_feats.get(key, 0.0)))
        if diff > max_diff:
            max_diff = diff

    replayed_digest = stable_json_digest(replayed_packet.bridged_features)
    recorded_digest = str(recorded_row["packet_digest"])
    digest_match = recorded_digest == replayed_digest and str(recorded_row["view_id"]) == replayed_packet.view_id

    if digest_match and max_diff <= 1e-6:
        drift = "EXACT_REPLAY_MATCH"
    elif str(recorded_row["view_id"]) != replayed_packet.view_id:
        drift = "VIEW_VERSION_DRIFT"
    else:
        drift = "FEATURE_VALUE_DRIFT"

    return LedgerReplayAudit(
        ledger_id=str(recorded_row["ledger_id"]),
        host_id=str(recorded_row["host_id"]),
        recorded_view_id=str(recorded_row["view_id"]),
        replayed_view_id=replayed_packet.view_id,
        recorded_digest=recorded_digest,
        replayed_digest=replayed_digest,
        digest_match=digest_match,
        feature_max_abs_diff=round(max_diff, 8),
        drift_status=drift,
    )
