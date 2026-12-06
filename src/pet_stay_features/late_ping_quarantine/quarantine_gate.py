"""Watermark lag evaluation, physical sensor checks, and diagonal Mahalanobis OOD detector."""

from __future__ import annotations

import math
from typing import Mapping, Sequence

from pet_stay_features.core.kennel_wal import parse_utc_timestamp
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice
from pet_stay_features.late_ping_quarantine.contracts import (
    QuarantineDecision,
    QuarantineSummary,
    SensorBoundRule,
)

IN_DISTRIBUTION_BREEDS = frozenset({"CORGI", "POODLE", "SHIBA", "GOLDEN", "SAMOYED", "RAGDOLL", "BRITISH_SHORTHAIR"})

DEFAULT_SENSOR_RULES: tuple[SensorBoundRule, ...] = (
    SensorBoundRule("temp_c", 10.0, 35.0, "TEMP_SENSOR_OUT_OF_RANGE"),
    SensorBoundRule("humidity_pct", 15.0, 88.0, "HUMIDITY_SENSOR_OUT_OF_RANGE"),
    SensorBoundRule("response_sec", 0.0, 3600.0, "RESPONSE_LATENCY_SPIKE"),
)

DEFAULT_CITY_LAG_ALLOWANCE_SEC: dict[str, int] = {
    "SH": 900,
    "BJ": 900,
    "HZ": 1020,
    "CD": 1080,
}


def compute_diagonal_mahalanobis(norm_slice: NormalizedSlice) -> float:
    """Compute L2 diagonal Mahalanobis norm from standardized kennel z-features."""
    if not norm_slice.z_features:
        return 0.0
    sq_sum = 0.0
    for val in norm_slice.z_features.values():
        if math.isfinite(val):
            sq_sum += val * val
        else:
            sq_sum += 100.0
    return math.sqrt(sq_sum / max(len(norm_slice.z_features), 1))


def inspect_sensor_plausibility(
    norm_slice: NormalizedSlice,
    rules: Sequence[SensorBoundRule] = DEFAULT_SENSOR_RULES,
) -> tuple[str, ...]:
    """Verify physical sensor bounds on response latency, temperature, and humidity."""
    metric_values = {
        "temp_c": norm_slice.temp_c,
        "humidity_pct": norm_slice.humidity_pct,
        "response_sec": norm_slice.response_sec,
    }
    violations: list[str] = []
    for rule in rules:
        observed = metric_values.get(rule.metric_name)
        if observed is None or not math.isfinite(observed):
            violations.append(rule.reason_code)
        elif observed < rule.min_value or observed > rule.max_value:
            violations.append(rule.reason_code)
    return tuple(violations)


def resolve_effective_lag_limit(
    city_code: str,
    base_max_sec: int,
    city_overrides: Mapping[str, int] | None = None,
) -> int:
    """Resolve effective watermark lag budget considering regional edge clock skew."""
    overrides = city_overrides or DEFAULT_CITY_LAG_ALLOWANCE_SEC
    city_limit = overrides.get(city_code.upper(), base_max_sec)
    return max(int(base_max_sec), int(city_limit))


def evaluate_host_quarantine(
    norm_slice: NormalizedSlice,
    watermark_utc: str,
    late_watermark_max_sec: int = 900,
    ood_mahalanobis_threshold: float = 3.8,
    sensor_rules: Sequence[SensorBoundRule] = DEFAULT_SENSOR_RULES,
) -> QuarantineDecision:
    """Classify one normalized host telemetry ping as healthy, late, empty, or OOD."""
    reasons: list[str] = []
    wm_dt = parse_utc_timestamp(watermark_utc)
    ping_dt = parse_utc_timestamp(norm_slice.ping_ts)
    lag_sec = (wm_dt - ping_dt).total_seconds()
    lag_limit = resolve_effective_lag_limit(norm_slice.city_code, late_watermark_max_sec)
    maha = compute_diagonal_mahalanobis(norm_slice)
    sensor_violations = inspect_sensor_plausibility(norm_slice, rules=sensor_rules)

    if "EMPTY_CAGE_BUCKET" in norm_slice.diagnostics:
        reasons.append("EMPTY_CAGE_BUCKET")
    if lag_sec > float(lag_limit):
        reasons.append("LATE_PING_WATERMARK")
    if maha > ood_mahalanobis_threshold or sensor_violations:
        reasons.append("OOD_HOST_REJECTED")
    if norm_slice.breed_group not in IN_DISTRIBUTION_BREEDS and norm_slice.stay_count == 0:
        if "OOD_HOST_REJECTED" not in reasons:
            reasons.append("OOD_BREED_UNSEEN")

    if "OOD_HOST_REJECTED" in reasons or "EMPTY_CAGE_BUCKET" in reasons:
        status = "QUARANTINED_OOD" if "OOD_HOST_REJECTED" in reasons else "QUARANTINED_EMPTY"
        allow = False
    elif "LATE_PING_WATERMARK" in reasons:
        status = "QUARANTINED_LATE"
        allow = False
    elif reasons:
        status = "DEGRADED_FALLBACK"
        allow = True
    else:
        status = "HEALTHY"
        allow = True

    return QuarantineDecision(
        host_id=norm_slice.host_id,
        status=status,
        allow_serving=allow,
        lag_seconds=lag_sec,
        effective_lag_limit_sec=lag_limit,
        mahalanobis_distance=round(maha, 6),
        sensor_violations=sensor_violations,
        reason_codes=tuple(reasons),
    )


def evaluate_batch_quarantine(
    slices: Sequence[NormalizedSlice],
    watermark_utc: str,
    late_watermark_max_sec: int = 900,
    ood_mahalanobis_threshold: float = 3.8,
    sensor_rules: Sequence[SensorBoundRule] = DEFAULT_SENSOR_RULES,
) -> QuarantineSummary:
    """Evaluate quarantine independently per host so batch composition never alters decisions."""
    decisions = tuple(
        evaluate_host_quarantine(
            item,
            watermark_utc=watermark_utc,
            late_watermark_max_sec=late_watermark_max_sec,
            ood_mahalanobis_threshold=ood_mahalanobis_threshold,
            sensor_rules=sensor_rules,
        )
        for item in slices
    )
    healthy = sum(1 for d in decisions if d.status == "HEALTHY")
    empty_cnt = sum(1 for d in decisions if "EMPTY_CAGE_BUCKET" in d.reason_codes)
    late_cnt = sum(1 for d in decisions if "LATE_PING_WATERMARK" in d.reason_codes)
    ood_cnt = sum(1 for d in decisions if "OOD_HOST_REJECTED" in d.reason_codes)
    max_maha = max((d.mahalanobis_distance for d in decisions), default=0.0)
    quarantined = len(decisions) - healthy
    return QuarantineSummary(
        decisions=decisions,
        healthy_count=healthy,
        quarantined_count=quarantined,
        empty_bucket_count=empty_cnt,
        late_count=late_cnt,
        ood_count=ood_cnt,
        max_mahalanobis=max_maha,
    )
