"""MCP client contract against harness handlers."""

from __future__ import annotations

import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from massaru.mcp_client import MCP_HEADER, MCPClientError, McpDataClient


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        raw = self.rfile.read(n)
        body = json.loads(raw[8:8 + int.from_bytes(raw[4:8], "big")])
        method = body["method"]
        self.server.seen = {"method": method, "params": body["params"]}
        self.server.calls += 1
        response = self.server.responses.get(method, {})
        status = self.server.statuses.get(method, 200)
        data = json.dumps({"result": response}).encode()
        framed = MCP_HEADER + len(data).to_bytes(4, "big") + data
        self.send_response(status)
        self.send_header("Content-Type", "application/nemeq-mcp")
        self.send_header("Content-Length", str(len(framed)))
        self.end_headers()
        self.wfile.write(framed)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _serve(path: Path, responses=None, statuses=None):
    if path.exists():
        path.unlink()
    srv = _Server(str(path), _Handler)
    srv.responses = responses or {}
    srv.statuses = statuses or {}
    srv.calls = 0
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_watch_actor_revision_count(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"epishu.watch": {"changes": [{"name": "a"}], "revision": 7}})
    try:
        out = McpDataClient(str(path), actor="massaru").watch(revision=5, count=10)
    finally:
        srv.shutdown(); srv.server_close()
    assert out == {"changes": [{"name": "a"}], "revision": 7}
    assert srv.seen["params"] == {"actor": "massaru", "revision": 5, "count": 10}


def test_410_is_typed_and_list_snapshot(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, statuses={"epishu.watch": 410})
    try:
        with pytest.raises(MCPClientError) as exc:
            McpDataClient(str(path)).watch(revision=2)
        assert exc.value.status == 410
    finally:
        srv.shutdown(); srv.server_close()

    srv = _serve(path, {"epishu.list": {"items": [{"name": "a"}], "revision": 7}})
    try:
        assert McpDataClient(str(path)).list() == {"items": [{"name": "a"}], "revision": 7}
    finally:
        srv.shutdown(); srv.server_close()


def test_claim_and_set_observed_contract(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {
        "epishu.claim": {"spec": {"ziRef": "z"}, "status": {}, "resourceVersion": 3},
        "epishu.set_observed": {"status": {"phase": "Ready"}},
    })
    try:
        client = McpDataClient(str(path))
        assert client.claim("golem", 2)["resourceVersion"] == 3
        assert client.set_observed(
            "golem", "Ready", observed_generation=2, epoch=1, resourceVersion=3,
        )["status"]["phase"] == "Ready"
    finally:
        srv.shutdown(); srv.server_close()
    assert srv.seen["method"] == "epishu.set_observed"
    assert srv.seen["params"] == {
        "actor": "massaru", "epishu": "golem", "phase": "Ready",
        "observed_generation": 2, "epoch": 1, "resourceVersion": 3,
    }
