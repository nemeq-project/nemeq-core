"""T3.1a: massaru serve --once / loop / SIGTERM."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

from massaru.serve import serve_loop, snapshot


def _root(tmp_path: Path) -> Path:
    root = tmp_path / "state"
    (root / "epishu").mkdir(parents=True)
    return root


def test_snapshot_empty(tmp_path: Path) -> None:
    payload = snapshot(_root(tmp_path))
    assert payload["served"] is True
    assert payload["instances"] == []


def test_serve_once_cli(tmp_path: Path) -> None:
    root = _root(tmp_path)
    proc = subprocess.run(
        [sys.executable, "-m", "massaru", "serve", "--once", "--state-root", str(root)],
        capture_output=True, text=True, timeout=20,
    )
    assert proc.returncode == 0, proc.stderr
    body = json.loads(proc.stdout)
    assert body["served"] is True


def test_serve_loop_stops_on_sigterm(tmp_path: Path) -> None:
    root = _root(tmp_path)
    proc = subprocess.Popen(
        [sys.executable, "-m", "massaru", "serve", "--state-root", str(root), "--interval", "0.1"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    try:
        line = proc.stdout.readline()
        assert json.loads(line)["served"] is True
        proc.send_signal(signal.SIGTERM)
        assert proc.wait(timeout=10) == 0
    finally:
        if proc.poll() is None:
            proc.kill()


def test_serve_loop_rejects_nonpositive_interval(tmp_path: Path) -> None:
    import pytest
    root = _root(tmp_path)
    for bad in (0, -0.1, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="interval"):
            serve_loop(root, once=True, interval=bad)


def test_serve_cli_rejects_bad_interval(tmp_path: Path) -> None:
    root = _root(tmp_path)
    for bad in ("0", "-1", "abc", "nan"):
        proc = subprocess.run(
            [sys.executable, "-m", "massaru", "serve", "--once",
             "--state-root", str(root), "--interval", bad],
            capture_output=True, text=True, timeout=20,
        )
        assert proc.returncode == 2, bad
        assert "interval" in (proc.stderr + proc.stdout).lower()


def test_serve_loop_waits_exact_interval(tmp_path: Path) -> None:
    root = _root(tmp_path)
    class Stop:
        def __init__(self):
            self.calls = []
        def is_set(self):
            return bool(self.calls)
        def wait(self, timeout):
            self.calls.append(timeout)
            return True
        def set(self):
            pass
    stop = Stop()
    assert serve_loop(root, interval=0.25, stop=stop) == 0
    assert stop.calls == [0.25]
