"""Service facade for cold-start hierarchical shrinkage and OOD calibration."""

from __future__ import annotations

from typing import Sequence

from pet_stay_features.breed_oof_encoder.contracts import BreedEncodingResult
from pet_stay_features.core.kennel_wal import PetStayPolicy
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice
from pet_stay_features.late_ping_quarantine.contracts import QuarantineDecision
from pet_stay_features.new_host_fallback.contracts import (
    ColdStartFallbackResult,
    HierarchicalPriorTable,
)
from pet_stay_features.new_host_fallback.hierarchical_shrinkage import (
    default_hierarchical_priors,
    evaluate_cold_start_fallback,
)


class NewHostFallbackService:
    """Applies hierarchical cold-start shrinkage and calibrated OOD rejection."""

    def __init__(
        self,
        policy: PetStayPolicy | None = None,
        priors: HierarchicalPriorTable | None = None,
    ) -> None:
        self.policy = policy or PetStayPolicy()
        self.priors = priors or default_hierarchical_priors()

    def fallback_single(
        self,
        norm_slice: NormalizedSlice,
        breed_res: BreedEncodingResult,
        quarantine: QuarantineDecision,
    ) -> ColdStartFallbackResult:
        """Compute cold-start shrinkage and OOD energy verdict for a single host."""
        return evaluate_cold_start_fallback(
            norm_slice=norm_slice,
            breed_res=breed_res,
            quarantine=quarantine,
            priors=self.priors,
            min_stays=self.policy.cold_start_min_stays,
            credibility_m=self.policy.cold_start_credibility_m,
            temperature=self.policy.calibration_temperature,
            ood_energy_threshold=self.policy.ood_energy_threshold,
        )

    def fallback_batch(
        self,
        slices: Sequence[NormalizedSlice],
        breed_results: Sequence[BreedEncodingResult],
        quarantines: Sequence[QuarantineDecision],
    ) -> list[ColdStartFallbackResult]:
        """Compute cold-start fallback independently per host across a batch."""
        return [
            self.fallback_single(s, b, q)
            for s, b, q in zip(slices, breed_results, quarantines, strict=True)
        ]
