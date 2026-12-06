"""Unit tests for breed_oof_encoder (leak-free OOF encoding, empty bucket fallback, batch invariance)."""

from __future__ import annotations

import unittest

from pet_stay_features.breed_oof_encoder import BreedOofEncoderService, OOFStayRecord
from pet_stay_features.kennel_slice_reader import KennelSlice, KennelSliceReaderService


class TestBreedOofEncoder(unittest.TestCase):
    """Verify Out-of-Fold target encoding anti-leakage, smoothing, and empty-fold fallback."""

    def setUp(self) -> None:
        self.svc = BreedOofEncoderService(smoothing_m=10.0, num_folds=4)
        self.reader = KennelSliceReaderService()

    def test_oof_excludes_validation_and_same_fold_labels(self) -> None:
        """mutating held-out/validation labels never changes training OOF encodings."""
        base_rows = [
            OOFStayRecord("r1", 0, "CORGI", "SUITE_L", 3, 1, is_val_or_future=False),
            OOFStayRecord("r2", 1, "CORGI", "SUITE_L", 3, 1, is_val_or_future=False),
            OOFStayRecord("r3", 2, "CORGI", "SUITE_L", 2, 0, is_val_or_future=False),
            OOFStayRecord("r4", 3, "POODLE", "STD_M", 2, 0, is_val_or_future=False),
            OOFStayRecord("val1", 0, "CORGI", "SUITE_L", 4, 0, is_val_or_future=True),
        ]
        flipped_val = [
            *base_rows[:-1],
            OOFStayRecord("val1", 0, "CORGI", "SUITE_L", 4, 1, is_val_or_future=True),
        ]
        art_a = self.svc.fit(base_rows)
        art_b = self.svc.fit(flipped_val)
        self.assertEqual(art_a.encoder_digest, art_b.encoder_digest)
        self.assertEqual(art_a.oof_rows, art_b.oof_rows)

    def test_same_fold_label_isolated_from_its_own_encoding(self) -> None:
        """flipping row r1's own label in fold 0 must not alter r1's OOF score."""
        rows_a = [
            OOFStayRecord("r1", 0, "CORGI", "SUITE_L", 3, 1),
            OOFStayRecord("r2", 1, "CORGI", "SUITE_L", 3, 1),
            OOFStayRecord("r3", 2, "POODLE", "STD_M", 2, 0),
        ]
        rows_b = [
            OOFStayRecord("r1", 0, "CORGI", "SUITE_L", 3, 0),
            OOFStayRecord("r2", 1, "CORGI", "SUITE_L", 3, 1),
            OOFStayRecord("r3", 2, "POODLE", "STD_M", 2, 0),
        ]
        score_a = self.svc.fit(rows_a).oof_rows[0].encoded_score
        score_b = self.svc.fit(rows_b).oof_rows[0].encoded_score
        self.assertEqual(score_a, score_b)

    def test_empty_training_set_returns_safe_prior(self) -> None:
        """empty or all-validation training input produces 0.5 prior without 0/0."""
        art = self.svc.fit([OOFStayRecord("v1", 0, "CORGI", "SUITE_L", 2, 1, is_val_or_future=True)])
        self.assertEqual(art.global_prior, 0.5)
        self.assertIn("EMPTY_TRAINING_SET", art.diagnostics)

    def test_single_fold_or_unseen_group_falls_back_gracefully(self) -> None:
        """fold with zero other-fold group support falls back to breed or global prior."""
        rows = [
            OOFStayRecord("r1", 0, "SAMOYED", "VIP_XL", 4, 1),
            OOFStayRecord("r2", 1, "CORGI", "STD_M", 2, 0),
        ]
        art = self.svc.fit(rows)
        self.assertEqual(art.oof_rows[0].fallback_tier, "GLOBAL_PRIOR_OOF")
        self.assertIn("EMPTY_OOF_BUCKET", art.diagnostics)

    def test_unseen_breed_inference_uses_global_prior(self) -> None:
        norm = self.reader.parse_single(
            KennelSlice("h-new-breed", "SH", "VIP_XL", "ALASKAN", 3, 6, 40.0, 23.0, 50.0, 5, 2, "2026-12-05T09:58:00Z")
        )
        res = self.svc.encode_slice(norm)
        self.assertEqual(res.fallback_tier, "GLOBAL_PRIOR")
        self.assertAlmostEqual(res.breed_oof_score, self.svc.artifact.global_prior, places=6)

    def test_batch_encoding_matches_single_slice_encoding(self) -> None:
        """encode_batch produces identical scores to encode_slice."""
        s1 = self.reader.parse_single(
            KennelSlice("h-1", "SH", "SUITE_L", "CORGI", 3, 6, 40.0, 23.0, 50.0, 12, 6, "2026-12-05T09:58:00Z")
        )
        s2 = self.reader.parse_single(
            KennelSlice("h-2", "BJ", "STD_M", "POODLE", 2, 8, 50.0, 22.0, 48.0, 9, 4, "2026-12-05T09:58:00Z")
        )
        batch_res = self.svc.encode_batch([s1, s2])
        self.assertEqual(batch_res[0].breed_oof_score, self.svc.encode_slice(s1).breed_oof_score)
        self.assertEqual(batch_res[1].breed_oof_score, self.svc.encode_slice(s2).breed_oof_score)
