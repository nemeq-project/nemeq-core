"""G22-R2: CONNECT-прокси browserd — реальные сокеты, без внешней сети."""

from __future__ import annotations

import socket
import socketserver
import threading

import pytest

from browserd.errors import BrowserError
from browserd.guard import DestinationGuard
from browserd.proxy import BrowserProxy
from egress.ledger import EgressLedger
from egress.policy import Decision


class _Policy:
    def __init__(self, allowed=("https://example.com",)):
        self.allowed = set(allowed)

    def authorize(self, epishu_id, origin, method):
        if origin in self.allowed and method == "GET":
            return Decision(True, "allowed", "web:example.com", 3)
        return Decision(False, "not_allowed", version=3)

    def assigned_group(self, epishu_id):
        return "web"


class _EchoHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            while True:
                data = self.request.recv(65536)
                if not data:
                    return
                self.request.sendall(data)
        except OSError:
            return


class _EchoServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


@pytest.fixture()
def echo():
    server = _EchoServer(("127.0.0.1", 0), _EchoHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


def _read_head(sock: socket.socket) -> str:
    data = b""
    while b"\r\n\r\n" not in data:
        chunk = sock.recv(4096)
        if not chunk:
            break
        data += chunk
    return data.decode("ascii", "replace")


def _connect(proxy_port: int, target: str):
    sock = socket.create_connection(("127.0.0.1", proxy_port), timeout=3)
    sock.settimeout(3)
    sock.sendall(f"CONNECT {target} HTTP/1.1\r\nHost: {target}\r\n\r\n".encode())
    return sock, _read_head(sock)


def _make_proxy(tmp_path, *, dns, echo_port, allowed=("https://example.com",),
                context=("ep-1", "r1")):
    ledger_path = tmp_path / "egress.jsonl"
    guard = DestinationGuard(
        _Policy(allowed), EgressLedger(ledger_path, clock=lambda: 100.0),
        dns=dns, dns_timeout_s=None,
    )
    calls = []

    def connector(ip, port, timeout):
        calls.append((ip, port))
        return socket.create_connection(("127.0.0.1", echo_port), timeout=timeout)

    proxy = BrowserProxy(guard, connector=connector, context=context).start()
    return proxy, calls, ledger_path


def test_allowed_connect_tunnels_to_pinned_ip(tmp_path, echo):
    proxy, calls, ledger_path = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "200 Connection Established" in head
        assert calls == [("93.184.216.34", 443)]
        sock.sendall(b"hello-through-proxy")
        assert sock.recv(1024) == b"hello-through-proxy"
        sock.close()
    finally:
        proxy.stop()
    rows = ledger_path.read_text().splitlines()
    assert any('"decision":"allow"' in row and '"method":"CONNECT"' in row
               for row in rows)


def test_forbidden_origin_returns_403_without_upstream(tmp_path, echo):
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "evil.example:443")
        assert "403 Forbidden" in head
        assert "X-Nemeq-Browser-Error: forbidden_origin" in head
        sock.close()
        assert calls == []
    finally:
        proxy.stop()


def test_private_dns_returns_403_ssrf(tmp_path, echo):
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: ["127.0.0.1"], echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "403 Forbidden" in head
        assert "ssrf_denied" in head
        sock.close()
        assert calls == []
    finally:
        proxy.stop()


def test_dns_rebinding_blocks_second_connection(tmp_path, echo):
    answers = iter([["93.184.216.34"], ["10.0.0.9"]])
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: next(answers), echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "200 Connection Established" in head
        sock.sendall(b"x")
        assert sock.recv(8) == b"x"
        sock.close()
        assert len(calls) == 1

        sock, head = _connect(proxy.port, "example.com:443")
        assert "403 Forbidden" in head
        assert "ssrf_denied" in head
        sock.close()
        assert len(calls) == 1
    finally:
        proxy.stop()


def test_dns_rebinding_aaaa_blocks_second_connection(tmp_path, echo):
    answers = iter([["93.184.216.34"], ["::1"]])
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: next(answers), echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "200 Connection Established" in head
        sock.close()
        sock, head = _connect(proxy.port, "example.com:443")
        assert "403 Forbidden" in head and "ssrf_denied" in head
        sock.close()
        assert len(calls) == 1
    finally:
        proxy.stop()


def test_non_connect_method_rejected(tmp_path, echo):
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
    )
    try:
        sock = socket.create_connection(("127.0.0.1", proxy.port), timeout=3)
        sock.sendall(b"GET http://example.com/ HTTP/1.1\r\nHost: example.com\r\n\r\n")
        head = _read_head(sock)
        assert "405 Method Not Allowed" in head and "connect_only" in head
        sock.close()
        assert calls == []
    finally:
        proxy.stop()


def test_non_443_port_rejected(tmp_path, echo):
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:8443")
        assert "403 Forbidden" in head and "bad_port" in head
        sock.close()
        assert calls == []
    finally:
        proxy.stop()


def test_missing_context_fails_closed(tmp_path, echo):
    proxy, calls, _ = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
        context=None,
    )
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "403 Forbidden" in head and "no_context" in head
        sock.close()
        assert calls == []
    finally:
        proxy.stop()


def test_set_context_per_request_is_used_by_guard(tmp_path, echo):
    proxy, calls, ledger_path = _make_proxy(
        tmp_path, dns=lambda host: ["93.184.216.34"], echo_port=echo,
    )
    try:
        proxy.set_context("ep-2", "req-2")
        sock, head = _connect(proxy.port, "example.com:443")
        assert "200 Connection Established" in head
        sock.close()
    finally:
        proxy.stop()
    assert '"epishu_id":"ep-2"' in ledger_path.read_text()
    assert '"request_id":"req-2"' in ledger_path.read_text()
    assert len(calls) == 1


def test_guard_receives_ip_not_hostname_from_connector(tmp_path, echo):
    seen = []

    def connector(ip, port, timeout):
        seen.append((ip, port))
        return socket.create_connection(("127.0.0.1", echo), timeout=timeout)

    guard = DestinationGuard(
        _Policy(), EgressLedger(tmp_path / "e.jsonl"),
        dns=lambda host: ["93.184.216.34"], dns_timeout_s=None,
    )
    proxy = BrowserProxy(guard, connector=connector,
                         context=("ep-1", "r1")).start()
    try:
        sock, head = _connect(proxy.port, "example.com:443")
        assert "200" in head
        sock.close()
    finally:
        proxy.stop()
    assert seen == [("93.184.216.34", 443)]
