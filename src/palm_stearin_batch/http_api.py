"""Prefix-dispatched ThreadingHTTPServer API for palm stearin batch operations."""

from __future__ import annotations

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from typing import Any
from urllib.parse import urlparse

from palm_stearin_batch.crystallizer_intake import SlurryReading
from palm_stearin_batch.palm_version_store import (
    IdempotencyMismatchError,
    RevisionConflictError,
    UnknownRevisionError,
)
from palm_stearin_batch.pipeline import PalmStearinPipeline
from palm_stearin_batch.stearin_parity_audit import (
    StearinParityAuditor,
    build_synthetic_slurry_lot,
)

ROUTES_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness and active rule revision probe"},
    {"method": "GET", "path": "/routes", "summary": "List registered HTTP endpoints"},
    {"method": "POST", "path": "/api/v1/slurry/commit", "summary": "Commit a crystallizer slurry lot"},
    {"method": "GET", "path": "/api/v1/store/snapshot", "summary": "Inspect WAL store and model state"},
    {"method": "POST", "path": "/api/v1/store/rollback", "summary": "Roll back rule revision atomically"},
    {"method": "POST", "path": "/api/v1/audit/parity", "summary": "Execute six-mode parity audit"},
    {"method": "POST", "path": "/api/v1/release/adjudicate", "summary": "Dry-run tower-run partial-release ruling"},
)

_REPORTED_TOWER_KEYS = (
    "reported_outlier_towers",
    "reported_outliers",
    "flagged_outlier_towers",
    "outlier_towers",
    "reported_outlier_tower_codes",
)


def _extract_reported_towers(payload: dict[str, Any]) -> list[str]:
    """Collect explicitly reported outlier tower codes from accepted payload aliases."""
    towers: list[str] = []
    for key in _REPORTED_TOWER_KEYS:
        value = payload.get(key)
        if isinstance(value, (list, tuple)):
            towers.extend(str(item).strip() for item in value if str(item).strip())
        elif isinstance(value, str) and value.strip():
            towers.extend(part.strip() for part in value.split(",") if part.strip())
    # Preserve deterministic order while de-duplicating.
    return list(dict.fromkeys(towers))


class StearinAPIDispatcher:
    """Socket-free prefix dispatcher handling JSON requests against PalmStearinPipeline."""

    def __init__(
        self,
        pipeline: PalmStearinPipeline,
        auditor: StearinParityAuditor | None = None,
    ) -> None:
        self._pipeline = pipeline
        self._auditor = auditor or StearinParityAuditor()

    def dispatch(
        self,
        method: str,
        raw_path: str,
        body_bytes: bytes = b"",
    ) -> tuple[int, dict[str, Any]]:
        """Route an HTTP request by method and path prefix into a status and JSON body."""
        path = urlparse(raw_path).path.rstrip("/") or "/"
        upper_method = method.upper()

        if upper_method == "GET" and path == "/healthz":
            return HTTPStatus.OK, {
                "status": "ok",
                "service": "palm_stearin_batch",
                "active_revision": self._pipeline.active_revision,
            }

        if upper_method == "GET" and path == "/routes":
            return HTTPStatus.OK, {
                "service": "palm_stearin_batch",
                "routes": list(ROUTES_CATALOG),
            }

        if path.startswith("/api/v1/slurry/"):
            return self._dispatch_slurry_prefix(upper_method, path, body_bytes)

        if path.startswith("/api/v1/store/"):
            return self._dispatch_store_prefix(upper_method, path, body_bytes)

        if path.startswith("/api/v1/audit/"):
            return self._dispatch_audit_prefix(upper_method, path, body_bytes)

        if path.startswith("/api/v1/release/"):
            return self._dispatch_release_prefix(upper_method, path, body_bytes)

        return HTTPStatus.NOT_FOUND, {"error": "route_not_found", "path": path}

    def _parse_json(self, body_bytes: bytes) -> dict[str, Any]:
        """Parse UTF-8 JSON request body, defaulting empty payload to empty dict."""
        if not body_bytes:
            return {}
        parsed = json.loads(body_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("JSON body must be an object")
        return parsed

    def _dispatch_slurry_prefix(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Handle /api/v1/slurry/* endpoints."""
        if method == "POST" and path == "/api/v1/slurry/commit":
            try:
                payload = self._parse_json(body_bytes)
                lot_key = str(payload.get("lot_key", "")).strip()
                if not lot_key:
                    return HTTPStatus.BAD_REQUEST, {"error": "missing_lot_key"}
                readings = payload.get("readings")
                if not isinstance(readings, list) or not readings:
                    return HTTPStatus.BAD_REQUEST, {"error": "readings_must_be_non_empty_list"}
                expected_rev = payload.get("expected_revision")
                cutoff_ts = payload.get("cutoff_ts")
                mb_size = payload.get("micro_batch_size")
                reported = _extract_reported_towers(payload)
                result = self._pipeline.commit_slurry_lot(
                    raw_readings=readings,
                    lot_key=lot_key,
                    expected_revision=int(expected_rev) if expected_rev is not None else None,
                    cutoff_ts=int(cutoff_ts) if cutoff_ts is not None else None,
                    micro_batch_size=int(mb_size) if mb_size is not None else None,
                    reported_outlier_towers=reported,
                )
                return HTTPStatus.OK, result
            except (RevisionConflictError, IdempotencyMismatchError) as exc:
                return HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)}
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": "invalid_payload", "detail": str(exc)}
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed", "path": path}

    def _dispatch_release_prefix(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Handle /api/v1/release/* partial-release adjudication endpoints."""
        if method == "POST" and path == "/api/v1/release/adjudicate":
            try:
                payload = self._parse_json(body_bytes)
                lot_key = str(payload.get("lot_key", "dry-run"))
                readings = payload.get("readings")
                if not isinstance(readings, list) or not readings:
                    return HTTPStatus.BAD_REQUEST, {"error": "readings_must_be_non_empty_list"}
                cutoff_ts = payload.get("cutoff_ts")
                expected_rev = payload.get("expected_revision")
                decision = self._pipeline.adjudicate_release(
                    raw_readings=readings,
                    lot_key=lot_key,
                    cutoff_ts=int(cutoff_ts) if cutoff_ts is not None else None,
                    reported_outlier_towers=_extract_reported_towers(payload),
                    rule_revision=int(expected_rev) if expected_rev is not None else None,
                )
                return HTTPStatus.OK, decision.to_dict()
            except (RevisionConflictError,) as exc:
                return HTTPStatus.CONFLICT, {"error": type(exc).__name__, "detail": str(exc)}
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": "invalid_payload", "detail": str(exc)}
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed", "path": path}

    def _dispatch_store_prefix(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Handle /api/v1/store/* endpoints."""
        if method == "GET" and path == "/api/v1/store/snapshot":
            return HTTPStatus.OK, self._pipeline.snapshot()
        if method == "POST" and path == "/api/v1/store/rollback":
            try:
                payload = self._parse_json(body_bytes)
                if "target_revision" not in payload:
                    return HTTPStatus.BAD_REQUEST, {"error": "missing_target_revision"}
                result = self._pipeline.rollback_rule_revision(int(payload["target_revision"]))
                return HTTPStatus.OK, result
            except UnknownRevisionError as exc:
                return HTTPStatus.NOT_FOUND, {"error": "unknown_revision", "detail": str(exc)}
            except (ValueError, json.JSONDecodeError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": "invalid_payload", "detail": str(exc)}
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed", "path": path}

    def _dispatch_audit_prefix(
        self,
        method: str,
        path: str,
        body_bytes: bytes,
    ) -> tuple[int, dict[str, Any]]:
        """Handle /api/v1/audit/* endpoints."""
        if method == "POST" and path == "/api/v1/audit/parity":
            try:
                payload = self._parse_json(body_bytes)
                lot_key = str(payload.get("lot_key", "http-parity-lot"))
                raw_list = payload.get("readings")
                if raw_list:
                    readings = [SlurryReading.from_dict(r, default_lot=lot_key) for r in raw_list]
                else:
                    count = int(payload.get("sample_count", 15))
                    readings = list(build_synthetic_slurry_lot(lot_key=lot_key, count=max(3, count)))
                report = self._auditor.run_six_mode_parity(readings, lot_key=lot_key)
                return HTTPStatus.OK, report.to_dict()
            except (ValueError, KeyError, json.JSONDecodeError) as exc:
                return HTTPStatus.BAD_REQUEST, {"error": "invalid_audit_payload", "detail": str(exc)}
        return HTTPStatus.METHOD_NOT_ALLOWED, {"error": "method_not_allowed", "path": path}


class _StearinRequestHandler(BaseHTTPRequestHandler):
    """HTTP handler forwarding all requests into StearinAPIDispatcher."""

    dispatcher: StearinAPIDispatcher

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def _handle(self, method: str) -> None:
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length) if length > 0 else b""
        status, payload = self.dispatcher.dispatch(method, self.path, body)
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        self.send_response(int(status))
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(encoded)))
        self.end_headers()
        self.wfile.write(encoded)

    def log_message(self, format: str, *args: Any) -> None:
        """Suppress noisy default stderr access logs during tests and CLI runs."""
        _ = (format, args)


def create_http_server(
    host: str,
    port: int,
    pipeline: PalmStearinPipeline,
) -> ThreadingHTTPServer:
    """Instantiate a ThreadingHTTPServer bound to the given host, port, and pipeline."""
    dispatcher = StearinAPIDispatcher(pipeline=pipeline)

    class _BoundHandler(_StearinRequestHandler):
        pass

    _BoundHandler.dispatcher = dispatcher
    return ThreadingHTTPServer((host, port), _BoundHandler)
