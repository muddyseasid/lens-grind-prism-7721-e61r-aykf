"""Contracts for A/B routing receipts and DAG cache key validation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class StageGraphCycleError(ValueError):
    """Raised when stage dependencies form a directed cycle."""


@dataclass(frozen=True, slots=True)
class EdgerDecisionReceipt:
    """Immutable audit receipt recording routing, arbitration, breaker, and uplift state."""

    receipt_id: str
    order_id: str
    edition_id: str
    revision: int
    config_hash: str
    assigned_arm: str
    resolved_arms: dict[str, str]
    winning_rule_id: str | None
    breaker_tripped: bool
    ood_rejected: bool
    reason_code: str
    cache_key: str
    created_at: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "order_id": self.order_id,
            "edition_id": self.edition_id,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "assigned_arm": self.assigned_arm,
            "resolved_arms": dict(self.resolved_arms),
            "winning_rule_id": self.winning_rule_id,
            "breaker_tripped": self.breaker_tripped,
            "ood_rejected": self.ood_rejected,
            "reason_code": self.reason_code,
            "cache_key": self.cache_key,
            "created_at": self.created_at,
        }


@dataclass(frozen=True, slots=True)
class CacheEntryStatus:
    """Status returned when probing the version-keyed stage cache."""

    cache_hit: bool
    stale_rejected: bool
    cache_key: str
    active_config_hash: str
    stored_config_hash: str | None
    reason_code: str
    payload: dict[str, Any] | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_hit": self.cache_hit,
            "stale_rejected": self.stale_rejected,
            "cache_key": self.cache_key,
            "active_config_hash": self.active_config_hash,
            "stored_config_hash": self.stored_config_hash,
            "reason_code": self.reason_code,
            "payload": self.payload,
        }
