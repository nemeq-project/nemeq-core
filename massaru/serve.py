"""Massaru controller serve loop (T3.1a).

Read-only skeleton for T3.1: reconcile actions will be added next; this
commit provides the daemon lifecycle (`serve --once` / loop / SIGTERM).
"""

from __future__ import annotations

import json
import math
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import SCHEMA
from .store import list_instances


def snapshot(state_root: Path) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "served": True,
        "instances": list_instances(state_root),
    }


def serve_loop(
    state_root: Path,
    *,
    once: bool = False,
    interval: float = 5.0,
    stop: threading.Event | None = None,
) -> int:
    if not isinstance(interval, (int, float)) or isinstance(interval, bool):
        raise ValueError("interval must be a number")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("interval must be finite and > 0")
    if once:
        print(json.dumps(snapshot(state_root), ensure_ascii=False, sort_keys=True), flush=True)
        return 0
    stop_event = stop or threading.Event()

    def _term(_signum, _frame):
        stop_event.set()

    old_term = signal.signal(signal.SIGTERM, _term)
    old_int = signal.signal(signal.SIGINT, _term)
    try:
        while not stop_event.is_set():
            print(json.dumps(snapshot(state_root), ensure_ascii=False, sort_keys=True), flush=True)
            stop_event.wait(interval)
    finally:
        signal.signal(signal.SIGTERM, old_term)
        signal.signal(signal.SIGINT, old_int)
    return 0
