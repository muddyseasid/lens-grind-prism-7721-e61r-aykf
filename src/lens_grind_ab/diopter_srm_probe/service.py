"""SRM chi-square probe and single-pass Welford variance reduction."""

from __future__ import annotations

import math
from typing import Iterable

from .contracts import DiopterStreamSummary, SrmInputError, SrmProbeResult


def _chi_square_survival_upper(chi2: float, df: int) -> float:
    """Approximate upper-tail p-value P(X >= chi2) using regularized gamma series/continued fraction."""
    if chi2 <= 0.0:
        return 1.0
    if df <= 0:
        raise SrmInputError("Degrees of freedom must be positive")
    a = 0.5 * df
    x = 0.5 * chi2
    if x < a + 1.0:
        term = 1.0 / a
        summand = term
        k = 1
        while k <= 200:
            term *= x / (a + k)
            summand += term
            if abs(term) <= abs(summand) * 1e-14:
                break
            k += 1
        log_pref = a * math.log(x) - x - math.lgamma(a)
        lower = summand * math.exp(log_pref)
        return max(0.0, min(1.0, 1.0 - lower))

    # Lentz continued fraction for upper incomplete gamma Q(a, x)
    tiny = 1e-30
    b = x + 1.0 - a
    c = 1.0 / tiny
    d = 1.0 / b if abs(b) > tiny else 1.0 / tiny
    h = d
    for i in range(1, 201):
        an = -i * (i - a)
        b += 2.0
        d = an * d + b
        if abs(d) < tiny:
            d = tiny
        c = b + an / c
        if abs(c) < tiny:
            c = tiny
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < 1e-13:
            break
    log_pref = a * math.log(x) - x - math.lgamma(a)
    upper = math.exp(log_pref) * h
    return max(0.0, min(1.0, upper))


def detect_sample_ratio_mismatch(
    observed_counts: dict[str, int],
    expected_ratios: dict[str, float],
    alpha: float = 0.001,
) -> SrmProbeResult:
    """Run Pearson chi-square test to detect experiment traffic allocation imbalance."""
    if not expected_ratios or len(expected_ratios) < 2:
        raise SrmInputError("At least two experiment arms are required for SRM probe")
    if not (0.0 < alpha < 1.0):
        raise SrmInputError(f"alpha must be in (0, 1), got {alpha}")
    ratio_sum = sum(float(v) for v in expected_ratios.values())
    if abs(ratio_sum - 1.0) > 1e-6 or any(float(v) <= 0.0 for v in expected_ratios.values()):
        raise SrmInputError("expected_ratios must be strictly positive and sum to 1.0")

    arms = sorted(expected_ratios.keys())
    obs = {arm: int(observed_counts.get(arm, 0)) for arm in arms}
    if any(v < 0 for v in obs.values()):
        raise SrmInputError("observed_counts cannot be negative")
    total = sum(obs.values())
    if total == 0:
        return SrmProbeResult(
            total_samples=0,
            chi_square_stat=0.0,
            degrees_of_freedom=len(arms) - 1,
            approx_p_value=1.0,
            alpha=alpha,
            mismatch_detected=False,
            reason_code="SRM_EMPTY_STREAM",
            expected_counts={arm: 0.0 for arm in arms},
            observed_counts=obs,
            relative_deviations={arm: 0.0 for arm in arms},
        )

    expected_counts = {arm: total * float(expected_ratios[arm]) for arm in arms}
    chi2 = 0.0
    rel_dev: dict[str, float] = {}
    for arm in arms:
        exp_val = max(expected_counts[arm], 1e-12)
        diff = obs[arm] - exp_val
        chi2 += (diff * diff) / exp_val
        rel_dev[arm] = diff / exp_val

    df = len(arms) - 1
    p_value = _chi_square_survival_upper(chi2, df)
    mismatch = p_value < alpha
    return SrmProbeResult(
        total_samples=total,
        chi_square_stat=round(chi2, 8),
        degrees_of_freedom=df,
        approx_p_value=p_value,
        alpha=alpha,
        mismatch_detected=mismatch,
        reason_code="SRM_CHI2_ALERT" if mismatch else "OK",
        expected_counts=expected_counts,
        observed_counts=obs,
        relative_deviations=rel_dev,
    )


class WelfordDiopterAccumulator:
    """Single-pass Welford online mean and variance accumulator immune to offset cancellation."""

    def __init__(self, eps: float = 1e-9) -> None:
        if eps <= 0.0:
            raise SrmInputError("eps must be strictly positive")
        self.eps = float(eps)
        self.count = 0
        self.mean = 0.0
        self.m2 = 0.0

    def update(self, value: float) -> None:
        val = float(value)
        if not math.isfinite(val):
            raise SrmInputError(f"Non-finite optical measurement: {value}")
        self.count += 1
        delta = val - self.mean
        self.mean += delta / self.count
        delta2 = val - self.mean
        self.m2 += delta * delta2

    def update_many(self, values: Iterable[float]) -> None:
        for val in values:
            self.update(val)

    @property
    def sample_variance(self) -> float:
        if self.count <= 1:
            return 0.0
        return max(0.0, self.m2 / (self.count - 1))

    @property
    def stabilized_std(self) -> float:
        """Compute sqrt(var + eps) so constant-value streams never produce zero division."""
        return math.sqrt(self.sample_variance + self.eps)


def summarize_diopter_stream(
    values: Iterable[float],
    eps: float = 1e-9,
) -> DiopterStreamSummary:
    """Reduce a diopter/micron deviation stream into stable mean, variance, and z-scores."""
    raw_list = [float(v) for v in values]
    if not raw_list:
        raise SrmInputError("Cannot summarize an empty diopter stream")
    tracker = WelfordDiopterAccumulator(eps=eps)
    tracker.update_many(raw_list)
    var = tracker.sample_variance
    denom = tracker.stabilized_std
    z_scores = tuple((v - tracker.mean) / denom for v in raw_list)
    return DiopterStreamSummary(
        count=tracker.count,
        mean=tracker.mean,
        variance=var,
        std_dev=math.sqrt(var),
        stable_denominator=denom,
        z_scores=z_scores,
        zero_variance_guarded=(var <= 1e-15),
        eps=eps,
    )
