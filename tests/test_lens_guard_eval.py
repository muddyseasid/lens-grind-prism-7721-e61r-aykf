"""Unit tests for lens_guard_eval skewed and empty-positive cohort evaluation."""

from __future__ import annotations

import unittest

from lens_grind_ab.lens_guard_eval.contracts import GuardEvalError
from lens_grind_ab.lens_guard_eval.service import compute_pr_auc, evaluate_cohort_guardrails


class TestLensGuardEval(unittest.TestCase):
    def test_empty_positive_cohort_safe_status(self) -> None:
        report = evaluate_cohort_guardrails(
            labels=[0, 0, 0, 0, 0],
            raw_confidences=[0.9, 0.85, 0.7, 0.2, 0.1],
            calibrated_confidences=[0.4, 0.3, 0.2, 0.1, 0.05],
            ood_flags=[True, False, False, False, False],
        )
        self.assertEqual(report.cohort_status, "EMPTY_POSITIVE_COHORT")
        self.assertEqual(report.positive_count, 0)
        self.assertEqual(report.pr_auc, 0.0)
        self.assertEqual(report.recall, 0.0)
        self.assertEqual(report.ood_rejected_count, 1)

    def test_all_negative_predictions_returns_explicit_status(self) -> None:
        report = evaluate_cohort_guardrails(
            labels=[1, 0, 0, 0, 0],
            raw_confidences=[0.4, 0.3, 0.2, 0.1, 0.1],
            calibrated_confidences=[0.35, 0.25, 0.15, 0.1, 0.05],
            decision_threshold=0.5,
        )
        self.assertEqual(report.cohort_status, "ALL_NEGATIVE_PREDICTIONS")
        self.assertEqual(report.predicted_positive_count, 0)
        self.assertEqual(report.precision, 0.0)
        self.assertGreater(report.pr_auc, 0.9)

    def test_empty_cohort_returns_zeroed_report(self) -> None:
        report = evaluate_cohort_guardrails([], [], [])
        self.assertEqual(report.cohort_status, "EMPTY_COHORT")
        self.assertEqual(report.cohort_size, 0)

    def test_balanced_cohort_ece_reduction_positive(self) -> None:
        labels = [1, 1, 0, 0]
        raw = [0.99, 0.99, 0.99, 0.99]
        cal = [0.95, 0.92, 0.08, 0.05]
        report = evaluate_cohort_guardrails(labels, raw, cal)
        self.assertEqual(report.cohort_status, "EVALUATED")
        self.assertGreater(report.ece_reduction, 0.3)
        self.assertAlmostEqual(report.pr_auc, 1.0, places=6)
        self.assertAlmostEqual(report.f1_macro, 1.0, places=6)

    def test_pr_auc_zero_when_no_positives(self) -> None:
        self.assertEqual(compute_pr_auc([0.9, 0.5, 0.2], [0, 0, 0]), 0.0)

    def test_mismatched_lengths_raise_guard_eval_error(self) -> None:
        with self.assertRaises(GuardEvalError):
            evaluate_cohort_guardrails([1, 0], [0.5], [0.5, 0.5])
        with self.assertRaises(GuardEvalError):
            evaluate_cohort_guardrails([1, 0], [0.5, 0.5], [0.5, 0.5], ood_flags=[True])


if __name__ == "__main__":
    unittest.main()
