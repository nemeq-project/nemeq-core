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
