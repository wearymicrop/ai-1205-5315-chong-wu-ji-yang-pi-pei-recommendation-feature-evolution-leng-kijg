"""Welford single-pass online reduction and batch-invariant telemetry parsing."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from pet_stay_features.kennel_slice_reader.contracts import (
    KennelSlice,
    NormalizedSlice,
    TelemetrySliceBatch,
    WelfordStats,
)

DEFAULT_REFERENCE_STATS: dict[str, tuple[float, float]] = {
    "vacancy_rate": (0.42, 0.22),
    "response_sec": (65.0, 45.0),
    "temp_c": (23.0, 2.5),
    "humidity_pct": (52.0, 10.0),
}


class OnlineWelfordAccumulator:
    """Numerically stable single-pass Welford mean and variance tracker."""

    def __init__(self, feature_name: str, eps: float = 1e-6) -> None:
        self.feature_name = feature_name
        self.eps = max(eps, 1e-12)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        """Incorporate one finite observation using centered Welford recurrence."""
        if not math.isfinite(value):
            return
        self.count += 1
        delta = value - self.mean
        self.mean += delta / self.count
        delta2 = value - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Sequence[float]) -> None:
        """Stream a sequence of values through Welford update."""
        for val in values:
            self.update(val)

    def snapshot(self) -> WelfordStats:
        """Compute non-negative variance and stabilized std = sqrt(var + eps)."""
        if self.count <= 0:
            return WelfordStats(
                feature_name=self.feature_name,
                count=0,
                mean=0.0,
                m2=0.0,
                variance=0.0,
                std=math.sqrt(self.eps),
            )
        variance = max(self.m2 / self.count, 0.0)
        std = math.sqrt(variance + self.eps)
        return WelfordStats(
            feature_name=self.feature_name,
            count=self.count,
            mean=self.mean,
            m2=self.m2,
            variance=variance,
            std=std,
        )


def standardize_welford(values: Sequence[float], eps: float = 1e-6) -> tuple[list[float], WelfordStats]:
    """Center and scale values using Welford single-pass statistics with eps inside sqrt."""
    acc = OnlineWelfordAccumulator("vector", eps=eps)
    acc.update_many(values)
    stats = acc.snapshot()
    normalized = [(float(v) - stats.mean) / stats.std for v in values]
    return normalized, stats


def coerce_kennel_slice(raw: KennelSlice | Mapping[str, Any]) -> KennelSlice:
    """Convert raw mapping or KennelSlice into validated KennelSlice contract."""
    if isinstance(raw, KennelSlice):
        return raw
    return KennelSlice(
        host_id=str(raw.get("host_id", "")).strip(),
        city_code=str(raw.get("city_code", "UNKNOWN")).strip().upper() or "UNKNOWN",
        cage_tier=str(raw.get("cage_tier", "STD_M")).strip().upper() or "STD_M",
        breed_group=str(raw.get("breed_group", "MIXED")).strip().upper() or "MIXED",
        vacant_cages=int(raw.get("vacant_cages", 0)),
        total_cages=int(raw.get("total_cages", 0)),
        response_sec=float(raw.get("response_sec", 0.0)),
        temp_c=float(raw.get("temp_c", 22.0)),
        humidity_pct=float(raw.get("humidity_pct", 50.0)),
        stay_count=max(0, int(raw.get("stay_count", 0))),
        booked_count=max(0, int(raw.get("booked_count", 0))),
        ping_ts=str(raw.get("ping_ts", "2026-12-05T00:00:00Z")).strip(),
        is_pad=bool(raw.get("is_pad", False)),
    )


def normalize_slice_single(
    item: KennelSlice,
    reference_stats: Mapping[str, tuple[float, float]] | None = None,
    eps: float = 1e-6,
) -> NormalizedSlice:
    """Normalize one KennelSlice using locked inference reference stats."""
    refs = reference_stats or DEFAULT_REFERENCE_STATS
    diagnostics: list[str] = []

    if item.total_cages <= 0:
        vacancy_rate = 0.0
        diagnostics.append("EMPTY_CAGE_BUCKET")
    else:
        clamped_vacant = max(0, min(item.vacant_cages, item.total_cages))
        if clamped_vacant != item.vacant_cages:
            diagnostics.append("VACANCY_CLAMPED")
        vacancy_rate = clamped_vacant / float(item.total_cages)

    if item.stay_count <= 0:
        raw_booking_rate = 0.0
        diagnostics.append("ZERO_STAY_HISTORY")
    else:
        clamped_booked = max(0, min(item.booked_count, item.stay_count))
        raw_booking_rate = clamped_booked / float(item.stay_count)

    raw_map = {
        "vacancy_rate": vacancy_rate,
        "response_sec": max(0.0, float(item.response_sec)),
        "temp_c": float(item.temp_c),
        "humidity_pct": float(item.humidity_pct),
    }
    z_features: dict[str, float] = {}
    for fname, val in raw_map.items():
        ref_mean, ref_std = refs.get(fname, (0.0, 1.0))
        denom = math.sqrt((ref_std * ref_std) + max(eps, 1e-12))
        z_features[fname] = (val - ref_mean) / denom

    return NormalizedSlice(
        host_id=item.host_id,
        city_code=item.city_code,
        cage_tier=item.cage_tier,
        breed_group=item.breed_group,
        vacancy_rate=vacancy_rate,
        raw_booking_rate=raw_booking_rate,
        response_sec=raw_map["response_sec"],
        temp_c=raw_map["temp_c"],
        humidity_pct=raw_map["humidity_pct"],
        stay_count=item.stay_count,
        booked_count=item.booked_count,
        ping_ts=item.ping_ts,
        z_features=z_features,
        diagnostics=tuple(diagnostics),
    )


def normalize_slice_batch(
    slices: Sequence[KennelSlice | Mapping[str, Any]],
    reference_stats: Mapping[str, tuple[float, float]] | None = None,
    eps: float = 1e-6,
) -> TelemetrySliceBatch:
    """Normalize a batch while strictly masking padded entries and locking per-sample stats."""
    active_results: list[NormalizedSlice] = []
    padded_count = 0
    batch_diags: list[str] = []

    accumulators = {
        "vacancy_rate": OnlineWelfordAccumulator("vacancy_rate", eps=eps),
        "response_sec": OnlineWelfordAccumulator("response_sec", eps=eps),
        "temp_c": OnlineWelfordAccumulator("temp_c", eps=eps),
        "humidity_pct": OnlineWelfordAccumulator("humidity_pct", eps=eps),
    }

    for entry in slices:
        parsed = coerce_kennel_slice(entry)
        if parsed.is_pad or not parsed.host_id:
            padded_count += 1
            continue
        norm = normalize_slice_single(parsed, reference_stats=reference_stats, eps=eps)
        active_results.append(norm)
        accumulators["vacancy_rate"].update(norm.vacancy_rate)
        accumulators["response_sec"].update(norm.response_sec)
        accumulators["temp_c"].update(norm.temp_c)
        accumulators["humidity_pct"].update(norm.humidity_pct)
        for d in norm.diagnostics:
            if d not in batch_diags:
                batch_diags.append(d)

    welford_summary = {name: acc.snapshot() for name, acc in accumulators.items()}
    return TelemetrySliceBatch(
        active_slices=tuple(active_results),
        padded_count=padded_count,
        welford_stats=welford_summary,
        diagnostics=tuple(batch_diags),
    )
