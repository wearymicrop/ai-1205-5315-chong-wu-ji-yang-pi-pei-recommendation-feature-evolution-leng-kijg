"""End-to-end integration tests for WAL propagation, CLI subcommands, and ThreadingHTTPServer."""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from pet_stay_features.cli import PetStayEngine, main as cli_main
from pet_stay_features.kennel_slice_reader import KennelSlice
from pet_stay_features.server import PetStayHttpContainer, create_http_server
from pet_stay_features.view_version_bridge import FeatureBridgeMapping


class TestPetStayEndToEnd(unittest.TestCase):
    """Verify full WAL propagation across 7 subpackages, CLI commands, and HTTP server."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "e2e.sqlite3"
        self.policy_path = Path(__file__).resolve().parents[1] / "configs" / "pet_stay_policy.json"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_wal_propagation_view_upgrade_invalidates_cache_and_updates_ledger(self) -> None:
        engine = PetStayEngine(self.db_path, self.policy_path)
        host = KennelSlice("h-e2e", "SH", "SUITE_L", "CORGI", 6, 18, 40.0, 23.5, 51.0, 40, 20, "2026-12-05T09:58:00Z")
        p1 = engine.ledger.assemble_single(host, watermark_utc="2026-12-05T10:00:00Z")
        p1_repeat = engine.ledger.assemble_single(host, watermark_utc="2026-12-05T10:00:00Z")
        self.assertTrue(p1_repeat.cache_hit)

        v2 = engine.bridge.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from="2027-01-01T00:00:00Z",
            effective_until="2028-01-01T00:00:00Z",
            feature_fields=("live_occupancy_rate", "breed_oof_score", "host_prior_rate"),
            bridges=(FeatureBridgeMapping("vacancy_rate", "live_occupancy_rate"),),
            parent_view_id="fv-kennel-v1",
        )
        promo = engine.bridge.promote_view(v2.view_id, v2.lock_version, "E2E rollout")
        self.assertEqual(promo.new_status, "ACTIVE")
        p2 = engine.ledger.assemble_single(host, watermark_utc="2026-12-05T10:00:00Z")
        self.assertFalse(p2.cache_hit)
        self.assertIn("live_occupancy_rate", p2.bridged_features)

    def test_cli_demo_and_degraded_emit_structured_json(self) -> None:
        buf_demo = io.StringIO()
        with redirect_stdout(buf_demo):
            rc1 = cli_main(["--db", str(self.db_path), "--policy", str(self.policy_path), "demo"])
        self.assertEqual(rc1, 0)
        demo = json.loads(buf_demo.getvalue())
        self.assertEqual(demo["scenario"], "demo")
        self.assertTrue(demo["v1_cached_hit"])
        self.assertTrue(demo["v2_packet_cache_invalidated"])
        self.assertEqual(demo["replay_exact"]["drift_status"], "EXACT_REPLAY_MATCH")

        buf_deg = io.StringIO()
        with redirect_stdout(buf_deg):
            rc2 = cli_main(["--db", str(self.db_path), "--policy", str(self.policy_path), "degraded"])
        self.assertEqual(rc2, 0)
        deg = json.loads(buf_deg.getvalue())
        self.assertEqual(deg["window_overlap_error"]["code"], "VIEW_WINDOW_OVERLAP")
        self.assertEqual(deg["stale_lock_error"]["code"], "STALE_LOCK_CONFLICT")
        self.assertEqual(deg["late_ping_packet"]["quarantine_status"], "QUARANTINED_LATE")

    def test_cli_assemble_and_replay_subcommands(self) -> None:
        buf_asm = io.StringIO()
        with redirect_stdout(buf_asm):
            rc1 = cli_main(
                [
                    "--db",
                    str(self.db_path),
                    "assemble",
                    "--host-id",
                    "host-cli-01",
                    "--city",
                    "SH",
                    "--tier",
                    "SUITE_L",
                    "--breed",
                    "CORGI",
                    "--stay-count",
                    "3",
                ]
            )
        self.assertEqual(rc1, 0)
        pkt = json.loads(buf_asm.getvalue())
        self.assertTrue(pkt["is_cold_start"])

        buf_rpl = io.StringIO()
        with redirect_stdout(buf_rpl):
            rc2 = cli_main(["--db", str(self.db_path), "replay", "--ledger-id", pkt["ledger_id"]])
        self.assertEqual(rc2, 0)
        rpl = json.loads(buf_rpl.getvalue())
        self.assertTrue(rpl["digest_match"])

    def test_sample_data_batches_process_cleanly(self) -> None:
        sample_dir = Path(__file__).resolve().parents[1] / "sample_data"
        batch_data = json.loads((sample_dir / "host_telemetry_batch.json").read_text(encoding="utf-8"))
        degraded_data = json.loads((sample_dir / "degraded_host_pings.json").read_text(encoding="utf-8"))
        oof_data = json.loads((sample_dir / "oof_training_stays.json").read_text(encoding="utf-8"))

        engine = PetStayEngine(self.db_path, self.policy_path)
        art = engine.oof_encoder.fit(oof_data["training_rows"])
        self.assertGreater(len(art.oof_rows), 0)

        rep = engine.ledger.assemble_batch(batch_data["telemetry_slices"], watermark_utc=batch_data["watermark_utc"])
        self.assertEqual(len(rep.packets), 2)
        self.assertTrue(rep.packets[1].is_cold_start)

        deg_rep = engine.ledger.assemble_batch(degraded_data["degraded_slices"], watermark_utc=degraded_data["watermark_utc"])
        self.assertEqual(deg_rep.quarantined_count, 2)

    def test_http_server_healthz_routes_and_assemble_replay(self) -> None:
        container = PetStayHttpContainer(self.db_path, self.policy_path)
        server = create_http_server("127.0.0.1", 0, container)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                health = json.loads(resp.read().decode("utf-8"))
                self.assertEqual(health["service"], "pet_stay_features")

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=3) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
                self.assertGreaterEqual(len(routes["routes"]), 10)

            req_payload = json.dumps(
                {
                    "watermark_utc": "2026-12-05T10:00:00Z",
                    "slice": {
                        "host_id": "host-http-1",
                        "city_code": "SH",
                        "cage_tier": "SUITE_L",
                        "breed_group": "CORGI",
                        "vacant_cages": 5,
                        "total_cages": 10,
                        "response_sec": 38.0,
                        "temp_c": 23.0,
                        "humidity_pct": 50.0,
                        "stay_count": 2,
                        "booked_count": 1,
                        "ping_ts": "2026-12-05T09:59:00Z",
                    },
                }
            ).encode("utf-8")
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/features/assemble",
                data=req_payload,
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=3) as resp:
                self.assertEqual(resp.status, 200)
                pkt = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(pkt["is_cold_start"])
                self.assertTrue(pkt["allow_serving"])
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)

    def test_http_server_stale_lock_returns_409_conflict(self) -> None:
        container = PetStayHttpContainer(self.db_path, self.policy_path)
        server = create_http_server("127.0.0.1", 0, container)
        port = server.server_address[1]
        t = threading.Thread(target=server.serve_forever, daemon=True)
        t.start()
        try:
            bad_req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/views/fv-kennel-v1/promote",
                data=json.dumps({"expected_lock_version": 888}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as ctx:
                urllib.request.urlopen(bad_req, timeout=3)
            self.assertEqual(ctx.exception.code, 409)
            body = json.loads(ctx.exception.read().decode("utf-8"))
            self.assertEqual(body["error"], "STALE_LOCK_CONFLICT")
        finally:
            server.shutdown()
            server.server_close()
            t.join(timeout=2)
