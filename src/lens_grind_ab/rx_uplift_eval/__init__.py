"""Stabilized treatment uplift scoring, temperature calibration, and OOD gate."""

from .contracts import CentroidStats, UpliftScoreResult
from .service import (
    compute_expected_calibration_error,
    fit_temperature_scaler,
    score_rx_uplift,
    shifted_logsumexp,
    stabilized_softmax,
)

__all__ = [
    "CentroidStats",
    "UpliftScoreResult",
    "compute_expected_calibration_error",
    "fit_temperature_scaler",
    "score_rx_uplift",
    "shifted_logsumexp",
    "stabilized_softmax",
]
