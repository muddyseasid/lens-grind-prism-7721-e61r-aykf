"""Data contracts for progressive lens edging request intake and traffic routing."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

SUPPORTED_MATERIALS = ("CR-39", "1.60_MR8", "1.67_MR7", "1.74_MR174", "POLYCARB")
SUPPORTED_CORRIDORS = (11, 13, 15)


class InvalidLensOrderError(ValueError):
    """Raised when an incoming lens edging order fails structural contract validation."""


@dataclass(frozen=True, slots=True)
class LensOrderRequest:
    """Normalized progressive lens prescription order entering the routing engine."""

    order_id: str
    optician_id: str
    material: str
    sphere_d: float
    cylinder_d: float
    add_power_d: float
    corridor_mm: int
    pd_mm: float
    request_ts: int
    logits: tuple[float, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "optician_id": self.optician_id,
            "material": self.material,
            "sphere_d": self.sphere_d,
            "cylinder_d": self.cylinder_d,
            "add_power_d": self.add_power_d,
            "corridor_mm": self.corridor_mm,
            "pd_mm": self.pd_mm,
            "request_ts": self.request_ts,
            "logits": list(self.logits),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LensOrderRequest:
        order_id = str(raw.get("order_id", "")).strip()
        optician_id = str(raw.get("optician_id", "")).strip()
        material = str(raw.get("material", "")).strip().upper()
        if not order_id or not optician_id:
            raise InvalidLensOrderError("order_id and optician_id must be non-empty")
        if material not in SUPPORTED_MATERIALS:
            raise InvalidLensOrderError(f"Unsupported lens material: {material}")
        corridor_mm = int(raw.get("corridor_mm", 13))
        if corridor_mm not in SUPPORTED_CORRIDORS:
            raise InvalidLensOrderError(f"Unsupported progressive corridor: {corridor_mm}")
        logits_raw = raw.get("logits", ())
        logits = tuple(float(v) for v in logits_raw)
        return cls(
            order_id=order_id,
            optician_id=optician_id,
            material=material,
            sphere_d=float(raw["sphere_d"]),
            cylinder_d=float(raw["cylinder_d"]),
            add_power_d=float(raw["add_power_d"]),
            corridor_mm=corridor_mm,
            pd_mm=float(raw["pd_mm"]),
            request_ts=int(raw["request_ts"]),
            logits=logits,
        )


@dataclass(frozen=True, slots=True)
class EdgerLayerSpec:
    """Traffic allocation specification for a single edging experiment layer."""

    layer_id: str
    domain_rank: int
    traffic_ratio: dict[str, float]
    mutex_group: str = "default_mutex"

    def validate(self) -> None:
        if not self.layer_id.strip():
            raise InvalidLensOrderError("layer_id must not be empty")
        if not self.traffic_ratio:
            raise InvalidLensOrderError(f"Layer {self.layer_id} has empty traffic_ratio")
        total = sum(float(v) for v in self.traffic_ratio.values())
        if any(float(v) < 0.0 for v in self.traffic_ratio.values()):
            raise InvalidLensOrderError(f"Layer {self.layer_id} contains negative arm ratio")
        if abs(total - 1.0) > 1e-6:
            raise InvalidLensOrderError(
                f"Layer {self.layer_id} ratios must sum to 1.0, got {total:.6f}"
            )

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> EdgerLayerSpec:
        spec = cls(
            layer_id=str(raw["layer_id"]),
            domain_rank=int(raw.get("domain_rank", 1)),
            traffic_ratio={str(k): float(v) for k, v in raw["traffic_ratio"].items()},
            mutex_group=str(raw.get("mutex_group", "default_mutex")),
        )
        spec.validate()
        return spec


@dataclass(frozen=True, slots=True)
class RoutedTrafficSlot:
    """Deterministic salted slot assignment for one order inside one layer."""

    order_id: str
    layer_id: str
    mutex_group: str
    slot: int
    total_slots: int
    assigned_arm: str
    salt_digest_prefix: str
    rx_complexity_band: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "layer_id": self.layer_id,
            "mutex_group": self.mutex_group,
            "slot": self.slot,
            "total_slots": self.total_slots,
            "assigned_arm": self.assigned_arm,
            "salt_digest_prefix": self.salt_digest_prefix,
            "rx_complexity_band": self.rx_complexity_band,
        }
