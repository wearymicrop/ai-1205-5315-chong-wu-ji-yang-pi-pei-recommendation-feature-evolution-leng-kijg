"""Unit tests for snapshot_key_cache (config-bound invalidation and DAG cycle check)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_stay_features.core.kennel_wal import KennelWalStore, PetStayError, PetStayPolicy
from pet_stay_features.snapshot_key_cache import SnapshotKeyCacheService
from pet_stay_features.view_version_bridge import ViewVersionBridgeService


class TestSnapshotKeyCache(unittest.TestCase):
    """Verify SHA-256 snapshot key invalidation on view/policy changes and DAG cycle detection."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.wal = KennelWalStore(Path(self.tmp.name) / "cache.sqlite3")
        self.bridge = ViewVersionBridgeService(self.wal)
        self.bridge.ensure_seed_view()
        self.policy = PetStayPolicy()
        self.cache = SnapshotKeyCacheService(self.wal, self.bridge, self.policy)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_store_and_hit_same_config_and_input(self) -> None:
        inp = {"vacant": 4, "total": 10}
        miss = self.cache.lookup("host-1", "enc-abc", inp)
        self.assertFalse(miss.cache_hit)
        self.cache.store(miss.spec, "host-1", {"score": 0.72})
        hit = self.cache.lookup("host-1", "enc-abc", inp)
        self.assertTrue(hit.cache_hit)
        self.assertEqual(hit.payload, {"score": 0.72})

    def test_view_promotion_evicts_stale_snapshot_cache(self) -> None:
        """advancing feature view invalidates old snapshot keys automatically."""
        inp = {"vacant": 4, "total": 10}
        spec1 = self.cache.lookup("host-1", "enc-abc", inp).spec
        self.cache.store(spec1, "host-1", {"score": 0.72})

        v2 = self.bridge.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("live_occupancy_rate",),
        )
        self.bridge.promote_view(v2.view_id, v2.lock_version, "v2 promotion")
        after = self.cache.lookup("host-1", "enc-abc", inp)
        self.assertFalse(after.cache_hit)
        self.assertEqual(after.reason, "STALE_SNAPSHOT_EVICTED")
        self.assertEqual(after.evicted_stale_count, 1)

    def test_policy_change_invalidates_cache_key(self) -> None:
        """changing smoothing hyperparameter invalidates cached snapshot."""
        inp = {"vacant": 4, "total": 10}
        spec1 = self.cache.lookup("host-1", "enc-abc", inp).spec
        self.cache.store(spec1, "host-1", {"score": 0.72})

        new_policy = PetStayPolicy(oof_smoothing_m=24.0)
        cache_v2 = SnapshotKeyCacheService(self.wal, self.bridge, new_policy)
        probe = cache_v2.lookup("host-1", "enc-abc", inp)
        self.assertFalse(probe.cache_hit)
        self.assertNotEqual(probe.spec.config_digest, spec1.config_digest)

    def test_encoder_digest_change_produces_distinct_snapshot_key(self) -> None:
        inp = {"vacant": 4, "total": 10}
        k1 = self.cache.build_key("host-1", "enc-v1", inp)
        k2 = self.cache.build_key("host-1", "enc-v2", inp)
        self.assertNotEqual(k1.snapshot_key, k2.snapshot_key)

    def test_dag_cycle_detected_and_rejected(self) -> None:
        """cyclic feature computation graph raises LINEAGE_CYCLE_DETECTED."""
        cyclic = {
            "stage_a": ("stage_b",),
            "stage_b": ("stage_c",),
            "stage_c": ("stage_a",),
        }
        res = self.cache.verify_dag(cyclic, raise_on_cycle=False)
        self.assertFalse(res.acyclic)
        self.assertGreaterEqual(len(res.cycle_path), 2)
        with self.assertRaises(PetStayError) as ctx:
            self.cache.verify_dag(cyclic, raise_on_cycle=True)
        self.assertEqual(ctx.exception.code, "LINEAGE_CYCLE_DETECTED")

    def test_acyclic_dag_returns_valid_topological_order(self) -> None:
        dag = {
            "reader": (),
            "oof": ("reader",),
            "ledger": ("reader", "oof"),
        }
        res = self.cache.verify_dag(dag, raise_on_cycle=True)
        self.assertTrue(res.acyclic)
        self.assertLess(res.topological_order.index("reader"), res.topological_order.index("oof"))
