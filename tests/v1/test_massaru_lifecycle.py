"""run/stop/wait_down: systemctl и ожидание пустого cgroup.procs (#105)."""
from __future__ import annotations

from pathlib import Path

from massaru import lifecycle


class Result:
    def __init__(self, code: int = 0, out: str = "", err: str = "") -> None:
        self.returncode, self.stdout, self.stderr = code, out, err


def test_control_uses_user_scope() -> None:
    calls = []

    def runner(cmd, **kw):
        calls.append(cmd)
        return Result()

    lifecycle.control("nemeq-default.service", "start", runner=runner)
    assert calls == [["systemctl", "--user", "start", "nemeq-default.service"]]


def test_wait_down_waits_for_empty_cgroup() -> None:
    state = {"n": 0}

    def runner(cmd, **kw):
        return Result(out="/system.slice/nemeq-default.service\n")

    def reader(path):
        state["n"] += 1
        return "123\n" if state["n"] < 3 else ""

    result = lifecycle.wait_down(
        "nemeq-default.service", system=True, timeout=5, runner=runner,
        reader=reader, sleep=lambda _: None, now=lambda: 0.0)
    assert result["status"] == "down"
    assert result["checks"] == 3
    assert result["cgroup"].endswith("cgroup.procs")


def test_wait_down_timeout() -> None:
    clock = {"t": 0.0}

    def runner(cmd, **kw):
        return Result(out="/system.slice/nemeq-default.service\n")

    result = lifecycle.wait_down(
        "nemeq-default.service", system=True, timeout=1, runner=runner,
        reader=lambda p: "42\n",
        sleep=lambda s: clock.__setitem__("t", clock["t"] + s),
        now=lambda: clock["t"])
    assert result["status"] == "timeout"
    assert result["procs"] == ["42"]


def test_unit_name_includes_instance() -> None:
    assert lifecycle.unit_name("alpha") == "nemeq-alpha.service"
