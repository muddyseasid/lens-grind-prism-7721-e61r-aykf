"""Unit tests for edger_req_router deterministic progressive lens routing."""

from __future__ import annotations

import unittest

from lens_grind_ab.edger_req_router.contracts import (
    EdgerLayerSpec,
    InvalidLensOrderError,
    LensOrderRequest,
)
from lens_grind_ab.edger_req_router.service import (
    bucket_edger_traffic,
    classify_rx_complexity,
    compute_salted_slot,
    normalize_lens_order,
    route_order_across_layers,
)


def _sample_order(**overrides) -> dict:
    base = {
        "order_id": "RX-1001",
        "optician_id": "OPT-SH-01",
        "material": "1.67_MR7",
        "sphere_d": -3.5,
        "cylinder_d": -1.25,
        "add_power_d": 1.75,
        "corridor_mm": 13,
        "pd_mm": 31.5,
        "request_ts": 1765000100,
        "logits": [1.0, 2.0, 0.5],
    }
    base.update(overrides)
    return base


class TestEdgerReqRouter(unittest.TestCase):
    def test_deterministic_salted_bucketing_reproducible(self) -> None:
        layer = EdgerLayerSpec("wheel_rough_grind_domain", 1, {"control": 0.5, "diamond_fine_v2": 0.5})
        first = bucket_edger_traffic(_sample_order(), layer, salt="salt_v3")
        second = bucket_edger_traffic(_sample_order(), layer, salt="salt_v3")
        self.assertEqual(first.slot, second.slot)
        self.assertEqual(first.assigned_arm, second.assigned_arm)
        self.assertEqual(first.salt_digest_prefix, second.salt_digest_prefix)

    def test_different_layers_produce_decorrelated_slots(self) -> None:
        s1, _ = compute_salted_slot("RX-1001", "wheel_rough_grind_domain", "salt_v3", 10000)
        s2, _ = compute_salted_slot("RX-1001", "polish_bevel_domain", "salt_v3", 10000)
        self.assertNotEqual(s1, s2)
        self.assertTrue(0 <= s1 < 10000)
        self.assertTrue(0 <= s2 < 10000)

    def test_rx_complexity_classification_bands(self) -> None:
        high = normalize_lens_order(_sample_order(material="1.74_MR174", corridor_mm=11))
        mod = normalize_lens_order(_sample_order(material="CR-39", sphere_d=-3.5, add_power_d=2.25))
        std = normalize_lens_order(_sample_order(material="CR-39", sphere_d=-1.0, cylinder_d=-0.25, add_power_d=1.25))
        self.assertEqual(classify_rx_complexity(high), "high_curvature_tight")
        self.assertEqual(classify_rx_complexity(mod), "moderate_progressive")
        self.assertEqual(classify_rx_complexity(std), "standard_corridor")

    def test_invalid_material_and_corridor_rejected(self) -> None:
        with self.assertRaises(InvalidLensOrderError):
            normalize_lens_order(_sample_order(material="UNKNOWN_RESIN"))
        with self.assertRaises(InvalidLensOrderError):
            normalize_lens_order(_sample_order(corridor_mm=9))
        with self.assertRaises(InvalidLensOrderError):
            normalize_lens_order(_sample_order(pd_mm=0.0))

    def test_layer_ratio_sum_conservation_validation(self) -> None:
        with self.assertRaises(InvalidLensOrderError):
            EdgerLayerSpec.from_dict({"layer_id": "bad", "traffic_ratio": {"a": 0.4, "b": 0.4}})
        with self.assertRaises(InvalidLensOrderError):
            EdgerLayerSpec.from_dict({"layer_id": "neg", "traffic_ratio": {"a": -0.2, "b": 1.2}})

    def test_route_order_across_multiple_layers_empirical_balance(self) -> None:
        layers = [
            EdgerLayerSpec("wheel_rough_grind_domain", 1, {"control": 0.5, "diamond_fine_v2": 0.5}, "g1"),
            EdgerLayerSpec("polish_bevel_domain", 2, {"control": 0.7, "cerium_adaptive_v2": 0.3}, "g1"),
        ]
        counts = {"control": 0, "diamond_fine_v2": 0}
        for i in range(400):
            routed = route_order_across_layers(_sample_order(order_id=f"RX-{i:04d}"), layers, salt="balance_salt")
            counts[routed["wheel_rough_grind_domain"].assigned_arm] += 1
        self.assertGreater(counts["control"], 160)
        self.assertGreater(counts["diamond_fine_v2"], 160)


if __name__ == "__main__":
    unittest.main()
