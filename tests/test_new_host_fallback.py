"""Unit tests for new_host_fallback (hierarchical shrinkage, zero-stay guard, OOD energy)."""

from __future__ import annotations

import unittest

from pet_stay_features.breed_oof_encoder import BreedOofEncoderService
from pet_stay_features.core.kennel_wal import PetStayPolicy
from pet_stay_features.kennel_slice_reader import KennelSlice, KennelSliceReaderService
from pet_stay_features.late_ping_quarantine import LatePingQuarantineService
from pet_stay_features.new_host_fallback import NewHostFallbackService


class TestNewHostFallback(unittest.TestCase):
    """Verify cold-start shrinkage, zero-stay protection, OOD energy rejection, and batch invariance."""

    def setUp(self) -> None:
        self.policy = PetStayPolicy()
        self.reader = KennelSliceReaderService(variance_eps=self.policy.welford_variance_eps)
        self.quarantine = LatePingQuarantineService(self.policy)
        self.oof = BreedOofEncoderService(smoothing_m=self.policy.oof_smoothing_m)
        self.svc = NewHostFallbackService(self.policy)
        self.wm = "2026-12-05T10:00:00Z"

    def _run_one(self, slc: KennelSlice):
        norm = self.reader.parse_single(slc)
        q = self.quarantine.assess_host(norm, self.wm)
        b = self.oof.encode_slice(norm)
        return self.svc.fallback_single(norm, b, q)

    def test_zero_stay_new_host_shrinks_purely_to_hierarchical_prior(self) -> None:
        """stay_count=0 yields weight=0 and shrunk_booking_rate == hierarchical_prior."""
        res = self._run_one(
            KennelSlice("h-zero", "SH", "SUITE_L", "CORGI", 5, 10, 40.0, 23.0, 50.0, 0, 0, "2026-12-05T09:58:00Z")
        )
        self.assertTrue(res.is_cold_start)
        self.assertEqual(res.credibility_weight, 0.0)
        self.assertAlmostEqual(res.shrunk_booking_rate, res.hierarchical_prior, places=6)
        self.assertIn("ZERO_STAY_HISTORY", res.fallback_reasons)

    def test_mature_host_receives_higher_credibility_than_new_host(self) -> None:
        new_res = self._run_one(
            KennelSlice("h-new", "SH", "STD_M", "POODLE", 4, 8, 40.0, 23.0, 50.0, 2, 2, "2026-12-05T09:58:00Z")
        )
        mature_res = self._run_one(
            KennelSlice("h-mat", "SH", "STD_M", "POODLE", 4, 8, 40.0, 23.0, 50.0, 80, 60, "2026-12-05T09:58:00Z")
        )
        self.assertTrue(new_res.is_cold_start)
        self.assertFalse(mature_res.is_cold_start)
        self.assertGreater(mature_res.credibility_weight, new_res.credibility_weight)

    def test_ood_anomalous_host_triggers_calibrated_energy_rejection(self) -> None:
        """OOD temperature/latency anomaly triggers OOD_HOST_REJECTED."""
        res = self._run_one(
            KennelSlice("h-ood", "HZ", "VIP_XL", "UNKNOWN_PET", 1, 10, 9500.0, 44.0, 96.0, 0, 0, "2026-12-05T09:58:00Z")
        )
        self.assertTrue(res.ood_rejected)
        self.assertIn("OOD_HOST_REJECTED", res.fallback_reasons)

    def test_healthy_host_is_not_ood_rejected_and_confidence_bounded(self) -> None:
        res = self._run_one(
            KennelSlice("h-ok", "SH", "SUITE_L", "CORGI", 6, 12, 35.0, 23.0, 51.0, 40, 22, "2026-12-05T09:58:00Z")
        )
        self.assertFalse(res.ood_rejected)
        self.assertGreater(res.calibrated_confidence, 0.0)
        self.assertLessEqual(res.calibrated_confidence, 1.0)

    def test_unknown_city_falls_back_to_default_prior(self) -> None:
        res = self._run_one(
            KennelSlice("h-cd", "CD", "MINI_S", "CORGI", 3, 5, 40.0, 23.0, 50.0, 0, 0, "2026-12-05T09:58:00Z")
        )
        self.assertTrue(res.is_cold_start)
        self.assertGreater(res.hierarchical_prior, 0.0)

    def test_batch_fallback_matches_single_fallback(self) -> None:
        """fallback_batch matches fallback_single elementwise."""
        s1 = KennelSlice("h-a", "SH", "SUITE_L", "CORGI", 5, 10, 40.0, 23.0, 50.0, 3, 1, "2026-12-05T09:58:00Z")
        s2 = KennelSlice("h-b", "BJ", "STD_M", "SHIBA", 2, 10, 50.0, 22.0, 51.0, 20, 8, "2026-12-05T09:58:00Z")
        norms = self.reader.parse_batch([s1, s2]).active_slices
        quars = self.quarantine.assess_batch(norms, self.wm).decisions
        breeds = self.oof.encode_batch(norms)
        batch_res = self.svc.fallback_batch(norms, breeds, quars)
        self.assertEqual(batch_res[0].shrunk_booking_rate, self._run_one(s1).shrunk_booking_rate)
        self.assertEqual(batch_res[1].free_energy, self._run_one(s2).free_energy)
