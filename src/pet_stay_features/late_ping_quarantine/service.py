"""Service facade for late telemetry quarantine and OOD host isolation."""

from __future__ import annotations

from typing import Sequence

from pet_stay_features.core.kennel_wal import PetStayPolicy
from pet_stay_features.kennel_slice_reader.contracts import NormalizedSlice
from pet_stay_features.late_ping_quarantine.contracts import (
    QuarantineDecision,
    QuarantineSummary,
    SensorBoundRule,
)
from pet_stay_features.late_ping_quarantine.quarantine_gate import (
    DEFAULT_SENSOR_RULES,
    evaluate_batch_quarantine,
    evaluate_host_quarantine,
)


class LatePingQuarantineService:
    """Applies watermark freshness, sensor plausibility, empty-bucket guards, and OOD checks."""

    def __init__(
        self,
        policy: PetStayPolicy | None = None,
        sensor_rules: Sequence[SensorBoundRule] = DEFAULT_SENSOR_RULES,
    ) -> None:
        self.policy = policy or PetStayPolicy()
        self.sensor_rules = tuple(sensor_rules)

    def assess_host(self, norm_slice: NormalizedSlice, watermark_utc: str) -> QuarantineDecision:
        """Assess a single normalized telemetry slice against watermark and OOD gates."""
        return evaluate_host_quarantine(
            norm_slice,
            watermark_utc=watermark_utc,
            late_watermark_max_sec=self.policy.late_watermark_max_sec,
            ood_mahalanobis_threshold=self.policy.ood_mahalanobis_threshold,
            sensor_rules=self.sensor_rules,
        )

    def assess_batch(self, slices: Sequence[NormalizedSlice], watermark_utc: str) -> QuarantineSummary:
        """Assess a batch of normalized slices independently per host."""
        return evaluate_batch_quarantine(
            slices,
            watermark_utc=watermark_utc,
            late_watermark_max_sec=self.policy.late_watermark_max_sec,
            ood_mahalanobis_threshold=self.policy.ood_mahalanobis_threshold,
            sensor_rules=self.sensor_rules,
        )
