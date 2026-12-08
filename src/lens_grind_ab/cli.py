"""Command-line interface for lens_grind_ab routing, SRM probing, and fault breaking."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Sequence

from lens_grind_ab.diopter_srm_probe.service import detect_sample_ratio_mismatch
from lens_grind_ab.lens_exp_registry.contracts import EditionSpec
from lens_grind_ab.pipeline import OpticalDispatchEngine, default_project_root, load_json_file
from lens_grind_ab.prism_fault_breaker.contracts import PrismTelemetrySample
from lens_grind_ab.prism_fault_breaker.replay_benchmark import (
    run_replay_benchmark,
    synthesize_net_readings,
)
from lens_grind_ab.prism_fault_breaker.robust_contracts import RobustBreakerConfig
from lens_grind_ab.prism_fault_breaker.robust_service import replay_telemetry_stream


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lens-grind-ab",
        description="Progressive lens edging A/B mutex router and prism fault breaker CLI",
    )
    parser.add_argument(
        "--store",
        default=os.environ.get(
            "LENS_GRIND_DB",
            str(Path(tempfile.gettempdir()) / "lens_grind_ab_cli.sqlite"),
        ),
        help="Path to SQLite WAL state database",
    )
    parser.add_argument("--policy", default=None, help="Path to edger_policy.json")
    parser.add_argument("--seed", default=None, help="Path to edger_seed.json")

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("demo", help="Run full normal pipeline demo over sample_data")
    sub.add_parser("degraded", help="Run extreme/OOD/zero-variance degraded diagnostics")

    pub_p = sub.add_parser("publish-edition", help="Publish an experiment edition JSON file")
    pub_p.add_argument("--edition-json", required=True)
    pub_p.add_argument("--expected-revision", type=int, default=None)
    pub_p.add_argument("--allow-overlap", action="store_true")

    route_p = sub.add_parser("route-order", help="Route a single progressive lens order JSON")
    route_p.add_argument("--order-json", required=True)

    srm_p = sub.add_parser("audit-srm", help="Run SRM chi-square probe from telemetry JSON")
    srm_p.add_argument("--telemetry-json", default=None)

    brk_p = sub.add_parser("check-breaker", help="Evaluate prism breach telemetry and trip if needed")
    brk_p.add_argument("--telemetry-json", default=None)
    brk_p.add_argument("--layer-id", default="wheel_rough_grind_domain")
    brk_p.add_argument("--arm", default="diamond_fine_v2")

    replay_p = sub.add_parser(
        "fault-replay",
        help="Spike-resistant single-scan replay of multi-arm inspection telemetry",
    )
    replay_p.add_argument("--telemetry-json", default=None)
    replay_p.add_argument("--layer-id", default="wheel_rough_grind_domain")

    bench_p = sub.add_parser(
        "bench",
        help="Single-core 10k net-reading benchmark vs. the current breaker",
    )
    bench_p.add_argument("--count", type=int, default=10_000)
    bench_p.add_argument("--runs", type=int, default=7)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    engine = OpticalDispatchEngine(
        db_path=args.store,
        policy_path=args.policy,
        seed_path=args.seed,
    )

    if args.command == "demo":
        result = engine.run_demo_suite()
    elif args.command == "degraded":
        result = engine.run_degraded_suite()
    elif args.command == "publish-edition":
        payload = load_json_file(Path(args.edition_json))
        spec = EditionSpec.from_dict(payload)
        res = engine.registry.publish_edition(
            spec,
            expected_revision=args.expected_revision,
            allow_overlap=args.allow_overlap,
        )
        result = res.to_dict()
    elif args.command == "route-order":
        order = load_json_file(Path(args.order_json))
        result = engine.allocate_order(order)
    elif args.command == "audit-srm":
        t_path = Path(
            args.telemetry_json
            or default_project_root() / "sample_data" / "prism_telemetry_stream.json"
        )
        telemetry = load_json_file(t_path)
        srm = detect_sample_ratio_mismatch(
            observed_counts=telemetry["arm_counts"],
            expected_ratios=telemetry["expected_ratios"],
            alpha=float(engine.policy.get("srm_alpha", 0.001)),
        )
        result = srm.to_dict()
    elif args.command == "check-breaker":
        t_path = Path(
            args.telemetry_json
            or default_project_root() / "sample_data" / "prism_telemetry_stream.json"
        )
        telemetry = load_json_file(t_path)
        _, config_hash = engine.ensure_seed_edition()
        samples = [PrismTelemetrySample.from_dict(x) for x in telemetry["breaker_telemetry"]]
        decision = engine.breaker.evaluate_and_record(
            layer_id=args.layer_id,
            arm=args.arm,
            samples=samples,
            config_hash=config_hash,
        )
        result = decision.to_dict()
    elif args.command == "fault-replay":
        t_path = Path(
            args.telemetry_json
            or default_project_root() / "sample_data" / "prism_telemetry_stream.json"
        )
        telemetry = load_json_file(t_path)
        _, config_hash = engine.ensure_seed_edition()
        samples = [PrismTelemetrySample.from_dict(x) for x in telemetry["breaker_telemetry"]]
        verdicts = replay_telemetry_stream(
            samples=samples,
            layer_id=args.layer_id,
            config_hash=config_hash,
            config=RobustBreakerConfig.from_policy(engine.policy),
        )
        result = {
            arm: verdict.to_dict()
            for arm, verdict in sorted(verdicts.items())
        }
    elif args.command == "bench":
        samples = synthesize_net_readings(count=args.count)
        report = run_replay_benchmark(samples, runs=args.runs)
        result = {
            "runs": report["runs"],
            "total_readings": report["total_readings"],
            "legacy": report["legacy"].to_dict(),
            "robust": report["robust"].to_dict(),
            "throughput_speedup": report["throughput_speedup"],
            "p95_latency_ratio": report["p95_latency_ratio"],
            "peak_memory_ratio": report["peak_memory_ratio"],
            "performance_accepted": report["performance_accepted"],
        }
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps(result, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
