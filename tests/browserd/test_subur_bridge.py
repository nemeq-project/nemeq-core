"""G22-V1 #393: browserd is spawned through subur.worker with claim result."""
from __future__ import annotations

import os
import sys

import pytest

from kernel.libbu import Kernel
from subur.worker import SuburWorkerManager

ROOT = str(__import__("pathlib").Path(__file__).resolve().parents[2])


class FakeHisabu:
    def reserve(self, **kw):
        return "res-1"
    def commit(self, rid, *, usage=None):
        pass
    def abort(self, rid, *, reason=""):
        pass


def _spawn(manager, url, *, failure=False):
    return manager.spawn(
        worker_id="w1", parent_epishu="ep-1", task=url,
        command=[sys.executable, "-m", "browserd.subur_child"],
        parent_qatum=("read",), allowlist=("read",), budget={"tokens": 10, "steps": 1, "seconds": 5},
        context={"epishu_id": "awilu-1", "qatum": "qatum-test"},
        env={"BROWSERD_WORKER_FACTORY": "tests.browserd.fake_worker_factory:make",
             "PYTHONPATH": ROOT},
        trace_id="tr-browser",
    )


def test_browserd_subur_worker_completed_with_claim(tmp_path):
    manager = SuburWorkerManager(Kernel(), FakeHisabu(), scratch_root=tmp_path / "scratch")
    record = _spawn(manager, "https://example.com/page")
    result = manager.reap(record["worker_id"], timeout=10)
    assert result["state"] == "completed"
    claim = result["claim"]
    assert claim["status"] == "completed" and claim["sources"] == ["https://example.com/page"]
    assert "Fake page" in claim["summary"]


def test_browserd_subur_worker_failure_is_claim_failed(tmp_path):
    manager = SuburWorkerManager(Kernel(), FakeHisabu(), scratch_root=tmp_path / "scratch")
    record = _spawn(manager, "https://example.com/captcha")
    result = manager.reap(record["worker_id"], timeout=10)
    assert result["state"] == "failed"
    assert result["claim"]["reason"] == "captcha_required"


def test_handle_task_requires_epishu_identity():
    from browserd.subur_child import handle_task

    class W:
        calls = 0
        def fetch(self, *a, **k):
            W.calls += 1
            raise AssertionError("fetch must not be called without identity")

    res = handle_task(W(), "https://example.com", {"qatum": "q"})
    assert res["status"] == "failed" and res["reason"] == "bad_task"
    assert W.calls == 0


def test_claim_sanitizes_url_and_title():
    from browserd.subur_child import _claim

    class R:
        status = 200
        final_url = "https://user:pass@example.com/page?token=SECRET&x=1#frag"
        title = "Bad\x00 title token=SECRET2 Bearer"

    claim = _claim(R())
    assert claim["sources"] == ["https://example.com/page"]
    dumped = str(claim)
    assert "SECRET" not in dumped and "pass" not in dumped and "token=" not in dumped.replace("token=<redacted>", "")
    assert "\x00" not in dumped
