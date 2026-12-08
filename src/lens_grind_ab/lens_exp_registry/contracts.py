"""Contracts for experiment edition versioning and config_hash propagation."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


class WindowCollisionError(ValueError):
    """Raised when an experiment edition overlaps an existing half-open effective window."""


class InvalidEditionError(ValueError):
    """Raised when an edition specification violates contract bounds."""


@dataclass(frozen=True, slots=True)
class EditionSpec:
    """Immutable definition of an active progressive-lens edging experiment edition."""

    edition_id: str
    revision: int
    effective_from: int
    effective_until: int
    salt: str
    layers: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    mutex_rules: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    breaker_overrides: dict[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        if not self.edition_id.strip():
            raise InvalidEditionError("edition_id must not be empty")
        if self.revision < 1:
            raise InvalidEditionError("revision must be >= 1")
        if self.effective_from >= self.effective_until:
            raise InvalidEditionError(
                f"Half-open window [{self.effective_from}, {self.effective_until}) must be non-empty"
            )
        if not self.salt.strip():
            raise InvalidEditionError("salt must not be empty")

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "revision": self.revision,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "salt": self.salt,
            "layers": [dict(layer) for layer in self.layers],
            "mutex_rules": [dict(rule) for rule in self.mutex_rules],
            "breaker_overrides": dict(self.breaker_overrides),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EditionSpec:
        spec = cls(
            edition_id=str(raw["edition_id"]),
            revision=int(raw["revision"]),
            effective_from=int(raw["effective_from"]),
            effective_until=int(raw["effective_until"]),
            salt=str(raw["salt"]),
            layers=tuple(dict(item) for item in raw.get("layers", ())),
            mutex_rules=tuple(dict(item) for item in raw.get("mutex_rules", ())),
            breaker_overrides={
                str(k): str(v) for k, v in dict(raw.get("breaker_overrides", {})).items()
            },
        )
        spec.validate()
        return spec


@dataclass(frozen=True, slots=True)
class EditionPublishResult:
    """Receipt emitted after publishing, rolling back, or validating an edition."""

    edition_id: str
    revision: int
    config_hash: str
    previous_config_hash: str | None
    invalidated_modules: tuple[str, ...]
    overlaps_detected: tuple[str, ...]
    status_code: str
    degraded: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "edition_id": self.edition_id,
            "revision": self.revision,
            "config_hash": self.config_hash,
            "previous_config_hash": self.previous_config_hash,
            "invalidated_modules": list(self.invalidated_modules),
            "overlaps_detected": list(self.overlaps_detected),
            "status_code": self.status_code,
            "degraded": self.degraded,
        }
