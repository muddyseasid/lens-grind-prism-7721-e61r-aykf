"""Data contracts for lens uplift probability calibration and OOD gating."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class UpliftInputError(ValueError):
    """Raised when logits or calibration temperature inputs are invalid."""


@dataclass(frozen=True, slots=True)
class CentroidStats:
    """In-distribution progressive lens Rx centroid and per-feature scale."""

    sphere_mean: float = -2.75
    sphere_std: float = 2.25
    cylinder_mean: float = -0.85
    cylinder_std: float = 0.75
    add_power_mean: float = 1.75
    add_power_std: float = 0.65
    pd_mm_mean: float = 31.5
    pd_mm_std: float = 2.4

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CentroidStats:
        return cls(
            sphere_mean=float(raw.get("sphere_mean", -2.75)),
            sphere_std=max(float(raw.get("sphere_std", 2.25)), 1e-6),
            cylinder_mean=float(raw.get("cylinder_mean", -0.85)),
            cylinder_std=max(float(raw.get("cylinder_std", 0.75)), 1e-6),
            add_power_mean=float(raw.get("add_power_mean", 1.75)),
            add_power_std=max(float(raw.get("add_power_std", 0.65)), 1e-6),
            pd_mm_mean=float(raw.get("pd_mm_mean", 31.5)),
            pd_mm_std=max(float(raw.get("pd_mm_std", 2.4)), 1e-6),
        )


@dataclass(frozen=True, slots=True)
class UpliftScoreResult:
    """Calibrated uplift probabilities, energy score, and OOD decision for one Rx order."""

    order_id: str
    logsumexp: float
    raw_probs: tuple[float, ...]
    calibrated_probs: tuple[float, ...]
    temperature: float
    free_energy_score: float
    mahalanobis_distance: float
    ood_rejected: bool
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "logsumexp": self.logsumexp,
            "raw_probs": list(self.raw_probs),
            "calibrated_probs": list(self.calibrated_probs),
            "temperature": self.temperature,
            "free_energy_score": self.free_energy_score,
            "mahalanobis_distance": self.mahalanobis_distance,
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
        }
