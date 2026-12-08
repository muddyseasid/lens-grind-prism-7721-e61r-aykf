"""Unit tests for lens_exp_registry versioning, overlap guard, and config_hash rotation."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from lens_grind_ab.lens_exp_registry.contracts import EditionSpec, WindowCollisionError
from lens_grind_ab.lens_exp_registry.service import (
    LensExperimentRegistry,
    compute_edition_config_hash,
)
from lens_grind_ab.optical_store import OpticalWalStore, StaleEditionError


def _edition(edition_id: str, rev: int, start: int, end: int, salt: str = "salt_a") -> EditionSpec:
    return EditionSpec(
        edition_id=edition_id,
        revision=rev,
        effective_from=start,
        effective_until=end,
        salt=salt,
        layers=({"layer_id": "wheel_rough_grind_domain", "domain_rank": 1, "traffic_ratio": {"control": 0.5, "v2": 0.5}},),
        mutex_rules=({"rule_id": "R1", "tier_rank": 1, "priority_weight": 50, "target_layer": "wheel_rough_grind_domain"},),
    )


class TestLensExpRegistry(unittest.TestCase):
    def test_publish_edition_computes_hash_and_invalidation_targets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "reg.sqlite")
            registry = LensExperimentRegistry(store, code_version="1.0.0")
            res = registry.publish_edition(_edition("ed_a", 1, 1000, 2000), expected_revision=0)
            self.assertEqual(res.status_code, "OK")
            self.assertEqual(
                set(res.invalidated_modules),
                {"axis_mutex_matrix", "prism_fault_breaker", "edger_ab_ledger"},
            )
            self.assertEqual(len(res.config_hash), 64)

    def test_overlapping_edition_windows_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "reg.sqlite")
            registry = LensExperimentRegistry(store)
            registry.publish_edition(_edition("ed_a", 1, 1000, 2000), expected_revision=0)

            # Adjacent half-open [2000, 3000) must succeed without collision
            adj = registry.publish_edition(_edition("ed_b", 1, 2000, 3000), expected_revision=0)
            self.assertEqual(adj.overlaps_detected, ())

            # Overlapping [1500, 2500) must raise WindowCollisionError by default
            with self.assertRaises(WindowCollisionError):
                registry.publish_edition(_edition("ed_c", 1, 1500, 2500), expected_revision=0)

            # When allow_overlap=True is explicitly requested for audit, overlaps are recorded
            flagged = registry.publish_edition(
                _edition("ed_c", 1, 1500, 2500), expected_revision=0, allow_overlap=True
            )
            self.assertEqual(flagged.status_code, "EDITION_WINDOW_CONFLICT")
            self.assertGreaterEqual(len(flagged.overlaps_detected), 1)

    def test_stale_revision_commit_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "reg.sqlite")
            registry = LensExperimentRegistry(store)
            registry.publish_edition(_edition("ed_a", 1, 1000, 2000), expected_revision=0)
            registry.publish_edition(_edition("ed_a", 2, 1000, 2000, salt="salt_b"), expected_revision=1)
            with self.assertRaises(StaleEditionError):
                registry.publish_edition(_edition("ed_a", 2, 1000, 2000, salt="stale"), expected_revision=1)

    def test_breaker_override_rotates_config_hash(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "reg.sqlite")
            registry = LensExperimentRegistry(store)
            r1 = registry.publish_edition(_edition("ed_a", 1, 1000, 2000), expected_revision=0)
            r2 = registry.apply_breaker_override("ed_a", "wheel_rough_grind_domain", "wheel_cn_diamond_safe_v1")
            self.assertEqual(r2.revision, 2)
            self.assertNotEqual(r2.config_hash, r1.config_hash)
            self.assertEqual(r2.previous_config_hash, r1.config_hash)

    def test_active_edition_half_open_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = OpticalWalStore(Path(tmp) / "reg.sqlite")
            registry = LensExperimentRegistry(store)
            registry.publish_edition(_edition("ed_a", 1, 1000, 2000), expected_revision=0)
            self.assertIsNotNone(registry.active_edition_at(1000))
            self.assertIsNone(registry.active_edition_at(2000))

    def test_canonical_config_hash_insensitive_to_layer_order(self) -> None:
        e1 = EditionSpec(
            edition_id="ed_x",
            revision=1,
            effective_from=10,
            effective_until=20,
            salt="s",
            layers=({"layer_id": "b"}, {"layer_id": "a"}),
        )
        e2 = EditionSpec(
            edition_id="ed_x",
            revision=1,
            effective_from=10,
            effective_until=20,
            salt="s",
            layers=({"layer_id": "a"}, {"layer_id": "b"}),
        )
        self.assertEqual(compute_edition_config_hash(e1), compute_edition_config_hash(e2))


if __name__ == "__main__":
    unittest.main()
