"""Order-invariant mutex rule arbitration and half-open window overlap inspection."""

from __future__ import annotations

from typing import Any

from lens_grind_ab.edger_req_router.contracts import LensOrderRequest, RoutedTrafficSlot
from lens_grind_ab.lens_exp_registry.contracts import EditionSpec

from .contracts import MutexArbitrationResult, MutexRuleSpec, StaleMutexMatrixError


def _rule_matches_order(rule: MutexRuleSpec, order: LensOrderRequest) -> bool:
    """Return True if all specified predicate conditions hold for the progressive Rx."""
    if rule.materials and order.material not in rule.materials:
        return False
    if rule.corridors and order.corridor_mm not in rule.corridors:
        return False
    if rule.min_add_power is not None and order.add_power_d < rule.min_add_power:
        return False
    if rule.effective_from is not None and rule.effective_until is not None:
        if not (rule.effective_from <= order.request_ts < rule.effective_until):
            return False
    return True


def scan_schedule_conflicts(rules: list[MutexRuleSpec]) -> tuple[str, ...]:
    """Detect overlapping half-open [effective_from, effective_until) rule windows per layer."""
    by_layer: dict[str, list[MutexRuleSpec]] = {}
    for rule in rules:
        if rule.effective_from is not None and rule.effective_until is not None:
            by_layer.setdefault(rule.target_layer, []).append(rule)

    overlaps: list[str] = []
    for layer_id in sorted(by_layer):
        group = sorted(
            by_layer[layer_id],
            key=lambda r: (int(r.effective_from or 0), int(r.effective_until or 0), r.rule_id),
        )
        for i in range(len(group)):
            for j in range(i + 1, len(group)):
                r1, r2 = group[i], group[j]
                if (r1.effective_from or 0) < (r2.effective_until or 0) and (
                    r2.effective_from or 0
                ) < (r1.effective_until or 0):
                    pair = f"{layer_id}:{r1.rule_id}<->{r2.rule_id}"
                    overlaps.append(pair)
    return tuple(sorted(overlaps))


def arbitrate_mutex_rules(
    order: LensOrderRequest,
    routed_slots: dict[str, RoutedTrafficSlot],
    rules: list[MutexRuleSpec],
    config_hash: str,
    baseline_arm: str = "control",
) -> MutexArbitrationResult:
    """Arbitrate all matching mutex rules deterministically independent of input rule order."""
    sorted_rules = sorted(
        rules,
        key=lambda r: (r.tier_rank, -r.priority_weight, r.rule_id),
    )
    matched = [rule for rule in sorted_rules if _rule_matches_order(rule, order)]
    overlaps = scan_schedule_conflicts(sorted_rules)

    resolved: dict[str, str] = {
        layer_id: slot.assigned_arm for layer_id, slot in sorted(routed_slots.items())
    }
    conflict_notes: list[str] = []
    winning_by_layer: dict[str, MutexRuleSpec] = {}

    for rule in matched:
        layer_id = rule.target_layer
        if layer_id not in resolved:
            continue
        prev = winning_by_layer.get(layer_id)
        if prev is not None:
            conflict_notes.append(
                f"{layer_id}:{prev.rule_id}(tier={prev.tier_rank},w={prev.priority_weight})"
                f" overrides {rule.rule_id}(tier={rule.tier_rank},w={rule.priority_weight})"
            )
            continue
        winning_by_layer[layer_id] = rule
        if resolved[layer_id] in rule.blocked_arms:
            conflict_notes.append(
                f"{layer_id}:{rule.rule_id} blocked arm={resolved[layer_id]} -> {baseline_arm}"
            )
            resolved[layer_id] = baseline_arm

    # Cross-layer mutual exclusion within the same mutex_group:
    # Keep non-control treatment on only the highest-precedence domain_rank layer.
    groups: dict[str, list[RoutedTrafficSlot]] = {}
    for slot in routed_slots.values():
        groups.setdefault(slot.mutex_group, []).append(slot)
    for group_name in sorted(groups):
        active_treatments = [
            s.layer_id for s in sorted(groups[group_name], key=lambda x: x.layer_id)
            if resolved.get(s.layer_id, baseline_arm) != baseline_arm
        ]
        if len(active_treatments) > 1:
            keeper = active_treatments[0]
            for dropped in active_treatments[1:]:
                conflict_notes.append(
                    f"mutex_group={group_name}: kept {keeper}, demoted {dropped}->{baseline_arm}"
                )
                resolved[dropped] = baseline_arm

    top_winner = matched[0].rule_id if matched else None
    status = "MUTEX_WINDOW_OVERLAP" if overlaps else "OK"
    return MutexArbitrationResult(
        order_id=order.order_id,
        config_hash=config_hash,
        winning_rule_id=top_winner,
        matched_rule_ids=tuple(r.rule_id for r in matched),
        conflict_notes=tuple(conflict_notes),
        resolved_arm_by_layer=resolved,
        schedule_overlaps=overlaps,
        status_code=status,
    )


class AxisMutexMatrix:
    """Cached mutex matrix bound to active registry config_hash; invalidates on hash change."""

    def __init__(self) -> None:
        self._cached_hash: str | None = None
        self._compiled_rules: tuple[MutexRuleSpec, ...] = ()

    def compile_for_edition(self, edition: EditionSpec, config_hash: str) -> tuple[MutexRuleSpec, ...]:
        if self._cached_hash == config_hash and self._compiled_rules:
            return self._compiled_rules
        compiled = tuple(
            sorted(
                (MutexRuleSpec.from_dict(r) for r in edition.mutex_rules),
                key=lambda r: (r.tier_rank, -r.priority_weight, r.rule_id),
            )
        )
        self._cached_hash = config_hash
        self._compiled_rules = compiled
        return compiled

    def assert_hash_fresh(self, expected_config_hash: str) -> None:
        if self._cached_hash is not None and self._cached_hash != expected_config_hash:
            raise StaleMutexMatrixError(
                f"Cached mutex matrix hash {self._cached_hash} != {expected_config_hash}"
            )

    def resolve(
        self,
        order: LensOrderRequest,
        routed_slots: dict[str, RoutedTrafficSlot],
        edition: EditionSpec,
        config_hash: str,
        baseline_arm: str = "control",
    ) -> MutexArbitrationResult:
        rules = list(self.compile_for_edition(edition, config_hash))
        result = arbitrate_mutex_rules(
            order=order,
            routed_slots=routed_slots,
            rules=rules,
            config_hash=config_hash,
            baseline_arm=baseline_arm,
        )
        for layer_id, override_recipe in sorted(edition.breaker_overrides.items()):
            if layer_id in result.resolved_arm_by_layer:
                result.resolved_arm_by_layer[layer_id] = override_recipe
        return result
