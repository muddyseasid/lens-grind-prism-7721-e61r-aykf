"""SRM chi-square goodness-of-fit probe and Welford online variance tracker."""

from .contracts import DiopterStreamSummary, SrmProbeResult
from .service import WelfordDiopterAccumulator, detect_sample_ratio_mismatch, summarize_diopter_stream

__all__ = [
    "DiopterStreamSummary",
    "SrmProbeResult",
    "WelfordDiopterAccumulator",
    "detect_sample_ratio_mismatch",
    "summarize_diopter_stream",
]
