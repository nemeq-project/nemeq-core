"""G22-R3 (#391): Subur worker contract over Libbu Spawn/reap."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from kernel.libbu import Kernel, ReapTimeout
from subur.worker import (
    ForbiddenCapability,
    ForbiddenWorkerField,
    SuburWorkerManager,
    WorkerContractError,
    WorkerLimitExceeded,
    WorkerRightsError,
    WorkerStateError,
    validate_claim,
)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.value = start

    def __call__(self) -> float:
        return self.value


class FakeHisabu:
    def __init__(self) -> None:
        self.reserves: list[dict] = []
        self.commits: list[tuple[str, object]] = []
        self.aborts: list[tuple[str, str]] = []
        self._next = 0

    def reserve(
        self,
        *,
        worker_id: str,
        parent_epishu: str,
        task: str,
        budget: dict[str, int],
        ttl_s: float,
    ) -> str:
        self._next += 1
        reservation_id = f"res-{self._next}"
        self.reserves.append(
            {
                "reservation_id": reservation_id,
                "worker_id": worker_id,
                "parent_epishu": parent_epishu,
                "task": task,
                "budget": dict(budget),
                "ttl_s": ttl_s,
            }
        )
        return reservation_id

    def commit(self, reservation_id: str, *, usage=None) -> None:
        self.commits.append((reservation_id, usage))

    def abort(self, reservation_id: str, *, reason: str = "") -> None:
        self.aborts.append((reservation_id, reason))


def _claim_command(claim: dict | None = None, exit_code: int = 0) -> list[str]:
    if claim is None:
        claim = {
            "status": "completed",
            "summary": "ok",
            "sources": ["s1"],
            "usage": {"tokens": 1},
        }
    script = (
        "import sys; from pathlib import Path; import os;"
        "Path(os.environ['NEMEQ_WORKER_RESULT_PATH']).write_text("
        "sys.argv[1], encoding='utf-8'); sys.exit(int(sys.argv[2]))"
    )
    return [
        sys.executable,
        "-c",
        script,
        json.dumps(claim, ensure_ascii=False),
        str(exit_code),
    ]


def _spawn(manager, *, worker_id: str = "w1", parent: str = "ep-1", **over):
    args = {
        "worker_id": worker_id,
        "parent_epishu": parent,
        "task": "task",
        "command": _claim_command(),
        "parent_qatum": ("read",),
        "allowlist": ("read",),
        "budget": {"tokens": 10, "steps": 2, "seconds": 5},
        "trace_id": "trace-1",
    }
    args.update(over)
    return manager.spawn(**args)


@pytest.fixture
def hisabu() -> FakeHisabu:
    return FakeHisabu()


@pytest.fixture
def manager(tmp_path, hisabu):
    m = SuburWorkerManager(
        Kernel(),
        hisabu,
        scratch_root=tmp_path / "scratch",
        clock=FakeClock(),
    )
    yield m
    try:
        m.sweep(now=1e18)
    except Exception:
        pass


def test_spawn_context_env_scratch_and_claim(manager, tmp_path, monkeypatch):
    monkeypatch.setenv("SECRET_SHOULD_NOT_LEAK", "secret")
    report_path = tmp_path / "report.json"
    script = tmp_path / "worker_report.py"
    script.write_text(
        "import json, os, sys\n"
        "from pathlib import Path\n"
        "report = {\n"
        "  'env': {k: v for k, v in os.environ.items() if k.startswith('NEMEQ_')},\n"
        "  'secret': 'SECRET_SHOULD_NOT_LEAK' in os.environ,\n"
        "  'context': json.loads(Path(os.environ['NEMEQ_WORKER_CONTEXT_PATH']).read_text(encoding='utf-8')),\n"
        "  'cwd': os.getcwd(),\n"
        "  'mode': oct(Path(os.getcwd()).stat().st_mode & 0o777),\n"
        "  'context_mode': oct(Path(os.environ['NEMEQ_WORKER_CONTEXT_PATH']).stat().st_mode & 0o777),\n"
        "}\n"
        "Path(sys.argv[1]).write_text(json.dumps(report), encoding='utf-8')\n"
        "Path(os.environ['NEMEQ_WORKER_RESULT_PATH']).write_text(json.dumps({\n"
        "  'status': 'completed', 'summary': 'ok', 'sources': ['s1'],\n"
        "  'usage': {'tokens': 1},\n"
        "}), encoding='utf-8')\n",
        encoding="utf-8",
    )
    context = {"task_hint": "original", "nested": {"a": 1}}
    record = _spawn(
        manager,
        command=[sys.executable, str(script), str(report_path)],
        context=context,
        parent_qatum=("read", "write", "settle"),
        allowlist=("read", "write", "settle"),
        trace_id="trace-abc",
    )
    context["task_hint"] = "changed"

    reaped = manager.reap(record["worker_id"], timeout=10)
    report = json.loads(report_path.read_text(encoding="utf-8"))

    assert record["state"] == "running"
    assert record["qatum"] == ["read", "write"]
    assert report["env"]["NEMEQ_WORKER_KIND"] == "subur-worker"
    assert report["env"]["NEMEQ_WORKER_ID"] == "w1"
    assert report["env"]["NEMEQ_PARENT_EPISHU"] == "ep-1"
    assert report["env"]["NEMEQ_WORKER_TRACE_ID"] == "trace-abc"
    assert report["env"]["NEMEQ_WORKER_QATUM"] == "read,write"
    assert report["secret"] is False
    assert report["context"]["task_hint"] == "original"
    assert Path(report["cwd"]).resolve() == Path(record["scratch"]).resolve()
    assert report["mode"] == "0o700"
    assert report["context_mode"] == "0o600"
    assert manager.can("w1", "read") is True
    assert manager.can("w1", "settle") is False
    assert manager.can("w1", "mint") is False
    assert reaped["state"] == "completed"
    assert reaped["claim"]["status"] == "completed"
    assert reaped["claim_committed"] is False
    assert not Path(record["scratch"]).exists()
    assert [event["event"] for event in manager.audit] == ["spawn", "result"]
    assert manager.audit[0]["trace_id"] == "trace-abc"
    assert manager.audit[0]["qatum"] == ["read", "write"]
    assert manager.audit[1]["trace_id"] == "trace-abc"
    assert manager.audit[1]["claim_committed"] is False


def test_qatum_is_parent_and_allowlist_intersection(manager, hisabu):
    with pytest.raises(WorkerRightsError):
        _spawn(
            manager,
            parent_qatum=("read",),
            allowlist=("write",),
            qatum=("read",),
        )
    with pytest.raises(ForbiddenCapability):
        _spawn(
            manager,
            parent_qatum=("settle",),
            allowlist=("settle",),
            qatum=("settle",),
        )
    assert hisabu.reserves == []

    record = _spawn(
        manager,
        parent_qatum=("read", "write", "settle", "delegate"),
        allowlist=("read", "write", "settle", "delegate"),
    )
    assert record["qatum"] == ["read", "write"]
    assert manager.can("w1", "settle") is False
    assert manager.can("w1", "delegate") is False
    manager.reap("w1", timeout=10)


def test_unsafe_identifiers_are_rejected(manager, hisabu):
    with pytest.raises(WorkerContractError):
        _spawn(manager, worker_id="../escape")
    with pytest.raises(WorkerContractError):
        _spawn(manager, parent="ep/1")
    with pytest.raises(WorkerContractError):
        manager.notify_parent_lost("../ep")
    assert hisabu.reserves == []


def test_context_persona_fields_are_rejected(manager, hisabu):
    for context in (
        {"style": "x"},
        {"ZI": "x"},
        {"goals": []},
        {"nested": {"zikru": []}},
    ):
        with pytest.raises(ForbiddenWorkerField):
            _spawn(manager, context=context)
    assert hisabu.reserves == []


def test_context_snapshot_is_size_limited(tmp_path, hisabu):
    m = SuburWorkerManager(
        Kernel(),
        hisabu,
        scratch_root=tmp_path / "scratch",
        max_context_bytes=32,
    )
    with pytest.raises(WorkerContractError):
        _spawn(m, context={"k": "x" * 64})
    assert hisabu.reserves == []


def test_duplicate_worker_id_is_rejected(manager, hisabu):
    _spawn(manager, worker_id="w1")
    with pytest.raises(WorkerContractError):
        _spawn(manager, worker_id="w1")
    assert len(hisabu.reserves) == 1
    manager.reap("w1", timeout=10)


def test_worker_limit_four_and_release_after_reap(manager, hisabu):
    sleeping = [sys.executable, "-c", "import time; time.sleep(30)"]
    for index in range(4):
        _spawn(manager, worker_id=f"w{index}", command=sleeping)
    with pytest.raises(WorkerLimitExceeded):
        _spawn(manager, worker_id="w4", command=sleeping)
    assert len(hisabu.reserves) == 4

    assert manager.cancel("w0")["state"] == "cancelling"
    assert manager.reap("w0", timeout=5)["state"] == "cancelled"
    record = _spawn(manager, worker_id="w4")
    assert record["state"] == "running"
    manager.reap("w4", timeout=10)


def test_budget_reserve_commit_and_abort(manager, hisabu):
    _spawn(manager, worker_id="w1")
    reserve = hisabu.reserves[0]
    assert reserve["worker_id"] == "w1"
    assert reserve["parent_epishu"] == "ep-1"
    assert reserve["task"] == "task"
    assert reserve["budget"] == {"tokens": 10, "steps": 2, "seconds": 5}
    assert reserve["ttl_s"] == 300.0
    assert manager.reap("w1", timeout=10)["state"] == "completed"
    assert hisabu.commits == [("res-1", {"tokens": 1})]
    assert hisabu.aborts == []

    _spawn(
        manager,
        worker_id="w2",
        command=[sys.executable, "-c", "import sys; sys.exit(2)"],
    )
    failed = manager.reap("w2", timeout=10)
    assert failed["state"] == "failed"
    assert hisabu.aborts == [("res-2", "failed")]


def test_spawn_failure_aborts_budget_and_cleans_scratch(tmp_path, hisabu):
    class BrokenKernel:
        def spawn(self, cmd, env=None, cwd=None):
            raise RuntimeError("boom")

        def reap(self, pid, timeout=None):
            raise AssertionError("must not reap")

    m = SuburWorkerManager(
        BrokenKernel(), hisabu, scratch_root=tmp_path / "scratch"
    )
    with pytest.raises(RuntimeError):
        _spawn(m)
    assert hisabu.aborts == [("res-1", "spawn_failed")]
    assert m.list() == []
    assert list((tmp_path / "scratch").glob("*")) == []


def test_cancel_is_idempotent_and_blocks_completion(manager, hisabu):
    sleeping = [sys.executable, "-c", "import time; time.sleep(30)"]
    record = _spawn(manager, command=sleeping)
    assert manager.cancel("w1", reason="stop")["state"] == "cancelling"
    assert manager.cancel("w1")["state"] == "cancelling"
    assert sum(1 for e in manager.audit if e["event"] == "cancel") == 1

    Path(record["scratch"], "result.json").write_text(
        json.dumps(
            {"status": "completed", "summary": "late", "sources": ["s1"]}
        ),
        encoding="utf-8",
    )
    reaped = manager.reap("w1", timeout=10)
    assert reaped["state"] == "cancelled"
    assert reaped["claim"] is None
    assert hisabu.aborts[-1] == ("res-1", "cancelled")
    assert manager.reap("w1") == reaped
    assert manager.cancel("w1")["state"] == "cancelled"


def test_reap_timeout_keeps_state_running(manager):
    _spawn(
        manager,
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    with pytest.raises(ReapTimeout):
        manager.reap("w1", timeout=0.05)
    assert manager.get("w1")["state"] == "running"


def test_sweep_ttl_orphans_worker(tmp_path, hisabu):
    clock = FakeClock(1000.0)
    m = SuburWorkerManager(
        Kernel(),
        hisabu,
        scratch_root=tmp_path / "scratch",
        clock=clock,
    )
    record = _spawn(
        m,
        ttl_s=10.0,
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    try:
        assert m.sweep(now=1009.0) == []
        assert m.get("w1")["state"] == "running"

        orphans = m.sweep(now=1011.0)
        assert len(orphans) == 1
        assert orphans[0]["state"] == "orphaned"
        assert orphans[0]["reason"] == "ttl_expired"
        assert hisabu.aborts == [("res-1", "ttl_expired")]
        assert not Path(record["scratch"]).exists()
        assert m.get("w1")["state"] == "orphaned"
        assert m.audit[-1]["event"] == "orphan_reap"
    finally:
        m.sweep(now=1e18)


def test_parent_lost_orphans_and_blocks_new_spawn(tmp_path, hisabu):
    clock = FakeClock(1000.0)
    m = SuburWorkerManager(
        Kernel(),
        hisabu,
        scratch_root=tmp_path / "scratch",
        clock=clock,
    )
    _spawn(
        m,
        ttl_s=1000.0,
        command=[sys.executable, "-c", "import time; time.sleep(30)"],
    )
    m.notify_parent_lost("ep-1")
    try:
        orphans = m.sweep()
        assert orphans[0]["state"] == "orphaned"
        assert orphans[0]["reason"] == "parent_lost"
        assert hisabu.aborts == [("res-1", "parent_lost")]
        with pytest.raises(WorkerStateError):
            _spawn(m, worker_id="w2")
    finally:
        m.sweep(now=1e18)


@pytest.mark.parametrize(
    "claim",
    [
        {"status": "running", "summary": "x"},
        {"status": "completed", "summary": "", "sources": ["s"]},
        {"status": "completed", "summary": "x", "sources": []},
        {"status": "failed", "summary": "x"},
        {"status": "failed", "summary": "x", "reason": ""},
        {
            "status": "completed",
            "summary": "x",
            "sources": ["s"],
            "usage": {"tokens": -1},
        },
        {
            "status": "completed",
            "summary": "x",
            "sources": ["s"],
            "usage": {"bogus": 1},
        },
    ],
)
def test_validate_claim_rejects(claim):
    with pytest.raises(WorkerContractError):
        validate_claim(claim)


def test_validate_claim_returns_normalized_copy():
    original = {
        "status": "completed",
        "summary": "ok",
        "sources": ["s1"],
        "usage": {"tokens": 2},
    }
    result = validate_claim(original)
    assert result == {**original, "reason": ""}
    assert result is not original
    assert result["sources"] is not original["sources"]


def test_invalid_claim_file_marks_failed(manager, hisabu):
    _spawn(
        manager,
        command=[
            sys.executable,
            "-c",
            "import os; from pathlib import Path;"
            "Path(os.environ['NEMEQ_WORKER_RESULT_PATH']).write_text("
            "'{\"status\": \"completed\"}', encoding='utf-8')",
        ],
    )
    record = manager.reap("w1", timeout=10)
    assert record["state"] == "failed"
    assert "invalid result claim" in record["error"]
    assert hisabu.aborts == [("res-1", "failed")]


def test_completed_claim_with_nonzero_exit_is_failed(manager, hisabu):
    claim = {"status": "completed", "summary": "ok", "sources": ["s1"]}
    _spawn(manager, command=_claim_command(claim, exit_code=1))
    record = manager.reap("w1", timeout=10)
    assert record["state"] == "failed"
    assert "nonzero exit" in record["reason"]
    assert hisabu.aborts == [("res-1", "failed")]


def test_failed_claim_with_usage_commits_used_budget(manager, hisabu):
    claim = {
        "status": "failed",
        "summary": "failed",
        "reason": "boom",
        "usage": {"tokens": 4},
    }
    _spawn(manager, command=_claim_command(claim))
    record = manager.reap("w1", timeout=10)
    assert record["state"] == "failed"
    assert record["claim"]["reason"] == "boom"
    assert hisabu.commits == [("res-1", {"tokens": 4})]
    assert hisabu.aborts == []


def test_child_env_preserves_runtime_loader_paths(manager, monkeypatch):
    monkeypatch.setenv("LD_LIBRARY_PATH", "/ci/lib")
    monkeypatch.setenv("PYTHONHOME", "/ci/python")
    env = manager._child_env(
        worker_id="w1", parent_epishu="ep-1", task="t", trace_id="tr",
        scratch="/tmp/s", context_path="/tmp/s/c.json", result_path="/tmp/s/r.json",
        qatum=frozenset(), extra=None,
    )
    assert env["LD_LIBRARY_PATH"] == "/ci/lib"
    assert env["PYTHONHOME"] == "/ci/python"
