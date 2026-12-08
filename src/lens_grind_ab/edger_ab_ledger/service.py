"""Stage DAG cycle detector, config_hash cache invalidation, and receipt ledger."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from lens_grind_ab.axis_mutex_matrix.contracts import MutexArbitrationResult
from lens_grind_ab.optical_store import OpticalWalStore
from lens_grind_ab.prism_fault_breaker.contracts import BreakerDecision

from .contracts import CacheEntryStatus, EdgerDecisionReceipt, StageGraphCycleError


def validate_stage_dag(dependencies: dict[str, list[str] | tuple[str, ...]]) -> list[str]:
    """Verify stage dependency graph is acyclic and return deterministic topological order."""
    state: dict[str, int] = {}
    stack: list[str] = []
    order: list[str] = []

    def visit(node: str) -> None:
        mark = state.get(node, 0)
        if mark == 1:
            idx = stack.index(node)
            cycle = " -> ".join(stack[idx:] + [node])
            raise StageGraphCycleError(f"Cycle detected in stage graph: {cycle}")
        if mark == 2:
            return
        state[node] = 1
        stack.append(node)
        for dep in sorted(dependencies.get(node, ())):
            visit(dep)
        stack.pop()
        state[node] = 2
        order.append(node)

    for stage in sorted(dependencies.keys()):
        if state.get(stage, 0) == 0:
            visit(stage)
    return order


def build_stage_cache_key(
    stage_name: str,
    code_version: str,
    config_hash: str,
    upstream_inputs: dict[str, Any],
) -> tuple[str, str]:
    """Derive deterministic (cache_key, upstream_digest) bound to code_version & config_hash."""
    upstream_blob = json.dumps(upstream_inputs, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    upstream_digest = hashlib.sha256(upstream_blob.encode("utf-8")).hexdigest()[:16]
    raw_key = f"{stage_name}|{code_version}|{config_hash}|{upstream_digest}"
    cache_key = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
    return cache_key, upstream_digest


class EdgerAbLedger:
    """Records versioned A/B decisions and rejects stale cached entries after config_hash shifts."""

    DEFAULT_STAGE_DAG = {
        "edger_req_router": (),
        "lens_exp_registry": (),
        "diopter_srm_probe": (),
        "axis_mutex_matrix": ("lens_exp_registry", "edger_req_router"),
        "prism_fault_breaker": ("lens_exp_registry", "diopter_srm_probe"),
        "rx_uplift_eval": ("edger_req_router",),
        "edger_ab_ledger": ("lens_exp_registry", "axis_mutex_matrix", "prism_fault_breaker"),
        "lens_guard_eval": ("rx_uplift_eval", "diopter_srm_probe"),
    }

    def __init__(self, store: OpticalWalStore, code_version: str = "1.0.0") -> None:
        self.store = store
        self.code_version = code_version
        validate_stage_dag(self.DEFAULT_STAGE_DAG)

    def lookup_stage_cache(
        self,
        stage_name: str,
        active_config_hash: str,
        upstream_inputs: dict[str, Any],
        previous_cache_key: str | None = None,
    ) -> CacheEntryStatus:
        """Check whether a stage cache entry matches active_config_hash; reject stale hashes."""
        cache_key, _ = build_stage_cache_key(
            stage_name=stage_name,
            code_version=self.code_version,
            config_hash=active_config_hash,
            upstream_inputs=upstream_inputs,
        )
        if previous_cache_key and previous_cache_key != cache_key:
            old_entry = self.store.get_cache(previous_cache_key)
            if old_entry is not None and old_entry["config_hash"] != active_config_hash:
                return CacheEntryStatus(
                    cache_hit=False,
                    stale_rejected=True,
                    cache_key=cache_key,
                    active_config_hash=active_config_hash,
                    stored_config_hash=str(old_entry["config_hash"]),
                    reason_code="CACHE_STALE_INVALIDATED",
                    payload=None,
                )
        entry = self.store.get_cache(cache_key)
        if entry is None:
            return CacheEntryStatus(
                cache_hit=False,
                stale_rejected=False,
                cache_key=cache_key,
                active_config_hash=active_config_hash,
                stored_config_hash=None,
                reason_code="CACHE_MISS",
                payload=None,
            )
        if entry["config_hash"] != active_config_hash:
            return CacheEntryStatus(
                cache_hit=False,
                stale_rejected=True,
                cache_key=cache_key,
                active_config_hash=active_config_hash,
                stored_config_hash=str(entry["config_hash"]),
                reason_code="CACHE_STALE_INVALIDATED",
                payload=None,
            )
        return CacheEntryStatus(
            cache_hit=True,
            stale_rejected=False,
            cache_key=cache_key,
            active_config_hash=active_config_hash,
            stored_config_hash=str(entry["config_hash"]),
            reason_code="CACHE_HIT",
            payload=dict(entry["result"]),
        )

    def store_stage_cache(
        self,
        stage_name: str,
        active_config_hash: str,
        upstream_inputs: dict[str, Any],
        result: dict[str, Any],
        now_ts: int | None = None,
    ) -> str:
        cache_key, upstream_digest = build_stage_cache_key(
            stage_name=stage_name,
            code_version=self.code_version,
            config_hash=active_config_hash,
            upstream_inputs=upstream_inputs,
        )
        ts = int(now_ts if now_ts is not None else time.time())
        self.store.put_cache(
            cache_key=cache_key,
            stage_name=stage_name,
            config_hash=active_config_hash,
            upstream_digest=upstream_digest,
            result=result,
            created_at=ts,
        )
        return cache_key

    def record_verdict(
        self,
        edition_id: str,
        revision: int,
        arbitration: MutexArbitrationResult,
        breaker: BreakerDecision | None,
        ood_rejected: bool,
        primary_layer: str,
        baseline_recipe: str = "wheel_cn_diamond_safe_v1",
        now_ts: int | None = None,
    ) -> EdgerDecisionReceipt:
        """Persist a full routing + breaker + OOD decision receipt into the WAL store."""
        ts = int(now_ts if now_ts is not None else time.time())
        tripped = bool(breaker and breaker.tripped)
        resolved = dict(arbitration.resolved_arm_by_layer)
        primary_arm = resolved.get(primary_layer, baseline_recipe)
        reason = "OK"
        if tripped:
            primary_arm = baseline_recipe
            resolved[primary_layer] = baseline_recipe
            reason = "PRISM_BREAKER_TRIPPED"
        elif ood_rejected:
            primary_arm = baseline_recipe
            resolved[primary_layer] = baseline_recipe
            reason = "OPTICAL_OOD_REJECTED"
        elif arbitration.status_code != "OK":
            reason = arbitration.status_code

        cache_key, _ = build_stage_cache_key(
            stage_name="edger_ab_ledger",
            code_version=self.code_version,
            config_hash=arbitration.config_hash,
            upstream_inputs={"order_id": arbitration.order_id, "revision": revision},
        )
        receipt_id = hashlib.sha256(
            f"{arbitration.order_id}:{edition_id}:{revision}:{arbitration.config_hash}".encode("utf-8")
        ).hexdigest()[:20]
        receipt = EdgerDecisionReceipt(
            receipt_id=receipt_id,
            order_id=arbitration.order_id,
            edition_id=edition_id,
            revision=revision,
            config_hash=arbitration.config_hash,
            assigned_arm=primary_arm,
            resolved_arms=resolved,
            winning_rule_id=arbitration.winning_rule_id,
            breaker_tripped=tripped,
            ood_rejected=ood_rejected,
            reason_code=reason,
            cache_key=cache_key,
            created_at=ts,
        )
        self.store.save_receipt(receipt.to_dict())
        return receipt
