"""Single-core replay benchmark: robust spike-resistant breaker vs. the current breaker.

The benchmark replays a deterministic stream of *net* inspection readings (already decoded
into :class:`PrismTelemetrySample` objects, so JSON parsing is excluded) and reports:

* throughput (readings/second),
* per-replay wall time with median and P95 latency across repeated runs,
* peak resident memory growth measured with :mod:`tracemalloc` (standard library only).

The acceptance rule is that the robust replay must beat the current implementation on
throughput while keeping P95 latency and peak memory at or below the current baseline.
"""

from __future__ import annotations

import math
import time
import tracemalloc
from dataclasses import dataclass, field
from typing import Callable, Iterable, Sequence

from lens_grind_ab.diopter_srm_probe.service import summarize_diopter_stream

from .contracts import PrismTelemetrySample
from .robust_contracts import RobustBreakerConfig
from .robust_service import replay_telemetry_stream
from .service import evaluate_prism_breaches


@dataclass(slots=True)
class ReplayProfile:
    name: str
    total_readings: int
    runs: int
    elapsed_seconds: tuple[float, ...] = field(default_factory=tuple)
    median_latency_ms: float = 0.0
    p95_latency_ms: float = 0.0
    throughput_per_sec: float = 0.0
    peak_kib: float = 0.0

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "total_readings": self.total_readings,
            "runs": self.runs,
            "elapsed_seconds": [round(x, 6) for x in self.elapsed_seconds],
            "median_latency_ms": round(self.median_latency_ms, 6),
            "p95_latency_ms": round(self.p95_latency_ms, 6),
            "throughput_per_sec": round(self.throughput_per_sec, 2),
            "peak_kib": round(self.peak_kib, 3),
        }


def _percentile(sorted_values: Sequence[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    if len(sorted_values) == 1:
        return sorted_values[0]
    pos = q * (len(sorted_values) - 1)
    lo = int(math.floor(pos))
    hi = min(lo + 1, len(sorted_values) - 1)
    frac = pos - lo
    return sorted_values[lo] * (1.0 - frac) + sorted_values[hi] * frac


def legacy_replay(samples: Sequence[PrismTelemetrySample]) -> tuple[int, int, float]:
    """Current production path: full materialization, per-arm filtering, Welford z-scores."""
    arms = {sample.arm for sample in samples}
    last = (0, 0, 0.0)
    for arm in arms:
        filtered = [s for s in samples if s.arm == arm]
        total, breaches, rate, mean, std = evaluate_prism_breaches(filtered)
        if total:
            # Mirror the per-read z-score allocation the current summary performs.
            prism_values = [abs(s.prism_delta) for s in filtered if math.isfinite(s.prism_delta)]
            if prism_values:
                summarize_diopter_stream(prism_values)
        last = (total, breaches, rate)
    return last


def robust_replay(
    samples: Sequence[PrismTelemetrySample],
    config: RobustBreakerConfig | None = None,
) -> dict[str, object]:
    """New path: one streaming scan, O(window + spikes) memory, arm-isolated verdicts."""
    verdicts = replay_telemetry_stream(
        samples,
        layer_id="benchmark_layer",
        config_hash="benchmark_hash",
        config=config,
    )
    return {arm: verdict.to_dict() for arm, verdict in verdicts.items()}


def _profile(
    name: str,
    samples: Sequence[PrismTelemetrySample],
    runner: Callable[[Sequence[PrismTelemetrySample]], object],
    runs: int,
) -> ReplayProfile:
    # Warmup run so import-time and allocation caches do not bias measurements.
    runner(samples)
    timings: list[float] = []
    tracemalloc.start()
    for _ in range(runs):
        start = time.perf_counter()
        runner(samples)
        timings.append(time.perf_counter() - start)
    _, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()

    ordered = sorted(timings)
    median_s = _percentile(ordered, 0.5)
    p95_s = _percentile(ordered, 0.95)
    total = len(samples)
    return ReplayProfile(
        name=name,
        total_readings=total,
        runs=runs,
        elapsed_seconds=tuple(timings),
        median_latency_ms=median_s * 1000.0,
        p95_latency_ms=p95_s * 1000.0,
        throughput_per_sec=total / median_s if median_s > 0 else float("inf"),
        peak_kib=peak / 1024.0,
    )


def run_replay_benchmark(
    samples: Sequence[PrismTelemetrySample],
    runs: int = 7,
    config: RobustBreakerConfig | None = None,
) -> dict[str, object]:
    """Profile both implementations and emit the single-core acceptance comparison."""
    if runs < 2:
        raise ValueError("benchmark runs must be at least 2")
    legacy = _profile("legacy_current_breaker", samples, legacy_replay, runs)
    robust = _profile(
        "robust_spike_resistant_breaker",
        samples,
        lambda s: robust_replay(s, config),
        runs,
    )
    accepted = (
        robust.throughput_per_sec > legacy.throughput_per_sec
        and robust.p95_latency_ms <= legacy.p95_latency_ms
        and robust.peak_kib <= legacy.peak_kib
    )
    return {
        "runs": runs,
        "total_readings": len(samples),
        "legacy": legacy,
        "robust": robust,
        "legacy_report": legacy.to_dict(),
        "robust_report": robust.to_dict(),
        "throughput_speedup": round(
            robust.throughput_per_sec / legacy.throughput_per_sec, 4
        )
        if legacy.throughput_per_sec
        else 0.0,
        "p95_latency_ratio": round(robust.p95_latency_ms / legacy.p95_latency_ms, 4)
        if legacy.p95_latency_ms
        else 0.0,
        "peak_memory_ratio": round(robust.peak_kib / legacy.peak_kib, 4)
        if legacy.peak_kib
        else 0.0,
        "performance_accepted": accepted,
    }


def synthesize_net_readings(
    count: int = 10_000,
    arms: Sequence[str] = ("control", "diamond_fine_v2"),
    spike_every: int = 250,
    seed: int = 20261208,
) -> list[PrismTelemetrySample]:
    """Deterministic net-reading generator: healthy baseline, rare focimeter spikes, gradual wear."""
    modulus = 2**31
    state = seed & (modulus - 1)

    def next_unit() -> float:
        nonlocal state
        state = (1103515245 * state + 12345) & (modulus - 1)
        return state / modulus

    samples: list[PrismTelemetrySample] = []
    arm_count = len(arms)
    wear_start = int(count * 0.7)
    wear_span = max(count - wear_start, 1)
    for idx in range(count):
        arm = arms[idx % arm_count]
        # The experiment arm suffers progressive wheel wear late in the stream: the drift
        # starts inside tolerance and crosses the tolerance boundary, so a healthy breaker
        # must trip on the *persistent* shift rather than on any single reading. The control
        # arm never wears, proving arm isolation.
        wear = 0.0
        if arm != arms[0] and idx >= wear_start:
            wear = 0.22 * (idx - wear_start) / wear_span
        prism = 0.08 + 0.03 * next_unit() + wear
        decentration = 0.4 + 0.2 * next_unit() + wear
        if spike_every and idx % spike_every == 0:
            prism = 40.0 + next_unit() * 5.0
            decentration = 25.0 + next_unit() * 3.0
        samples.append(
            PrismTelemetrySample(
                order_id=f"RX-{idx:06d}",
                arm=arm,
                prism_delta=prism,
                decentration_mm=decentration,
            )
        )
    return samples
