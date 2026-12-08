"""Max-shifted LogSumExp/Softmax, temperature calibration, and free-energy OOD gate."""

from __future__ import annotations

import math
from typing import Iterable, Sequence

from lens_grind_ab.edger_req_router.contracts import LensOrderRequest

from .contracts import CentroidStats, UpliftInputError, UpliftScoreResult


def shifted_logsumexp(logits: Sequence[float]) -> float:
    """Compute log(sum(exp(z))) safely for arbitrarily large positive or negative logits."""
    vals = [float(x) for x in logits]
    if not vals:
        raise UpliftInputError("logits sequence cannot be empty")
    if any(not math.isfinite(x) for x in vals):
        raise UpliftInputError("logits contain non-finite values")
    peak = max(vals)
    acc = sum(math.exp(x - peak) for x in vals)
    return peak + math.log(acc)


def stabilized_softmax(logits: Sequence[float], temperature: float = 1.0) -> tuple[float, ...]:
    """Compute temperature-scaled softmax via max subtraction to prevent overflow/underflow."""
    if temperature <= 0.0 or not math.isfinite(temperature):
        raise UpliftInputError(f"temperature must be finite and > 0, got {temperature}")
    vals = [float(x) / temperature for x in logits]
    lse = shifted_logsumexp(vals)
    probs = tuple(math.exp(x - lse) for x in vals)
    return probs


def compute_rx_mahalanobis(order: LensOrderRequest, centroid: CentroidStats) -> float:
    """Compute diagonal Mahalanobis L2 distance of an Rx order from lab training centroid."""
    z_sph = (order.sphere_d - centroid.sphere_mean) / centroid.sphere_std
    z_cyl = (order.cylinder_d - centroid.cylinder_mean) / centroid.cylinder_std
    z_add = (order.add_power_d - centroid.add_power_mean) / centroid.add_power_std
    z_pd = (order.pd_mm - centroid.pd_mm_mean) / centroid.pd_mm_std
    return math.sqrt((z_sph * z_sph + z_cyl * z_cyl + z_add * z_add + z_pd * z_pd) / 4.0)


def score_rx_uplift(
    order: LensOrderRequest,
    centroid: CentroidStats | None = None,
    temperature: float = 1.45,
    ood_energy_threshold: float = -1.35,
    max_mahalanobis: float = 3.0,
) -> UpliftScoreResult:
    """Score Rx order uplift probabilities and apply hybrid energy + distance OOD rejection."""
    logits = order.logits if order.logits else (0.5, 1.0, 0.2)
    stats = centroid or CentroidStats()
    raw_probs = stabilized_softmax(logits, temperature=1.0)
    cal_probs = stabilized_softmax(logits, temperature=temperature)
    lse_t = shifted_logsumexp([x / temperature for x in logits])
    dist = compute_rx_mahalanobis(order, stats)
    # Free-energy proxy penalized by out-of-distribution Rx distance
    free_energy = -temperature * lse_t + 0.65 * dist
    # Higher free_energy or excessive distance signals distribution shift;
    # also keep negative-energy OOD check for weak-logit outliers.
    is_ood = dist > max_mahalanobis or (-free_energy < ood_energy_threshold and dist > 1.8)
    return UpliftScoreResult(
        order_id=order.order_id,
        logsumexp=round(shifted_logsumexp(logits), 8),
        raw_probs=tuple(round(p, 8) for p in raw_probs),
        calibrated_probs=tuple(round(p, 8) for p in cal_probs),
        temperature=temperature,
        free_energy_score=round(free_energy, 6),
        mahalanobis_distance=round(dist, 6),
        ood_rejected=is_ood,
        reason_code="OPTICAL_OOD_REJECTED" if is_ood else "OK",
    )


def compute_expected_calibration_error(
    confidences: Sequence[float],
    labels: Sequence[int],
    n_bins: int = 10,
) -> float:
    """Compute ECE over [0, 1] confidence bins."""
    if len(confidences) != len(labels):
        raise UpliftInputError("confidences and labels must have identical length")
    if not confidences:
        return 0.0
    total = len(confidences)
    ece = 0.0
    for b in range(n_bins):
        low = b / n_bins
        high = (b + 1) / n_bins
        indices = [
            idx
            for idx, c in enumerate(confidences)
            if (low <= c < high) or (b == n_bins - 1 and c == 1.0)
        ]
        if not indices:
            continue
        avg_conf = sum(confidences[i] for i in indices) / len(indices)
        avg_acc = sum(1.0 if labels[i] == 1 else 0.0 for i in indices) / len(indices)
        ece += (len(indices) / total) * abs(avg_acc - avg_conf)
    return ece


def fit_temperature_scaler(
    logits_batch: Iterable[Sequence[float]],
    labels: Sequence[int],
    grid_min: float = 0.5,
    grid_max: float = 5.0,
    steps: int = 46,
) -> float:
    """Minimize negative log-likelihood over a 1D temperature grid."""
    batch = [tuple(float(v) for v in row) for row in logits_batch]
    if len(batch) != len(labels) or not batch:
        raise UpliftInputError("Non-empty matching logits_batch and labels required")
    best_temp = 1.0
    best_nll = float("inf")
    for idx in range(steps):
        temp = grid_min + (grid_max - grid_min) * idx / max(steps - 1, 1)
        nll = 0.0
        for row, target in zip(batch, labels):
            probs = stabilized_softmax(row, temperature=temp)
            cls_idx = 1 if int(target) == 1 and len(probs) > 1 else 0
            p = max(probs[cls_idx], 1e-12)
            nll -= math.log(p)
        if nll < best_nll:
            best_nll = nll
            best_temp = temp
    return round(best_temp, 4)


def compute_brier_score(confidences: Sequence[float], labels: Sequence[int]) -> float:
    """Compute mean squared probability error (Brier score) for calibration validation."""
    if len(confidences) != len(labels):
        raise UpliftInputError("confidences and labels must match in length")
    if not confidences:
        return 0.0
    sq_err = sum((float(p) - (1.0 if int(y) == 1 else 0.0)) ** 2 for p, y in zip(confidences, labels))
    return sq_err / len(confidences)
