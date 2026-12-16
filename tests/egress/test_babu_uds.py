"""#330: UDS HTTP Babu (health и /v1/fetch)."""

from __future__ import annotations

import base64
import json
import os
import socket
import stat
import threading
from dataclasses import dataclass


from egress.babu_uds import BabuHTTPHandler, serve_babu_uds


@dataclass
class FakeResult:
    status: int = 200
    body: bytes = b"ok"
    truncated: bool = False
    pinned_ip: str = "93.184.216.34"
    host: str = "example.com"
    origin: str = "https://example.com"
    method: str = "GET"
    untrusted: bool = True


class FakeError(Exception):
    def __init__(self, code: str, http_status: int, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.http_status = http_status
        self.detail = detail


class FakeService:
    def __init__(self, result=None, error=None, ready=True):
        self.result = result or FakeResult()
        self.error = error
        self.ready_value = ready
        self.calls = []

    def ready(self):
        return self.ready_value

    def handle(self, epishu_id, url, method, qatum):
        self.calls.append((epishu_id, url, method, qatum))
        if self.error is not None:
            raise self.error
        return self.result


def _start(tmp_path, service):
    path = str(tmp_path / "babu.sock")
    server = serve_babu_uds(service, path, mode=0o660, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, path


def _request(path: str, method: str, target: str, body: bytes | None = None):
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(10)
    client.connect(path)
    headers = [f"{method} {target} HTTP/1.0", "Host: localhost", "Connection: close"]
    if body is not None:
        headers.append("Content-Type: application/json")
        headers.append(f"Content-Length: {len(body)}")
    raw = ("\r\n".join(headers) + "\r\n\r\n").encode() + (body or b"")
    client.sendall(raw)
    chunks = []
    while True:
        data = client.recv(4096)
        if not data:
            break
        chunks.append(data)
    client.close()
    raw_response = b"".join(chunks)
    head, _, body_raw = raw_response.partition(b"\r\n\r\n")
    status = int(head.split(b" ")[1])
    return status, json.loads(body_raw or b"{}")


def test_health_and_unknown_path(tmp_path):
    server, thread, path = _start(tmp_path, FakeService())
    try:
        status, payload = _request(path, "GET", "/healthz")
        assert status == 200 and payload["service"] == "babu" and payload["status"] == "ok"
        status, payload = _request(path, "GET", "/readyz")
        assert status == 200 and payload["service"] == "babu" and payload["status"] == "ready"
        status, payload = _request(path, "GET", "/unknown")
        assert status == 404 and payload["code"] == "NotFound"
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_roundtrip_passes_fields_and_encodes_body(tmp_path):
    svc = FakeService()
    server, thread, path = _start(tmp_path, svc)
    try:
        body = json.dumps({"epishu_id": "awilu-1", "url": "https://example.com/a",
                           "method": "GET", "qatum": "tok"}).encode()
        status, payload = _request(path, "POST", "/v1/fetch", body)
        assert status == 200
        assert base64.b64decode(payload["body_b64"]) == b"ok"
        assert payload["pinned_ip"] == "93.184.216.34"
        assert payload["untrusted"] is True
        assert svc.calls == [("awilu-1", "https://example.com/a", "GET", "tok")]
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_error_mapping_and_bad_requests(tmp_path):
    svc = FakeService(error=FakeError("qatum_denied", 403, "bad token"))
    server, thread, path = _start(tmp_path, svc)
    try:
        body = json.dumps({"epishu_id": "awilu-1", "url": "https://example.com/",
                           "qatum": "bad"}).encode()
        status, payload = _request(path, "POST", "/v1/fetch", body)
        assert status == 403 and payload["code"] == "qatum_denied"
        assert payload["message"] == "bad token"

        status, payload = _request(path, "POST", "/v1/fetch", b"{bad")
        assert status == 400 and payload["code"] == "bad_request"
        missing = json.dumps({"epishu_id": "awilu-1", "url": "https://example.com/"}).encode()
        status, payload = _request(path, "POST", "/v1/fetch", missing)
        assert status == 400 and payload["code"] == "bad_request"
        status, payload = _request(path, "POST", "/v1/nope", b"{}")
        assert status == 404 and payload["code"] == "NotFound"
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_body_too_large(tmp_path):
    server, thread, path = _start(tmp_path, FakeService())
    try:
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        client.connect(path)
        client.sendall(b"POST /v1/fetch HTTP/1.0\r\nHost: localhost\r\n"
                       b"Content-Length: 70000\r\n\r\n")
        data = client.recv(4096)
        client.close()
        assert b" 413 " in data.split(b"\r\n")[0]
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_socket_mode(tmp_path):
    server, thread, path = _start(tmp_path, FakeService())
    try:
        assert stat.S_ISSOCK(os.lstat(path).st_mode)
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o660
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_readyz_reports_not_ready(tmp_path):
    server, thread, path = _start(tmp_path, FakeService(ready=False))
    try:
        status, payload = _request(path, "GET", "/healthz")
        assert status == 200
        status, payload = _request(path, "GET", "/readyz")
        assert status == 503 and payload["status"] == "not_ready"
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_two_servers_keep_own_service(tmp_path):
    s1 = FakeService(result=FakeResult(body=b"one"))
    s2 = FakeService(result=FakeResult(body=b"two"))
    server1, t1, path1 = _start(tmp_path / "a", s1) if (tmp_path / "a").mkdir() is None else (None, None, None)
    (tmp_path / "b").mkdir()
    server2, t2, path2 = _start(tmp_path / "b", s2)
    try:
        body = json.dumps({"epishu_id": "awilu-1", "url": "https://example.com/a",
                           "qatum": "tok"}).encode()
        st1, p1 = _request(path1, "POST", "/v1/fetch", body)
        st2, p2 = _request(path2, "POST", "/v1/fetch", body)
        assert st1 == 200 and base64.b64decode(p1["body_b64"]) == b"one"
        assert st2 == 200 and base64.b64decode(p2["body_b64"]) == b"two"
        assert s1.calls and s2.calls
    finally:
        server1.shutdown(); server1.server_close(); t1.join(5)
        server2.shutdown(); server2.server_close(); t2.join(5)


def test_malformed_content_length_and_incomplete_body(tmp_path):
    server, thread, path = _start(tmp_path, FakeService())
    try:
        # нечисловой Content-Length → 400
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); c.settimeout(10)
        c.connect(path)
        c.sendall(b"POST /v1/fetch HTTP/1.0\r\nHost: localhost\r\n"
                  b"Content-Length: abc\r\n\r\n")
        data = c.recv(4096); c.close()
        assert b" 400 " in data.split(b"\r\n")[0]
        # короткое тело (EOF раньше Content-Length) → 400
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); c.settimeout(10)
        c.connect(path)
        c.sendall(b"POST /v1/fetch HTTP/1.0\r\nHost: localhost\r\n"
                  b"Content-Length: 50\r\n\r\n{")
        c.shutdown(socket.SHUT_WR)
        data = c.recv(4096); c.close()
        assert b" 400 " in data.split(b"\r\n")[0]
    finally:
        server.shutdown(); server.server_close(); thread.join(5)


def test_hanging_body_times_out(tmp_path):
    (tmp_path / "c").mkdir()
    server, thread, path = _start(tmp_path / "c", FakeService())
    # handler_timeout в _start — 5s; поднимем отдельный сервер с коротким таймаутом
    server.shutdown(); server.server_close(); thread.join(5)
    path2 = str(tmp_path / "c" / "fast.sock")
    srv2 = serve_babu_uds(FakeService(), path2, dry_run=True, handler_timeout=0.2)
    th2 = threading.Thread(target=srv2.serve_forever, daemon=True); th2.start()
    try:
        c = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); c.settimeout(5)
        c.connect(path2)
        c.sendall(b"POST /v1/fetch HTTP/1.0\r\nHost: localhost\r\n"
                  b"Content-Length: 20\r\n\r\n")
        data = c.recv(4096); c.close()
        assert b" 400 " in data.split(b"\r\n")[0] or b" 500 " in data.split(b"\r\n")[0]
    finally:
        srv2.shutdown(); srv2.server_close(); th2.join(5)


def test_concurrent_uds_requests(tmp_path):
    import time as _time
    class SlowService(FakeService):
        def __init__(self):
            super().__init__()
            self.lock = threading.Lock()
            self.active = 0
            self.peak = 0
        def handle(self, epishu_id, url, method, qatum):
            with self.lock:
                self.active += 1
                self.peak = max(self.peak, self.active)
            _time.sleep(0.05)
            with self.lock:
                self.active -= 1
            return FakeResult()
    svc = SlowService()
    (tmp_path / "d").mkdir()
    server, thread, path = _start(tmp_path / "d", svc)
    results = []
    try:
        def worker():
            body = json.dumps({"epishu_id": "awilu-1", "url": "https://example.com/a",
                               "qatum": "tok"}).encode()
            st, p = _request(path, "POST", "/v1/fetch", body)
            results.append((st, p.get("status")))
        threads = [threading.Thread(target=worker) for _ in range(3)]
        for t in threads: t.start()
        for t in threads: t.join(20)
        assert len(results) == 3 and all(st == 200 and s == 200 for st, s in results)
        assert svc.peak >= 2, f"requests were not concurrent (peak={svc.peak})"
    finally:
        server.shutdown(); server.server_close(); thread.join(5)



def test_stale_socket_refused_and_relaunch_after_explicit_cleanup(tmp_path):
    """Политика Idu: stale-сокет не удаляется кодом — отказ; очистка владельцем (rm)."""
    (tmp_path / "e").mkdir()
    path = str(tmp_path / "e" / "babu.sock")
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(path)
    stale.close()
    import pytest as _pytest
    with _pytest.raises(SystemExit) as ei:
        serve_babu_uds(FakeService(), path, dry_run=True)
    assert "stale socket" in str(ei.value)
    os.unlink(path)  # очистка владельцем запуска (ExecStartPre=-rm -f)
    server = serve_babu_uds(FakeService(), path, dry_run=True)
    th = threading.Thread(target=server.serve_forever, daemon=True); th.start()
    try:
        st, payload = _request(path, "GET", "/healthz")
        assert st == 200 and payload["service"] == "babu"
    finally:
        server.shutdown(); server.server_close(); th.join(5)



def test_live_socket_refused(tmp_path):
    import pytest as _pytest
    (tmp_path / "f").mkdir()
    path = str(tmp_path / "f" / "babu.sock")
    server = serve_babu_uds(FakeService(), path, dry_run=True)
    th = threading.Thread(target=server.serve_forever, daemon=True); th.start()
    try:
        with _pytest.raises(SystemExit) as ei:
            serve_babu_uds(FakeService(), path, dry_run=True)
        assert "live process" in str(ei.value)
    finally:
        server.shutdown(); server.server_close(); th.join(5)


def test_flock_serializes_second_server(tmp_path):
    import fcntl as _fcntl
    import time as _time
    (tmp_path / "g").mkdir()
    path = str(tmp_path / "g" / "babu.sock")
    lock_fd = os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    _fcntl.flock(lock_fd, _fcntl.LOCK_EX)
    outcome = []

    def attempt():
        try:
            srv = serve_babu_uds(FakeService(), path, dry_run=True)
            outcome.append(("started", srv))
        except BaseException as exc:  # noqa: BLE001
            outcome.append(("error", exc))

    t = threading.Thread(target=attempt, daemon=True)
    t.start()
    _time.sleep(0.4)
    assert t.is_alive() and outcome == [], "второй экземпляр обязан ждать flock"
    _fcntl.flock(lock_fd, _fcntl.LOCK_UN)
    os.close(lock_fd)
    t.join(5)
    assert outcome and outcome[0][0] == "started", outcome
    srv = outcome[0][1]
    srv.server_close()
