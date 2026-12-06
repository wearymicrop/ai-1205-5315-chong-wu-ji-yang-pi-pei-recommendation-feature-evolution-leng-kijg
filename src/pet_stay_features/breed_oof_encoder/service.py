"""Service facade for Out-of-Fold breed target encoding."""

from __future__ import annotations

from typing import Any, Mapping, Sequence

from pet_stay_features.breed_oof_encoder.contracts import (
    BreedEncodingResult,
    OOFEncoderArtifact,
    OOFStayRecord,
)
from pet_stay_features.breed_oof_encoder.oof_target_encoder import (
    fit_oof_target_encoder,
    score_host_with_oof,
)
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice

DEFAULT_SEED_STAYS: tuple[OOFStayRecord, ...] = (
    OOFStayRecord("seed-01", 0, "CORGI", "SUITE_L", 3, 1),
    OOFStayRecord("seed-02", 0, "CORGI", "SUITE_L", 2, 0),
    OOFStayRecord("seed-03", 1, "CORGI", "SUITE_L", 4, 1),
    OOFStayRecord("seed-04", 1, "POODLE", "STD_M", 2, 1),
    OOFStayRecord("seed-05", 2, "POODLE", "STD_M", 5, 0),
    OOFStayRecord("seed-06", 2, "SHIBA", "STD_M", 3, 1),
    OOFStayRecord("seed-07", 3, "CORGI", "SUITE_L", 3, 1),
    OOFStayRecord("seed-08", 3, "SHIBA", "STD_M", 1, 0),
    OOFStayRecord("seed-09", 4, "POODLE", "STD_M", 3, 1),
    OOFStayRecord("seed-10", 4, "GOLDEN", "VIP_XL", 7, 1),
)


class BreedOofEncoderService:
    """Fits and serves leak-free Out-of-Fold breed x cage_tier target encodings."""

    def __init__(
        self,
        smoothing_m: float = 12.0,
        num_folds: int = 5,
        seed_records: Sequence[OOFStayRecord | Mapping[str, Any]] | None = None,
    ) -> None:
        self.smoothing_m = smoothing_m
        self.num_folds = num_folds
        self.artifact = fit_oof_target_encoder(
            seed_records if seed_records is not None else DEFAULT_SEED_STAYS,
            smoothing_m=self.smoothing_m,
            num_folds=self.num_folds,
        )

    def fit(self, records: Sequence[OOFStayRecord | Mapping[str, Any]]) -> OOFEncoderArtifact:
        """Fit a fresh OOF encoder artifact strictly on training folds."""
        self.artifact = fit_oof_target_encoder(
            records,
            smoothing_m=self.smoothing_m,
            num_folds=self.num_folds,
        )
        return self.artifact

    def encode_slice(self, norm_slice: NormalizedSlice) -> BreedEncodingResult:
        """Encode a single normalized telemetry slice deterministically."""
        return score_host_with_oof(
            self.artifact,
            host_id=norm_slice.host_id,
            breed_group=norm_slice.breed_group,
            cage_tier=norm_slice.cage_tier,
        )

    def encode_batch(self, slices: Sequence[NormalizedSlice]) -> list[BreedEncodingResult]:
        """Encode a batch of slices independently per item for exact batch invariance."""
        return [self.encode_slice(item) for item in slices]
