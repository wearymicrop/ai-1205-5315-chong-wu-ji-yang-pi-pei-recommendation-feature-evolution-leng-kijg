"""Unit tests for view_version_bridge (half-open windows, CAS locks, bridging, DAG cycles)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_stay_features.core.kennel_wal import KennelWalStore, PetStayError
from pet_stay_features.view_version_bridge import FeatureBridgeMapping, ViewVersionBridgeService


class TestViewVersionBridge(unittest.TestCase):
    """Verify half-open validity intervals, CAS promotion, schema bridging, and cycle checks."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.wal = KennelWalStore(Path(self.tmp.name) / "bridge.sqlite3")
        self.svc = ViewVersionBridgeService(self.wal)
        self.svc.ensure_seed_view()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_adjacent_half_open_windows_allowed(self) -> None:
        """[2026-01-01, 2027-01-01) and [2027-01-01, 2028-01-01) must NOT overlap."""
        v2 = self.svc.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("live_occupancy_rate", "host_prior_rate"),
            bridges=(FeatureBridgeMapping("vacancy_rate", "live_occupancy_rate"),),
            parent_view_id="fv-kennel-v1",
        )
        self.assertEqual(v2.version_num, 2)
        self.assertEqual(v2.status, "STAGED")

    def test_overlapping_half_open_windows_rejected(self) -> None:
        """overlapping [effective_from, effective_until) window triggers VIEW_WINDOW_OVERLAP."""
        overlaps = self.svc.inspect_window_overlaps(
            "fv-overlap",
            "2026-06-01T00:00:00Z",
            "2026-12-31T00:00:00Z",
        )
        self.assertEqual(len(overlaps), 1)
        self.assertEqual(overlaps[0].conflicting_view_id, "fv-kennel-v1")
        with self.assertRaises(PetStayError) as ctx:
            self.svc.register_view(
                view_id="fv-overlap",
                version_num=2,
                effective_from="2026-06-01T00:00:00Z",
                effective_until="2026-12-31T00:00:00Z",
                feature_fields=("vacancy_rate",),
            )
        self.assertEqual(ctx.exception.code, "VIEW_WINDOW_OVERLAP")

    def test_stale_lock_version_promotion_rejected(self) -> None:
        """stale expected_lock_version raises STALE_LOCK_CONFLICT without overwriting."""
        v2 = self.svc.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("vacancy_rate",),
        )
        with self.assertRaises(PetStayError) as ctx:
            self.svc.promote_view(v2.view_id, expected_lock_version=99, reason="stale")
        self.assertEqual(ctx.exception.code, "STALE_LOCK_CONFLICT")
        self.assertEqual(self.svc.get_active_view().view_id, "fv-kennel-v1")

    def test_cross_generation_bridge_applies_affine_transform_and_defaults(self) -> None:
        v2 = self.svc.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("live_occupancy_pct", "missing_signal"),
            bridges=(
                FeatureBridgeMapping("vacancy_rate", "live_occupancy_pct", scale=100.0, offset=0.0),
                FeatureBridgeMapping("legacy_missing", "missing_signal", default_value=0.25),
            ),
        )
        report = self.svc.bridge_features({"vacancy_rate": 0.4}, target_view=v2)
        self.assertAlmostEqual(report.bridged_features["live_occupancy_pct"], 40.0)
        self.assertAlmostEqual(report.bridged_features["missing_signal"], 0.25)
        self.assertIn("vacancy_rate->live_occupancy_pct", report.applied_rules)
        self.assertIn("missing_signal", report.missing_fields_filled)

    def test_self_parent_lineage_cycle_rejected(self) -> None:
        """self-referencing parent_view_id raises LINEAGE_CYCLE_DETECTED."""
        with self.assertRaises(PetStayError) as ctx:
            self.svc.register_view(
                view_id="fv-self-loop",
                version_num=2,
                effective_from="2027-01-01T00:00:00Z",
                effective_until="2028-01-01T00:00:00Z",
                feature_fields=("vacancy_rate",),
                parent_view_id="fv-self-loop",
            )
        self.assertEqual(ctx.exception.code, "LINEAGE_CYCLE_DETECTED")

    def test_resolve_view_at_half_open_boundary(self) -> None:
        v2 = self.svc.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("vacancy_rate",),
        )
        self.assertEqual(self.svc.resolve_view_at("2026-12-31T23:59:59Z").view_id, "fv-kennel-v1")
        self.assertEqual(self.svc.resolve_view_at("2027-01-01T00:00:00Z").view_id, v2.view_id)
