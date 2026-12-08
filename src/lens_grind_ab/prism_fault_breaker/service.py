"""Prism diopter breach evaluation and optimistic-lock circuit breaker state machine."""

from __future__ import annotations

import math
import time
from typing import Iterable

from lens_grind_ab.diopter_srm_probe.service import summarize_diopter_stream
from lens_grind_ab.optical_store import OpticalWalStore

from .contracts import BreakerDecision, PrismTelemetrySample, StaleBreakerStateError


def evaluate_prism_breaches(
    samples: Iterable[PrismTelemetrySample],
    prism_tolerance: float = 0.25,
    decentration_limit_mm: float = 1.5,
    eps: float = 1e-9,
) -> tuple[int, int, float, float, float]:
    """Count prism/decentration breaches and summarize prism error via Welford reduction."""
    sample_list = list(samples)
    if not sample_list:
        return 0, 0, 0.0, 0.0, 0.0

    breaches = 0
    prism_values: list[float] = []
    for item in sample_list:
        if not (math.isfinite(item.prism_delta) and math.isfinite(item.decentration_mm)):
            breaches += 1
            continue
        prism_abs = abs(item.prism_delta)
        dec_abs = abs(item.decentration_mm)
        prism_values.append(prism_abs)
        if prism_abs >= prism_tolerance or dec_abs > decentration_limit_mm:
            breaches += 1

    total = len(sample_list)
    breach_rate = breaches / total
    if not prism_values:
        return total, breaches, breach_rate, 0.0, 0.0
    summary = summarize_diopter_stream(prism_values, eps=eps)
    return total, breaches, breach_rate, summary.mean, summary.std_dev


class PrismFaultBreaker:
    """Monitors prism tolerances, trips circuit on breach, and enforces revision CAS."""

    def __init__(
        self,
        store: OpticalWalStore,
        prism_tolerance: float = 0.25,
        decentration_limit_mm: float = 1.5,
        max_breach_rate: float = 0.06,
        min_samples: int = 10,
        baseline_recipe_id: str = "wheel_cn_diamond_safe_v1",
    ) -> None:
        self.store = store
        self.prism_tolerance = float(prism_tolerance)
        self.decentration_limit_mm = float(decentration_limit_mm)
        self.max_breach_rate = float(max_breach_rate)
        self.min_samples = int(min_samples)
        self.baseline_recipe_id = baseline_recipe_id
        self._cached_config_hash: str | None = None
        self._cached_decisions: dict[str, BreakerDecision] = {}

    def invalidate_on_hash_change(self, active_config_hash: str) -> bool:
        """Clear local breaker cache whenever upstream registry config_hash changes."""
        if self._cached_config_hash is not None and self._cached_config_hash != active_config_hash:
            self._cached_decisions.clear()
            self._cached_config_hash = active_config_hash
            return True
        self._cached_config_hash = active_config_hash
        return False

    def evaluate_and_record(
        self,
        layer_id: str,
        arm: str,
        samples: Iterable[PrismTelemetrySample],
        config_hash: str,
        expected_revision: int | None = None,
        now_ts: int | None = None,
    ) -> BreakerDecision:
        """Evaluate arm telemetry, persist breaker transition with CAS, and return decision."""
        self.invalidate_on_hash_change(config_hash)
        filtered = [s for s in samples if s.arm == arm]
        total, breaches, breach_rate, mean_prism, std_prism = evaluate_prism_breaches(
            filtered,
            prism_tolerance=self.prism_tolerance,
            decentration_limit_mm=self.decentration_limit_mm,
        )

        existing = self.store.get_breaker(layer_id)
        cur_rev = int(existing["revision"]) if existing is not None else 0
        if expected_revision is not None and expected_revision != cur_rev:
            raise StaleBreakerStateError(
                f"Stale breaker revision {expected_revision} for {layer_id} (current={cur_rev})"
            )

        tripped = total >= self.min_samples and breach_rate > self.max_breach_rate
        reason_code = "PRISM_BREAKER_TRIPPED" if tripped else (
            "INSUFFICIENT_BREAKER_SAMPLES" if total < self.min_samples else "OK"
        )
        active_recipe = self.baseline_recipe_id if tripped else arm
        next_rev = cur_rev + 1
        ts = int(now_ts if now_ts is not None else time.time())

        self.store.upsert_breaker(
            layer_id=layer_id,
            revision=next_rev,
            tripped=tripped,
            config_hash=config_hash,
            fallback_recipe=active_recipe,
            reason_code=reason_code,
            breach_rate=breach_rate,
            updated_at=ts,
            expected_revision=cur_rev,
        )
        decision = BreakerDecision(
            layer_id=layer_id,
            arm=arm,
            revision=next_rev,
            config_hash=config_hash,
            total_inspected=total,
            breach_count=breaches,
            breach_rate=round(breach_rate, 6),
            mean_prism_delta=round(mean_prism, 6),
            prism_std_dev=round(std_prism, 6),
            tripped=tripped,
            active_recipe=active_recipe,
            reason_code=reason_code,
        )
        self._cached_decisions[f"{layer_id}:{arm}"] = decision
        return decision

    def read_cached_decision(self, layer_id: str, arm: str, active_config_hash: str) -> BreakerDecision | None:
        """Return cached decision only if its config_hash matches active registry hash."""
        entry = self._cached_decisions.get(f"{layer_id}:{arm}")
        if entry is None:
            return None
        if entry.config_hash != active_config_hash:
            self._cached_decisions.pop(f"{layer_id}:{arm}", None)
            return None
        return entry
