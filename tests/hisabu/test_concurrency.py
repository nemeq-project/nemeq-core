"""Параллельные резервы, идемпотентность ключа и p99 задержки reserve."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from hisabu import Usage
from tests.hisabu.helpers import (
    AGENT,
    CHAIN,
    DAY,
    SHORT_CHAIN,
    Clock,
    make_hisabu,
    make_policies,
)

REPO = Path(__file__).resolve().parents[2]

WORKER_SCRIPT = r"""
import json
import sys
import time
from pathlib import Path

from hisabu import Hisabu, Policies, Quota, QuotaExceeded, Scope

db, call_id, estimated, tokens_day, barrier_dir, index = sys.argv[1:]
barrier = Path(barrier_dir)
inst = Scope("installation", "inst")
agent = Scope("agent", "vera")
chain = (inst, agent)
limit = int(tokens_day)
policies = Policies(
    {
        inst: Quota(max_tokens_per_day=limit),
        agent: Quota(max_tokens_per_day=limit),
    }
)
try:
    h = Hisabu(
        db,
        policies=policies,
        policy_version="v1",
        clock=lambda: 1_800_000_000.0,
    )
except BaseException as exc:
    (barrier / f"ready-{index}").write_text("1", encoding="utf-8")
    (barrier / f"result-{index}.json").write_text(
        json.dumps({"ok": False, "error": type(exc).__name__, "detail": str(exc)}),
        encoding="utf-8",
    )
    raise SystemExit(0)

(barrier / f"ready-{index}").write_text("1", encoding="utf-8")
while not (barrier / "go").exists():
    time.sleep(0.005)

try:
    reservation = h.reserve(
        call_id=call_id,
        attempt_id=0,
        scope_chain=chain,
        estimated_tokens=int(estimated),
    )
    result = {"ok": True, "reservation_id": reservation.reservation_id}
except QuotaExceeded as exc:
    result = {
        "ok": False,
        "quota": True,
        "scope": exc.scope.kind,
        "metric": exc.metric,
    }
except BaseException as exc:
    result = {"ok": False, "error": type(exc).__name__, "detail": str(exc)}
finally:
    h.close()
(barrier / f"result-{index}.json").write_text(json.dumps(result), encoding="utf-8")
"""


def _run_workers(db: Path, jobs: list[tuple[str, int]], *, tokens_day: int) -> list[dict]:
    barrier = db.parent / f"barrier-{time.time_ns()}"
    barrier.mkdir(parents=True)
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    processes = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                WORKER_SCRIPT,
                str(db),
                call_id,
                str(estimated),
                str(tokens_day),
                str(barrier),
                str(index),
            ],
            cwd=str(REPO),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for index, (call_id, estimated) in enumerate(jobs)
    ]
    deadline = time.time() + 60
    while time.time() < deadline:
        if all((barrier / f"ready-{index}").exists() for index in range(len(jobs))):
            break
        if all(process.poll() is not None for process in processes):
            break
        time.sleep(0.01)
    else:
        pass
    (barrier / "go").write_text("1", encoding="utf-8")

    outputs = []
    for process in processes:
        try:
            stdout, stderr = process.communicate(timeout=60)
        except subprocess.TimeoutExpired:
            process.kill()
            stdout, stderr = process.communicate(timeout=5)
            raise AssertionError(f"worker timed out: {stderr or stdout}") from None
        outputs.append((process.returncode, stdout, stderr))

    results = []
    for index in range(len(jobs)):
        result_file = barrier / f"result-{index}.json"
        if not result_file.exists():
            raise AssertionError(
                f"worker {index} produced no result: {outputs[index]!r}"
            )
        results.append(json.loads(result_file.read_text(encoding="utf-8")))
    return results


def test_parallel_reserves_do_not_exceed_remaining_quota(tmp_path):
    work = tmp_path / "parallel"
    db = work / "hisabu.sqlite"
    init = make_hisabu(
        work,
        clock=Clock(),
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=1000, requests_day=None, tokens_call=None
        ),
    )
    init.close()
    jobs = [(f"call-{index}", 100) for index in range(12)]
    results = _run_workers(db, jobs, tokens_day=1000)
    kinds = sum(1 for result in results if result["ok"])
    quota = sum(1 for result in results if result.get("quota"))
    errors = [result for result in results if "error" in result]
    assert not errors, errors
    assert kinds == 10
    assert quota == 2

    h = make_hisabu(work, clock=Clock())
    try:
        summary = h.usage(AGENT)
        assert summary.reserved_requests == 10
        assert summary.reserved_tokens == 1000
    finally:
        h.close()


def test_parallel_same_attempt_key_creates_one_reservation(tmp_path):
    work = tmp_path / "same-key"
    db = work / "hisabu.sqlite"
    init = make_hisabu(work, clock=Clock())
    init.close()
    jobs = [("same-key", 100) for _ in range(8)]
    results = _run_workers(db, jobs, tokens_day=1000)
    assert all(result.get("ok") for result in results), results
    reservation_ids = {result["reservation_id"] for result in results}
    assert len(reservation_ids) == 1

    h = make_hisabu(work, clock=Clock())
    try:
        summary = h.usage(AGENT)
        assert summary.reserved_requests == 1
        assert summary.reserved_tokens == 100
    finally:
        h.close()


def _p99(samples: list[int]) -> int:
    ordered = sorted(samples)
    index = max(0, int(len(ordered) * 0.99) - 1)
    return ordered[index]


@pytest.mark.slow
def test_p99_reserve_latency_on_busy_day(tmp_path):
    """p99 резерва при 1000 фактах в ledger и 4 уровнях scope.

    Порог — 10 мс на добавленную задержку (ADR §7). Тест является
    soak-замером: он печатает p50/p95/p99 и max.
    """
    clock = Clock()
    h = make_hisabu(
        tmp_path / "soak",
        clock=clock,
        policies=make_policies(
            chain=CHAIN,
            tokens_day=10_000_000,
            requests_day=1_000_000,
            tokens_call=None,
        ),
    )
    try:
        for index in range(1000):
            reservation = h.reserve(
                call_id=f"seed-{index}",
                attempt_id=0,
                scope_chain=CHAIN,
                estimated_tokens=1,
            )
            h.commit(
                reservation.reservation_id,
                usage=Usage(prompt_tokens=10, completion_tokens=5),
                pricing_version="p1",
            )

        for index in range(20):
            reservation = h.reserve(
                call_id=f"warm-{index}",
                attempt_id=0,
                scope_chain=CHAIN,
                estimated_tokens=1,
            )
            h.abort(reservation.reservation_id)

        samples: list[int] = []
        for index in range(200):
            start = time.perf_counter_ns()
            reservation = h.reserve(
                call_id=f"sample-{index}",
                attempt_id=0,
                scope_chain=CHAIN,
                estimated_tokens=1,
            )
            samples.append(time.perf_counter_ns() - start)
            h.abort(reservation.reservation_id)

        ordered = sorted(samples)
        p50 = ordered[len(ordered) // 2]
        p95 = ordered[int(len(ordered) * 0.95) - 1]
        p99 = _p99(samples)
        print(
            f"reserve latency ns: p50={p50} p95={p95} p99={p99} max={max(samples)}"
        )
        assert p99 <= 10_000_000, f"p99={p99 / 1_000_000:.2f} ms > 10 ms"
    finally:
        h.close()
