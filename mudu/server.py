"""HTTP-обёртка Mudu: `POST /v1/turn`, `GET /healthz`, `GET /metrics`.

Слушает loopback: awilu ходит на `127.0.0.1:<port>`; наружу не выставляется.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .client import IduError
from .gateway import Mudu

MAX_BODY = 8 * 1024 * 1024


class _Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._http: dict[tuple[str, str, int], int] = {}
        self._turns: dict[str, int] = {}

    def http(self, method: str, path: str, status: int) -> None:
        with self._lock:
            key = (method, path, status)
            self._http[key] = self._http.get(key, 0) + 1

    def turn(self, kind: str) -> None:
        with self._lock:
            self._turns[kind] = self._turns.get(kind, 0) + 1

    def render(self, models: int) -> str:
        with self._lock:
            http = dict(self._http)
            turns = dict(self._turns)
        lines = ["# TYPE nq_mudu_up gauge", "nq_mudu_up 1",
                 "# TYPE nq_mudu_models gauge", f"nq_mudu_models {models}"]
        for (method, path, status), value in sorted(http.items()):
            lines.append("# TYPE nq_mudu_http_requests_total counter")
            lines.append(f'nq_mudu_http_requests_total{{method="{method}",path="{path}",status="{status}"}} {value}')
        for kind, value in sorted(turns.items()):
            lines.append("# TYPE nq_mudu_turns_total counter")
            lines.append(f'nq_mudu_turns_total{{state="{kind}"}} {value}')
        return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    mudu: Mudu | None = None
    metrics = _Metrics()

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
        if self.path == "/metrics":
            body = self.metrics.render(len(self.mudu.config.models) if self.mudu else 0).encode()
            self.metrics.http("GET", "/metrics", 200)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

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
        self.metrics.http("POST", "/v1/turn", status)
        self.metrics.turn("ok" if 200 <= status < 300 else "error")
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
