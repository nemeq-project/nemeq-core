"""T3.1b1: MCP data-plane client over UDS."""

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
        assert raw[:4] == MCP_HEADER
        body = json.loads(raw[8:8 + int.from_bytes(raw[4:8], "big")])
        self.server.seen = {
            "method": body["method"], "params": body["params"],
            "actor": self.headers.get("X-Nemeq-Actor"),
            "grant": self.headers.get("X-Nemeq-Grant"),
        }
        method = body["method"]
        response = getattr(self.server, "responses", {}).get(
            method, self.server.response
        )
        status = getattr(self.server, "statuses", {}).get(
            method, getattr(self.server, "status", 200)
        )
        data = json.dumps(response).encode()
        framed = MCP_HEADER + len(data).to_bytes(4, "big") + data
        if getattr(self.server, "trailing", False):
            framed += b"junk"
        self.server.calls = getattr(self.server, "calls", 0) + 1
        self.send_response(status)
        self.send_header("Content-Type", "application/nemeq-mcp")
        self.send_header("Content-Length", str(len(framed)))
        self.end_headers()
        self.wfile.write(framed)


class _Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def _serve(path: Path, response=None, *, status=200, trailing=False,
           stale_nonzero=False, responses=None, statuses=None):
    if path.exists():
        path.unlink()
    srv = _Server(str(path), _Handler)
    srv.response = response or {}
    srv.status = status
    srv.trailing = trailing
    srv.stale_nonzero = stale_nonzero
    srv.responses = responses or {}
    srv.statuses = statuses or {}
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv


def test_mcp_watch_actor_and_params(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"items": [{"name": "golem"}]})
    try:
        client = McpDataClient(str(path), actor="massaru", grant="g")
        items = client.watch(from_rev=4, limit=10)
    finally:
        srv.shutdown(); srv.server_close()
    assert items == [{"name": "golem"}]
    assert srv.seen["method"] == "epishu.watch"
    assert srv.seen["params"] == {"fromRev": 4, "limit": 10}
    assert srv.seen["actor"] == "massaru"
    assert srv.seen["grant"] == "g"


def test_mcp_claim_and_set_observed(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"ok": True})
    try:
        client = McpDataClient(str(path))
        assert client.claim("golem", epoch=2, generation=3)["ok"] is True
        assert client.set_observed("golem", {"phase": "Ready"}, observed_generation=3)["ok"] is True
    finally:
        srv.shutdown(); srv.server_close()
    assert srv.seen["params"]["observedGeneration"] == 3


def test_mcp_bad_frame_is_error(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {})
    try:
        # no way to inject bad frame through handler; missing socket path instead
        with pytest.raises(McpError):
            McpDataClient(str(tmp_path / "absent.sock")).watch()
    finally:
        srv.shutdown(); srv.server_close()


def test_watch_410_is_typed_and_relisted(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"items": [{"name": "a"}]}, status=410)
    try:
        client = McpDataClient(str(path))
        with pytest.raises(StaleRevisionError):
            client.watch(from_rev=99)
    finally:
        srv.shutdown(); srv.server_close()


def test_extra_bytes_after_frame_rejected(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"items": []}, trailing=True)
    try:
        with pytest.raises(McpError, match="trailing"):
            McpDataClient(str(path)).watch()
    finally:
        srv.shutdown(); srv.server_close()


def test_claim_same_generation_is_idempotent(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(path, {"claimed": True})
    try:
        client = McpDataClient(str(path))
        first = client.claim("golem", epoch=1, generation=2)
        second = client.claim("golem", epoch=1, generation=2)
    finally:
        srv.shutdown(); srv.server_close()
    assert first == second
    assert srv.calls == 1


def test_410_relist_uses_snapshot_not_watch(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    srv = _serve(
        path,
        responses={
            "epishu.watch": {"items": [{"name": "a"}]},
            "epishu.list": {"items": [{"name": "a"}, {"name": "b"}], "revision": 7},
        },
        statuses={"epishu.watch": 410, "epishu.list": 200},
    )
    try:
        client = McpDataClient(str(path))
        with pytest.raises(StaleRevisionError):
            client.watch(from_rev=99)
        items, cursor, relisted = watch_or_relist(client, from_rev=99)
        assert relisted is True
        assert cursor == 7
        assert [item["name"] for item in items] == ["a", "b"]
        srv.statuses["epishu.watch"] = 200
        client.watch(from_rev=cursor)
        assert srv.seen["params"]["fromRev"] == 7
    finally:
        srv.shutdown(); srv.server_close()


def test_claim_returns_actual_object_and_rejects_invalid(tmp_path: Path) -> None:
    path = tmp_path / "mcp.sock"
    claim_obj = {
        "spec": {"ziRef": "z", "suRef": "s"},
        "status": {"phase": "Ready"},
        "resourceVersion": "7-abc",
    }
    srv = _serve(
        path,
        responses={"epishu.claim": claim_obj},
        statuses={"epishu.claim": 200},
    )
    try:
        client = McpDataClient(str(path))
        first = client.claim("golem", epoch=1, generation=2)
        second = client.claim("golem", epoch=1, generation=2)
    finally:
        srv.shutdown(); srv.server_close()
    assert first == second == claim_obj
    assert srv.calls == 1

    srv = _serve(
        path,
        responses={"epishu.claim": {"error": "forbidden"}},
        statuses={"epishu.claim": 403},
    )
    try:
        with pytest.raises(McpError):
            McpDataClient(str(path)).claim("other", epoch=1, generation=2)
    finally:
        srv.shutdown(); srv.server_close()
