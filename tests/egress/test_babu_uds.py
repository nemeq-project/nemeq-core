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
    def __init__(self, result=None, error=None):
        self.result = result or FakeResult()
        self.error = error
        self.calls = []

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
        for route in ("/healthz", "/readyz"):
            status, payload = _request(path, "GET", route)
            assert status == 200 and payload["service"] == "babu"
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
        assert base64.b64decode(payload["body"]) == b"ok"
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
