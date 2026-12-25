"""UDS HTTP-адаптер админ-API Subur Babu (G16-R6).

Principal (actor) определяется ядром через peer credentials Unix-сокета
(SO_PEERCRED): uid процесса-клиента → имя пользователя в passwd → роль из
roles.json.  Поле ``actor`` в теле запроса запрещено (400): подделать
личность через API нельзя.  In-process ``AdminAPI.call`` остаётся только для
доверенного кода внутри процесса (не является внешней границей).
"""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import socket
import struct
from http.server import BaseHTTPRequestHandler
from typing import Any

from idu.server import UnixHTTPServer, prepare_uds

MAX_BODY = 65536
DEFAULT_SOCKET = "/run/babu/admin.sock"
_SO_PEERCRED = getattr(socket, "SO_PEERCRED", 17)


def peer_uid(conn: Any) -> int:
    raw = conn.getsockopt(socket.SOL_SOCKET, _SO_PEERCRED, struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", raw)
    return int(uid)


def peer_actor(conn: Any) -> str | None:
    """OS user name for the connecting peer (from kernel credentials)."""
    try:
        return pwd.getpwuid(peer_uid(conn)).pw_name
    except (OSError, KeyError):
        return None


class AdminHTTPHandler(BaseHTTPRequestHandler):
    timeout = 5.0

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # журнал — audit-файлы, не stderr

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.path == "/healthz":
            return self._json(200, {"status": "ok", "service": "babu-admin"})
        return self._json(404, {"ok": False, "code": "not_found",
                                "http_status": 404, "message": "unknown path"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/admin/call":
            return self._json(404, {"ok": False, "code": "not_found",
                                    "http_status": 404, "message": "unknown path"})
        api = getattr(self, "api", None)
        if api is None:
            return self._json(503, {"ok": False, "code": "unavailable",
                                    "http_status": 503, "message": "api not bound"})
        actor = peer_actor(self.connection)
        if not actor:
            return self._json(403, {"ok": False, "code": "unauthenticated_peer",
                                    "http_status": 403,
                                    "message": "peer credentials unavailable"})
        raw_len = self.headers.get("Content-Length", "")
        try:
            length = int(raw_len) if raw_len else 0
        except (TypeError, ValueError):
            return self._json(400, {"ok": False, "code": "bad_request",
                                    "http_status": 400, "message": "bad Content-Length"})
        if length <= 0 or length > MAX_BODY:
            return self._json(400, {"ok": False, "code": "bad_request",
                                    "http_status": 400, "message": "body required"})
        try:
            raw = self.rfile.read(length)
            payload = json.loads(raw)
        except (OSError, ValueError):
            return self._json(400, {"ok": False, "code": "bad_request",
                                    "http_status": 400, "message": "invalid JSON"})
        if not isinstance(payload, dict) or not isinstance(payload.get("action"), str):
            return self._json(400, {"ok": False, "code": "bad_request",
                                    "http_status": 400, "message": "action required"})
        if "actor" in payload:
            return self._json(400, {"ok": False, "code": "actor_not_accepted",
                                    "http_status": 400,
                                    "message": "actor is derived from peer credentials"})
        params = payload.get("params") or {}
        if not isinstance(params, dict):
            return self._json(400, {"ok": False, "code": "bad_request",
                                    "http_status": 400, "message": "params must be an object"})
        out = api.call(actor, payload["action"], **params)
        status = 200 if out.get("ok") else int(out.get("http_status", 400))
        return self._json(status, out)


def serve_admin_uds(api: Any, path: str = DEFAULT_SOCKET, *, mode: int = 0o660,
                    gid: int | None = None, dry_run: Any = None,
                    handler_timeout: float = 5.0):
    """UDS-сервер админ-API; lifecycle как у Idu/Babu: flock -> prepare -> bind -> serve."""
    class _Handler(AdminHTTPHandler):
        timeout = handler_timeout

    _Handler.api = api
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


def uds_call(path: str, action: str, params: dict | None = None,
             timeout: float = 5.0) -> dict[str, Any]:
    """Client call to the admin UDS API (principal comes from peer credentials)."""
    body = json.dumps({"action": action, "params": params or {}},
                      ensure_ascii=False).encode("utf-8")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(path)
        head = (
            "POST /v1/admin/call HTTP/1.0\r\n"
            "Host: localhost\r\nConnection: close\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii")
        sock.sendall(head + body)
        chunks: list[bytes] = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    except OSError as exc:
        return {"ok": False, "code": "uds_unavailable", "http_status": 503,
                "message": str(exc)}
    finally:
        sock.close()
    raw = b"".join(chunks)
    _head, _, payload = raw.partition(b"\r\n\r\n")
    try:
        return json.loads(payload.decode("utf-8") or "{}")
    except ValueError:
        return {"ok": False, "code": "bad_response", "http_status": 502,
                "message": raw[:200].decode("utf-8", "replace")}
