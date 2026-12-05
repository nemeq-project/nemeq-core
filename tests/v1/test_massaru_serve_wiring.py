"""T3.1b2c: massaru serve wiring to controller/MCP."""

from __future__ import annotations

from pathlib import Path

from massaru.api_types import EpishuSpec
from massaru.awilu_package import load_package, materialize_package
from massaru.layout import epishu_dir
from massaru import serve
from massaru.controller import ControllerError


def _state(tmp_path: Path):
    src = tmp_path / "src"; src.mkdir(); (src / "p.md").write_text("x")
    manifest = {"schema_version": "1.0", "id": "golem", "prompt": "p.md",
                "tools": [], "limits": {"context": 10, "output": 10}}
    digest, _ = load_package(manifest, src)
    state = tmp_path / "state"
    dest = epishu_dir(state, "golem") / "materialized"
    materialize_package(manifest, src, dest, package_revision=1)
    spec = {"packageRef": "golem", "packageDigest": digest,
            "packageRevision": 1, "kind": "awilu", "readOnly": True}
    return state, spec


class FakeClient:
    def __init__(self):
        self.observed = []
        self.claimed = []
    def watch(self, revision=1, count=100):
        return {"changes": [{"id": "golem", "generation": 1}], "revision": 2}
    def list(self):
        return {"items": [], "revision": 2}
    def claim(self, epishu, generation, epoch=1):
        self.claimed.append((epishu, generation, epoch))
        return {"spec": self.spec, "status": {"epoch": 1}, "resourceVersion": 5}
    def set_observed(self, epishu, phase, **kwargs):
        self.observed.append((epishu, phase, kwargs))
        return {}


def test_serve_once_uses_controller(tmp_path, monkeypatch):
    state, spec = _state(tmp_path)
    fake = FakeClient(); fake.spec = spec
    monkeypatch.setattr(serve, "McpDataClient", lambda _sock: fake)
    assert serve.serve_loop(state, once=True, mcp_sock="/tmp/fake.sock") == 0
    assert fake.observed[0][1] == "Ready"
    assert fake.observed[0][2]["resourceVersion"] == 5
    assert fake.claimed == [("golem", 1, 1)]


def test_serve_without_mcp_is_snapshot(tmp_path, capsys):
    state, _ = _state(tmp_path)
    assert serve.serve_loop(state, once=True) == 0
    assert '"served": true' in capsys.readouterr().out


class FailingClaimClient(FakeClient):
    def claim(self, epishu, generation, epoch=1):
        raise ControllerError("boom in claim")


def test_serve_once_controller_error_exits_2(tmp_path, monkeypatch):
    """Ошибка controller (не MCPClientError) → exit 2, не трейсбек."""
    state, spec = _state(tmp_path)
    fake = FailingClaimClient(); fake.spec = spec
    monkeypatch.setattr(serve, "McpDataClient", lambda _sock: fake)
    assert serve.serve_loop(state, once=True, mcp_sock="/tmp/fake.sock") == 2


def test_serve_loop_stops_on_stop_event(tmp_path, monkeypatch):
    """Loop-режим завершается по stop event без единой итерации."""
    import threading
    state, spec = _state(tmp_path)
    fake = FakeClient(); fake.spec = spec
    monkeypatch.setattr(serve, "McpDataClient", lambda _sock: fake)
    ev = threading.Event(); ev.set()
    assert serve.serve_loop(state, interval=0.01, stop=ev, mcp_sock="/tmp/fake.sock") == 0
    assert fake.claimed == []


def test_serve_loop_caps_deterministic_errors(tmp_path, monkeypatch):
    """ControllerError подряд → exit 2 после N (не маскировать баг)."""
    state, spec = _state(tmp_path)
    fake = FailingClaimClient(); fake.spec = spec
    monkeypatch.setattr(serve, "McpDataClient", lambda _sock: fake)
    monkeypatch.setenv("NEMEQ_SERVE_MAX_DETERMINISTIC", "2")
    assert serve.serve_loop(state, interval=0.01, mcp_sock="/tmp/fake.sock") == 2
