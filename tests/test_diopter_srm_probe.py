"""Unit tests for diopter_srm_probe chi-square and Welford variance stability."""

from __future__ import annotations

import math
import statistics
import unittest

from lens_grind_ab.diopter_srm_probe.contracts import SrmInputError
from lens_grind_ab.diopter_srm_probe.service import (
    WelfordDiopterAccumulator,
    detect_sample_ratio_mismatch,
    summarize_diopter_stream,
)


class TestDiopterSrmProbe(unittest.TestCase):
    def test_balanced_traffic_passes_srm_probe(self) -> None:
        res = detect_sample_ratio_mismatch(
            observed_counts={"control": 502, "diamond_fine_v2": 498},
            expected_ratios={"control": 0.5, "diamond_fine_v2": 0.5},
            alpha=0.001,
        )
        self.assertFalse(res.mismatch_detected)
        self.assertEqual(res.reason_code, "OK")
        self.assertGreater(res.approx_p_value, 0.5)

    def test_skewed_traffic_triggers_srm_alert(self) -> None:
        res = detect_sample_ratio_mismatch(
            observed_counts={"control": 650, "diamond_fine_v2": 350},
            expected_ratios={"control": 0.5, "diamond_fine_v2": 0.5},
            alpha=0.001,
        )
        self.assertTrue(res.mismatch_detected)
        self.assertEqual(res.reason_code, "SRM_CHI2_ALERT")
        self.assertLess(res.approx_p_value, 1e-10)

    def test_large_offset_welford_and_zero_variance(self) -> None:
        # Naive E[x^2] - E[x]^2 with huge baseline 1e9 + tiny perturbation suffers catastrophic cancellation
        base = 1e9
        stream = [base + 0.001, base + 0.002, base + 0.003, base + 0.001, base + 0.004]
        summary = summarize_diopter_stream(stream, eps=1e-9)
        ref_var = statistics.variance(stream)
        self.assertTrue(math.isfinite(summary.variance))
        self.assertAlmostEqual(summary.variance, ref_var, places=9)
        self.assertTrue(all(math.isfinite(z) for z in summary.z_scores))

        # Constant stream must guard denominator with eps instead of dividing by zero
        const_summary = summarize_diopter_stream([250.0, 250.0, 250.0, 250.0], eps=1e-9)
        self.assertTrue(const_summary.zero_variance_guarded)
        self.assertEqual(const_summary.variance, 0.0)
        self.assertAlmostEqual(const_summary.stable_denominator, math.sqrt(1e-9), places=12)
        self.assertEqual(const_summary.z_scores, (0.0, 0.0, 0.0, 0.0))

    def test_empty_stream_srm_returns_explicit_empty_code(self) -> None:
        res = detect_sample_ratio_mismatch(
            observed_counts={"control": 0, "diamond_fine_v2": 0},
            expected_ratios={"control": 0.5, "diamond_fine_v2": 0.5},
        )
        self.assertEqual(res.reason_code, "SRM_EMPTY_STREAM")
        self.assertFalse(res.mismatch_detected)

    def test_incremental_accumulator_matches_batch_summary(self) -> None:
        vals = [0.12, 0.18, 0.25, 0.09, 0.31]
        acc = WelfordDiopterAccumulator(eps=1e-9)
        for v in vals:
            acc.update(v)
        summary = summarize_diopter_stream(vals, eps=1e-9)
        self.assertAlmostEqual(acc.mean, summary.mean, places=12)
        self.assertAlmostEqual(acc.sample_variance, summary.variance, places=12)

    def test_invalid_ratios_or_non_finite_readings_rejected(self) -> None:
        with self.assertRaises(SrmInputError):
            detect_sample_ratio_mismatch({"a": 10, "b": 10}, {"a": 0.3, "b": 0.3})
        with self.assertRaises(SrmInputError):
            summarize_diopter_stream([1.0, float("nan")])
        with self.assertRaises(SrmInputError):
            summarize_diopter_stream([])


if __name__ == "__main__":
    unittest.main()
