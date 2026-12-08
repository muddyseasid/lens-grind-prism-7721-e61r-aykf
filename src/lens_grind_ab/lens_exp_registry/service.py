"""Experiment edition registry with half-open overlap guard and config_hash broadcast."""

from __future__ import annotations

import hashlib
import json
import time
from typing import Any

from lens_grind_ab.optical_store import OpticalWalStore

from .contracts import (
    EditionPublishResult,
    EditionSpec,
    InvalidEditionError,
    WindowCollisionError,
)

DOWNSTREAM_INVALIDATION_TARGETS = (
    "axis_mutex_matrix",
    "prism_fault_breaker",
    "edger_ab_ledger",
)


def compute_edition_config_hash(spec: EditionSpec, code_version: str = "1.0.0") -> str:
    """Compute canonical SHA-256 config fingerprint over edition layers, rules, and overrides."""
    canonical = {
        "code_version": code_version,
        "edition_id": spec.edition_id,
        "revision": spec.revision,
        "salt": spec.salt,
        "layers": sorted(spec.layers, key=lambda x: str(x.get("layer_id", ""))),
        "mutex_rules": sorted(spec.mutex_rules, key=lambda x: str(x.get("rule_id", ""))),
        "breaker_overrides": dict(sorted(spec.breaker_overrides.items())),
    }
    blob = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def windows_overlap_half_open(
    a_start: int,
    a_end: int,
    b_start: int,
    b_end: int,
) -> bool:
    """Check whether two half-open intervals [start, end) intersect."""
    return a_start < b_end and b_start < a_end


class LensExperimentRegistry:
    """Manages progressive lens experiment editions, overlap detection, and hash propagation."""

    def __init__(self, store: OpticalWalStore, code_version: str = "1.0.0") -> None:
        self.store = store
        self.code_version = code_version

    def detect_window_overlaps(
        self,
        candidate: EditionSpec,
        existing_editions: list[dict[str, Any]] | None = None,
    ) -> list[str]:
        """Identify active editions whose [effective_from, effective_until) overlaps candidate."""
        editions = (
            existing_editions
            if existing_editions is not None
            else self.store.list_editions(active_only=True)
        )
        conflicts: list[str] = []
        for item in editions:
            other_id = str(item["edition_id"])
            if other_id == candidate.edition_id:
                continue
            if windows_overlap_half_open(
                candidate.effective_from,
                candidate.effective_until,
                int(item["effective_from"]),
                int(item["effective_until"]),
            ):
                conflicts.append(
                    f"{other_id}[{item['effective_from']},{item['effective_until']})"
                )
        return sorted(conflicts)

    def publish_edition(
        self,
        spec: EditionSpec | dict[str, Any],
        expected_revision: int | None = None,
        allow_overlap: bool = False,
        now_ts: int | None = None,
    ) -> EditionPublishResult:
        """Persist a new or updated edition with optimistic revision check and hash broadcast."""
        edition = spec if isinstance(spec, EditionSpec) else EditionSpec.from_dict(spec)
        edition.validate()
        ts = int(now_ts if now_ts is not None else time.time())
        overlaps = self.detect_window_overlaps(edition)
        if overlaps and not allow_overlap:
            raise WindowCollisionError(
                f"Edition {edition.edition_id} overlaps active windows: {', '.join(overlaps)}"
            )

        existing = {e["edition_id"]: e for e in self.store.list_editions(active_only=False)}
        prev_record = existing.get(edition.edition_id)
        prev_hash = prev_record["config_hash"] if prev_record else None
        config_hash = compute_edition_config_hash(edition, self.code_version)

        self.store.upsert_edition(
            edition_id=edition.edition_id,
            revision=edition.revision,
            effective_from=edition.effective_from,
            effective_until=edition.effective_until,
            config_hash=config_hash,
            payload=edition.to_dict(),
            updated_at=ts,
            expected_revision=expected_revision,
            active=True,
        )
        status = "EDITION_WINDOW_CONFLICT" if overlaps else "OK"
        return EditionPublishResult(
            edition_id=edition.edition_id,
            revision=edition.revision,
            config_hash=config_hash,
            previous_config_hash=prev_hash,
            invalidated_modules=DOWNSTREAM_INVALIDATION_TARGETS,
            overlaps_detected=tuple(overlaps),
            status_code=status,
            degraded=self.store.degraded,
        )

    def apply_breaker_override(
        self,
        edition_id: str,
        layer_id: str,
        fallback_recipe: str,
        expected_revision: int | None = None,
        now_ts: int | None = None,
    ) -> EditionPublishResult:
        """Mutate active edition with a breaker fallback override, rotating config_hash."""
        editions = {e["edition_id"]: e for e in self.store.list_editions(active_only=False)}
        record = editions.get(edition_id)
        if record is None:
            raise InvalidEditionError(f"Unknown edition_id: {edition_id}")
        cur_spec = EditionSpec.from_dict(record["payload"])
        next_overrides = dict(cur_spec.breaker_overrides)
        next_overrides[layer_id] = fallback_recipe
        next_spec = EditionSpec(
            edition_id=cur_spec.edition_id,
            revision=cur_spec.revision + 1,
            effective_from=cur_spec.effective_from,
            effective_until=cur_spec.effective_until,
            salt=cur_spec.salt,
            layers=cur_spec.layers,
            mutex_rules=cur_spec.mutex_rules,
            breaker_overrides=next_overrides,
        )
        return self.publish_edition(
            next_spec,
            expected_revision=expected_revision if expected_revision is not None else cur_spec.revision,
            allow_overlap=True,
            now_ts=now_ts,
        )

    def active_edition_at(self, request_ts: int) -> tuple[EditionSpec, str] | None:
        """Resolve the single active edition covering [effective_from, effective_until)."""
        matches: list[dict[str, Any]] = []
        for item in self.store.list_editions(active_only=True):
            if int(item["effective_from"]) <= request_ts < int(item["effective_until"]):
                matches.append(item)
        if not matches:
            return None
        matches.sort(key=lambda r: (-int(r["revision"]), -int(r["updated_at"]), r["edition_id"]))
        chosen = matches[0]
        return EditionSpec.from_dict(chosen["payload"]), str(chosen["config_hash"])
