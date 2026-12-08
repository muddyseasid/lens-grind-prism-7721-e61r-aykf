"""Experiment edition registry, overlap detection, and config_hash propagation."""

from .contracts import EditionPublishResult, EditionSpec, WindowCollisionError
from .service import LensExperimentRegistry, compute_edition_config_hash

__all__ = [
    "EditionPublishResult",
    "EditionSpec",
    "LensExperimentRegistry",
    "WindowCollisionError",
    "compute_edition_config_hash",
]
