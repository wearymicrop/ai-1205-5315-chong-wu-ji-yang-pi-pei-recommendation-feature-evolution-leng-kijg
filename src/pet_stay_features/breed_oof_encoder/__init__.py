"""Strict Out-of-Fold Bayesian-smoothed target encoder for breed and cage tiers."""

from pet_stay_features.breed_oof_encoder.contracts import (
    BreedEncodingResult,
    OOFEncodedRow,
    OOFEncoderArtifact,
    OOFStayRecord,
)
from pet_stay_features.breed_oof_encoder.service import BreedOofEncoderService

__all__ = [
    "BreedEncodingResult",
    "BreedOofEncoderService",
    "OOFEncodedRow",
    "OOFEncoderArtifact",
    "OOFStayRecord",
]
