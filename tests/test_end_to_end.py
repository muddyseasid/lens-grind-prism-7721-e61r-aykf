"""End-to-end tests covering CLI, HTTP dispatch, cross-module propagation, and degraded mode."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from lens_grind_ab.cli import main as cli_main
from lens_grind_ab.optical_store import OpticalWalStore
from lens_grind_ab.pipeline import OpticalDispatchEngine, default_project_root
from lens_grind_ab.prism_fault_breaker.contracts import PrismTelemetrySample
from lens_grind_ab.server import dispatch


class TestEndToEndLensGrind(unittest.TestCase):
    def test_cli_demo_and_degraded_commands_succeed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / "cli_demo.sqlite")
            buf_demo = io.StringIO()
            with redirect_stdout(buf_demo):
                rc1 = cli_main(["--store", db, "demo"])
            self.assertEqual(rc1, 0)
            demo_out = json.loads(buf_demo.getvalue())
            self.assertEqual(demo_out["allocated_count"], 6)
            self.assertTrue(demo_out["breaker_decision"]["tripped"])

            buf_deg = io.StringIO()
            with redirect_stdout(buf_deg):
                rc2 = cli_main(["--store", db, "degraded"])
            self.assertEqual(rc2, 0)
            deg_out = json.loads(buf_deg.getvalue())
            self.assertGreaterEqual(deg_out["ood_rejections"], 2)
            self.assertEqual(deg_out["empty_positive_guard"]["cohort_status"], "EMPTY_POSITIVE_COHORT")

    def test_http_dispatch_routes_and_allocation_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "http.sqlite"
            code, health = dispatch("GET", "/healthz", db_path=db)
            self.assertEqual(code, 200)
            self.assertEqual(health["service"], "lens_grind_ab")

            code, routes_res = dispatch("GET", "/routes", db_path=db)
            self.assertEqual(code, 200)
            self.assertGreaterEqual(len(routes_res["routes"]), 8)

            orders = json.loads(
                (default_project_root() / "sample_data" / "progressive_orders_normal.json").read_text(
                    encoding="utf-8"
                )
            )
            code, alloc = dispatch("POST", "/api/edger/allocate", orders[0], db_path=db)
            self.assertEqual(code, 200)
            self.assertEqual(alloc["result"]["receipt"]["order_id"], orders[0]["order_id"])

            code, exported = dispatch("GET", "/api/ledger/export", db_path=db)
            self.assertEqual(code, 200)
            self.assertEqual(exported["result"]["count"], 1)

    def test_registry_and_breaker_propagation_invalidates_downstream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "prop.sqlite"
            engine = OpticalDispatchEngine(db_path=db)
            edition, hash_v1 = engine.ensure_seed_edition()

            # Prime downstream caches with hash_v1
            cache_key_v1 = engine.ledger.store_stage_cache(
                stage_name="axis_mutex_matrix",
                active_config_hash=hash_v1,
                upstream_inputs={"order_id": "RX-PROP-1"},
                result={"arm": "diamond_fine_v2"},
            )
            telemetry = [
                PrismTelemetrySample(f"RX-T-{i}", "diamond_fine_v2", 0.35, 1.8)
                for i in range(12)
            ]
            breaker_res = engine.breaker.evaluate_and_record(
                layer_id="wheel_rough_grind_domain",
                arm="diamond_fine_v2",
                samples=telemetry,
                config_hash=hash_v1,
            )
            self.assertTrue(breaker_res.tripped)

            pub2 = engine.registry.apply_breaker_override(
                edition_id=edition.edition_id,
                layer_id="wheel_rough_grind_domain",
                fallback_recipe=breaker_res.active_recipe,
            )
            self.assertNotEqual(pub2.config_hash, hash_v1)

            # Downstream breaker cache, mutex matrix, and ledger cache must reject hash_v1
            self.assertIsNone(
                engine.breaker.read_cached_decision("wheel_rough_grind_domain", "diamond_fine_v2", pub2.config_hash)
            )
            cache_probe = engine.ledger.lookup_stage_cache(
                stage_name="axis_mutex_matrix",
                active_config_hash=pub2.config_hash,
                upstream_inputs={"order_id": "RX-PROP-1"},
                previous_cache_key=cache_key_v1,
            )
            self.assertTrue(cache_probe.stale_rejected)
            self.assertEqual(cache_probe.reason_code, "CACHE_STALE_INVALIDATED")

    def test_unwritable_regular_file_parent_triggers_degraded_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            blocker_file = Path(tmp) / "regular_blocker"
            blocker_file.write_text("not a directory", encoding="utf-8")
            unwritable_db = blocker_file / "nested.sqlite"

            store = OpticalWalStore(unwritable_db)
            self.assertTrue(store.degraded)
            self.assertIn("STORAGE_DEGRADED", store.degraded_reason)

            engine = OpticalDispatchEngine(db_path=unwritable_db)
            self.assertTrue(engine.store.degraded)
            res = engine.run_degraded_suite()
            self.assertTrue(res["storage_degraded"])

    def test_atomic_snapshot_export_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "exp.sqlite")
            out_file = store.export_atomic_json(
                Path(tmp) / "bundle" / "verdict_snapshot.json",
                {"edition": "ed_1", "count": 2},
            )
            self.assertTrue(out_file.is_file())
            loaded = json.loads(out_file.read_text(encoding="utf-8"))
            self.assertEqual(loaded["edition"], "ed_1")

    def test_http_conflict_and_bad_request_error_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "err.sqlite"
            code, bad = dispatch("POST", "/api/edger/allocate", {"order_id": "", "optician_id": ""}, db_path=db)
            self.assertEqual(code, 400)
            self.assertEqual(bad["code"], "BAD_REQUEST")

            code404, not_found = dispatch("GET", "/api/nonexistent", db_path=db)
            self.assertEqual(code404, 404)
            self.assertEqual(not_found["code"], "NOT_FOUND")


if __name__ == "__main__":
    unittest.main()
