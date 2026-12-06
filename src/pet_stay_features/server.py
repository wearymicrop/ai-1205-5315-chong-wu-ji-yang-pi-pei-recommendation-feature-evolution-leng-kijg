"""Standard library ThreadingHTTPServer exposing pet_stay_features JSON API routes."""

from __future__ import annotations

import argparse
import json
import os
import re
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

from pet_stay_features.cli import PetStayEngine, execute_degraded_flow, execute_demo_flow
from pet_stay_features.core.kennel_wal import PetStayError
from pet_stay_features.view_version_bridge.contracts import FeatureBridgeMapping

EndpointFn = Callable[[PetStayEngine, dict[str, str], dict[str, Any]], tuple[int, dict[str, Any]]]


def _ep_healthz(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    active = engine.bridge.get_active_view()
    return int(HTTPStatus.OK), {
        "status": "ok",
        "service": "pet_stay_features",
        "active_view_id": active.view_id,
        "active_version": active.version_num,
        "schema_digest": active.schema_digest,
    }


def _ep_routes(_engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {
        "routes": [{"method": m, "pattern": p.pattern} for m, p, _ in API_ROUTE_TABLE]
    }


def _ep_normalize_slices(engine: PetStayEngine, _params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    slices = body.get("slices", [])
    report = engine.reader.parse_batch(slices)
    return int(HTTPStatus.OK), report.to_dict()


def _ep_list_views(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {"views": [v.to_dict() for v in engine.bridge.list_views()]}


def _ep_register_view(engine: PetStayEngine, _params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    bridges = [
        FeatureBridgeMapping(
            source_field=str(b["source_field"]),
            target_field=str(b["target_field"]),
            scale=float(b.get("scale", 1.0)),
            offset=float(b.get("offset", 0.0)),
            default_value=float(b.get("default_value", 0.0)),
            required=bool(b.get("required", True)),
        )
        for b in body.get("bridges", [])
    ]
    contract = engine.bridge.register_view(
        view_id=str(body["view_id"]),
        version_num=int(body["version_num"]),
        effective_from=str(body["effective_from"]),
        effective_until=str(body["effective_until"]),
        feature_fields=list(body.get("feature_fields", [])),
        bridges=bridges,
        parent_view_id=body.get("parent_view_id"),
    )
    return int(HTTPStatus.CREATED), contract.to_dict()


def _ep_promote_view(engine: PetStayEngine, params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    receipt = engine.bridge.promote_view(
        view_id=params["view_id"],
        expected_lock_version=int(body["expected_lock_version"]),
        reason=str(body.get("reason", "")),
    )
    return int(HTTPStatus.OK), receipt.to_dict()


def _ep_fit_oof(engine: PetStayEngine, _params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    artifact = engine.oof_encoder.fit(body.get("records", []))
    return int(HTTPStatus.OK), artifact.to_dict()


def _ep_assemble_features(engine: PetStayEngine, _params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    watermark = str(body.get("watermark_utc", "2026-12-05T10:00:00Z"))
    target_view = body.get("target_view_id")
    record_wal = bool(body.get("record_wal", True))
    if "slices" in body:
        report = engine.ledger.assemble_batch(
            body["slices"],
            watermark_utc=watermark,
            target_view_id=target_view,
            record_wal=record_wal,
        )
        return int(HTTPStatus.OK), report.to_dict()
    pkt = engine.ledger.assemble_single(
        body["slice"],
        watermark_utc=watermark,
        target_view_id=target_view,
        record_wal=record_wal,
    )
    return int(HTTPStatus.OK), pkt.to_dict()


def _ep_assemble_at_business_time(
    engine: PetStayEngine, _params: dict[str, str], body: dict[str, Any]
) -> tuple[int, dict[str, Any]]:
    """Business-time assembly entry: window-only view arbitration plus per-host gates."""
    business_time = str(
        body.get("business_time_utc")
        or body.get("business_time")
        or body.get("as_of_utc")
        or body.get("as_of")
        or ""
    ).strip()
    if not business_time:
        return int(HTTPStatus.BAD_REQUEST), {
            "error": "INVALID_REQUEST",
            "message": "business_time_utc (or as_of_utc) is required",
        }
    watermark = body.get("watermark_utc") or body.get("watermark")
    target_view = body.get("target_view_id")
    record_wal = bool(body.get("record_wal", True))
    if "slices" in body:
        outcome = engine.feature_assembly.assemble_batch(
            body["slices"],
            business_time_utc=business_time,
            watermark_utc=str(watermark) if watermark else None,
            target_view_id=target_view,
            record_wal=record_wal,
        )
        return int(HTTPStatus.OK), outcome.to_dict()
    outcome = engine.feature_assembly.assemble_one(
        body["slice"],
        business_time_utc=business_time,
        watermark_utc=str(watermark) if watermark else None,
        target_view_id=target_view,
        record_wal=record_wal,
    )
    return int(HTTPStatus.OK), outcome.to_dict()


def _ep_list_assembly_audit(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {"events": engine.feature_assembly.recent_audit_events(limit=50)}


def _ep_list_ledger(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), {"entries": engine.ledger.recent_entries(limit=25)}


def _ep_replay_ledger(engine: PetStayEngine, params: dict[str, str], body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    audit = engine.ledger.replay_entry(params["ledger_id"], target_view_id=body.get("target_view_id"))
    return int(HTTPStatus.OK), audit.to_dict()


def _ep_demo(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), execute_demo_flow(engine)


def _ep_degraded(engine: PetStayEngine, _params: dict[str, str], _body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    return int(HTTPStatus.OK), execute_degraded_flow(engine)


API_ROUTE_TABLE: tuple[tuple[str, re.Pattern[str], EndpointFn], ...] = (
    ("GET", re.compile(r"^/healthz$"), _ep_healthz),
    ("GET", re.compile(r"^/routes$"), _ep_routes),
    ("POST", re.compile(r"^/api/slices/normalize$"), _ep_normalize_slices),
    ("GET", re.compile(r"^/api/views$"), _ep_list_views),
    ("POST", re.compile(r"^/api/views$"), _ep_register_view),
    ("POST", re.compile(r"^/api/views/(?P<view_id>[A-Za-z0-9._-]+)/promote$"), _ep_promote_view),
    ("POST", re.compile(r"^/api/oof/fit$"), _ep_fit_oof),
    ("POST", re.compile(r"^/api/features/assemble$"), _ep_assemble_features),
    ("POST", re.compile(r"^/api/features/assemble-at$"), _ep_assemble_at_business_time),
    ("POST", re.compile(r"^/api/assembly/assemble$"), _ep_assemble_at_business_time),
    ("GET", re.compile(r"^/api/assembly/audit$"), _ep_list_assembly_audit),
    ("GET", re.compile(r"^/api/ledger$"), _ep_list_ledger),
    ("POST", re.compile(r"^/api/ledger/(?P<ledger_id>[A-Za-z0-9._-]+)/replay$"), _ep_replay_ledger),
    ("POST", re.compile(r"^/api/demo$"), _ep_demo),
    ("POST", re.compile(r"^/api/degraded$"), _ep_degraded),
)


class PetStayHttpContainer:
    """In-process HTTP dispatcher wrapping PetStayEngine for testing and ThreadingHTTPServer."""

    def __init__(self, db_path: str | Path, policy_path: str | Path | None = None) -> None:
        self.engine = PetStayEngine(db_path=db_path, policy_path=policy_path)

    def handle_request(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        """Dispatch HTTP method and path to matching endpoint handler."""
        clean_path = path.split("?", 1)[0]
        body = payload or {}
        for route_method, pattern, handler in API_ROUTE_TABLE:
            if route_method != method.upper():
                continue
            match = pattern.match(clean_path)
            if match is not None:
                try:
                    return handler(self.engine, match.groupdict(), body)
                except PetStayError as exc:
                    status = HTTPStatus.CONFLICT if "CONFLICT" in exc.code or "OVERLAP" in exc.code else HTTPStatus.BAD_REQUEST
                    return int(status), {"error": exc.code, "message": exc.message, "detail": exc.detail}
                except (KeyError, TypeError, ValueError) as exc:
                    return int(HTTPStatus.BAD_REQUEST), {"error": "INVALID_REQUEST", "message": str(exc)}
        return int(HTTPStatus.NOT_FOUND), {"error": "ROUTE_NOT_FOUND", "path": clean_path}


def create_http_server(host: str, port: int, container: PetStayHttpContainer) -> ThreadingHTTPServer:
    """Create a ThreadingHTTPServer serving PetStayHttpContainer JSON routes."""

    class _PetStayHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def _write_json(self, code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            code, data = container.handle_request("GET", self.path, {})
            self._write_json(code, data)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8")) if raw.strip() else {}
            except json.JSONDecodeError as exc:
                self._write_json(int(HTTPStatus.BAD_REQUEST), {"error": "INVALID_JSON", "message": str(exc)})
                return
            code, data = container.handle_request("POST", self.path, payload)
            self._write_json(code, data)

    return ThreadingHTTPServer((host, port), _PetStayHandler)


def main(argv: list[str] | None = None) -> int:
    """Run ThreadingHTTPServer until interrupted."""
    parser = argparse.ArgumentParser(description="pet_stay_features HTTP server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PET_STAY_PORT", "18415")))
    parser.add_argument("--db", default=os.environ.get("PET_STAY_DB", "/tmp/pet_stay_features.sqlite3"))
    parser.add_argument("--policy", default=os.environ.get("PET_STAY_POLICY", ""))
    args = parser.parse_args(argv)
    container = PetStayHttpContainer(db_path=args.db, policy_path=args.policy or None)
    server = create_http_server(args.host, args.port, container)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
