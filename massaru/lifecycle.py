"""run/stop/wait_down для инстанса через systemd-юнит (issue #105).

Только `systemctl` (allow-list §2.3). cgroup-путь берётся у systemd
(`systemctl show -p ControlGroup`), `wait_down` ждёт пустой `cgroup.procs` —
так `kill -9` не маскируется мгновенным `stop`.
"""
from __future__ import annotations

import subprocess
import time
from pathlib import Path

CGROUP_ROOT = Path("/sys/fs/cgroup")
DEFAULT_WAIT_TIMEOUT = 30.0
DEFAULT_POLL = 0.1


def unit_name(instance: str) -> str:
    return f"nemeq-{instance}.service"


def _systemctl(args: list[str], *, runner=subprocess.run) -> dict:
    cmd = ["systemctl", *args]
    result = runner(cmd, capture_output=True, text=True)
    return {"command": cmd, "returncode": result.returncode,
            "stdout": (result.stdout or "").strip(),
            "stderr": (result.stderr or "").strip()}


def control(unit: str, action: str, *, system: bool = False,
            runner=subprocess.run) -> dict:
    """``start``/``stop`` юнита; user-scope по умолчанию."""
    args = ([] if system else ["--user"]) + [action, unit]
    return _systemctl(args, runner=runner)


def control_group(unit: str, *, system: bool = False,
                  runner=subprocess.run) -> str | None:
    """ControlGroup юнита (``/system.slice/...``) или ``None``."""
    args = ([] if system else ["--user"]) + ["show", "-p", "ControlGroup",
                                            "--value", unit]
    result = _systemctl(args, runner=runner)
    if result["returncode"] != 0:
        return None
    value = result["stdout"].strip()
    return value or None


def cgroup_procs_path(unit: str, *, system: bool = False,
                      runner=subprocess.run) -> Path | None:
    group = control_group(unit, system=system, runner=runner)
    if not group:
        return None
    return CGROUP_ROOT / group.lstrip("/") / "cgroup.procs"


def read_procs(path: Path | None, *, reader=None) -> list[str]:
    if path is None:
        return []
    read = reader or (lambda p: p.read_text(encoding="utf-8"))
    try:
        text = read(path)
    except OSError:
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


def wait_down(unit: str, *, system: bool = False,
              timeout: float = DEFAULT_WAIT_TIMEOUT,
              poll: float = DEFAULT_POLL, runner=subprocess.run,
              reader=None, sleep=time.sleep, now=time.monotonic) -> dict:
    """Дождаться пустого ``cgroup.procs``; вернуть ``down``/``timeout``."""
    path = cgroup_procs_path(unit, system=system, runner=runner)
    deadline = now() + timeout
    checks = 0
    while True:
        procs = read_procs(path, reader=reader)
        checks += 1
        if not procs:
            return {"status": "down", "unit": unit, "checks": checks,
                    "cgroup": str(path) if path else ""}
        if now() >= deadline:
            return {"status": "timeout", "unit": unit, "checks": checks,
                    "cgroup": str(path) if path else "", "procs": procs}
        sleep(poll)
