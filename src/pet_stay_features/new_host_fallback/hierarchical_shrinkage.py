"""Hierarchical empirical Bayes shrinkage, temperature calibration, and OOD energy gate."""

from __future__ import annotations

import math
from typing import Sequence

from pet_stay_features.breed_oof_encoder.contracts import BreedEncodingResult
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice
from pet_stay_features.late_ping_quarantine.contracts import QuarantineDecision
from pet_stay_features.new_host_fallback.contracts import (
    ColdStartFallbackResult,
    HierarchicalPriorTable,
)


def default_hierarchical_priors() -> HierarchicalPriorTable:
    """Build baseline city x cage-tier priors for cold-start shrinkage."""
    return HierarchicalPriorTable(
        city_tier_priors={
            "SH::SUITE_L": 0.46,
            "SH::STD_M": 0.41,
            "BJ::STD_M": 0.39,
            "BJ::VIP_XL": 0.48,
            "HZ::STD_M": 0.42,
        },
        city_priors={
            "SH": 0.43,
            "BJ": 0.41,
            "HZ": 0.40,
        },
        default_prior=0.38,
    )


def stable_logsumexp(logits: Sequence[float]) -> float:
    """Compute numerically stable logsumexp via max-shift."""
    if not logits:
        return 0.0
    m = max(logits)
    acc = sum(math.exp(x - m) for x in logits)
    return m + math.log(max(acc, 1e-300))


def temperature_calibrated_energy(
    logits: Sequence[float],
    temperature: float,
) -> tuple[float, float]:
    """Return (max_calibrated_prob, Helmholtz_free_energy) under temperature T."""
    t = max(float(temperature), 1e-3)
    scaled = [float(x) / t for x in logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(x - lse) for x in scaled]
    free_energy = -t * lse
    return max(probs), free_energy


def evaluate_cold_start_fallback(
    norm_slice: NormalizedSlice,
    breed_res: BreedEncodingResult,
    quarantine: QuarantineDecision,
    priors: HierarchicalPriorTable,
    min_stays: int = 8,
    credibility_m: float = 10.0,
    temperature: float = 1.25,
    ood_energy_threshold: float = -0.45,
) -> ColdStartFallbackResult:
    """Blend low-support host rate with hierarchical prior and apply calibrated OOD gate."""
    reasons: list[str] = []
    ct_key = f"{norm_slice.city_code}::{norm_slice.cage_tier}"
    if ct_key in priors.city_tier_priors:
        hier_prior = priors.city_tier_priors[ct_key]
    elif norm_slice.city_code in priors.city_priors:
        hier_prior = priors.city_priors[norm_slice.city_code]
    else:
        hier_prior = priors.default_prior

    blended_prior = 0.65 * hier_prior + 0.35 * breed_res.breed_oof_score
    is_cold = norm_slice.stay_count < min_stays
    if is_cold:
        reasons.append("NEW_HOST_COLD_START")
    if norm_slice.stay_count == 0:
        reasons.append("ZERO_STAY_HISTORY")

    weight = float(norm_slice.stay_count) / float(norm_slice.stay_count + max(credibility_m, 1e-6))
    shrunk_rate = weight * norm_slice.raw_booking_rate + (1.0 - weight) * blended_prior

    # Build discriminative logits reflecting telemetry quality vs anomaly energy
    comfort_penalty = abs(norm_slice.z_features.get("temp_c", 0.0)) + abs(norm_slice.z_features.get("humidity_pct", 0.0))
    latency_penalty = max(0.0, norm_slice.z_features.get("response_sec", 0.0))
    anomaly_mag = comfort_penalty + latency_penalty

    logit_accept = 2.4 * shrunk_rate + 1.2 * norm_slice.vacancy_rate - 0.95 * anomaly_mag
    logit_caution = 0.5 - 0.4 * anomaly_mag
    logit_reject = -1.2 + 0.35 * anomaly_mag
    if quarantine.status.startswith("QUARANTINED"):
        logit_accept -= 2.5
        logit_caution -= 1.8

    conf, energy = temperature_calibrated_energy(
        (logit_accept, logit_caution, logit_reject),
        temperature=temperature,
    )
    ood_rejected = energy > ood_energy_threshold or quarantine.status == "QUARANTINED_OOD"
    if ood_rejected:
        reasons.append("OOD_HOST_REJECTED")

    return ColdStartFallbackResult(
        host_id=norm_slice.host_id,
        is_cold_start=is_cold,
        credibility_weight=round(weight, 6),
        hierarchical_prior=round(blended_prior, 6),
        shrunk_booking_rate=round(shrunk_rate, 6),
        calibrated_confidence=round(conf, 6),
        free_energy=round(energy, 6),
        ood_rejected=ood_rejected,
        fallback_reasons=tuple(reasons),
    )
