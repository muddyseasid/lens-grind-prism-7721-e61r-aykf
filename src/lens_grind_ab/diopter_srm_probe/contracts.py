"""Data contracts for optical SRM detection and Welford variance monitoring."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class SrmInputError(ValueError):
    """Raised when observed or expected traffic distributions are malformed."""


@dataclass(frozen=True, slots=True)
class SrmProbeResult:
    """Goodness-of-fit chi-square result for experiment arm sample ratio mismatch."""

    total_samples: int
    chi_square_stat: float
    degrees_of_freedom: int
    approx_p_value: float
    alpha: float
    mismatch_detected: bool
    reason_code: str
    expected_counts: dict[str, float]
    observed_counts: dict[str, int]
    relative_deviations: dict[str, float]

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_samples": self.total_samples,
            "chi_square_stat": self.chi_square_stat,
            "degrees_of_freedom": self.degrees_of_freedom,
            "approx_p_value": self.approx_p_value,
            "alpha": self.alpha,
            "mismatch_detected": self.mismatch_detected,
            "reason_code": self.reason_code,
            "expected_counts": dict(self.expected_counts),
            "observed_counts": dict(self.observed_counts),
            "relative_deviations": dict(self.relative_deviations),
        }


@dataclass(frozen=True, slots=True)
class DiopterStreamSummary:
    """Numerically stable summary of optical center or diopter deviation streams."""

    count: int
    mean: float
    variance: float
    std_dev: float
    stable_denominator: float
    z_scores: tuple[float, ...]
    zero_variance_guarded: bool
    eps: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "variance": self.variance,
            "std_dev": self.std_dev,
            "stable_denominator": self.stable_denominator,
            "z_scores": list(self.z_scores),
            "zero_variance_guarded": self.zero_variance_guarded,
            "eps": self.eps,
        }
