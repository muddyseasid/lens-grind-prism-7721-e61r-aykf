"""Contracts for spike-resistant prism quality gate and wheel-wear circuit breaker.

The robust gate distinguishes three kinds of inspection readings:

* ``robust``   - in-distribution measurements used for statistics and tolerance verdicts;
* ``spike``    - isolated focimeter (焦度计) transients quarantined from breach statistics so
                 healthy orders are never rerouted by a single contaminated reading;
* ``invalid``  - non-finite probe telemetry. Invalid readings are isolated to the experiment
                 arm that produced them and never poison other arms' verdicts.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .contracts import BreakerDecision, PrismTelemetrySample, StaleBreakerStateError

__all__ = [
    "BreakerDecision",
    "PrismTelemetrySample",
    "RobustBreakerConfig",
    "RobustBreakerVerdict",
    "RobustStreamStats",
    "StaleBreakerStateError",
]


@dataclass(frozen=True, slots=True)
class RobustBreakerConfig:
    """Tunable policy for the spike-resistant breaker (all thresholds are policy-driven)."""

    prism_tolerance: float = 0.25
    decentration_limit_mm: float = 1.5
    max_breach_rate: float = 0.06
    min_samples: int = 12
    # A reading is a focimeter spike when it lies this many robust standard deviations beyond
    # the robust (median + MAD) center, unless the deviation is physically impossible anyway.
    spike_z_threshold: float = 6.0
    # Persistent level shift: sustained readings beyond this many robust SD above tolerance
    # indicate progressive grinding-wheel wear rather than random noise.
    wear_z_threshold: float = 2.5
    # Share of the most recent window that must breach tolerance to confirm gradual wear.
    wear_window_ratio: float = 0.5
    wear_window_size: int = 20
    # At least this many valid observations are required before spike/wear statistics engage.
    robust_min_pairs: int = 5
    baseline_recipe_id: str = "wheel_cn_diamond_safe_v1"

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None = None) -> "RobustBreakerConfig":
        policy = policy or {}
        return cls(
            prism_tolerance=float(policy.get("prism_tolerance_delta", 0.25)),
            decentration_limit_mm=float(policy.get("decentration_limit_mm", 1.5)),
            max_breach_rate=float(policy.get("max_prism_breach_rate", 0.06)),
            min_samples=int(policy.get("min_breaker_samples", 12)),
            spike_z_threshold=float(policy.get("spike_z_threshold", 6.0)),
            wear_z_threshold=float(policy.get("wear_z_threshold", 2.5)),
            wear_window_ratio=float(policy.get("wear_window_ratio", 0.5)),
            wear_window_size=int(policy.get("wear_window_size", 20)),
            robust_min_pairs=int(policy.get("robust_min_pairs", 5)),
            baseline_recipe_id=str(
                policy.get("baseline_recipe_id", "wheel_cn_diamond_safe_v1")
            ),
        )


@dataclass(frozen=True, slots=True)
class RobustStreamStats:
    """Finite, order-independent statistics for one experiment arm's robust readings."""

    count: int
    mean: float
    std_dev: float
    median: float
    robust_std: float
    min_value: float
    max_value: float
    recent_breach_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "count": self.count,
            "mean": self.mean,
            "std_dev": self.std_dev,
            "median": self.median,
            "robust_std": self.robust_std,
            "min_value": self.min_value,
            "max_value": self.max_value,
            "recent_breach_rate": self.recent_breach_rate,
        }


@dataclass(frozen=True, slots=True)
class RobustBreakerVerdict:
    """Spike-resistant quality-gate verdict for a single (layer, arm) experiment group."""

    layer_id: str
    arm: str
    revision: int
    config_hash: str
    total_received: int
    valid_samples: int
    invalid_samples: int
    spike_samples: int
    robust_breach_count: int
    robust_breach_rate: float
    recent_breach_rate: float
    stats: RobustStreamStats
    tripped: bool
    active_recipe: str
    reason_code: str
    trigger: str
    quarantined_order_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer_id": self.layer_id,
            "arm": self.arm,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "total_received": self.total_received,
            "valid_samples": self.valid_samples,
            "invalid_samples": self.invalid_samples,
            "spike_samples": self.spike_samples,
            "robust_breach_count": self.robust_breach_count,
            "robust_breach_rate": self.robust_breach_rate,
            "recent_breach_rate": self.recent_breach_rate,
            "stats": self.stats.to_dict(),
            "tripped": self.tripped,
            "active_recipe": self.active_recipe,
            "reason_code": self.reason_code,
            "trigger": self.trigger,
            "quarantined_order_ids": list(self.quarantined_order_ids),
        }
