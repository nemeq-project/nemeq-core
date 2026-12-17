"""Локальный CONNECT-прокси browserd: каждая сеть браузера идёт через guard.

Браузер запускается с ``--proxy-server=http://127.0.0.1:<port>`` (или
Playwright ``proxy={"server": ...}``), поэтому прямого доступа в сеть у него
нет. На каждый ``CONNECT host:443`` прокси:

1. берёт контекст запроса (epishu_id/request_id);
2. вызывает ``DestinationGuard.check_origin`` — policy, DNS после резолва,
   pinned IP и запись в единый egress-журнал;
3. соединяется ТОЛЬКО с проверенным IP (connector получает IP, не имя) и
   туннелирует байты без расшифровки TLS.

Отказ на любом этапе — ``403``/``502`` и никакого соединения с целью.
"""

from __future__ import annotations

import select
import socket
import socketserver
import threading

from .errors import BrowserError

MAX_HEADER_BYTES = 16 * 1024
CONNECT_TIMEOUT_S = 10.0


def _default_connector(ip: str, port: int, timeout: float) -> socket.socket:
    return socket.create_connection((ip, port), timeout=timeout)


def _send_status(sock: socket.socket, status: int, code: str) -> None:
    reason = {200: "Connection Established", 400: "Bad Request",
              403: "Forbidden", 405: "Method Not Allowed",
              502: "Bad Gateway"}.get(status, "Forbidden")
    safe = "".join(c for c in code if c.isalnum() or c in "_.:-")[:128]
    if status == 200:
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"X-Nemeq-Browser-Error: {safe}\r\n"
            "\r\n"
        )
    else:
        head = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"X-Nemeq-Browser-Error: {safe}\r\n"
            "Content-Length: 0\r\n"
            "Connection: close\r\n\r\n"
        )
    try:
        sock.sendall(head.encode("ascii"))
    except OSError:
        pass


def _parse_authority(target: str) -> tuple[str, int]:
    if target.startswith("["):
        end = target.find("]")
        if end < 0 or end + 1 >= len(target) or target[end + 1] != ":":
            raise BrowserError("bad_url", "malformed CONNECT authority")
        host, port_s = target[1:end], target[end + 2:]
    elif ":" in target:
        host, port_s = target.rsplit(":", 1)
    else:
        host, port_s = target, "443"
    if not host or not port_s.isdigit():
        raise BrowserError("bad_url", "malformed CONNECT authority")
    port = int(port_s)
    if not 1 <= port <= 65535:
        raise BrowserError("bad_port", "port out of range")
    return host, port


def _relay(a: socket.socket, b: socket.socket) -> None:
    sockets = [a, b]
    try:
        while True:
            readable, _, _ = select.select(sockets, [], [], 5.0)
            for source in readable:
                data = source.recv(65536)
                if not data:
                    return
                target = b if source is a else a
                target.sendall(data)
    except OSError:
        return


class _ProxyServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, addr, handler, *, guard, connector=None,
                 context: tuple[str, str] | None = None) -> None:
        super().__init__(addr, handler)
        self.guard = guard
        self.connector = connector or _default_connector
        self._ctx = context
        self._ctx_lock = threading.Lock()

    def set_context(self, epishu_id: str, request_id: str) -> None:
        with self._ctx_lock:
            self._ctx = (epishu_id, request_id)

    def context(self) -> tuple[str, str] | None:
        with self._ctx_lock:
            return self._ctx


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        client: socket.socket = self.request
        try:
            client.settimeout(CONNECT_TIMEOUT_S)
        except OSError:
            return
        buf = b""
        try:
            while b"\r\n\r\n" not in buf:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf += chunk
                if len(buf) > MAX_HEADER_BYTES:
                    _send_status(client, 400, "header_too_large")
                    return
            head, rest = buf.split(b"\r\n\r\n", 1)
            first = head.split(b"\r\n", 1)[0].decode("ascii", "replace")
            parts = first.split(" ", 2)
            if len(parts) != 3 or parts[0] != "CONNECT":
                _send_status(client, 405, "connect_only")
                return
            try:
                host, port = _parse_authority(parts[1])
            except BrowserError as exc:
                _send_status(client, 400, exc.code)
                return
            ctx = self.server.context()  # type: ignore[attr-defined]
            if ctx is None:
                _send_status(client, 403, "no_context")
                return
            epishu_id, request_id = ctx
            try:
                destination = self.server.guard.check_origin(  # type: ignore[attr-defined]
                    epishu_id, request_id, host, port=port,
                )
            except BrowserError as exc:
                status = 502 if exc.code in ("dns_failed", "dns_empty",
                                             "dns_timeout") else 403
                _send_status(client, status, exc.code)
                return
            try:
                upstream = self.server.connector(  # type: ignore[attr-defined]
                    destination.ip, port, CONNECT_TIMEOUT_S,
                )
            except OSError:
                _send_status(client, 502, "connect_failed")
                return
            try:
                _send_status(client, 200, "ok")
                if rest:
                    upstream.sendall(rest)
                _relay(client, upstream)
            finally:
                try:
                    upstream.close()
                except OSError:
                    pass
        finally:
            try:
                client.close()
            except OSError:
                pass


class BrowserProxy:
    """TCP CONNECT-прокси на 127.0.0.1; один экземпляр на browser-сессию."""

    def __init__(
        self,
        guard,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        connector=None,
        context: tuple[str, str] | None = None,
    ) -> None:
        self.guard = guard
        self.connector = connector or _default_connector
        self._server = _ProxyServer(
            (host, port), _Handler, guard=guard, connector=self.connector,
            context=context,
        )
        self.host = host
        self.port = int(self._server.server_address[1])
        self._thread: threading.Thread | None = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}"

    def set_context(self, epishu_id: str, request_id: str) -> None:
        self._server.set_context(epishu_id, request_id)

    def start(self) -> "BrowserProxy":
        if self._thread is None:
            self._thread = threading.Thread(target=self._server.serve_forever,
                                            kwargs={"poll_interval": 0.05},
                                            daemon=True)
            self._thread.start()
        return self

    def stop(self) -> None:
        if self._thread is not None:
            try:
                self._server.shutdown()
            finally:
                self._server.server_close()
                self._thread.join(timeout=5)
                self._thread = None


__all__ = ["BrowserProxy", "MAX_HEADER_BYTES"]
