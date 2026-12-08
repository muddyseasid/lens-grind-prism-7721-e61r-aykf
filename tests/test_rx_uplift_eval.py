"""Unit tests for rx_uplift_eval numerical stability, calibration, and OOD gating."""

from __future__ import annotations

import decimal
import math
import unittest

from lens_grind_ab.edger_req_router.contracts import LensOrderRequest
from lens_grind_ab.rx_uplift_eval.contracts import CentroidStats, UpliftInputError
from lens_grind_ab.rx_uplift_eval.service import (
    compute_expected_calibration_error,
    fit_temperature_scaler,
    score_rx_uplift,
    shifted_logsumexp,
    stabilized_softmax,
)


def _rx(order_id: str, logits: tuple[float, ...], sphere: float = -2.5, pd: float = 31.5) -> LensOrderRequest:
    return LensOrderRequest(
        order_id=order_id,
        optician_id="OPT-1",
        material="1.67_MR7",
        sphere_d=sphere,
        cylinder_d=-0.75,
        add_power_d=1.75,
        corridor_mm=13,
        pd_mm=pd,
        request_ts=1765000100,
        logits=logits,
    )


class TestRxUpliftEval(unittest.TestCase):
    def test_extreme_logits_no_overflow(self) -> None:
        extreme = (500.0, 498.5, -500.0)
        lse = shifted_logsumexp(extreme)
        probs = stabilized_softmax(extreme, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        # Compare against Decimal high-precision oracle
        with decimal.localcontext() as ctx:
            ctx.prec = 80
            shift = decimal.Decimal("500.0")
            exps = [(decimal.Decimal(str(x)) - shift).exp() for x in extreme]
            oracle_lse = float(shift + sum(exps).ln())
            oracle_p0 = float(exps[0] / sum(exps))
        self.assertLess(abs(lse - oracle_lse), 1e-6)
        self.assertLess(abs(probs[0] - oracle_p0), 1e-6)

    def test_extreme_negative_logits_no_underflow_zero_div(self) -> None:
        probs = stabilized_softmax((-500.0, -499.0, -505.0), temperature=1.0)
        self.assertAlmostEqual(sum(probs), 1.0, places=9)
        self.assertGreater(probs[1], probs[0])

    def test_temperature_calibration_and_ood_gate(self) -> None:
        # Overconfident miscalibrated logits
        logits_batch = [
            (0.0, 4.0), (0.0, 4.0), (0.0, 4.0),
            (0.0, 4.0), (4.0, 0.0), (4.0, 0.0),
        ]
        labels = [1, 1, 0, 0, 0, 1]
        raw_confs = [max(stabilized_softmax(row, 1.0)) for row in logits_batch]
        raw_ece = compute_expected_calibration_error(raw_confs, labels)
        best_t = fit_temperature_scaler(logits_batch, labels)
        cal_confs = [max(stabilized_softmax(row, best_t)) for row in logits_batch]
        cal_ece = compute_expected_calibration_error(cal_confs, labels)
        self.assertGreater(best_t, 1.0)
        self.assertLess(cal_ece, raw_ece)

        # Synthetic OOD prescription must be explicitly rejected
        ood_order = _rx("RX-OOD", (400.0, -400.0), sphere=-28.0, pd=18.0)
        res = score_rx_uplift(ood_order, centroid=CentroidStats(), temperature=best_t)
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.reason_code, "OPTICAL_OOD_REJECTED")

    def test_in_distribution_rx_passes_ood_gate(self) -> None:
        in_dist = _rx("RX-IN", (1.1, 2.2, 0.4), sphere=-2.75, pd=31.5)
        res = score_rx_uplift(in_dist, centroid=CentroidStats())
        self.assertFalse(res.ood_rejected)
        self.assertEqual(res.reason_code, "OK")
        self.assertLess(res.mahalanobis_distance, 1.0)

    def test_invalid_logits_and_temperature_raise(self) -> None:
        with self.assertRaises(UpliftInputError):
            shifted_logsumexp(())
        with self.assertRaises(UpliftInputError):
            stabilized_softmax((1.0, 2.0), temperature=0.0)
        with self.assertRaises(UpliftInputError):
            compute_expected_calibration_error([0.5], [1, 0])

    def test_temperature_monotonically_flattens_probability_entropy(self) -> None:
        sharp = stabilized_softmax((1.0, 3.0, 0.0), temperature=1.0)
        smooth = stabilized_softmax((1.0, 3.0, 0.0), temperature=2.5)
        self.assertLess(max(smooth), max(sharp))
        self.assertGreater(min(smooth), min(sharp))


if __name__ == "__main__":
    unittest.main()
