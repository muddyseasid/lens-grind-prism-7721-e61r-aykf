"""Imbalanced cohort metrics, zero-positive status handling, and PR-AUC / ECE auditing."""

from __future__ import annotations

from typing import Sequence

from lens_grind_ab.rx_uplift_eval.service import compute_expected_calibration_error

from .contracts import CohortGuardReport, GuardEvalError


def _safe_divide(num: float, den: float) -> float:
    return num / den if den > 0.0 else 0.0


def compute_pr_auc(scores: Sequence[float], labels: Sequence[int]) -> float:
    """Compute step-interpolated Precision-Recall AUC safely when positives are zero."""
    total_pos = sum(1 for y in labels if int(y) == 1)
    if total_pos == 0 or not scores:
        return 0.0
    paired = sorted(zip(scores, labels), key=lambda pair: -float(pair[0]))
    tp = 0
    fp = 0
    prev_recall = 0.0
    auc = 0.0
    for _, label in paired:
        if int(label) == 1:
            tp += 1
        else:
            fp += 1
        recall = tp / total_pos
        precision = tp / (tp + fp)
        auc += (recall - prev_recall) * precision
        prev_recall = recall
    return auc


def _compute_f1_for_class(labels: Sequence[int], preds: Sequence[int], target_cls: int) -> float:
    tp = sum(1 for y, p in zip(labels, preds) if y == target_cls and p == target_cls)
    fp = sum(1 for y, p in zip(labels, preds) if y != target_cls and p == target_cls)
    fn = sum(1 for y, p in zip(labels, preds) if y == target_cls and p != target_cls)
    denom = 2 * tp + fp + fn
    return (2.0 * tp / denom) if denom > 0 else 0.0


def evaluate_cohort_guardrails(
    labels: Sequence[int],
    raw_confidences: Sequence[float],
    calibrated_confidences: Sequence[float],
    ood_flags: Sequence[bool] | None = None,
    decision_threshold: float = 0.5,
) -> CohortGuardReport:
    """Evaluate classification, PR-AUC, macro/micro F1, and ECE without 0/0 crashes."""
    n = len(labels)
    if len(raw_confidences) != n or len(calibrated_confidences) != n:
        raise GuardEvalError("labels and confidence arrays must share the same length")
    if ood_flags is not None and len(ood_flags) != n:
        raise GuardEvalError("ood_flags length must match labels length")

    if n == 0:
        return CohortGuardReport(
            cohort_size=0,
            positive_count=0,
            negative_count=0,
            predicted_positive_count=0,
            cohort_status="EMPTY_COHORT",
            accuracy=0.0,
            precision=0.0,
            recall=0.0,
            f1_macro=0.0,
            f1_micro=0.0,
            pr_auc=0.0,
            raw_ece=0.0,
            calibrated_ece=0.0,
            ece_reduction=0.0,
            ood_rejected_count=0,
        )

    y_true = [1 if int(y) == 1 else 0 for y in labels]
    y_pred = [1 if float(p) >= decision_threshold else 0 for p in calibrated_confidences]
    pos_count = sum(y_true)
    neg_count = n - pos_count
    pred_pos = sum(y_pred)

    tp = sum(1 for y, p in zip(y_true, y_pred) if y == 1 and p == 1)
    fp = sum(1 for y, p in zip(y_true, y_pred) if y == 0 and p == 1)
    fn = sum(1 for y, p in zip(y_true, y_pred) if y == 1 and p == 0)

    accuracy = sum(1 for y, p in zip(y_true, y_pred) if y == p) / n
    precision = _safe_divide(tp, tp + fp)
    recall = _safe_divide(tp, tp + fn)
    f1_pos = _compute_f1_for_class(y_true, y_pred, 1)
    f1_neg = _compute_f1_for_class(y_true, y_pred, 0)
    f1_macro = 0.5 * (f1_pos + f1_neg)
    f1_micro = accuracy

    pr_auc = compute_pr_auc(calibrated_confidences, y_true)
    raw_ece = compute_expected_calibration_error(raw_confidences, y_true)
    cal_ece = compute_expected_calibration_error(calibrated_confidences, y_true)
    ood_count = sum(1 for flag in (ood_flags or ()) if flag)

    if pos_count == 0:
        cohort_status = "EMPTY_POSITIVE_COHORT"
    elif pred_pos == 0:
        cohort_status = "ALL_NEGATIVE_PREDICTIONS"
    else:
        cohort_status = "EVALUATED"

    return CohortGuardReport(
        cohort_size=n,
        positive_count=pos_count,
        negative_count=neg_count,
        predicted_positive_count=pred_pos,
        cohort_status=cohort_status,
        accuracy=round(accuracy, 6),
        precision=round(precision, 6),
        recall=round(recall, 6),
        f1_macro=round(f1_macro, 6),
        f1_micro=round(f1_micro, 6),
        pr_auc=round(pr_auc, 6),
        raw_ece=round(raw_ece, 6),
        calibrated_ece=round(cal_ece, 6),
        ece_reduction=round(raw_ece - cal_ece, 6),
        ood_rejected_count=ood_count,
    )


def summarize_cohort_bins(
    labels: Sequence[int],
    confidences: Sequence[float],
    num_bins: int = 5,
) -> list[dict[str, float | int]]:
    """Produce per-bin reliability calibration buckets without zero-division errors."""
    if len(labels) != len(confidences):
        raise GuardEvalError("labels and confidences must match in length")
    if num_bins <= 0:
        raise GuardEvalError("num_bins must be positive")
    buckets: list[dict[str, float | int]] = []
    for idx in range(num_bins):
        low = idx / num_bins
        high = (idx + 1) / num_bins
        members = [
            (int(y), float(p))
            for y, p in zip(labels, confidences)
            if (low <= float(p) < high) or (idx == num_bins - 1 and float(p) == 1.0)
        ]
        count = len(members)
        avg_conf = _safe_divide(sum(p for _, p in members), count)
        emp_rate = _safe_divide(sum(1.0 for y, _ in members if y == 1), count)
        buckets.append(
            {
                "bin_index": idx,
                "lower": round(low, 4),
                "upper": round(high, 4),
                "count": count,
                "avg_confidence": round(avg_conf, 6),
                "empirical_positive_rate": round(emp_rate, 6),
                "calibration_gap": round(abs(emp_rate - avg_conf), 6),
            }
        )
    return buckets
