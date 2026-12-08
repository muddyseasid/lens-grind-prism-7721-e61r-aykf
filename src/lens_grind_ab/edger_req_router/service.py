"""Deterministic request normalization and SHA-256 salted slot assignment."""

from __future__ import annotations

import hashlib
import math
from typing import Any

from .contracts import (
    EdgerLayerSpec,
    InvalidLensOrderError,
    LensOrderRequest,
    RoutedTrafficSlot,
)


def classify_rx_complexity(order: LensOrderRequest) -> str:
    """Categorize progressive Rx difficulty by spherical equivalent and corridor."""
    for value, name in (
        (order.sphere_d, "sphere_d"),
        (order.cylinder_d, "cylinder_d"),
        (order.add_power_d, "add_power_d"),
        (order.pd_mm, "pd_mm"),
    ):
        if not math.isfinite(value):
            raise InvalidLensOrderError(f"Non-finite optical parameter: {name}")
    spherical_eq = abs(order.sphere_d + 0.5 * order.cylinder_d)
    if spherical_eq >= 6.0 or order.material == "1.74_MR174" or order.corridor_mm == 11:
        return "high_curvature_tight"
    if spherical_eq >= 3.0 or order.add_power_d >= 2.0:
        return "moderate_progressive"
    return "standard_corridor"


def normalize_lens_order(raw: dict[str, Any] | LensOrderRequest) -> LensOrderRequest:
    """Validate and canonicalize incoming progressive lens edging request."""
    if isinstance(raw, LensOrderRequest):
        order = raw
    else:
        order = LensOrderRequest.from_dict(raw)
    classify_rx_complexity(order)
    if order.pd_mm <= 0.0:
        raise InvalidLensOrderError("pd_mm must be strictly positive")
    if order.request_ts < 0:
        raise InvalidLensOrderError("request_ts must be non-negative")
    return order


def compute_salted_slot(
    order_id: str,
    layer_id: str,
    salt: str,
    total_slots: int = 10000,
) -> tuple[int, str]:
    """Compute a deterministic integer bucket in [0, total_slots) via SHA-256."""
    if total_slots <= 0:
        raise InvalidLensOrderError("total_slots must be positive")
    if not salt.strip():
        raise InvalidLensOrderError("salt must not be empty")
    material = f"{salt}:{layer_id}:{order_id}".encode("utf-8")
    digest = hashlib.sha256(material).digest()
    slot = int.from_bytes(digest[:8], byteorder="big", signed=False) % total_slots
    return slot, digest.hex()[:12]


def _allocate_arm_boundaries(
    traffic_ratio: dict[str, float],
    total_slots: int,
) -> list[tuple[str, int, int]]:
    """Convert arm ratios to contiguous slot intervals summing exactly to total_slots."""
    arms = sorted(traffic_ratio.keys())
    raw_counts = [(arm, float(traffic_ratio[arm]) * total_slots) for arm in arms]
    floors = {arm: int(math.floor(val)) for arm, val in raw_counts}
    remainder = total_slots - sum(floors.values())
    by_frac = sorted(
        arms,
        key=lambda a: (-(float(traffic_ratio[a]) * total_slots - floors[a]), a),
    )
    for idx in range(remainder):
        floors[by_frac[idx]] += 1

    boundaries: list[tuple[str, int, int]] = []
    cursor = 0
    for arm in arms:
        width = floors[arm]
        boundaries.append((arm, cursor, cursor + width))
        cursor += width
    return boundaries


def bucket_edger_traffic(
    order: LensOrderRequest | dict[str, Any],
    layer: EdgerLayerSpec | dict[str, Any],
    salt: str,
    total_slots: int = 10000,
) -> RoutedTrafficSlot:
    """Assign a normalized progressive lens order deterministically into a layer arm."""
    norm_order = normalize_lens_order(order)
    layer_spec = layer if isinstance(layer, EdgerLayerSpec) else EdgerLayerSpec.from_dict(layer)
    layer_spec.validate()
    slot, digest_prefix = compute_salted_slot(
        order_id=norm_order.order_id,
        layer_id=layer_spec.layer_id,
        salt=salt,
        total_slots=total_slots,
    )
    boundaries = _allocate_arm_boundaries(layer_spec.traffic_ratio, total_slots)
    chosen_arm = boundaries[-1][0]
    for arm, low, high in boundaries:
        if low <= slot < high:
            chosen_arm = arm
            break
    band = classify_rx_complexity(norm_order)
    return RoutedTrafficSlot(
        order_id=norm_order.order_id,
        layer_id=layer_spec.layer_id,
        mutex_group=layer_spec.mutex_group,
        slot=slot,
        total_slots=total_slots,
        assigned_arm=chosen_arm,
        salt_digest_prefix=digest_prefix,
        rx_complexity_band=band,
    )


def route_order_across_layers(
    order: LensOrderRequest | dict[str, Any],
    layers: list[EdgerLayerSpec | dict[str, Any]],
    salt: str,
    total_slots: int = 10000,
) -> dict[str, RoutedTrafficSlot]:
    """Route a single order across multiple edging experiment layers deterministically."""
    norm_order = normalize_lens_order(order)
    routed: dict[str, RoutedTrafficSlot] = {}
    for layer in sorted(
        (l if isinstance(l, EdgerLayerSpec) else EdgerLayerSpec.from_dict(l) for l in layers),
        key=lambda item: (item.domain_rank, item.layer_id),
    ):
        routed[layer.layer_id] = bucket_edger_traffic(
            order=norm_order,
            layer=layer,
            salt=salt,
            total_slots=total_slots,
        )
    return routed
