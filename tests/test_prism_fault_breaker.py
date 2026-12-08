"""Unit tests for prism_fault_breaker tolerance breach tripping and optimistic locks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lens_grind_ab.optical_store import OpticalWalStore, StaleEditionError
from lens_grind_ab.prism_fault_breaker.contracts import (
    PrismTelemetrySample,
    StaleBreakerStateError,
)
from lens_grind_ab.prism_fault_breaker.service import (
    PrismFaultBreaker,
    evaluate_prism_breaches,
)


def _samples(n_bad: int, n_good: int, arm: str = "diamond_fine_v2") -> list[PrismTelemetrySample]:
    items = [
        PrismTelemetrySample(order_id=f"BAD-{i}", arm=arm, prism_delta=0.32, decentration_mm=1.7)
        for i in range(n_bad)
    ]
    items.extend(
        PrismTelemetrySample(order_id=f"OK-{i}", arm=arm, prism_delta=0.08, decentration_mm=0.4)
        for i in range(n_good)
    )
    return items


class TestPrismFaultBreaker(unittest.TestCase):
    def test_prism_breach_trips_breaker_to_safe_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "prism.sqlite")
            breaker = PrismFaultBreaker(store, min_samples=10, max_breach_rate=0.06)
            decision = breaker.evaluate_and_record(
                layer_id="wheel_rough_grind_domain",
                arm="diamond_fine_v2",
                samples=_samples(3, 9),
                config_hash="cfg_v1",
                expected_revision=0,
            )
            self.assertTrue(decision.tripped)
            self.assertEqual(decision.reason_code, "PRISM_BREAKER_TRIPPED")
            self.assertEqual(decision.active_recipe, "wheel_cn_diamond_safe_v1")

    def test_healthy_stream_keeps_experiment_arm_active(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "prism.sqlite")
            breaker = PrismFaultBreaker(store, min_samples=10, max_breach_rate=0.10)
            decision = breaker.evaluate_and_record(
                layer_id="wheel_rough_grind_domain",
                arm="diamond_fine_v2",
                samples=_samples(0, 12),
                config_hash="cfg_v1",
            )
            self.assertFalse(decision.tripped)
            self.assertEqual(decision.reason_code, "OK")
            self.assertEqual(decision.active_recipe, "diamond_fine_v2")

    def test_stale_breaker_revision_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "prism.sqlite")
            breaker = PrismFaultBreaker(store, min_samples=10, max_breach_rate=0.06)
            d1 = breaker.evaluate_and_record(
                "wheel_rough_grind_domain", "diamond_fine_v2", _samples(3, 9), "cfg_v1", expected_revision=0
            )
            self.assertEqual(d1.revision, 1)
            with self.assertRaises(StaleBreakerStateError):
                breaker.evaluate_and_record(
                    "wheel_rough_grind_domain", "diamond_fine_v2", _samples(0, 12), "cfg_v1", expected_revision=0
                )
            with self.assertRaises(StaleEditionError):
                store.upsert_breaker("wheel_rough_grind_domain", 1, False, "cfg_v1", "arm", "OK", 0.0, 100)

    def test_config_hash_change_invalidates_breaker_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "prism.sqlite")
            breaker = PrismFaultBreaker(store, min_samples=10)
            breaker.evaluate_and_record("wheel_rough_grind_domain", "diamond_fine_v2", _samples(0, 12), "cfg_v1")
            self.assertIsNotNone(breaker.read_cached_decision("wheel_rough_grind_domain", "diamond_fine_v2", "cfg_v1"))
            self.assertIsNone(breaker.read_cached_decision("wheel_rough_grind_domain", "diamond_fine_v2", "cfg_v2"))

    def test_insufficient_samples_does_not_false_trip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "prism.sqlite")
            breaker = PrismFaultBreaker(store, min_samples=12)
            decision = breaker.evaluate_and_record(
                "wheel_rough_grind_domain", "diamond_fine_v2", _samples(2, 2), "cfg_v1"
            )
            self.assertFalse(decision.tripped)
            self.assertEqual(decision.reason_code, "INSUFFICIENT_BREAKER_SAMPLES")

    def test_non_finite_telemetry_counted_as_breach(self) -> None:
        samples = [
            PrismTelemetrySample("O1", "diamond_fine_v2", float("nan"), 0.5),
            PrismTelemetrySample("O2", "diamond_fine_v2", 0.05, 0.3),
        ]
        total, breaches, rate, _, _ = evaluate_prism_breaches(samples)
        self.assertEqual(total, 2)
        self.assertEqual(breaches, 1)
        self.assertAlmostEqual(rate, 0.5)


if __name__ == "__main__":
    unittest.main()
