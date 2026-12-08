"""Unit tests for edger_ab_ledger DAG validation, cache invalidation, and receipts."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lens_grind_ab.axis_mutex_matrix.contracts import MutexArbitrationResult
from lens_grind_ab.edger_ab_ledger.contracts import StageGraphCycleError
from lens_grind_ab.edger_ab_ledger.service import (
    EdgerAbLedger,
    build_stage_cache_key,
    validate_stage_dag,
)
from lens_grind_ab.optical_store import OpticalWalStore
from lens_grind_ab.prism_fault_breaker.contracts import BreakerDecision


class TestEdgerAbLedger(unittest.TestCase):
    def test_stage_dag_cycle_detection_rejects_loop(self) -> None:
        cyclic = {
            "lens_exp_registry": ("edger_ab_ledger",),
            "axis_mutex_matrix": ("lens_exp_registry",),
            "edger_ab_ledger": ("axis_mutex_matrix",),
        }
        with self.assertRaises(StageGraphCycleError) as ctx:
            validate_stage_dag(cyclic)
        self.assertIn("->", str(ctx.exception))

    def test_stage_dag_acyclic_topological_order(self) -> None:
        order = validate_stage_dag(EdgerAbLedger.DEFAULT_STAGE_DAG)
        self.assertLess(order.index("lens_exp_registry"), order.index("axis_mutex_matrix"))
        self.assertLess(order.index("axis_mutex_matrix"), order.index("edger_ab_ledger"))

    def test_registry_change_invalidates_ledger_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "ledger.sqlite")
            ledger = EdgerAbLedger(store, code_version="1.0.0")
            upstream = {"order_id": "RX-55", "layer": "wheel_rough_grind_domain"}
            old_key = ledger.store_stage_cache(
                stage_name="axis_mutex_matrix",
                active_config_hash="hash_rev1",
                upstream_inputs=upstream,
                result={"arm": "diamond_fine_v2"},
            )
            hit = ledger.lookup_stage_cache("axis_mutex_matrix", "hash_rev1", upstream)
            self.assertTrue(hit.cache_hit)
            self.assertEqual(hit.reason_code, "CACHE_HIT")

            # After config_hash changes to hash_rev2, stale cache must be rejected
            miss = ledger.lookup_stage_cache(
                "axis_mutex_matrix",
                "hash_rev2",
                upstream,
                previous_cache_key=old_key,
            )
            self.assertFalse(miss.cache_hit)
            self.assertTrue(miss.stale_rejected)
            self.assertEqual(miss.reason_code, "CACHE_STALE_INVALIDATED")

    def test_record_verdict_overrides_arm_when_breaker_tripped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "ledger.sqlite")
            ledger = EdgerAbLedger(store)
            arb = MutexArbitrationResult(
                order_id="RX-77",
                config_hash="hash_rev1",
                winning_rule_id=None,
                matched_rule_ids=(),
                conflict_notes=(),
                resolved_arm_by_layer={"wheel_rough_grind_domain": "diamond_fine_v2"},
                schedule_overlaps=(),
                status_code="OK",
            )
            brk = BreakerDecision(
                layer_id="wheel_rough_grind_domain",
                arm="diamond_fine_v2",
                revision=1,
                config_hash="hash_rev1",
                total_inspected=12,
                breach_count=4,
                breach_rate=0.333,
                mean_prism_delta=0.22,
                prism_std_dev=0.09,
                tripped=True,
                active_recipe="wheel_cn_diamond_safe_v1",
                reason_code="PRISM_BREAKER_TRIPPED",
            )
            receipt = ledger.record_verdict(
                edition_id="ed1",
                revision=1,
                arbitration=arb,
                breaker=brk,
                ood_rejected=False,
                primary_layer="wheel_rough_grind_domain",
            )
            self.assertTrue(receipt.breaker_tripped)
            self.assertEqual(receipt.assigned_arm, "wheel_cn_diamond_safe_v1")
            self.assertEqual(receipt.reason_code, "PRISM_BREAKER_TRIPPED")
            self.assertEqual(len(store.list_receipts()), 1)

    def test_record_verdict_blocks_ood_order_to_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "ledger.sqlite")
            ledger = EdgerAbLedger(store)
            arb = MutexArbitrationResult(
                order_id="RX-OOD-9",
                config_hash="hash_rev1",
                winning_rule_id=None,
                matched_rule_ids=(),
                conflict_notes=(),
                resolved_arm_by_layer={"wheel_rough_grind_domain": "diamond_fine_v2"},
                schedule_overlaps=(),
                status_code="OK",
            )
            receipt = ledger.record_verdict(
                edition_id="ed1",
                revision=1,
                arbitration=arb,
                breaker=None,
                ood_rejected=True,
                primary_layer="wheel_rough_grind_domain",
            )
            self.assertEqual(receipt.reason_code, "OPTICAL_OOD_REJECTED")
            self.assertEqual(receipt.assigned_arm, "wheel_cn_diamond_safe_v1")

    def test_cache_key_sensitive_to_code_version_and_hash(self) -> None:
        k1, _ = build_stage_cache_key("axis_mutex_matrix", "1.0.0", "h1", {"a": 1})
        k2, _ = build_stage_cache_key("axis_mutex_matrix", "1.0.1", "h1", {"a": 1})
        k3, _ = build_stage_cache_key("axis_mutex_matrix", "1.0.0", "h2", {"a": 1})
        self.assertEqual(len({k1, k2, k3}), 3)


if __name__ == "__main__":
    unittest.main()
