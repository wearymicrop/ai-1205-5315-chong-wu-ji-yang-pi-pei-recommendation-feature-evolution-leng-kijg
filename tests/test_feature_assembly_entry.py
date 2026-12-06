"""Tests for the business-time pet boarding feature assembly entry.

Covers the task invariants:
* views (legacy/active/scheduled) are selected solely by half-open effective window;
* no covering window -> UNSERVABLE, never borrowing the ACTIVE view;
* lineage migration walks every intermediate view applying scale/offset stage by stage
  and accepts both old and new field names;
* missing required source features or out-of-range vacancy rate reject only the affected
  household (no zero-fill scoring) while the rest of the batch is assembled;
* every produced package is persisted to the WAL ledger and replays exactly.
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from pet_stay_features.cli import PetStayEngine, main as cli_main
from pet_stay_features.feature_assembly import (
    AssemblyRequest,
    FeatureAssemblyEntry,
    FeatureAssemblyService,
    REASON_MISSING_REQUIRED_SOURCE,
    REASON_NO_EFFECTIVE_VIEW,
    REASON_VACANCY_OUT_OF_RANGE,
    validate_source_slice,
)
from pet_stay_features.kennel_slice_reader import KennelSlice
from pet_stay_features.server import PetStayHttpContainer, create_http_server
from pet_stay_features.view_version_bridge import FeatureBridgeMapping


def healthy_slice(host_id: str = "h-good", **overrides: object) -> dict[str, object]:
    """Return a valid in-distribution telemetry slice mapping."""
    data: dict[str, object] = {
        "host_id": host_id,
        "city_code": "SH",
        "cage_tier": "SUITE_L",
        "breed_group": "CORGI",
        "vacant_cages": 6,
        "total_cages": 12,
        "response_sec": 40.0,
        "temp_c": 23.0,
        "humidity_pct": 50.0,
        "stay_count": 30,
        "booked_count": 15,
        "ping_ts": "2026-12-05T09:58:00Z",
    }
    data.update(overrides)
    return data


CHAIN_V2_WINDOW = ("2027-01-01T00:00:00Z", "2028-01-01T00:00:00Z")
CHAIN_V3_WINDOW = ("2028-01-01T00:00:00Z", "2029-01-01T00:00:00Z")


class TestBusinessTimeAssemblyEntry(unittest.TestCase):
    """End-to-end behavior of the FeatureAssemblyEntry against a real SQLite WAL."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "assembly.sqlite3"
        self.engine = PetStayEngine(self.db_path)
        self.entry: FeatureAssemblyEntry = self.engine.feature_assembly

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def register_three_generation_chain(self, promote_v2: bool = False):
        """Register v1 (seed) -> v2 (x100) -> v3 (x0.1 + 0.25) adjacent windows."""
        v2 = self.engine.bridge.register_view(
            view_id="fv-kennel-v2",
            version_num=2,
            effective_from=CHAIN_V2_WINDOW[0],
            effective_until=CHAIN_V2_WINDOW[1],
            feature_fields=("vacancy_pct", "response_sec_z", "breed_oof_score", "host_prior_rate"),
            bridges=(FeatureBridgeMapping("vacancy_rate", "vacancy_pct", scale=100.0, offset=0.0),),
            parent_view_id="fv-kennel-v1",
        )
        v3 = self.engine.bridge.register_view(
            view_id="fv-kennel-v3",
            version_num=3,
            effective_from=CHAIN_V3_WINDOW[0],
            effective_until=CHAIN_V3_WINDOW[1],
            feature_fields=("occupancy_index", "response_sec_z", "breed_oof_score", "host_prior_rate"),
            bridges=(
                FeatureBridgeMapping("vacancy_pct", "occupancy_index", scale=0.1, offset=0.25),
            ),
            parent_view_id="fv-kennel-v2",
        )
        if promote_v2:
            self.engine.bridge.promote_view(v2.view_id, v2.lock_version, "promote v2 for test")
        return v2, v3

    # ------------------------------------------------------------ view arbitration

    def test_healthy_host_assembled_at_business_time_and_ledger_replays(self) -> None:
        result = self.entry.assemble_one(healthy_slice(), "2026-06-01T10:00:00Z")
        self.assertTrue(result.assembled)
        self.assertTrue(result.recommendable)
        self.assertIsNotNone(result.packet)
        packet = result.packet  # type: ignore[assignment]
        self.assertEqual(packet.view_id, "fv-kennel-v1")
        self.assertEqual(packet.view_version, 1)
        self.assertAlmostEqual(packet.bridged_features["vacancy_rate"], 0.5, places=6)

        row = self.engine.wal.get_ledger_entry(packet.ledger_id)
        self.assertIsNotNone(row)
        envelope = json.loads(str(row["packet_json"]))  # type: ignore[arg-type]
        self.assertEqual(envelope["business_time_utc"], "2026-06-01T10:00:00Z")

        audit = self.engine.ledger.replay_entry(packet.ledger_id)
        self.assertTrue(audit.digest_match)
        self.assertEqual(audit.drift_status, "EXACT_REPLAY_MATCH")

    def test_scheduled_view_in_window_serves_even_when_still_staged(self) -> None:
        v2, _ = self.register_three_generation_chain()
        self.assertEqual(v2.status, "STAGED")
        result = self.entry.assemble_one(
            healthy_slice(),
            "2027-06-01T10:00:00Z",
            watermark_utc="2026-12-05T10:00:00Z",
        )
        self.assertTrue(result.view_resolution.servable)
        self.assertEqual(result.view_resolution.view.view_id, "fv-kennel-v2")  # type: ignore[union-attr]
        self.assertEqual(result.packet.view_id, "fv-kennel-v2")  # type: ignore[union-attr]
        self.assertTrue(result.recommendable)
        self.assertAlmostEqual(
            result.packet.bridged_features["vacancy_pct"], 50.0, places=6  # type: ignore[union-attr]
        )

    def test_future_window_never_serves_even_if_view_promoted_active(self) -> None:
        self.register_three_generation_chain(promote_v2=True)
        # Operational ACTIVE status moved to v2, but at the 2026 business moment v2's
        # window is not yet effective: arbitration must stay on the v1 window.
        self.assertEqual(self.engine.bridge.get_active_view().view_id, "fv-kennel-v2")
        result = self.entry.assemble_one(healthy_slice(), "2026-12-05T10:00:00Z")
        self.assertEqual(result.view_resolution.mode, "WINDOW_ARBITRATION")
        self.assertEqual(result.packet.view_id, "fv-kennel-v1")  # type: ignore[union-attr]
        self.assertIn("vacancy_rate", result.packet.bridged_features)  # type: ignore[union-attr]
        self.assertNotIn("vacancy_pct", result.packet.bridged_features)  # type: ignore[union-attr]

        # Exactly at the v2 boundary the half-open window takes over.
        boundary = self.entry.assemble_one(
            healthy_slice(), "2027-01-01T00:00:00Z", watermark_utc="2026-12-05T10:00:00Z"
        )
        self.assertEqual(boundary.packet.view_id, "fv-kennel-v2")  # type: ignore[union-attr]

    def test_no_covering_window_returns_unservable_without_borrowing_active(self) -> None:
        self.register_three_generation_chain(promote_v2=True)
        before = len(self.engine.wal.list_ledger_entries(limit=500))

        future = self.entry.assemble_batch([healthy_slice()], "2030-06-01T10:00:00Z")
        self.assertEqual(future.status, "UNSERVABLE")
        self.assertFalse(future.servable)
        self.assertEqual(future.view_resolution.reason_code, REASON_NO_EFFECTIVE_VIEW)
        self.assertEqual(future.packets, ())
        self.assertEqual(future.rejections, ())
        self.assertIsNone(future.view_resolution.view)
        # The ACTIVE view (v2) exists and would be borrowed by the legacy fallback;
        # the entry must not use it.
        self.assertEqual(self.engine.bridge.get_active_view().view_id, "fv-kennel-v2")
        self.assertIn(
            "fv-kennel-v2",
            [c["view_id"] for c in future.view_resolution.candidate_windows],
        )

        past = self.entry.assemble_one(healthy_slice(), "2025-06-01T10:00:00Z")
        self.assertFalse(past.view_resolution.servable)
        self.assertIsNone(past.packet)
        self.assertEqual(past.view_resolution.reason_code, REASON_NO_EFFECTIVE_VIEW)

        # Unservable runs write no feature ledger packets.
        after = len(self.engine.wal.list_ledger_entries(limit=500))
        self.assertEqual(before, after)
        events = self.entry.recent_audit_events()
        self.assertTrue(any(e["outcome"] == "UNSERVABLE" for e in events))

    def test_invalid_business_time_raises_domain_error(self) -> None:
        from pet_stay_features.core.kennel_wal import PetStayError

        with self.assertRaises(PetStayError) as ctx:
            self.entry.assemble_one(healthy_slice(), "not-a-timestamp")
        self.assertEqual(ctx.exception.code, "INVALID_BUSINESS_TIME")

    # ------------------------------------------------------------ lineage migration

    def test_lineage_chain_applies_each_stage_scale_and_offset_in_order(self) -> None:
        self.register_three_generation_chain()
        # Business moment is 2028 (v3 window); the sample ping/watermark stay at the
        # telemetry slice date so freshness gating is exercised independently.
        watermark = "2026-12-05T10:00:00Z"
        result = self.entry.assemble_one(
            healthy_slice(host_id="h-chain"),
            "2028-06-01T10:00:00Z",
            watermark_utc=watermark,
        )
        self.assertTrue(result.recommendable)
        self.assertEqual(result.packet.quarantine_status, "HEALTHY")  # type: ignore[union-attr]
        packet = result.packet  # type: ignore[assignment]
        # 0.5 (v1 ratio) -> *100 = 50.0 (v2 percent) -> *0.1 + 0.25 = 5.25 (v3 index).
        self.assertAlmostEqual(packet.bridged_features["occupancy_index"], 5.25, places=6)

        stage_rules = [d for d in packet.diagnostics if d.startswith("vacancy_") and "@fv-kennel-v" in d]
        self.assertEqual(
            stage_rules,
            [
                "vacancy_rate->vacancy_pct@fv-kennel-v2",
                "vacancy_pct->occupancy_index@fv-kennel-v3",
            ],
        )

        # The recorded lineage ledger replays through the same staged walk.
        audit = self.engine.ledger.replay_entry(packet.ledger_id)
        self.assertTrue(audit.digest_match)
        self.assertEqual(audit.drift_status, "EXACT_REPLAY_MATCH")

        # Direct bridge-layer checks for field compatibility across generations.
        views = {v.view_id: v for v in self.engine.bridge.list_views()}
        v3 = views["fv-kennel-v3"]
        chain_report = self.engine.bridge.bridge_along_lineage({"vacancy_rate": 0.5}, target_view=v3)
        self.assertEqual(chain_report.lineage_path, ("fv-kennel-v1", "fv-kennel-v2", "fv-kennel-v3"))
        self.assertAlmostEqual(chain_report.bridged_features["occupancy_index"], 5.25, places=9)
        # An input already carrying the intermediate (v2) field starts at stage v3.
        mid_report = self.engine.bridge.bridge_along_lineage({"vacancy_pct": 40.0}, target_view=v3)
        self.assertAlmostEqual(mid_report.bridged_features["occupancy_index"], 4.25, places=9)
        # An input carrying the newest field is passed through unchanged.
        new_report = self.engine.bridge.bridge_along_lineage({"occupancy_index": 0.99}, target_view=v3)
        self.assertAlmostEqual(new_report.bridged_features["occupancy_index"], 0.99, places=9)
        # A naive one-hop application of the final affine rule to the legacy field
        # would yield 0.30 -- clearly different from the staged 5.25.
        self.assertNotAlmostEqual(
            chain_report.bridged_features["occupancy_index"], 0.5 * 0.1 + 0.25, places=3
        )

    def test_broken_lineage_is_rejected_instead_of_skipping_stage(self) -> None:
        from pet_stay_features.core.kennel_wal import PetStayError

        ghost = self.engine.bridge.register_view(
            view_id="fv-ghost-chain",
            version_num=9,
            effective_from="2030-01-01T00:00:00Z",
            effective_until="2031-01-01T00:00:00Z",
            feature_fields=("occupancy_index",),
            bridges=(FeatureBridgeMapping("vacancy_rate", "occupancy_index"),),
            parent_view_id="fv-does-not-exist",
        )
        with self.assertRaises(PetStayError) as ctx:
            self.engine.bridge.bridge_along_lineage({"vacancy_rate": 0.5}, target_view=ghost)
        self.assertEqual(ctx.exception.code, "VIEW_LINEAGE_BROKEN")

    # ------------------------------------------------------------ per-household gates

    def test_missing_required_source_rejects_only_that_household(self) -> None:
        good = healthy_slice("h-ok")
        missing_total = healthy_slice("h-missing-total", total_cages=None)
        missing_vacant = healthy_slice("h-missing-vacant", vacant_cages=None)
        missing_ping = healthy_slice("h-missing-ping", ping_ts="")
        result = self.entry.assemble_batch(
            [good, missing_total, missing_vacant, missing_ping],
            "2026-06-01T10:00:00Z",
        )
        self.assertEqual(result.status, "SERVABLE")
        self.assertEqual(len(result.packets), 1)
        self.assertEqual(result.packets[0].host_id, "h-ok")
        self.assertTrue(result.packets[0].allow_serving)

        by_host = {r.host_id: r for r in result.rejections}
        self.assertEqual(set(by_host), {"h-missing-total", "h-missing-vacant", "h-missing-ping"})
        self.assertEqual(by_host["h-missing-total"].reason_code, REASON_MISSING_REQUIRED_SOURCE)
        self.assertIn("total_cages", by_host["h-missing-total"].missing_fields)
        self.assertIn("vacant_cages", by_host["h-missing-vacant"].missing_fields)
        self.assertIn("ping_ts", by_host["h-missing-ping"].missing_fields)
        # Rejected households carry no scored packet and no ledger row.
        self.assertTrue(by_host["h-missing-total"].audit_id is not None)
        ledger_hosts = {row["host_id"] for row in self.engine.wal.list_ledger_entries(limit=500)}
        self.assertIn("h-ok", ledger_hosts)
        for rejected_id in by_host:
            self.assertNotIn(rejected_id, ledger_hosts)

        events = self.entry.recent_audit_events()
        rejected_events = [e for e in events if e["outcome"] == "REJECTED"]
        self.assertEqual(len(rejected_events), 3)

    def test_vacancy_rate_out_of_bounds_rejected_without_zero_fill(self) -> None:
        bad_cases = [
            healthy_slice("h-vac-overflow", vacant_cages=15, total_cages=10),
            healthy_slice("h-vac-negative", vacant_cages=-1, total_cages=10),
            healthy_slice("h-vac-zero-total", vacant_cages=0, total_cages=0),
            healthy_slice("h-vac-direct-high", vacancy_rate=1.2),
            healthy_slice("h-vac-direct-low", vacancy_rate=-0.01),
            healthy_slice("h-vac-direct-nan", vacancy_rate="not-a-number"),
        ]
        for case in bad_cases:
            issue = validate_source_slice(case)  # type: ignore[arg-type]
            self.assertIsNotNone(issue, msg=f"expected rejection for {case['host_id']}")
            self.assertEqual(issue.reason_code, REASON_VACANCY_OUT_OF_RANGE, msg=case["host_id"])

        good = healthy_slice("h-again-ok")
        result = self.entry.assemble_batch(
            [good, *bad_cases],
            "2026-06-01T10:00:00Z",
        )
        self.assertEqual(len(result.packets), 1)
        self.assertEqual(result.packets[0].host_id, "h-again-ok")
        self.assertEqual(len(result.rejections), len(bad_cases))
        self.assertTrue(
            all(r.reason_code == REASON_VACANCY_OUT_OF_RANGE for r in result.rejections)
        )
        # No zero-filled scoring packet exists for any rejected host.
        self.assertEqual(
            {p.host_id for p in result.packets}, {"h-again-ok"}
        )

    def test_vacancy_boundary_values_are_accepted(self) -> None:
        for vacant, total in ((0, 10), (10, 10)):
            result = self.entry.assemble_one(
                healthy_slice(f"h-bound-{vacant}", vacant_cages=vacant, total_cages=total),
                "2026-06-01T10:00:00Z",
            )
            self.assertTrue(result.assembled, msg=f"vacancy {vacant}/{total} should be valid")
            self.assertEqual(result.rejection, None)

    def test_padding_rows_are_skipped_and_do_not_reject_batch(self) -> None:
        pad = KennelSlice(
            "", "SH", "STD_M", "CORGI", 0, 0, 9999.0, 99.0, 99.0, 0, 0,
            "2026-12-05T00:00:00Z", is_pad=True,
        )
        result = self.entry.assemble_batch([healthy_slice("h-real"), pad], "2026-06-01T10:00:00Z")
        self.assertEqual(result.padded_skipped, 1)
        self.assertEqual(len(result.packets), 1)
        self.assertEqual(result.rejections, ())

    # ------------------------------------------------------------ API surface

    def test_entry_accepts_multiple_call_styles_and_request_object(self) -> None:
        bt = "2026-06-01T10:00:00Z"
        via_list = self.entry.assemble([healthy_slice("h-style-list")], business_time_utc=bt)
        self.assertEqual(len(via_list.packets), 1)

        via_single_dict = self.entry.assemble(healthy_slice("h-style-dict"), as_of_utc=bt)
        self.assertEqual(len(via_single_dict.packets), 1)

        via_request_mapping = self.entry.assemble(
            {"business_time_utc": bt, "slice": healthy_slice("h-style-map")}
        )
        self.assertEqual(len(via_request_mapping.packets), 1)

        request = AssemblyRequest(business_time_utc=bt, slices=(healthy_slice("h-style-req"),))
        via_request_obj = self.entry.assemble_request(request)
        self.assertEqual(len(via_request_obj.packets), 1)

        via_ledger_delegate = self.engine.ledger.assemble_at_business_time(
            healthy_slice("h-style-ledger"), bt
        )
        self.assertTrue(via_ledger_delegate.assembled)
        self.assertIsInstance(self.engine.feature_assembly, FeatureAssemblyService)

    def test_result_to_dict_is_json_serializable(self) -> None:
        result = self.entry.assemble_batch(
            [healthy_slice("h-json"), healthy_slice("h-json-bad", total_cages=None)],
            "2026-06-01T10:00:00Z",
        )
        encoded = json.dumps(result.to_dict(), ensure_ascii=False)
        parsed = json.loads(encoded)
        self.assertEqual(parsed["status"], "SERVABLE")
        self.assertEqual(parsed["recommendable_count"], 1)
        self.assertEqual(parsed["rejections"][0]["reason_code"], REASON_MISSING_REQUIRED_SOURCE)
        self.assertEqual(parsed["view_resolution"]["view"]["view_id"], "fv-kennel-v1")


class TestAssemblyEntryCliAndHttp(unittest.TestCase):
    """CLI and HTTP exposure of the business-time assembly entry."""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "assembly_cli.sqlite3"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_cli_assemble_at_single_unservable_and_input_batch(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = cli_main(
                [
                    "--db", str(self.db_path),
                    "assemble-at",
                    "--host-id", "cli-at-01",
                    "--business-time", "2026-06-01T10:00:00Z",
                ]
            )
        self.assertEqual(rc, 0)
        single = json.loads(buf.getvalue())
        self.assertEqual(single["status"], "SERVABLE")
        self.assertTrue(single["recommendable"])
        self.assertEqual(single["packet"]["view_id"], "fv-kennel-v1")

        buf_unservable = io.StringIO()
        with redirect_stdout(buf_unservable):
            rc_unservable = cli_main(
                [
                    "--db", str(self.db_path),
                    "assemble-at",
                    "--host-id", "cli-at-future",
                    "--business-time", "2030-01-01T00:00:00Z",
                ]
            )
        self.assertEqual(rc_unservable, 0)
        unservable = json.loads(buf_unservable.getvalue())
        self.assertEqual(unservable["status"], "UNSERVABLE")
        self.assertEqual(
            unservable["view_resolution"]["reason_code"], REASON_NO_EFFECTIVE_VIEW
        )

        request_file = Path(self.tmp.name) / "batch_request.json"
        request_file.write_text(
            json.dumps(
                {
                    "business_time_utc": "2026-06-01T10:00:00Z",
                    "slices": [
                        healthy_slice("cli-batch-good"),
                        healthy_slice("cli-batch-bad", total_cages=None),
                    ],
                }
            ),
            encoding="utf-8",
        )
        buf_batch = io.StringIO()
        with redirect_stdout(buf_batch):
            rc_batch = cli_main(
                ["--db", str(self.db_path), "assemble-at", "--input-json", str(request_file)]
            )
        self.assertEqual(rc_batch, 0)
        batch = json.loads(buf_batch.getvalue())
        self.assertEqual(batch["status"], "SERVABLE")
        self.assertEqual(len(batch["packets"]), 1)
        self.assertEqual(batch["packets"][0]["host_id"], "cli-batch-good")
        self.assertEqual(len(batch["rejections"]), 1)
        self.assertEqual(
            batch["rejections"][0]["reason_code"], REASON_MISSING_REQUIRED_SOURCE
        )

    def test_http_assemble_at_routes_and_audit(self) -> None:
        container = PetStayHttpContainer(self.db_path)
        server = create_http_server("127.0.0.1", 0, container)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            def post(path: str, payload: dict) -> tuple[int, dict]:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return resp.status, json.loads(resp.read().decode("utf-8"))

            status, body = post(
                "/api/features/assemble-at",
                {"business_time_utc": "2026-06-01T10:00:00Z", "slice": healthy_slice("http-good")},
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "SERVABLE")
            self.assertEqual(body["packet"]["view_id"], "fv-kennel-v1")

            status, body = post(
                "/api/assembly/assemble",
                {
                    "business_time_utc": "2026-06-01T10:00:00Z",
                    "slices": [healthy_slice("http-good-2"), healthy_slice("http-bad", total_cages=0)],
                },
            )
            self.assertEqual(status, 200)
            self.assertEqual(len(body["packets"]), 1)
            self.assertEqual(body["rejections"][0]["reason_code"], REASON_VACANCY_OUT_OF_RANGE)

            status, body = post(
                "/api/features/assemble-at",
                {"business_time_utc": "2030-01-01T00:00:00Z", "slice": healthy_slice("http-future")},
            )
            self.assertEqual(status, 200)
            self.assertEqual(body["status"], "UNSERVABLE")

            with urllib.request.urlopen(
                f"http://127.0.0.1:{port}/api/assembly/audit", timeout=5
            ) as resp:
                audit_body = json.loads(resp.read().decode("utf-8"))
            self.assertGreaterEqual(len(audit_body["events"]), 1)

            with urllib.request.urlopen(f"http://127.0.0.1:{port}/routes", timeout=5) as resp:
                routes_body = json.loads(resp.read().decode("utf-8"))
            patterns = [route["pattern"] for route in routes_body["routes"]]
            self.assertIn(r"^/api/features/assemble-at$", patterns)
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
