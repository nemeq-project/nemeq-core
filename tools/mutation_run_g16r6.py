#!/usr/bin/env python3
"""G16-R6 admin + kill-switch mutants: distinguish a killed mutant from a broken environment.

A mutant is killed only when pytest exits 1 (test failures) and the output
does not show a collection/import error.  Pytest exit 2/3/4/5, missing pytest
or a failing canary are environment errors, not kills.
"""
from __future__ import annotations

import json
import pathlib
import shutil
import subprocess
import sys
from dataclasses import dataclass

ROOT = pathlib.Path(__file__).resolve().parents[1]
MANIFEST = ROOT / "tests" / "mutations" / "g16r6.json"
CANARY = "tests/egress/test_admin.py::test_kill_switch_blocks_new_requests_without_qatum_bypass"


@dataclass(frozen=True)
class Verdict:
    status: str  # killed | survived | error
    detail: str = ""


def classify_pytest_result(returncode: int, output: str) -> Verdict:
    """Classify a pytest run; only a real test failure counts as killed."""
    if returncode == 0:
        return Verdict("survived")
    if returncode != 1:
        return Verdict("error", f"pytest exit {returncode}")
    lowered = output.lower()
    for marker in (
        "error at setup",
        "error at teardown",
        "errors during collection",
        "error collecting",
        "importerror",
        "modulenotfounderror",
        "fixture",
        "no tests ran",
    ):
        if marker in lowered:
            return Verdict("error", f"execution/setup problem: {marker}")
    if "failed" not in lowered:
        return Verdict("error", "pytest exit 1 without a test failure marker")
    return Verdict("killed")


def run_pytest(test: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", test],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )


def preflight() -> str | None:
    version = subprocess.run(
        [sys.executable, "-m", "pytest", "--version"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    if version.returncode != 0:
        return f"pytest unavailable: {version.stderr.strip() or version.stdout.strip()}"
    canary = run_pytest(CANARY)
    if canary.returncode != 0:
        return f"canary test failed: {(canary.stdout or canary.stderr).strip()[-300:]}"
    return None


def main() -> int:
    problem = preflight()
    if problem:
        print(f"ENVIRONMENT ERROR: {problem}")
        return 2

    mutants = json.loads(MANIFEST.read_text(encoding="utf-8"))
    killed = errors = 0
    for m in mutants:
        path = ROOT / m["file"]
        original = path.read_text(encoding="utf-8")
        if original.count(m["old"]) != 1:
            print(f"{m['name']}: ERROR anchor count={original.count(m['old'])}")
            errors += 1
            continue
        try:
            path.write_text(original.replace(m["old"], m["new"], 1), encoding="utf-8")
            # A same-size mutation can otherwise be hidden by a stale .pyc.
            for cache in ROOT.rglob("__pycache__"):
                shutil.rmtree(cache, ignore_errors=True)
            proc = run_pytest(m["test"])
            verdict = classify_pytest_result(
                proc.returncode, (proc.stdout or "") + (proc.stderr or "")
            )
            if verdict.status == "killed":
                killed += 1
            elif verdict.status == "error":
                errors += 1
            tail = (proc.stdout or proc.stderr).strip().splitlines()
            print(
                f"{m['name']}: {verdict.status.upper()}"
                + (f" ({verdict.detail})" if verdict.detail else "")
                + (f" [{tail[-1]}]" if tail and verdict.status != "error" else "")
            )
        finally:
            path.write_text(original, encoding="utf-8")
    print(f"killed {killed}/{len(mutants)}, errors {errors}")
    return 0 if killed == len(mutants) and errors == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
