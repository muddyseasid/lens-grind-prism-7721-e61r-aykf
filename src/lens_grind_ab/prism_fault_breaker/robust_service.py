"""Streaming robust statistics and the spike-resistant prism fault breaker.

Design goals (see docs/SPEC.md section on the robust quality gate):

* Single streaming scan, bounded memory per experiment arm: Welford moments, exact scalar
  counters, a fixed-size wheel-wear window, a fixed-size recent-reading anchor ring, and the
  (rare) quarantined order ids. A 10k-reading replay never materializes per-reading copies.
* Focimeter (焦度计) spikes are quarantined with a robust median/MAD z-rule instead of being
  counted as tolerance breaches, while a *sustained* level shift (grinding-wheel wear,
  砂轮渐磨) still trips the breaker via the recent-window persistence rule.
* Non-finite probe readings are invalidated and isolated to their own arm.
* Empty batches report an explicit no-sample verdict and never trip.
* Every emitted number is finite; extreme-magnitude readings use the hardened Welford path.
"""

from __future__ import annotations

import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Iterable, Sequence

from lens_grind_ab.diopter_srm_probe.service import WelfordDiopterAccumulator
from lens_grind_ab.optical_store import OpticalWalStore

from .contracts import PrismTelemetrySample, StaleBreakerStateError
from .robust_contracts import RobustBreakerConfig, RobustBreakerVerdict, RobustStreamStats

# 1.4826 * MAD is a consistent estimator of the standard deviation for normal data.
_MAD_TO_STD = 1.4826
# Bounded anchor ring: median/MAD are computed on demand only for breach candidates, so the
# ring's size bounds both memory and the worst-case work of the robust-center calculation.
_ANCHOR_RING_SIZE = 256


def _finite_or_zero(value: float) -> float:
    return float(value) if math.isfinite(value) else 0.0


def _median_of(ordered: Sequence[float]) -> float:
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return 0.5 * (ordered[mid - 1] + ordered[mid])


def _robust_center_of(values: Sequence[float], eps: float) -> tuple[float, float]:
    """Exact median and MAD-derived robust std over a bounded, already-small value set."""
    ordered = sorted(values)
    median = _median_of(ordered)
    deviations = sorted(abs(value - median) for value in ordered)
    mad = _median_of(deviations)
    return median, max(_MAD_TO_STD * mad, math.sqrt(eps))


@dataclass(slots=True)
class ArmRobustReduction:
    """Single-scan per-arm reducer; memory is O(wear_window + anchor_ring + quarantined)."""

    arm: str
    config: RobustBreakerConfig
    eps: float
    clean_welford: WelfordDiopterAccumulator
    wear_window: deque[int]
    anchor_ring: deque[float]
    total: int = 0
    invalid: int = 0
    valid: int = 0
    hard_breaches: int = 0
    spikes: int = 0
    window_breaches: int = 0
    min_value: float = 0.0
    max_value: float = 0.0
    quarantined: list[str] | None = None

    @classmethod
    def create(cls, arm: str, config: RobustBreakerConfig, eps: float) -> "ArmRobustReduction":
        return cls(
            arm=arm,
            config=config,
            eps=eps,
            clean_welford=WelfordDiopterAccumulator(eps=eps),
            wear_window=deque(maxlen=max(int(config.wear_window_size), 1)),
            anchor_ring=deque(maxlen=_ANCHOR_RING_SIZE),
            quarantined=[],
        )

    def ingest(self, sample: PrismTelemetrySample) -> None:
        isfinite = math.isfinite
        self.total += 1
        prism = sample.prism_delta
        dec = sample.decentration_mm
        if not (isfinite(prism) and isfinite(dec)):
            self.invalid += 1
            return

        cfg = self.config
        prism_abs = prism if prism >= 0.0 else -prism
        dec_abs = dec if dec >= 0.0 else -dec
        hard_breach = (
            prism_abs >= cfg.prism_tolerance or dec_abs > cfg.decentration_limit_mm
        )
        valid = self.valid + 1
        self.valid = valid
        self.anchor_ring.append(prism_abs)
        if valid == 1:
            self.min_value = prism_abs
            self.max_value = prism_abs
        else:
            if prism_abs < self.min_value:
                self.min_value = prism_abs
            if prism_abs > self.max_value:
                self.max_value = prism_abs
        if hard_breach:
            self.hard_breaches += 1

        window = self.wear_window
        if len(window) == window.maxlen:
            self.window_breaches -= window[0]
        flag = 1 if hard_breach else 0
        window.append(flag)
        self.window_breaches += flag

        is_spike = hard_breach and self._is_focimeter_spike(prism_abs)
        if is_spike:
            self.spikes += 1
            self.quarantined.append(sample.order_id)
            # The quarantined transient must not feed the wheel-wear persistence window,
            # the robust process anchor, or the reported mean/variance.
            window[-1] = 0
            self.window_breaches -= 1
        else:
            # Single Welford anchor over non-quarantined readings; update_clean is the fast
            # in-range path and automatically escalates to the hardened scaled branch at the
            # float overflow boundary.
            self.clean_welford.update_clean(prism_abs)

    def _is_focimeter_spike(self, prism_abs: float) -> bool:
        """Median/MAD robust-z classification over the bounded recent-reading anchor.

        A genuine isolated spike sits many robust standard deviations beyond the recent
        median and the preceding wear window is still clean. Sustained wheel wear keeps
        breaching the window ratio and therefore never gets quarantined as a transient.
        An O(1) clean-process Welford pre-filter rejects ordinary tolerance breaches
        immediately, so the bounded median/MAD sort runs only for extreme candidates.
        """
        cfg = self.config
        if self.valid < cfg.robust_min_pairs:
            return False
        clean_mean = self.clean_welford.finite_mean()
        clean_std = self.clean_welford.stabilized_std
        if clean_std > 0.0 and (prism_abs - clean_mean) / clean_std < cfg.spike_z_threshold:
            return False
        median, robust_std = _robust_center_of(self.anchor_ring, self.eps)
        robust_z = (prism_abs - median) / robust_std
        if robust_z < cfg.spike_z_threshold:
            return False
        window = self.wear_window
        prior_len = len(window) - 1
        if prior_len > 0:
            # window[-1] holds the current flag; subtract it to get the prior-window count
            # without materializing any per-reading list.
            prior_breaches = self.window_breaches - window[-1]
            if prior_breaches >= cfg.wear_window_ratio * prior_len:
                return False
        return True

    def finalize(self, layer_id: str, config_hash: str) -> RobustBreakerVerdict:
        if self.total == 0:
            return _empty_verdict(layer_id, self.arm, config_hash)

        cfg = self.config
        breaches = self.hard_breaches - self.spikes
        robust_rate = breaches / self.valid if self.valid else 0.0
        window_len = len(self.wear_window)
        recent_rate = self.window_breaches / window_len if window_len else 0.0
        mean = self.clean_welford.finite_mean()
        variance = self.clean_welford.sample_variance
        std = self.clean_welford.stabilized_std
        if self.anchor_ring:
            median, robust_std = _robust_center_of(self.anchor_ring, self.eps)
        else:
            median, robust_std = 0.0, std
        stream_stats = RobustStreamStats(
            count=self.valid,
            mean=_finite_or_zero(mean),
            std_dev=_finite_or_zero(math.sqrt(variance)),
            median=_finite_or_zero(median),
            robust_std=_finite_or_zero(robust_std),
            min_value=_finite_or_zero(self.min_value),
            max_value=_finite_or_zero(self.max_value),
            recent_breach_rate=round(recent_rate, 6),
        )

        enough = self.valid >= cfg.min_samples
        rate_trip = enough and robust_rate > cfg.max_breach_rate
        wear_trip = enough and _persistent_wear(cfg, self, median, robust_std, recent_rate)
        tripped = rate_trip or wear_trip
        if tripped:
            reason_code = "PRISM_BREAKER_TRIPPED"
            # A shifted process center onto the tolerance boundary is wheel wear even when the
            # breach share also exceeds the rate cap; otherwise an elevated rate with a healthy
            # center is a plain robust-rate breach.
            trigger = "WHEEL_WEAR_DRIFT" if wear_trip else "ROBUST_BREACH_RATE"
            active_recipe = cfg.baseline_recipe_id
        elif self.valid < cfg.min_samples:
            reason_code = "INSUFFICIENT_BREAKER_SAMPLES"
            trigger = "NONE"
            active_recipe = self.arm
        else:
            reason_code = "OK"
            trigger = "NONE"
            active_recipe = self.arm

        return RobustBreakerVerdict(
            layer_id=layer_id,
            arm=self.arm,
            revision=0,
            config_hash=config_hash,
            total_received=self.total,
            valid_samples=self.valid,
            invalid_samples=self.invalid,
            spike_samples=self.spikes,
            robust_breach_count=breaches,
            robust_breach_rate=round(robust_rate, 6),
            recent_breach_rate=round(recent_rate, 6),
            stats=stream_stats,
            tripped=tripped,
            active_recipe=active_recipe,
            reason_code=reason_code,
            trigger=trigger,
            quarantined_order_ids=tuple(self.quarantined),
        )


def _persistent_wear(
    cfg: RobustBreakerConfig,
    reduction: ArmRobustReduction,
    median: float,
    robust_std: float,
    recent_rate: float,
) -> bool:
    window = reduction.wear_window
    if len(window) < min(cfg.wear_window_size, cfg.min_samples):
        return False
    if recent_rate < cfg.wear_window_ratio:
        return False
    # Wheel wear means the process center itself drifted onto the tolerance boundary. Require
    # the median to sit within one tolerance band of the limit: a low-median stream with
    # occasional breaches is a rate problem, not a shifted grinding process.
    if median < cfg.prism_tolerance * 0.8:
        return False
    shifted_z = (median - cfg.prism_tolerance) / robust_std if robust_std > 0.0 else 0.0
    return shifted_z > -cfg.wear_z_threshold


def _empty_verdict(layer_id: str, arm: str, config_hash: str) -> RobustBreakerVerdict:
    empty_stats = RobustStreamStats(
        count=0,
        mean=0.0,
        std_dev=0.0,
        median=0.0,
        robust_std=0.0,
        min_value=0.0,
        max_value=0.0,
        recent_breach_rate=0.0,
    )
    return RobustBreakerVerdict(
        layer_id=layer_id,
        arm=arm,
        revision=0,
        config_hash=config_hash,
        total_received=0,
        valid_samples=0,
        invalid_samples=0,
        spike_samples=0,
        robust_breach_count=0,
        robust_breach_rate=0.0,
        recent_breach_rate=0.0,
        stats=empty_stats,
        tripped=False,
        active_recipe=arm,
        reason_code="EMPTY_BREAKER_BATCH",
        trigger="NONE",
        quarantined_order_ids=(),
    )


class RobustPrismFaultBreaker:
    """Spike-resistant, arm-isolated circuit breaker over prism inspection telemetry."""

    def __init__(
        self,
        store: OpticalWalStore | None,
        config: RobustBreakerConfig | None = None,
        eps: float = 1e-9,
    ) -> None:
        self.store = store
        self.config = config or RobustBreakerConfig()
        if eps <= 0.0:
            raise ValueError("eps must be strictly positive")
        self.eps = float(eps)
        self._cached_config_hash: str | None = None
        self._cached_verdicts: dict[str, RobustBreakerVerdict] = {}

    def invalidate_on_hash_change(self, active_config_hash: str) -> bool:
        if self._cached_config_hash is not None and self._cached_config_hash != active_config_hash:
            self._cached_verdicts.clear()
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
    ) -> RobustBreakerVerdict:
        """Reduce one arm's telemetry, persist the CAS-guarded verdict, and return it."""
        if self.store is None:
            raise ValueError("evaluate_and_record requires a persistent OpticalWalStore")
        self.invalidate_on_hash_change(config_hash)
        verdict = self.evaluate(layer_id, arm, samples, config_hash)

        existing = self.store.get_breaker(layer_id)
        cur_rev = int(existing["revision"]) if existing is not None else 0
        if expected_revision is not None and expected_revision != cur_rev:
            raise StaleBreakerStateError(
                f"Stale breaker revision {expected_revision} for {layer_id} (current={cur_rev})"
            )
        next_rev = cur_rev + 1
        ts = int(now_ts if now_ts is not None else time.time())
        self.store.upsert_breaker(
            layer_id=layer_id,
            revision=next_rev,
            tripped=verdict.tripped,
            config_hash=config_hash,
            fallback_recipe=verdict.active_recipe,
            reason_code=verdict.reason_code,
            breach_rate=verdict.robust_breach_rate,
            updated_at=ts,
            expected_revision=cur_rev,
        )
        stored = self._with_revision(verdict, next_rev)
        self._cached_verdicts[f"{layer_id}:{arm}"] = stored
        return stored

    @staticmethod
    def _with_revision(verdict: RobustBreakerVerdict, revision: int) -> RobustBreakerVerdict:
        return RobustBreakerVerdict(
            layer_id=verdict.layer_id,
            arm=verdict.arm,
            revision=revision,
            config_hash=verdict.config_hash,
            total_received=verdict.total_received,
            valid_samples=verdict.valid_samples,
            invalid_samples=verdict.invalid_samples,
            spike_samples=verdict.spike_samples,
            robust_breach_count=verdict.robust_breach_count,
            robust_breach_rate=verdict.robust_breach_rate,
            recent_breach_rate=verdict.recent_breach_rate,
            stats=verdict.stats,
            tripped=verdict.tripped,
            active_recipe=verdict.active_recipe,
            reason_code=verdict.reason_code,
            trigger=verdict.trigger,
            quarantined_order_ids=verdict.quarantined_order_ids,
        )

    def evaluate(
        self,
        layer_id: str,
        arm: str,
        samples: Iterable[PrismTelemetrySample],
        config_hash: str,
    ) -> RobustBreakerVerdict:
        """Pure, side-effect-free reduction for one arm (one streaming scan, bounded memory)."""
        reduction = ArmRobustReduction.create(arm, self.config, self.eps)
        saw_any = False
        for sample in samples:
            if sample.arm != arm:
                continue
            saw_any = True
            reduction.ingest(sample)
        if not saw_any:
            return _empty_verdict(layer_id, arm, config_hash)
        return reduction.finalize(layer_id, config_hash)

    def read_cached_verdict(
        self, layer_id: str, arm: str, active_config_hash: str
    ) -> RobustBreakerVerdict | None:
        entry = self._cached_verdicts.get(f"{layer_id}:{arm}")
        if entry is None:
            return None
        if entry.config_hash != active_config_hash:
            self._cached_verdicts.pop(f"{layer_id}:{arm}", None)
            return None
        return entry


def replay_telemetry_stream(
    samples: Iterable[PrismTelemetrySample],
    layer_id: str,
    config_hash: str,
    config: RobustBreakerConfig | None = None,
    eps: float = 1e-9,
) -> dict[str, RobustBreakerVerdict]:
    """Single-scan multi-arm replay; each arm owns an isolated reducer.

    A bad probe or spike storm in one experiment group can never contaminate another group's
    statistics or reroute its orders because every arm keeps independent streaming state, and
    an entirely empty stream yields an explicit no-sample verdict instead of a silent default.
    Memory is O(arms * (wear_window + anchor_ring) + quarantined_spikes), independent of
    stream length.
    """
    cfg = config or RobustBreakerConfig()
    reductions: dict[str, ArmRobustReduction] = {}
    saw_any = False
    for sample in samples:
        saw_any = True
        reduction = reductions.get(sample.arm)
        if reduction is None:
            reduction = ArmRobustReduction.create(sample.arm, cfg, eps)
            reductions[sample.arm] = reduction
        reduction.ingest(sample)

    if not saw_any:
        return {"_unassigned_": _empty_verdict(layer_id, "_unassigned_", config_hash)}
    return {
        arm: reduction.finalize(layer_id, config_hash)
        for arm, reduction in reductions.items()
    }
