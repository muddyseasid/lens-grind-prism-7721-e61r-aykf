"""End-to-end orchestration pipeline across all eight lens_grind_ab subsystems."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from lens_grind_ab.axis_mutex_matrix.service import AxisMutexMatrix
from lens_grind_ab.diopter_srm_probe.service import (
    detect_sample_ratio_mismatch,
    summarize_diopter_stream,
)
from lens_grind_ab.edger_ab_ledger.service import EdgerAbLedger
from lens_grind_ab.edger_req_router.contracts import EdgerLayerSpec
from lens_grind_ab.edger_req_router.service import normalize_lens_order, route_order_across_layers
from lens_grind_ab.lens_exp_registry.contracts import EditionSpec
from lens_grind_ab.lens_exp_registry.service import LensExperimentRegistry
from lens_grind_ab.lens_guard_eval.service import evaluate_cohort_guardrails
from lens_grind_ab.optical_store import OpticalWalStore
from lens_grind_ab.prism_fault_breaker.contracts import PrismTelemetrySample
from lens_grind_ab.prism_fault_breaker.robust_contracts import RobustBreakerConfig
from lens_grind_ab.prism_fault_breaker.robust_service import (
    RobustPrismFaultBreaker,
    replay_telemetry_stream,
)
from lens_grind_ab.prism_fault_breaker.service import PrismFaultBreaker
from lens_grind_ab.rx_uplift_eval.contracts import CentroidStats
from lens_grind_ab.rx_uplift_eval.service import score_rx_uplift


def default_project_root() -> Path:
    return Path(__file__).resolve().parents[2]


def load_json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


class OpticalDispatchEngine:
    """Coordinating facade wiring registry, routing, mutex matrix, SRM, breaker, uplift, and ledger."""

    def __init__(
        self,
        db_path: str | Path,
        policy_path: str | Path | None = None,
        seed_path: str | Path | None = None,
    ) -> None:
        root = default_project_root()
        resolved_policy = Path(
            policy_path
            or os.environ.get("LENS_GRIND_POLICY", root / "configs" / "edger_policy.json")
        )
        resolved_seed = Path(
            seed_path
            or os.environ.get("LENS_GRIND_SEED", root / "configs" / "edger_seed.json")
        )
        self.policy: dict[str, Any] = load_json_file(resolved_policy)
        self.seed_cfg: dict[str, Any] = load_json_file(resolved_seed)
        self.code_version = str(self.policy.get("code_version", "1.0.0"))
        self.store = OpticalWalStore(db_path)
        self.registry = LensExperimentRegistry(self.store, code_version=self.code_version)
        self.mutex_matrix = AxisMutexMatrix()
        self.breaker = PrismFaultBreaker(
            store=self.store,
            prism_tolerance=float(self.policy.get("prism_tolerance_delta", 0.25)),
            decentration_limit_mm=float(self.policy.get("decentration_limit_mm", 1.5)),
            max_breach_rate=float(self.policy.get("max_prism_breach_rate", 0.06)),
            min_samples=int(self.policy.get("min_breaker_samples", 12)),
            baseline_recipe_id=str(
                self.policy.get("baseline_recipe_id", "wheel_cn_diamond_safe_v1")
            ),
        )
        self.robust_breaker = RobustPrismFaultBreaker(
            store=self.store,
            config=RobustBreakerConfig.from_policy(self.policy),
            eps=float(self.policy.get("variance_eps", 1e-9)),
        )
        self.ledger = EdgerAbLedger(self.store, code_version=self.code_version)
        self.centroid = CentroidStats.from_dict(self.policy.get("centroid_stats", {}))

    def ensure_seed_edition(self) -> tuple[EditionSpec, str]:
        """Load seed edition into registry if no edition is currently persisted."""
        editions = self.store.list_editions(active_only=True)
        if editions:
            first = editions[-1]
            return EditionSpec.from_dict(first["payload"]), str(first["config_hash"])
        spec = EditionSpec.from_dict(self.seed_cfg)
        res = self.registry.publish_edition(spec, expected_revision=0, now_ts=spec.effective_from)
        return spec, res.config_hash

    def allocate_order(self, raw_order: dict[str, Any]) -> dict[str, Any]:
        """Route one progressive Rx order through bucketing, mutex arbitration, OOD check, and ledger."""
        order = normalize_lens_order(raw_order)
        resolved = self.registry.active_edition_at(order.request_ts)
        if resolved is None:
            edition, config_hash = self.ensure_seed_edition()
        else:
            edition, config_hash = resolved

        layers = [EdgerLayerSpec.from_dict(item) for item in edition.layers]
        primary_layer = layers[0].layer_id if layers else "wheel_rough_grind_domain"
        total_slots = int(self.policy.get("total_slots", 10000))
        routed_slots = route_order_across_layers(
            order=order,
            layers=layers,
            salt=edition.salt,
            total_slots=total_slots,
        )
        arbitration = self.mutex_matrix.resolve(
            order=order,
            routed_slots=routed_slots,
            edition=edition,
            config_hash=config_hash,
        )
        uplift = score_rx_uplift(
            order=order,
            centroid=self.centroid,
            temperature=float(self.policy.get("calibration_temperature", 1.45)),
            ood_energy_threshold=float(self.policy.get("ood_energy_threshold", -1.35)),
        )
        breaker_row = self.store.get_breaker(primary_layer)
        breaker_tripped = bool(breaker_row and breaker_row["tripped"])
        receipt = self.ledger.record_verdict(
            edition_id=edition.edition_id,
            revision=edition.revision,
            arbitration=arbitration,
            breaker=None,
            ood_rejected=uplift.ood_rejected,
            primary_layer=primary_layer,
            baseline_recipe=self.breaker.baseline_recipe_id,
            now_ts=order.request_ts,
        )
        if breaker_tripped:
            resolved_arms = dict(receipt.resolved_arms)
            resolved_arms[primary_layer] = self.breaker.baseline_recipe_id
            receipt_dict = receipt.to_dict()
            receipt_dict["assigned_arm"] = self.breaker.baseline_recipe_id
            receipt_dict["resolved_arms"] = resolved_arms
            receipt_dict["breaker_tripped"] = True
            receipt_dict["reason_code"] = "PRISM_BREAKER_TRIPPED"
        else:
            receipt_dict = receipt.to_dict()

        return {
            "receipt": receipt_dict,
            "slots": {k: v.to_dict() for k, v in routed_slots.items()},
            "arbitration": arbitration.to_dict(),
            "uplift": uplift.to_dict(),
            "storage_degraded": self.store.degraded,
        }

    def inspect_telemetry_robust(
        self,
        telemetry_samples: list[PrismTelemetrySample],
        layer_id: str = "wheel_rough_grind_domain",
        arm: str | None = None,
    ) -> dict[str, Any]:
        """Spike-resistant quality-gate entry; its verdicts are the reroute basis.

        Without ``arm`` the stream is replayed as isolated per-arm verdicts (a bad probe in
        one experiment group cannot affect another). With ``arm`` the CAS-guarded verdict is
        persisted and, when tripped, the registry rotates the config hash so downstream orders
        are rerouted onto the baseline recipe through the existing cache-invalidation chain.
        """
        _, config_hash = self.ensure_seed_edition()
        if arm is None:
            verdicts = replay_telemetry_stream(
                samples=telemetry_samples,
                layer_id=layer_id,
                config_hash=config_hash,
                config=self.robust_breaker.config,
                eps=self.robust_breaker.eps,
            )
            return {
                arm_name: verdict.to_dict()
                for arm_name, verdict in sorted(verdicts.items())
            }
        verdict = self.robust_breaker.evaluate_and_record(
            layer_id=layer_id,
            arm=arm,
            samples=telemetry_samples,
            config_hash=config_hash,
        )
        if verdict.tripped:
            self.registry.apply_breaker_override(
                edition_id=self.ensure_seed_edition()[0].edition_id,
                layer_id=verdict.layer_id,
                fallback_recipe=verdict.active_recipe,
            )
        return verdict.to_dict()

    def run_demo_suite(self) -> dict[str, Any]:
        """Run end-to-end pipeline over bundled normal sample orders and telemetry."""
        root = default_project_root()
        orders = load_json_file(root / "sample_data" / "progressive_orders_normal.json")
        telemetry = load_json_file(root / "sample_data" / "prism_telemetry_stream.json")
        edition, config_hash = self.ensure_seed_edition()

        outcomes = [self.allocate_order(order) for order in orders]
        srm = detect_sample_ratio_mismatch(
            observed_counts=telemetry["arm_counts"],
            expected_ratios=telemetry["expected_ratios"],
            alpha=float(self.policy.get("srm_alpha", 0.001)),
        )
        welford = summarize_diopter_stream(
            telemetry["high_offset_micron_stream"],
            eps=float(self.policy.get("variance_eps", 1e-9)),
        )
        samples = [PrismTelemetrySample.from_dict(x) for x in telemetry["breaker_telemetry"]]
        breaker_decision = self.breaker.evaluate_and_record(
            layer_id="wheel_rough_grind_domain",
            arm="diamond_fine_v2",
            samples=samples,
            config_hash=config_hash,
        )
        if breaker_decision.tripped:
            self.registry.apply_breaker_override(
                edition_id=edition.edition_id,
                layer_id="wheel_rough_grind_domain",
                fallback_recipe=breaker_decision.active_recipe,
            )

        labels = [int(o["label"]) for o in orders]
        raw_confs = [max(res["uplift"]["raw_probs"]) for res in outcomes]
        cal_confs = [max(res["uplift"]["calibrated_probs"]) for res in outcomes]
        ood_flags = [bool(res["uplift"]["ood_rejected"]) for res in outcomes]
        guard_report = evaluate_cohort_guardrails(
            labels=labels,
            raw_confidences=raw_confs,
            calibrated_confidences=cal_confs,
            ood_flags=ood_flags,
        )
        return {
            "edition_id": edition.edition_id,
            "initial_config_hash": config_hash,
            "allocated_count": len(outcomes),
            "srm_probe": srm.to_dict(),
            "welford_summary": welford.to_dict(),
            "breaker_decision": breaker_decision.to_dict(),
            "guard_report": guard_report.to_dict(),
            "storage_degraded": self.store.degraded,
        }

    def run_degraded_suite(self) -> dict[str, Any]:
        """Execute degraded/extreme Rx, zero-variance, empty-positive, and OOD checks."""
        root = default_project_root()
        degraded_orders = load_json_file(root / "sample_data" / "progressive_orders_degraded.json")
        telemetry = load_json_file(root / "sample_data" / "prism_telemetry_stream.json")
        self.ensure_seed_edition()

        outcomes = [self.allocate_order(order) for order in degraded_orders]
        zero_var = summarize_diopter_stream(
            telemetry["constant_zero_var_stream"],
            eps=float(self.policy.get("variance_eps", 1e-9)),
        )
        empty_pos_guard = evaluate_cohort_guardrails(
            labels=[int(o["label"]) for o in degraded_orders],
            raw_confidences=[max(res["uplift"]["raw_probs"]) for res in outcomes],
            calibrated_confidences=[max(res["uplift"]["calibrated_probs"]) for res in outcomes],
            ood_flags=[bool(res["uplift"]["ood_rejected"]) for res in outcomes],
        )
        return {
            "degraded_orders": len(outcomes),
            "ood_rejections": sum(1 for res in outcomes if res["uplift"]["ood_rejected"]),
            "zero_variance_summary": zero_var.to_dict(),
            "empty_positive_guard": empty_pos_guard.to_dict(),
            "storage_degraded": self.store.degraded,
            "degraded_reason": self.store.degraded_reason,
        }
