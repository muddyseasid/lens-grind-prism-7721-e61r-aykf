"""Contracts for imbalanced optical cohort evaluation and calibration auditing."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class GuardEvalError(ValueError):
    """Raised when evaluation input arrays have mismatched or invalid lengths."""


@dataclass(frozen=True, slots=True)
class CohortGuardReport:
    """Offline quality metrics safe under zero-positive or all-negative cohorts."""

    cohort_size: int
    positive_count: int
    negative_count: int
    predicted_positive_count: int
    cohort_status: str
    accuracy: float
    precision: float
    recall: float
    f1_macro: float
    f1_micro: float
    pr_auc: float
    raw_ece: float
    calibrated_ece: float
    ece_reduction: float
    ood_rejected_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "cohort_size": self.cohort_size,
            "positive_count": self.positive_count,
            "negative_count": self.negative_count,
            "predicted_positive_count": self.predicted_positive_count,
            "cohort_status": self.cohort_status,
            "accuracy": self.accuracy,
            "precision": self.precision,
            "recall": self.recall,
            "f1_macro": self.f1_macro,
            "f1_micro": self.f1_micro,
            "pr_auc": self.pr_auc,
            "raw_ece": self.raw_ece,
            "calibrated_ece": self.calibrated_ece,
            "ece_reduction": self.ece_reduction,
            "ood_rejected_count": self.ood_rejected_count,
        }
