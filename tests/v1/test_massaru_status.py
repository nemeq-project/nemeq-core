"""massaru status: /healthz и /metrics."""

from __future__ import annotations

import json
import urllib.request

from massaru.status import StatusState, render_metrics, start_status_server


def test_health_and_metrics(tmp_path):
    state = StatusState()
    state.ok(processed=2, cursor=7)
    server = start_status_server(0, state)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    try:
        with urllib.request.urlopen(base + "/healthz", timeout=5) as resp:
            body = json.loads(resp.read())
        assert resp.status == 200 and body["status"] == "ok" and body["cursor"] == 7
        with urllib.request.urlopen(base + "/metrics", timeout=5) as resp:
            text = resp.read().decode()
        assert "nq_massaru_loops_total 1" in text
        assert "nq_massaru_processed_total 2" in text
        assert "nq_massaru_cursor 7" in text
    finally:
        server.shutdown(); server.server_close()


def test_errors_counter_in_render():
    state = StatusState()
    state.error()
    text = render_metrics(state.snapshot())
    assert "nq_massaru_errors_total 1" in text


def test_serve_loop_exposes_status(monkeypatch, tmp_path):
    """serve_loop поднимает /healthz,/metrics по NEMEQ_MASSARU_STATUS_PORT."""
    import threading
    import time
    import urllib.request
    from massaru import serve as serve_mod

    class FakeClient:
        def __init__(self, *_a, **_kw):
            pass

        def watch(self, revision=0, count=100):
            return {"changes": [], "revision": revision}

        def list(self):
            return {"items": [], "revision": 0}

        def claim(self, epishu, generation):
            raise AssertionError("no items expected")

        def set_observed(self, *a, **kw):
            return {}

    monkeypatch.setattr(serve_mod, "McpDataClient", FakeClient)
    import socket as _socket
    probe = _socket.socket(); probe.bind(("127.0.0.1", 0)); port = probe.getsockname()[1]; probe.close()
    monkeypatch.setenv("NEMEQ_MASSARU_STATUS_PORT", str(port))
    stop = threading.Event()
    t = threading.Thread(target=serve_mod.serve_loop,
                         kwargs=dict(state_root=tmp_path, interval=0.1, stop=stop, mcp_sock="fake.sock"),
                         daemon=True)
    t.start()
    try:
        base = f"http://127.0.0.1:{port}"
        for _ in range(50):
            try:
                with urllib.request.urlopen(base + "/healthz", timeout=2) as resp:
                    body = json.loads(resp.read())
                break
            except OSError:
                time.sleep(0.05)
        assert body["status"] == "ok"
        with urllib.request.urlopen(base + "/metrics", timeout=2) as resp:
            text = resp.read().decode()
        assert "nq_massaru_up 1" in text
    finally:
        stop.set()
        t.join(timeout=5)
