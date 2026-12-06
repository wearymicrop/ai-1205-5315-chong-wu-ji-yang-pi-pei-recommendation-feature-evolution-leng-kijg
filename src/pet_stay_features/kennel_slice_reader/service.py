"""Service facade for kennel telemetry slice normalization and Welford standardization."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from pet_stay_features.kennel_slice_reader.contracts import (
    KennelSlice,
    NormalizedSlice,
    TelemetrySliceBatch,
    WelfordStats,
)
from pet_stay_features.kennel_slice_reader.ping_parser import (
    DEFAULT_REFERENCE_STATS,
    coerce_kennel_slice,
    normalize_slice_batch,
    normalize_slice_single,
    standardize_welford,
)


class KennelSliceReaderService:
    """Stateless inference-time telemetry parser and Welford standardizer."""

    def __init__(
        self,
        reference_stats: Mapping[str, tuple[float, float]] | None = None,
        variance_eps: float = 1e-6,
    ) -> None:
        self.reference_stats = dict(reference_stats or DEFAULT_REFERENCE_STATS)
        self.variance_eps = variance_eps

    def parse_single(self, raw_slice: KennelSlice | Mapping[str, Any]) -> NormalizedSlice:
        """Normalize a single kennel telemetry slice with locked reference stats."""
        parsed = coerce_kennel_slice(raw_slice)
        return normalize_slice_single(
            parsed,
            reference_stats=self.reference_stats,
            eps=self.variance_eps,
        )

    def parse_batch(self, raw_slices: Sequence[KennelSlice | Mapping[str, Any]]) -> TelemetrySliceBatch:
        """Normalize a batch of kennel slices, ignoring padded entries identically to batch=1."""
        return normalize_slice_batch(
            raw_slices,
            reference_stats=self.reference_stats,
            eps=self.variance_eps,
        )

    def standardize_series(self, values: Sequence[float]) -> tuple[list[float], WelfordStats]:
        """Standardize an arbitrary numeric telemetry series via single-pass Welford."""
        return standardize_welford(values, eps=self.variance_eps)
