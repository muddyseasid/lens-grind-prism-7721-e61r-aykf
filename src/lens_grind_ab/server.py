"""Standard library ThreadingHTTPServer and pure dispatch router for lens_grind_ab."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from lens_grind_ab.diopter_srm_probe.contracts import SrmInputError
from lens_grind_ab.diopter_srm_probe.service import detect_sample_ratio_mismatch
from lens_grind_ab.edger_req_router.contracts import InvalidLensOrderError
from lens_grind_ab.edger_req_router.service import normalize_lens_order
from lens_grind_ab.lens_exp_registry.contracts import (
    EditionSpec,
    InvalidEditionError,
    WindowCollisionError,
)
from lens_grind_ab.lens_guard_eval.contracts import GuardEvalError
from lens_grind_ab.lens_guard_eval.service import evaluate_cohort_guardrails
from lens_grind_ab.optical_store import StaleEditionError
from lens_grind_ab.pipeline import OpticalDispatchEngine
from lens_grind_ab.prism_fault_breaker.contracts import (
    PrismTelemetrySample,
    StaleBreakerStateError,
)
from lens_grind_ab.prism_fault_breaker.robust_contracts import RobustBreakerConfig
from lens_grind_ab.prism_fault_breaker.robust_service import (
    RobustPrismFaultBreaker,
    replay_telemetry_stream,
)
from lens_grind_ab.rx_uplift_eval.contracts import UpliftInputError
from lens_grind_ab.rx_uplift_eval.service import score_rx_uplift

REGISTERED_ROUTES = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and store status"},
    {"method": "GET", "path": "/routes", "summary": "List available API routes"},
    {"method": "POST", "path": "/api/editions/activate", "summary": "Publish experiment edition"},
    {"method": "POST", "path": "/api/edger/allocate", "summary": "Allocate progressive lens order"},
    {"method": "POST", "path": "/api/srm/probe", "summary": "Run chi-square SRM probe"},
    {"method": "POST", "path": "/api/breaker/evaluate", "summary": "Evaluate prism fault breaker"},
    {"method": "POST", "path": "/api/breaker/robust-evaluate", "summary": "Spike-resistant arm-isolated quality gate"},
    {"method": "POST", "path": "/api/uplift/calibrate", "summary": "Score calibrated uplift and OOD"},
    {"method": "GET", "path": "/api/ledger/export", "summary": "Read persisted routing receipts"},
    {"method": "POST", "path": "/api/guard/report", "summary": "Evaluate cohort guard metrics"},
)


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    db_path: str | Path | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP routing dispatcher usable both in-process by tests and by ThreadingHTTPServer."""
    clean_method = method.upper().strip()
    parsed_path = urlparse(path).path
    body = payload or {}
    resolved_db = db_path or os.environ.get(
        "LENS_GRIND_DB",
        str(Path(tempfile.gettempdir()) / "lens_grind_ab_srv.sqlite"),
    )

    if clean_method == "GET" and parsed_path == "/healthz":
        engine = OpticalDispatchEngine(db_path=resolved_db)
        return HTTPStatus.OK, {
            "status": "ok",
            "service": "lens_grind_ab",
            "degraded": engine.store.degraded,
            "degraded_reason": engine.store.degraded_reason,
        }

    if clean_method == "GET" and parsed_path == "/routes":
        return HTTPStatus.OK, {"status": "ok", "routes": list(REGISTERED_ROUTES)}

    engine = OpticalDispatchEngine(db_path=resolved_db)

    try:
        if clean_method == "POST" and parsed_path == "/api/editions/activate":
            spec = EditionSpec.from_dict(body["edition"])
            res = engine.registry.publish_edition(
                spec=spec,
                expected_revision=body.get("expected_revision"),
                allow_overlap=bool(body.get("allow_overlap", False)),
            )
            return HTTPStatus.OK, {"status": "ok", "result": res.to_dict()}

        if clean_method == "POST" and parsed_path == "/api/edger/allocate":
            res = engine.allocate_order(body)
            return HTTPStatus.OK, {"status": "ok", "result": res}

        if clean_method == "POST" and parsed_path == "/api/srm/probe":
            srm = detect_sample_ratio_mismatch(
                observed_counts=body["observed_counts"],
                expected_ratios=body["expected_ratios"],
                alpha=float(body.get("alpha", engine.policy.get("srm_alpha", 0.001))),
            )
            return HTTPStatus.OK, {"status": "ok", "result": srm.to_dict()}

        if clean_method == "POST" and parsed_path == "/api/breaker/evaluate":
            edition, config_hash = engine.ensure_seed_edition()
            samples = [PrismTelemetrySample.from_dict(item) for item in body.get("samples", ())]
            decision = engine.breaker.evaluate_and_record(
                layer_id=str(body.get("layer_id", "wheel_rough_grind_domain")),
                arm=str(body.get("arm", "diamond_fine_v2")),
                samples=samples,
                config_hash=str(body.get("config_hash", config_hash)),
                expected_revision=body.get("expected_revision"),
            )
            if decision.tripped:
                engine.registry.apply_breaker_override(
                    edition_id=edition.edition_id,
                    layer_id=decision.layer_id,
                    fallback_recipe=decision.active_recipe,
                )
            return HTTPStatus.OK, {"status": "ok", "result": decision.to_dict()}

        if clean_method == "POST" and parsed_path == "/api/breaker/robust-evaluate":
            edition, config_hash = engine.ensure_seed_edition()
            samples = [
                PrismTelemetrySample.from_dict(item)
                for item in body.get("samples", ())
            ]
            layer_id = str(body.get("layer_id", "wheel_rough_grind_domain"))
            config = RobustBreakerConfig.from_policy(engine.policy)
            if "arm" in body and body["arm"]:
                # Single-arm mode persists the CAS-guarded verdict and rotates the config hash
                # when the breaker trips, exactly like the legacy inspection entry point.
                arm = str(body["arm"])
                robust_breaker = RobustPrismFaultBreaker(engine.store, config=config)
                verdict = robust_breaker.evaluate_and_record(
                    layer_id=layer_id,
                    arm=arm,
                    samples=samples,
                    config_hash=str(body.get("config_hash", config_hash)),
                    expected_revision=body.get("expected_revision"),
                )
                if verdict.tripped:
                    engine.registry.apply_breaker_override(
                        edition_id=edition.edition_id,
                        layer_id=verdict.layer_id,
                        fallback_recipe=verdict.active_recipe,
                    )
                return HTTPStatus.OK, {"status": "ok", "result": verdict.to_dict()}
            # Multi-arm replay: one isolated verdict per experiment group, no persistence.
            verdicts = replay_telemetry_stream(
                samples=samples,
                layer_id=layer_id,
                config_hash=str(body.get("config_hash", config_hash)),
                config=config,
            )
            return HTTPStatus.OK, {
                "status": "ok",
                "result": {arm: verdict.to_dict() for arm, verdict in sorted(verdicts.items())},
            }

        if clean_method == "POST" and parsed_path == "/api/uplift/calibrate":
            order = normalize_lens_order(body)
            scored = score_rx_uplift(
                order=order,
                centroid=engine.centroid,
                temperature=float(
                    body.get("temperature", engine.policy.get("calibration_temperature", 1.45))
                ),
            )
            return HTTPStatus.OK, {"status": "ok", "result": scored.to_dict()}

        if clean_method == "GET" and parsed_path == "/api/ledger/export":
            receipts = engine.store.list_receipts()
            return HTTPStatus.OK, {
                "status": "ok",
                "result": {"count": len(receipts), "receipts": receipts},
            }

        if clean_method == "POST" and parsed_path == "/api/guard/report":
            report = evaluate_cohort_guardrails(
                labels=body["labels"],
                raw_confidences=body["raw_confidences"],
                calibrated_confidences=body["calibrated_confidences"],
                ood_flags=body.get("ood_flags"),
                decision_threshold=float(body.get("decision_threshold", 0.5)),
            )
            return HTTPStatus.OK, {"status": "ok", "result": report.to_dict()}

    except (StaleEditionError, StaleBreakerStateError, WindowCollisionError) as exc:
        return HTTPStatus.CONFLICT, {"status": "error", "code": "CONFLICT", "detail": str(exc)}
    except (
        InvalidLensOrderError,
        InvalidEditionError,
        SrmInputError,
        UpliftInputError,
        GuardEvalError,
        KeyError,
        TypeError,
        ValueError,
    ) as exc:
        return HTTPStatus.BAD_REQUEST, {
            "status": "error",
            "code": "BAD_REQUEST",
            "detail": str(exc),
        }

    return HTTPStatus.NOT_FOUND, {
        "status": "error",
        "code": "NOT_FOUND",
        "detail": f"Unsupported endpoint: {clean_method} {parsed_path}",
    }


def make_handler(db_path: str | Path | None = None) -> type[BaseHTTPRequestHandler]:
    class OpticalRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, data: dict[str, Any]) -> None:
            raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            status_code, data = dispatch("GET", self.path, None, db_path=db_path)
            self._send_json(status_code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw_body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw_body.decode("utf-8"))
            except json.JSONDecodeError as exc:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"status": "error", "code": "INVALID_JSON", "detail": str(exc)},
                )
                return
            status_code, data = dispatch("POST", self.path, payload, db_path=db_path)
            self._send_json(status_code, data)

        def log_message(self, format: str, *args: Any) -> None:
            return

    return OpticalRequestHandler


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="HTTP server for lens_grind_ab")
    parser.add_argument("--host", default=os.environ.get("LENS_GRIND_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("LENS_GRIND_PORT", "8000")))
    parser.add_argument("--store", default=os.environ.get("LENS_GRIND_DB"))
    args = parser.parse_args(argv)
    server = ThreadingHTTPServer((args.host, args.port), make_handler(args.store))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
