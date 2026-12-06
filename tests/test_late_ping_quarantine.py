"""Unit tests for late_ping_quarantine (watermark lag, empty cage bucket, OOD isolation)."""

from __future__ import annotations

import unittest

from pet_stay_features.core.kennel_wal import PetStayPolicy
from pet_stay_features.kennel_slice_reader import KennelSlice, KennelSliceReaderService
from pet_stay_features.late_ping_quarantine import LatePingQuarantineService


class TestLatePingQuarantine(unittest.TestCase):
    """Verify late watermark isolation, empty cage protection, and OOD host rejection."""

    def setUp(self) -> None:
        self.policy = PetStayPolicy()
        self.reader = KennelSliceReaderService(variance_eps=self.policy.welford_variance_eps)
        self.svc = LatePingQuarantineService(self.policy)
        self.watermark = "2026-12-05T10:00:00Z"

    def test_healthy_host_passes_quarantine(self) -> None:
        norm = self.reader.parse_single(
            KennelSlice("h-ok", "SH", "SUITE_L", "CORGI", 4, 12, 40.0, 23.0, 50.0, 30, 14, "2026-12-05T09:57:00Z")
        )
        res = self.svc.assess_host(norm, self.watermark)
        self.assertEqual(res.status, "HEALTHY")
        self.assertTrue(res.allow_serving)
        self.assertEqual(res.reason_codes, ())

    def test_late_watermark_ping_quarantined(self) -> None:
        norm = self.reader.parse_single(
            KennelSlice("h-late", "BJ", "STD_M", "SHIBA", 3, 10, 55.0, 22.0, 52.0, 12, 4, "2026-12-05T09:00:00Z")
        )
        res = self.svc.assess_host(norm, self.watermark)
        self.assertEqual(res.status, "QUARANTINED_LATE")
        self.assertFalse(res.allow_serving)
        self.assertIn("LATE_PING_WATERMARK", res.reason_codes)

    def test_ood_extreme_telemetry_rejected(self) -> None:
        """extreme response_sec/temp_c/humidity triggers OOD_HOST_REJECTED."""
        norm = self.reader.parse_single(
            KennelSlice("h-ood", "HZ", "VIP_XL", "CORGI", 2, 10, 9500.0, 42.0, 95.0, 20, 5, "2026-12-05T09:59:00Z")
        )
        res = self.svc.assess_host(norm, self.watermark)
        self.assertEqual(res.status, "QUARANTINED_OOD")
        self.assertFalse(res.allow_serving)
        self.assertIn("OOD_HOST_REJECTED", res.reason_codes)

    def test_empty_cage_bucket_quarantined_without_crash(self) -> None:
        """total_cages=0 triggers QUARANTINED_EMPTY cleanly."""
        norm = self.reader.parse_single(
            KennelSlice("h-zero", "SH", "STD_M", "POODLE", 0, 0, 45.0, 23.0, 50.0, 0, 0, "2026-12-05T09:59:00Z")
        )
        res = self.svc.assess_host(norm, self.watermark)
        self.assertEqual(res.status, "QUARANTINED_EMPTY")
        self.assertFalse(res.allow_serving)
        self.assertIn("EMPTY_CAGE_BUCKET", res.reason_codes)

    def test_unseen_breed_with_zero_stays_degraded_fallback(self) -> None:
        norm = self.reader.parse_single(
            KennelSlice("h-unseen", "SH", "STD_M", "CAPYBARA", 2, 5, 45.0, 23.0, 50.0, 0, 0, "2026-12-05T09:59:00Z")
        )
        res = self.svc.assess_host(norm, self.watermark)
        self.assertEqual(res.status, "DEGRADED_FALLBACK")
        self.assertTrue(res.allow_serving)
        self.assertIn("OOD_BREED_UNSEEN", res.reason_codes)

    def test_batch_quarantine_matches_single_assessments(self) -> None:
        """batch quarantine counts and verdicts match single-host assessments."""
        raws = [
            KennelSlice("h-1", "SH", "SUITE_L", "CORGI", 4, 10, 40.0, 23.0, 50.0, 20, 9, "2026-12-05T09:58:00Z"),
            KennelSlice("h-2", "BJ", "STD_M", "SHIBA", 2, 10, 9000.0, 40.0, 90.0, 5, 1, "2026-12-05T09:58:00Z"),
        ]
        norms = self.reader.parse_batch(raws).active_slices
        summary = self.svc.assess_batch(norms, self.watermark)
        self.assertEqual(summary.healthy_count, 1)
        self.assertEqual(summary.quarantined_count, 1)
        self.assertEqual(summary.decisions[0].status, self.svc.assess_host(norms[0], self.watermark).status)
