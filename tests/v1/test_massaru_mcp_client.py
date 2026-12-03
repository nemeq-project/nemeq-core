"""T3.1b2: MCP data client matches harness handler canon."""

from __future__ import annotations

import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler
from pathlib import Path

import pytest

from massaru.mcp_client import (
    MCP_HEADER, McpDataClient, McpError, StaleRevisionError, watch_or_relist,
)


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
        data = json.dumps({"result": response} if getattr(self.server, "wrap", True) else response).encode()
        framed = MCP_HEADER + len(data).to_bytes(4, "big") + data
        if self.server.trailing:
            framed += b"junk"
        self.send_response(status)
        self.send_header("Content-Type", "application/nemeq-mcp")
        self.send_header("Content-Length", str(len(framed)))
        self.end_headers()
        self.wfile.write(framed)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _serve(path: Path, responses=None, statuses=None, trailing=False, wrap=True):
    if path.exists():
        path.unlink()
    srv = _Server(str(path), _Handler)
    srv.responses = responses or {}
    srv.statuses = statuses or {}
    srv.trailing = trailing
    srv.calls = 0
    srv.wrap = wrap
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_watch_uses_revision_count_and_returns_changes(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"epishu.watch": {"changes": [{"name": "a"}], "revision": 7}})
    try:
        changes, rev = McpDataClient(str(path)).watch(revision=5, count=10)
    finally:
        srv.shutdown(); srv.server_close()
    assert changes == [{"name": "a"}] and rev == 7
    assert srv.seen["params"] == {"revision": 5, "count": 10, "actor": "massaru"}


def test_410_uses_list_snapshot_and_resumes_at_revision(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(
        path,
        responses={
            "epishu.watch": {"changes": [], "revision": 1},
            "epishu.list": {"items": [{"name": "a"}, {"name": "b"}], "revision": 7},
        },
        statuses={"epishu.watch": 410},
    )
    try:
        client = McpDataClient(str(path))
        with pytest.raises(StaleRevisionError):
            client.watch(revision=2)
        items, cursor, relisted = watch_or_relist(client, revision=2)
        assert relisted and cursor == 7 and [i["name"] for i in items] == ["a", "b"]
        srv.statuses["epishu.watch"] = 200
        client.watch(revision=cursor)
        assert srv.seen["params"]["revision"] == 7
    finally:
        srv.shutdown(); srv.server_close()


def test_claim_generation_cache_and_invalid(tmp_path):
    path = tmp_path / "mcp.sock"
    obj = {"spec": {"ziRef": "z"}, "status": {"phase": "Ready"}, "resourceVersion": "5-x"}
    srv = _serve(path, {"epishu.claim": obj})
    try:
        client = McpDataClient(str(path))
        assert client.claim("golem", generation=2) == obj
        assert client.claim("golem", generation=2) == obj
        assert srv.calls == 1
        assert srv.seen["params"] == {
            "epishu": "golem", "generation": 2, "actor": "massaru",
        }
    finally:
        srv.shutdown(); srv.server_close()

    srv = _serve(path, {"epishu.claim": {}}, statuses={"epishu.claim": 409})
    try:
        with pytest.raises(McpError):
            McpDataClient(str(path)).claim("other", generation=999)
    finally:
        srv.shutdown(); srv.server_close()


def test_set_observed_contract_and_extra_frame_bytes(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"epishu.set_observed": {"phase": "Ready"}})
    try:
        client = McpDataClient(str(path))
        client.set_observed("golem", phase="Ready", observed_generation=3,
                            epoch=1, resource_version=9)
    finally:
        srv.shutdown(); srv.server_close()
    assert srv.seen["params"] == {
        "epishu": "golem", "phase": "Ready", "observed_generation": 3,
        "epoch": 1, "resourceVersion": 9, "actor": "massaru",
    }

    srv = _serve(path, {"epishu.list": {"items": [], "revision": 1}}, trailing=True)
    try:
        with pytest.raises(McpError, match="trailing"):
            McpDataClient(str(path)).list()
    finally:
        srv.shutdown(); srv.server_close()


def test_missing_result_envelope_is_protocol_error(tmp_path):
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"epishu.list": {"items": [], "revision": 1}}, wrap=False)
    try:
        with pytest.raises(McpError, match="result"):
            McpDataClient(str(path)).list()
    finally:
        srv.shutdown(); srv.server_close()
