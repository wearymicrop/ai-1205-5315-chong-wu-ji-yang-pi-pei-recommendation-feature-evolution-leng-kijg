"""Unit tests for kennel_slice_reader (Welford stability, empty bucket, batch invariance)."""

from __future__ import annotations

import math
import unittest

from pet_stay_features.kennel_slice_reader import KennelSlice, KennelSliceReaderService


class TestKennelSliceReader(unittest.TestCase):
    """Verify Welford single-pass reduction, empty cage safety, and batch padding invariance."""

    def setUp(self) -> None:
        self.svc = KennelSliceReaderService(variance_eps=1e-6)

    def test_welford_large_offset_avoids_catastrophic_cancellation(self) -> None:
        """1e5 + small perturbation must yield finite positive std without NaN."""
        series = [100000.0 + i * 0.001 for i in range(10)]
        normalized, stats = self.svc.standardize_series(series)
        self.assertEqual(stats.count, 10)
        self.assertTrue(math.isfinite(stats.variance))
        self.assertGreater(stats.variance, 0.0)
        self.assertAlmostEqual(sum(normalized) / len(normalized), 0.0, places=6)

    def test_welford_constant_zero_variance_uses_eps_guard(self) -> None:
        """constant feature series must not divide by zero."""
        series = [42.5, 42.5, 42.5, 42.5]
        normalized, stats = self.svc.standardize_series(series)
        self.assertEqual(stats.variance, 0.0)
        self.assertAlmostEqual(stats.std, math.sqrt(1e-6), places=9)
        self.assertEqual(normalized, [0.0, 0.0, 0.0, 0.0])

    def test_empty_cage_bucket_zero_total_cages_safe(self) -> None:
        """zero total_cages produces vacancy_rate=0.0 and EMPTY_CAGE_BUCKET code."""
        raw = KennelSlice("h-empty", "SH", "STD_M", "CORGI", 0, 0, 50.0, 23.0, 50.0, 0, 0, "2026-12-05T09:50:00Z")
        norm = self.svc.parse_single(raw)
        self.assertEqual(norm.vacancy_rate, 0.0)
        self.assertEqual(norm.raw_booking_rate, 0.0)
        self.assertIn("EMPTY_CAGE_BUCKET", norm.diagnostics)
        self.assertIn("ZERO_STAY_HISTORY", norm.diagnostics)

    def test_batch_one_vs_padded_batch_invariance(self) -> None:
        """batch=1 single inference matches padded batch=4 outputs within 1e-6."""
        target = KennelSlice("h-target", "SH", "SUITE_L", "CORGI", 5, 12, 38.0, 22.5, 49.0, 20, 9, "2026-12-05T09:55:00Z")
        other = KennelSlice("h-other", "BJ", "VIP_XL", "SHIBA", 1, 20, 180.0, 28.0, 72.0, 10, 2, "2026-12-05T09:56:00Z")
        pad_a = KennelSlice("", "SH", "STD_M", "CORGI", 0, 0, 9999.0, 99.0, 99.0, 0, 0, "2026-12-05T00:00:00Z", is_pad=True)
        pad_b = KennelSlice("pad-2", "BJ", "STD_M", "POODLE", 0, 1, 5000.0, -10.0, 10.0, 0, 0, "2026-12-05T00:00:00Z", is_pad=True)

        single_out = self.svc.parse_single(target)
        batch_out = self.svc.parse_batch([target, pad_a, other, pad_b])
        self.assertEqual(batch_out.padded_count, 2)
        self.assertEqual(len(batch_out.active_slices), 2)
        batched_target = batch_out.active_slices[0]
        for key, single_val in single_out.z_features.items():
            self.assertAlmostEqual(single_val, batched_target.z_features[key], places=7)

    def test_vacancy_clamping_above_total_cages(self) -> None:
        raw = {"host_id": "h-clamp", "vacant_cages": 25, "total_cages": 10, "stay_count": 5, "booked_count": 7}
        norm = self.svc.parse_single(raw)
        self.assertEqual(norm.vacancy_rate, 1.0)
        self.assertEqual(norm.raw_booking_rate, 1.0)
        self.assertIn("VACANCY_CLAMPED", norm.diagnostics)

    def test_empty_welford_snapshot_is_finite(self) -> None:
        norm, stats = self.svc.standardize_series([])
        self.assertEqual(norm, [])
        self.assertEqual(stats.count, 0)
        self.assertTrue(math.isfinite(stats.std))
