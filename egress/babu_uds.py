"""UDS HTTP-обвязка Babu (#330): health и /v1/fetch поверх BabuService."""

from __future__ import annotations

import base64
import fcntl
import json
import os
from http.server import BaseHTTPRequestHandler
from typing import Any

from idu.server import UnixHTTPServer, prepare_uds

MAX_BODY = 65536
DEFAULT_SOCKET = "/run/babu/babu.sock"


class BabuHTTPHandler(BaseHTTPRequestHandler):
    timeout = 5.0

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # журнал — ledger/audit, не stderr

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        svc = getattr(self, "service", None)
        if svc is None:
            return self._json(503, {"code": "Unavailable", "message": "service not bound"})
        if self.path == "/healthz":
            return self._json(200, {"status": "ok", "service": "babu"})
        if self.path == "/readyz":
            ready_fn = getattr(svc, "ready", None)
            try:
                ready = bool(ready_fn()) if callable(ready_fn) else False
            except Exception:  # noqa: BLE001 - readiness fail-closed
                ready = False
            if ready:
                return self._json(200, {"status": "ready", "service": "babu"})
            return self._json(503, {"status": "not_ready", "service": "babu"})
        return self._json(404, {"code": "NotFound", "message": "unknown path"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/fetch":
            return self._json(404, {"code": "NotFound", "message": "unknown path"})
        svc = getattr(self, "service", None)
        if svc is None:
            return self._json(503, {"code": "Unavailable", "message": "service not bound"})
        raw_len = self.headers.get("Content-Length", "")
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            return self._json(400, {"code": "bad_request",
                                    "message": "invalid Content-Length"})
        if length <= 0:
            return self._json(400, {"code": "bad_request", "message": "body required"})
        if length > MAX_BODY:
            return self._json(413, {"code": "too_large", "message": "body size"})
        try:
            raw = self.rfile.read(length)
        except OSError:
            return self._json(400, {"code": "bad_request", "message": "incomplete body"})
        if not isinstance(raw, (bytes, bytearray)) or len(raw) != length:
            return self._json(400, {"code": "bad_request", "message": "incomplete body"})
        try:
            payload = json.loads(raw)
        except ValueError:
            return self._json(400, {"code": "bad_request", "message": "invalid JSON"})
        if not isinstance(payload, dict) or not all(
                isinstance(payload.get(k), str) and payload.get(k)
                for k in ("epishu_id", "url", "qatum")):
            return self._json(400, {"code": "bad_request",
                                    "message": "epishu_id, url, qatum required"})
        method = payload.get("method", "GET")
        if not isinstance(method, str):
            return self._json(400, {"code": "bad_request", "message": "method"})
        try:
            result = svc.handle(
                payload["epishu_id"], payload["url"], method, payload["qatum"])
        except Exception as exc:  # noqa: BLE001 - BabuError duck typing
            status = getattr(exc, "http_status", None)
            if isinstance(status, int):
                code = getattr(exc, "code", "Error")
                detail = getattr(exc, "detail", "")
                return self._json(status, {"code": str(code),
                                           "message": str(detail or code)})
            return self._json(500, {"code": "Internal", "message": "internal error"})
        try:
            body = base64.b64encode(result.body).decode("ascii")
            out = {
                "status": int(result.status), "body_b64": body,
                "truncated": bool(result.truncated),
                "pinned_ip": str(result.pinned_ip), "host": str(result.host),
                "origin": str(result.origin), "method": str(result.method),
                "untrusted": bool(getattr(result, "untrusted", True)),
            }
        except Exception:  # noqa: BLE001
            return self._json(500, {"code": "Internal", "message": "internal error"})
        return self._json(200, out)


def serve_babu_uds(service: Any, path: str = DEFAULT_SOCKET, *,
                   mode: int = 0o660, gid: int | None = None,
                   dry_run: Any = None, handler_timeout: float = 5.0):
    """UDS-сервер Babu; lifecycle Idu: flock -> prepare -> bind -> serve.

    Каждый сервер получает собственный подкласс handler с service в атрибуте
    экземпляра (без общего глобального состояния между экземплярами).
    """
    class _Handler(BabuHTTPHandler):
        timeout = handler_timeout

    _Handler.service = service
    lock_fd = os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    server = None
    keep = dry_run is not None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        prepare_uds(path, gid=gid, mode=mode)
        server = UnixHTTPServer(path, _Handler, mode=mode, gid=gid)
        if keep:
            return server
        server.serve_forever()
        return server
    finally:
        if server is not None and not keep:
            server.server_close()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
