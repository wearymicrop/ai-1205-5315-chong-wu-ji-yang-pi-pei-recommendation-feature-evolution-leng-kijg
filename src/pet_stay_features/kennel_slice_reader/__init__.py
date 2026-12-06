"""Kennel telemetry slice reader with Welford standardization and batch-invariant masking."""

from pet_stay_features.kennel_slice_reader.contracts import (
    KennelSlice,
    NormalizedSlice,
    TelemetrySliceBatch,
    WelfordStats,
)
from pet_stay_features.kennel_slice_reader.service import KennelSliceReaderService

__all__ = [
    "KennelSlice",
    "KennelSliceReaderService",
    "NormalizedSlice",
    "TelemetrySliceBatch",
    "WelfordStats",
]
