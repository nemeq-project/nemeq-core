"""The T2 mutant runner must not count environment failures as kills."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest


def load_runner():
    path = Path(__file__).resolve().parents[2] / "tools" / "mutation_run_t2.py"
    spec = importlib.util.spec_from_file_location("mutation_run_t2", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


runner = load_runner()


@pytest.mark.parametrize(
    "rc,out,status",
    [
        (0, "1 passed", "survived"),
        (1, "FAILED tests/v1/test_staging.py::test_x", "killed"),
        (1, "ERROR at setup of test_x\nE   RuntimeError", "error"),
        (1, "ERROR collecting tests/x.py", "error"),
        (1, "fixture 'db' not found", "error"),
        (1, "ImportError: no module named x", "error"),
        (1, "no tests ran", "error"),
        (2, "Interrupted", "error"),
        (3, "internal error", "error"),
        (4, "usage error", "error"),
        (5, "no tests collected", "error"),
    ],
)
def test_classify(rc: int, out: str, status: str) -> None:
    assert runner.classify_pytest_result(rc, out).status == status
