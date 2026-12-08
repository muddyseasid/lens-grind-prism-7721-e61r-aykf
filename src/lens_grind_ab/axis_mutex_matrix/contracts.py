"""Data contracts for lens edging mutex arbitration and rule precedence."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class StaleMutexMatrixError(RuntimeError):
    """Raised when cached mutex matrix state does not match active registry config_hash."""


@dataclass(frozen=True, slots=True)
class MutexRuleSpec:
    """Explicit priority rule governing progressive lens arm exclusions."""

    rule_id: str
    tier_rank: int
    priority_weight: int
    target_layer: str
    blocked_arms: tuple[str, ...] = field(default_factory=tuple)
    materials: tuple[str, ...] = field(default_factory=tuple)
    corridors: tuple[int, ...] = field(default_factory=tuple)
    min_add_power: float | None = None
    effective_from: int | None = None
    effective_until: int | None = None

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> MutexRuleSpec:
        return cls(
            rule_id=str(raw["rule_id"]),
            tier_rank=int(raw.get("tier_rank", 1)),
            priority_weight=int(raw.get("priority_weight", 50)),
            target_layer=str(raw["target_layer"]),
            blocked_arms=tuple(str(x) for x in raw.get("blocked_arms", ())),
            materials=tuple(str(x).upper() for x in raw.get("materials", ())),
            corridors=tuple(int(x) for x in raw.get("corridors", ())),
            min_add_power=(
                float(raw["min_add_power"]) if raw.get("min_add_power") is not None else None
            ),
            effective_from=(
                int(raw["effective_from"]) if raw.get("effective_from") is not None else None
            ),
            effective_until=(
                int(raw["effective_until"]) if raw.get("effective_until") is not None else None
            ),
        )


@dataclass(frozen=True, slots=True)
class MutexArbitrationResult:
    """Deterministic arbitration verdict across matched mutex rules."""

    order_id: str
    config_hash: str
    winning_rule_id: str | None
    matched_rule_ids: tuple[str, ...]
    conflict_notes: tuple[str, ...]
    resolved_arm_by_layer: dict[str, str]
    schedule_overlaps: tuple[str, ...]
    status_code: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "config_hash": self.config_hash,
            "winning_rule_id": self.winning_rule_id,
            "matched_rule_ids": list(self.matched_rule_ids),
            "conflict_notes": list(self.conflict_notes),
            "resolved_arm_by_layer": dict(self.resolved_arm_by_layer),
            "schedule_overlaps": list(self.schedule_overlaps),
            "status_code": self.status_code,
        }
