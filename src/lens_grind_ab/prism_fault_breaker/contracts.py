"""Contracts for prism error and optical center circuit breaking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class StaleBreakerStateError(RuntimeError):
    """Raised when a circuit breaker evaluation encounters a stale config_hash or revision."""


@dataclass(frozen=True, slots=True)
class PrismTelemetrySample:
    """Single optical inspection reading after progressive lens edging."""

    order_id: str
    arm: str
    prism_delta: float
    decentration_mm: float

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PrismTelemetrySample:
        return cls(
            order_id=str(raw["order_id"]),
            arm=str(raw["arm"]),
            prism_delta=float(raw["prism_delta"]),
            decentration_mm=float(raw["decentration_mm"]),
        )


@dataclass(frozen=True, slots=True)
class BreakerDecision:
    """Circuit breaker verdict and fallback recipe assignment for one layer."""

    layer_id: str
    arm: str
    revision: int
    config_hash: str
    total_inspected: int
    breach_count: int
    breach_rate: float
    mean_prism_delta: float
    prism_std_dev: float
    tripped: bool
    active_recipe: str
    reason_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm": self.arm,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "total_inspected": self.total_inspected,
            "breach_count": self.breach_count,
            "breach_rate": self.breach_rate,
            "mean_prism_delta": self.mean_prism_delta,
            "prism_std_dev": self.prism_std_dev,
            "tripped": self.tripped,
            "active_recipe": self.active_recipe,
            "reason_code": self.reason_code,
        }
