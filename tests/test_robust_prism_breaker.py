"""Unit tests for the spike-resistant prism fault breaker and streaming replay."""

from __future__ import annotations

import math
import tempfile
import unittest
from pathlib import Path

from lens_grind_ab.optical_store import OpticalWalStore
from lens_grind_ab.prism_fault_breaker.contracts import (
    PrismTelemetrySample,
    StaleBreakerStateError,
)
from lens_grind_ab.prism_fault_breaker.replay_benchmark import (
    ReplayProfile,
    run_replay_benchmark,
    synthesize_net_readings,
)
from lens_grind_ab.prism_fault_breaker.robust_contracts import (
    RobustBreakerConfig,
    RobustBreakerVerdict,
)
from lens_grind_ab.prism_fault_breaker.robust_service import (
    ArmRobustReduction,
    RobustPrismFaultBreaker,
    replay_telemetry_stream,
)


def _healthy(n: int, arm: str = "diamond_fine_v2", start: int = 0) -> list[PrismTelemetrySample]:
    return [
        PrismTelemetrySample(f"RX-H-{start + i}", arm, 0.08 + (i % 3) * 0.01, 0.4)
        for i in range(n)
    ]


def _spikes(n: int, arm: str = "diamond_fine_v2", start: int = 0) -> list[PrismTelemetrySample]:
    return [
        PrismTelemetrySample(f"RX-S-{start + i}", arm, 50.0 + i, 30.0 + i)
        for i in range(n)
    ]


class TestRobustBreakerCore(unittest.TestCase):
    def _breaker(self, **kwargs: object) -> RobustPrismFaultBreaker:
        tmp = tempfile.mkdtemp()
        store = OpticalWalStore(Path(tmp) / "robust.sqlite")
        return RobustPrismFaultBreaker(store, RobustBreakerConfig(**kwargs))

    def test_empty_batch_reports_no_sample_and_never_trips(self) -> None:
        breaker = self._breaker()
        verdict = breaker.evaluate("layer", "armA", [], "cfg1")
        self.assertIsInstance(verdict, RobustBreakerVerdict)
        self.assertEqual(verdict.reason_code, "EMPTY_BREAKER_BATCH")
        self.assertFalse(verdict.tripped)
        self.assertEqual(verdict.total_received, 0)
        self.assertEqual(verdict.valid_samples, 0)
        self.assertEqual(verdict.active_recipe, "armA")
        self.assertEqual(verdict.quarantined_order_ids, ())

    def test_replay_empty_stream_returns_explicit_empty_verdict(self) -> None:
        verdicts = replay_telemetry_stream(iter(()), "layer", "cfg1")
        self.assertEqual(len(verdicts), 1)
        verdict = next(iter(verdicts.values()))
        self.assertEqual(verdict.reason_code, "EMPTY_BREAKER_BATCH")
        self.assertFalse(verdict.tripped)

    def test_constant_batch_statistics_are_stable_and_finite(self) -> None:
        samples = [
            PrismTelemetrySample(f"C{i}", "armA", 0.10, 0.4)
            for i in range(30)
        ]
        verdict = self._breaker().evaluate("layer", "armA", samples, "cfg1")
        self.assertEqual(verdict.reason_code, "OK")
        self.assertEqual(verdict.stats.std_dev, 0.0)
        self.assertGreater(verdict.stats.robust_std, 0.0)
        self.assertTrue(math.isfinite(verdict.stats.mean))
        self.assertTrue(math.isfinite(verdict.stats.robust_std))
        self.assertEqual(verdict.stats.min_value, verdict.stats.max_value)

    def test_focimeter_spike_storm_does_not_reroute_healthy_orders(self) -> None:
        samples = _healthy(40) + _spikes(4, start=40)
        verdict = self._breaker().evaluate("layer", "diamond_fine_v2", samples, "cfg1")
        self.assertFalse(verdict.tripped)
        self.assertEqual(verdict.reason_code, "OK")
        self.assertEqual(verdict.spike_samples, 4)
        self.assertEqual(verdict.robust_breach_count, 0)
        self.assertEqual(verdict.robust_breach_rate, 0.0)
        self.assertEqual(len(verdict.quarantined_order_ids), 4)
        self.assertTrue(all(oid.startswith("RX-S-") for oid in verdict.quarantined_order_ids))

    def test_sporadic_spikes_inside_large_stream_remain_quarantined(self) -> None:
        samples = _healthy(5000)
        for idx in (733, 2017, 4099):
            samples.append(
                PrismTelemetrySample(f"RX-BIG-{idx}", "diamond_fine_v2", 42.0, 28.0)
            )
        verdict = self._breaker().evaluate("layer", "diamond_fine_v2", samples, "cfg1")
        self.assertFalse(verdict.tripped)
        self.assertEqual(verdict.spike_samples, 3)
        self.assertEqual(verdict.robust_breach_count, 0)

    def test_sustained_wheel_wear_trips_breaker_to_baseline(self) -> None:
        samples = [
            PrismTelemetrySample(f"W{i}", "diamond_fine_v2", 0.26 + 0.004 * i, 1.52 + 0.01 * i)
            for i in range(30)
        ]
        breaker = self._breaker()
        verdict = breaker.evaluate("layer", "diamond_fine_v2", samples, "cfg1")
        self.assertTrue(verdict.tripped)
        self.assertEqual(verdict.reason_code, "PRISM_BREAKER_TRIPPED")
        self.assertEqual(verdict.trigger, "WHEEL_WEAR_DRIFT")
        self.assertEqual(verdict.active_recipe, "wheel_cn_diamond_safe_v1")
        # Sustained breaches must not be hidden as quarantined spikes.
        self.assertEqual(verdict.spike_samples, 0)
        self.assertGreater(verdict.recent_breach_rate, 0.0)

    def test_rate_breach_without_level_shift_trips_on_robust_rate(self) -> None:
        # Many independent moderate breaches (no extreme outlier, no single level shift).
        samples = []
        for i in range(30):
            prism = 0.30 if i % 2 == 0 else 0.09
            samples.append(PrismTelemetrySample(f"R{i}", "armA", prism, 0.5))
        verdict = self._breaker(max_breach_rate=0.1).evaluate("layer", "armA", samples, "cfg1")
        self.assertTrue(verdict.tripped)
        self.assertEqual(verdict.trigger, "ROBUST_BREACH_RATE")

    def test_non_finite_probe_readings_isolated_to_their_arm(self) -> None:
        bad = [
            PrismTelemetrySample(f"B{i}", "badArm", float("nan"), float("inf"))
            for i in range(12)
        ]
        good = _healthy(18, arm="goodArm")
        verdicts = replay_telemetry_stream(bad + good, "layer", "cfg1")
        self.assertEqual(set(verdicts), {"badArm", "goodArm"})
        bad_verdict = verdicts["badArm"]
        good_verdict = verdicts["goodArm"]
        self.assertEqual(bad_verdict.invalid_samples, 12)
        self.assertEqual(bad_verdict.valid_samples, 0)
        self.assertFalse(bad_verdict.tripped)
        self.assertEqual(good_verdict.invalid_samples, 0)
        self.assertEqual(good_verdict.reason_code, "OK")
        self.assertFalse(good_verdict.tripped)

    def test_arm_isolation_under_mixed_spike_and_wear_traffic(self) -> None:
        control = _healthy(60, arm="control")
        experiment = [
            PrismTelemetrySample(f"E{i}", "diamond_fine_v2", 0.27 + 0.003 * i, 1.6)
            for i in range(30)
        ]
        experiment += _spikes(2, arm="diamond_fine_v2", start=900)
        verdicts = replay_telemetry_stream(control + experiment, "layer", "cfg1")
        self.assertFalse(verdicts["control"].tripped)
        self.assertTrue(verdicts["diamond_fine_v2"].tripped)
        self.assertEqual(
            verdicts["diamond_fine_v2"].trigger, "WHEEL_WEAR_DRIFT"
        )

    def test_extreme_magnitude_readings_never_overflow_verdict(self) -> None:
        samples = _healthy(20)
        samples.append(PrismTelemetrySample("X1", "armA", 1e308, 0.4))
        samples.append(PrismTelemetrySample("X2", "armA", -1e308, 0.4))
        verdict = self._breaker().evaluate("layer", "armA", samples, "cfg1")
        payload = verdict.to_dict()
        for key, value in payload["stats"].items():
            if isinstance(value, float):
                self.assertTrue(math.isfinite(value), key)
        self.assertTrue(math.isfinite(verdict.robust_breach_rate))
        self.assertTrue(math.isfinite(verdict.recent_breach_rate))
        # Extreme readings are tolerance breaches; they are either quarantined as spikes or
        # counted as robust breaches, and every emitted statistic stays finite.
        self.assertGreaterEqual(verdict.spike_samples + verdict.robust_breach_count, 1)
        self.assertFalse(verdict.tripped)

    def test_insufficient_samples_never_trips(self) -> None:
        samples = [
            PrismTelemetrySample("P1", "armA", 0.33, 1.7),
            PrismTelemetrySample("P2", "armA", 0.31, 1.65),
        ]
        verdict = self._breaker(min_samples=12).evaluate("layer", "armA", samples, "cfg1")
        self.assertFalse(verdict.tripped)
        self.assertEqual(verdict.reason_code, "INSUFFICIENT_BREAKER_SAMPLES")

    def test_evaluate_and_record_persists_with_revision_cas(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "cas.sqlite")
            breaker = RobustPrismFaultBreaker(store)
            samples = _healthy(20) + _spikes(2, start=20)
            first = breaker.evaluate_and_record(
                "layer", "armA", samples, "cfg1", expected_revision=0
            )
            self.assertEqual(first.revision, 1)
            row = store.get_breaker("layer")
            assert row is not None
            self.assertFalse(row["tripped"])
            with self.assertRaises(StaleBreakerStateError):
                breaker.evaluate_and_record(
                    "layer", "armA", samples, "cfg1", expected_revision=0
                )
            second = breaker.evaluate_and_record(
                "layer", "armA", samples, "cfg1", expected_revision=1
            )
            self.assertEqual(second.revision, 2)

    def test_config_hash_change_invalidates_cached_verdict(self) -> None:
        breaker = self._breaker()
        verdict = breaker.evaluate_and_record(
            "layer", "armA", _healthy(14), "cfg1"
        )
        self.assertEqual(verdict.revision, 1)
        self.assertIsNotNone(breaker.read_cached_verdict("layer", "armA", "cfg1"))
        self.assertIsNone(breaker.read_cached_verdict("layer", "armA", "cfg2"))
        self.assertTrue(breaker.invalidate_on_hash_change("cfg2"))

    def test_reduction_memory_is_bounded_independent_of_stream_length(self) -> None:
        small = ArmRobustReduction.create("armA", RobustBreakerConfig(), 1e-9)
        for sample in _healthy(50):
            small.ingest(sample)
        large = ArmRobustReduction.create("armA", RobustBreakerConfig(), 1e-9)
        for sample in _healthy(20_000):
            large.ingest(sample)
        self.assertLessEqual(len(large.anchor_ring), 256)
        self.assertLessEqual(len(large.wear_window), RobustBreakerConfig().wear_window_size)
        self.assertEqual(len(large.wear_window), len(small.wear_window))


class TestReplayBenchmark(unittest.TestCase):
    def test_synthetic_stream_captures_spikes_and_wear_semantics(self) -> None:
        samples = synthesize_net_readings(10_000)
        self.assertEqual(len(samples), 10_000)
        verdicts = replay_telemetry_stream(samples, "layer", "cfg1")
        control = verdicts["control"]
        experiment = verdicts["diamond_fine_v2"]
        self.assertFalse(control.tripped)
        self.assertGreater(control.spike_samples, 0)
        self.assertTrue(experiment.tripped)
        self.assertEqual(experiment.trigger, "WHEEL_WEAR_DRIFT")

    def test_benchmark_meets_throughput_p95_and_memory_budget(self) -> None:
        samples = synthesize_net_readings(10_000)
        report = run_replay_benchmark(samples, runs=5)
        self.assertIn("performance_accepted", report)
        legacy = report["legacy"]
        robust = report["robust"]
        self.assertIsInstance(legacy, ReplayProfile)
        self.assertIsInstance(robust, ReplayProfile)
        self.assertGreater(
            robust.throughput_per_sec,
            legacy.throughput_per_sec,
            "robust replay must outperform the current breaker on throughput",
        )
        self.assertLessEqual(
            robust.p95_latency_ms,
            legacy.p95_latency_ms,
            "P95 latency must not exceed the current breaker baseline",
        )
        self.assertLessEqual(
            robust.peak_kib,
            legacy.peak_kib,
            "peak memory must not exceed the current breaker baseline",
        )
        self.assertTrue(report["performance_accepted"])


if __name__ == "__main__":
    unittest.main()
