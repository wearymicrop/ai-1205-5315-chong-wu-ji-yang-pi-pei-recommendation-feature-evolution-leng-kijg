"""Unit tests for pet_feature_ledger (packet assembly, WAL persistence, replay audit)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_stay_features.cli import PetStayEngine
from pet_stay_features.core.kennel_wal import PetStayError
from pet_stay_features.kennel_slice_reader import KennelSlice
from pet_stay_features.view_version_bridge import FeatureBridgeMapping


class TestPetFeatureLedger(unittest.TestCase):
    """Verify full packet assembly, WAL ledger persistence, batch padding, and replay."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = PetStayEngine(Path(self.tmp.name) / "ledger.sqlite3")
        self.wm = "2026-12-05T10:00:00Z"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_assemble_persists_wal_and_hits_cache_on_repeat(self) -> None:
        slc = KennelSlice("h-10", "SH", "SUITE_L", "CORGI", 6, 12, 36.0, 23.0, 50.0, 30, 15, "2026-12-05T09:58:00Z")
        p1 = self.engine.ledger.assemble_single(slc, watermark_utc=self.wm)
        p2 = self.engine.ledger.assemble_single(slc, watermark_utc=self.wm)
        self.assertFalse(p1.cache_hit)
        self.assertTrue(p2.cache_hit)
        self.assertEqual(p1.bridged_features, p2.bridged_features)
        self.assertGreaterEqual(len(self.engine.ledger.recent_entries()), 2)

    def test_exact_replay_matches_recorded_digest(self) -> None:
        slc = KennelSlice("h-11", "SH", "STD_M", "POODLE", 4, 10, 42.0, 23.5, 51.0, 4, 2, "2026-12-05T09:59:00Z")
        pkt = self.engine.ledger.assemble_single(slc, watermark_utc=self.wm)
        audit = self.engine.ledger.replay_entry(pkt.ledger_id)
        self.assertTrue(audit.digest_match)
        self.assertEqual(audit.drift_status, "EXACT_REPLAY_MATCH")
        self.assertEqual(audit.feature_max_abs_diff, 0.0)

    def test_cross_view_replay_detects_view_version_drift(self) -> None:
        slc = KennelSlice("h-12", "SH", "SUITE_L", "CORGI", 5, 10, 40.0, 23.0, 50.0, 20, 10, "2026-12-05T09:58:00Z")
        pkt = self.engine.ledger.assemble_single(slc, watermark_utc=self.wm)

        v2 = self.engine.bridge.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("live_occupancy_rate", "host_prior_rate"),
            bridges=(FeatureBridgeMapping("vacancy_rate", "live_occupancy_rate"),),
            parent_view_id="fv-kennel-v1",
        )
        self.engine.bridge.promote_view(v2.view_id, v2.lock_version, "upgrade")
        audit = self.engine.ledger.replay_entry(pkt.ledger_id)
        self.assertFalse(audit.digest_match)
        self.assertEqual(audit.drift_status, "VIEW_VERSION_DRIFT")

    def test_batch_assembly_skips_padding_with_identical_features(self) -> None:
        """padded batch produces exact same features and scores as single assembly."""
        s1 = KennelSlice("h-b1", "SH", "SUITE_L", "CORGI", 4, 10, 40.0, 23.0, 50.0, 20, 10, "2026-12-05T09:58:00Z")
        pad = KennelSlice("", "SH", "STD_M", "CORGI", 0, 0, 9999.0, 99.0, 99.0, 0, 0, "2026-12-05T00:00:00Z", is_pad=True)
        single = self.engine.ledger.assemble_single(s1, watermark_utc=self.wm, record_wal=False)
        batch = self.engine.ledger.assemble_batch([s1, pad], watermark_utc=self.wm, record_wal=False)
        self.assertEqual(batch.padded_skipped, 1)
        self.assertEqual(len(batch.packets), 1)
        self.assertEqual(batch.packets[0].bridged_features, single.bridged_features)
        self.assertEqual(batch.packets[0].ranking_score_hint, single.ranking_score_hint)

    def test_quarantined_host_receives_zero_ranking_score_hint(self) -> None:
        bad = KennelSlice("h-bad", "HZ", "VIP_XL", "UNKNOWN", 0, 0, 9900.0, 44.0, 95.0, 0, 0, "2026-12-05T09:58:00Z")
        pkt = self.engine.ledger.assemble_single(bad, watermark_utc=self.wm)
        self.assertFalse(pkt.allow_serving)
        self.assertTrue(pkt.ood_rejected)
        self.assertEqual(pkt.ranking_score_hint, 0.0)

    def test_missing_ledger_id_replay_raises_not_found(self) -> None:
        with self.assertRaises(PetStayError) as ctx:
            self.engine.ledger.replay_entry("lgr-missing-999")
        self.assertEqual(ctx.exception.code, "LEDGER_NOT_FOUND")
