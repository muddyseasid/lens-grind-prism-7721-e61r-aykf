"""Unit tests for axis_mutex_matrix arbitration and half-open window overlap checks."""

from __future__ import annotations

import unittest

from lens_grind_ab.axis_mutex_matrix.contracts import MutexRuleSpec, StaleMutexMatrixError
from lens_grind_ab.axis_mutex_matrix.service import (
    AxisMutexMatrix,
    arbitrate_mutex_rules,
    scan_schedule_conflicts,
)
from lens_grind_ab.edger_req_router.contracts import LensOrderRequest, RoutedTrafficSlot
from lens_grind_ab.lens_exp_registry.contracts import EditionSpec


def _make_order(**kwargs) -> LensOrderRequest:
    params = dict(
        order_id="RX-MTX-1",
        optician_id="OPT-1",
        material="1.74_MR174",
        sphere_d=-6.0,
        cylinder_d=-1.5,
        add_power_d=2.75,
        corridor_mm=11,
        pd_mm=30.0,
        request_ts=1765000500,
        logits=(1.0, 2.0),
    )
    params.update(kwargs)
    return LensOrderRequest(**params)


def _make_slots() -> dict[str, RoutedTrafficSlot]:
    return {
        "wheel_rough_grind_domain": RoutedTrafficSlot(
            order_id="RX-MTX-1",
            layer_id="wheel_rough_grind_domain",
            mutex_group="axis_spindle_exclusive",
            slot=7200,
            total_slots=10000,
            assigned_arm="diamond_fine_v2",
            salt_digest_prefix="abc",
            rx_complexity_band="high_curvature_tight",
        ),
        "polish_bevel_domain": RoutedTrafficSlot(
            order_id="RX-MTX-1",
            layer_id="polish_bevel_domain",
            mutex_group="axis_spindle_exclusive",
            slot=8100,
            total_slots=10000,
            assigned_arm="cerium_adaptive_v2",
            salt_digest_prefix="def",
            rx_complexity_band="high_curvature_tight",
        ),
    }


class TestAxisMutexMatrix(unittest.TestCase):
    def test_order_invariant_arbitration(self) -> None:
        order = _make_order()
        slots = _make_slots()
        rule_a = MutexRuleSpec(
            rule_id="R_LOW_TIER",
            tier_rank=2,
            priority_weight=99,
            target_layer="wheel_rough_grind_domain",
            blocked_arms=(),
            materials=("1.74_MR174",),
        )
        rule_b = MutexRuleSpec(
            rule_id="R_HIGH_TIER_BLOCK",
            tier_rank=0,
            priority_weight=50,
            target_layer="wheel_rough_grind_domain",
            blocked_arms=("diamond_fine_v2",),
            materials=("1.74_MR174",),
        )
        res_ab = arbitrate_mutex_rules(order, slots, [rule_a, rule_b], config_hash="h1")
        res_ba = arbitrate_mutex_rules(order, slots, [rule_b, rule_a], config_hash="h1")
        self.assertEqual(res_ab.winning_rule_id, "R_HIGH_TIER_BLOCK")
        self.assertEqual(res_ab.winning_rule_id, res_ba.winning_rule_id)
        self.assertEqual(res_ab.resolved_arm_by_layer, res_ba.resolved_arm_by_layer)
        self.assertEqual(res_ab.resolved_arm_by_layer["wheel_rough_grind_domain"], "control")

    def test_cross_layer_mutex_group_prevents_dual_treatment(self) -> None:
        order = _make_order(material="CR-39", corridor_mm=15, add_power_d=1.25)
        slots = _make_slots()
        res = arbitrate_mutex_rules(order, slots, [], config_hash="h2")
        non_control = [v for v in res.resolved_arm_by_layer.values() if v != "control"]
        self.assertEqual(len(non_control), 1)
        self.assertTrue(any("mutex_group=axis_spindle_exclusive" in n for n in res.conflict_notes))

    def test_schedule_half_open_boundary_no_overlap(self) -> None:
        r1 = MutexRuleSpec("R1", 1, 50, "wheel_rough_grind_domain", effective_from=100, effective_until=200)
        r2 = MutexRuleSpec("R2", 1, 60, "wheel_rough_grind_domain", effective_from=200, effective_until=300)
        self.assertEqual(scan_schedule_conflicts([r1, r2]), ())

    def test_schedule_overlap_detected_and_reported(self) -> None:
        r1 = MutexRuleSpec("R1", 1, 50, "wheel_rough_grind_domain", effective_from=100, effective_until=250)
        r2 = MutexRuleSpec("R2", 1, 60, "wheel_rough_grind_domain", effective_from=200, effective_until=300)
        overlaps = scan_schedule_conflicts([r1, r2])
        self.assertEqual(len(overlaps), 1)
        self.assertIn("R1<->R2", overlaps[0])
        res = arbitrate_mutex_rules(_make_order(), _make_slots(), [r1, r2], config_hash="h3")
        self.assertEqual(res.status_code, "MUTEX_WINDOW_OVERLAP")

    def test_matrix_cache_invalidation_on_config_hash_change(self) -> None:
        edition_v1 = EditionSpec(
            edition_id="ed1",
            revision=1,
            effective_from=100,
            effective_until=900,
            salt="s1",
            mutex_rules=({"rule_id": "R1", "tier_rank": 1, "priority_weight": 50, "target_layer": "wheel_rough_grind_domain"},),
        )
        matrix = AxisMutexMatrix()
        matrix.compile_for_edition(edition_v1, "hash_v1")
        with self.assertRaises(StaleMutexMatrixError):
            matrix.assert_hash_fresh("hash_v2")

    def test_breaker_override_propagates_through_matrix(self) -> None:
        edition_v2 = EditionSpec(
            edition_id="ed1",
            revision=2,
            effective_from=100,
            effective_until=1767000000,
            salt="s1",
            breaker_overrides={"wheel_rough_grind_domain": "wheel_cn_diamond_safe_v1"},
        )
        matrix = AxisMutexMatrix()
        res = matrix.resolve(_make_order(), _make_slots(), edition_v2, "hash_v2")
        self.assertEqual(res.resolved_arm_by_layer["wheel_rough_grind_domain"], "wheel_cn_diamond_safe_v1")


if __name__ == "__main__":
    unittest.main()
