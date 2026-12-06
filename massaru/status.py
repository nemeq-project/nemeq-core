"""Health/metrics для massaru serve (productize).

Loopback HTTP: `/healthz` и `/metrics` (Prometheus-текст), без внешних зависимостей.
Счётчики: циклы, обработанные объекты, ошибки, текущий cursor.
"""

from __future__ import annotations

import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any


class StatusState:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.loops = 0
        self.processed = 0
        self.errors = 0
        self.cursor = 0
        self.last_ok_ts = 0.0
        self.started_ts = time.time()

    def ok(self, processed: int, cursor: int) -> None:
        with self._lock:
            self.loops += 1
            self.processed += max(0, int(processed))
            self.cursor = int(cursor)
            self.last_ok_ts = time.time()

    def error(self) -> None:
        with self._lock:
            self.loops += 1
            self.errors += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "loops": self.loops,
                "processed": self.processed,
                "errors": self.errors,
                "cursor": self.cursor,
                "last_ok_ts": self.last_ok_ts,
                "uptime_s": round(time.time() - self.started_ts, 3),
            }


def render_metrics(snap: dict[str, Any]) -> str:
    lines = [
        "# TYPE nq_massaru_up gauge", "nq_massaru_up 1",
        "# TYPE nq_massaru_loops_total counter",
        f"nq_massaru_loops_total {snap['loops']}",
        "# TYPE nq_massaru_processed_total counter",
        f"nq_massaru_processed_total {snap['processed']}",
        "# TYPE nq_massaru_errors_total counter",
        f"nq_massaru_errors_total {snap['errors']}",
        "# TYPE nq_massaru_cursor gauge",
        f"nq_massaru_cursor {snap['cursor']}",
        "# TYPE nq_massaru_uptime_seconds gauge",
        f"nq_massaru_uptime_seconds {snap['uptime_s']}",
    ]
    return "\n".join(lines) + "\n"


class _Handler(BaseHTTPRequestHandler):
    state: StatusState | None = None

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass

    def _send(self, status: int, ctype: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        state = self.state or StatusState()
        snap = state.snapshot()
        if self.path == "/healthz":
            healthy = snap["errors"] == 0 or snap["last_ok_ts"] > 0
            code = 200 if healthy else 503
            body = __import__("json").dumps(
                {"status": "ok" if healthy else "degraded", **snap}, sort_keys=True
            ).encode()
            return self._send(code, "application/json", body)
        if self.path == "/metrics":
            return self._send(200, "text/plain; version=0.0.4", render_metrics(snap).encode())
        return self._send(404, "application/json", b'{"code":"NotFound"}')


def start_status_server(port: int, state: StatusState,
                        host: str = "127.0.0.1") -> ThreadingHTTPServer:
    _Handler.state = state
    server = ThreadingHTTPServer((host, port), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server
