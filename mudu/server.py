"""HTTP-обёртка Mudu: `POST /v1/turn`, `GET /healthz`, `GET /metrics`.

Слушает loopback: awilu ходит на `127.0.0.1:<port>`; наружу не выставляется.
"""

from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .client import IduError
from .gateway import Mudu

MAX_BODY = 8 * 1024 * 1024


class Handler(BaseHTTPRequestHandler):
    mudu: Mudu | None = None

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            return self._json(200, {"status": "ok", "models": len(self.mudu.config.models) if self.mudu else 0})
        if self.path == "/v1/catalog":
            if self.mudu is None:
                return self._json(503, {"code": "Unavailable", "message": "mudu not bound"})
            try:
                return self._json(200, self.mudu.client.catalog())
            except IduError as exc:
                return self._json(502, {"code": exc.code, "message": exc.message})
        return self._json(404, {"code": "NotFound", "message": "unknown path"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/turn":
            return self._json(404, {"code": "NotFound", "message": "unknown path"})
        if self.mudu is None:
            return self._json(503, {"code": "Unavailable", "message": "mudu not bound"})
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"code": "TooLarge", "message": "body size"})
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return self._json(400, {"code": "BadRequest", "message": "invalid JSON"})
        status, body = self.mudu.turn(payload)
        return self._json(status, body)


def serve(
    mudu: Mudu,
    *,
    host: str = "127.0.0.1",
    port: int = 0,
    dry_run: bool = False,
) -> ThreadingHTTPServer:
    handler = type("BoundHandler", (Handler,), {"mudu": mudu})
    server = ThreadingHTTPServer((host, port), handler)
    if dry_run:
        return server
    server.serve_forever()
    return server
