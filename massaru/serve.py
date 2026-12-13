"""Massaru controller serve loop (T3.1a).

Read-only skeleton for T3.1: reconcile actions will be added next; this
commit provides the daemon lifecycle (`serve --once` / loop / SIGTERM).
"""

from __future__ import annotations

import json
import logging
import os
import math
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from . import SCHEMA
from .api_client import ApiDataClient
from .controller import Controller, ControllerError
from .mcp_client import MCPClientError, McpDataClient
from .status import StatusState, start_status_server
from .store import list_instances

log = logging.getLogger("massaru.serve")


def snapshot(state_root: Path) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "served": True,
        "instances": list_instances(state_root),
    }


def _controller_loop(
    controller: Controller,
    *,
    once: bool,
    interval: float,
    stop_event: threading.Event,
) -> int:
    """Общий цикл контроллера: sync → once/loop; статус-сервер и ретраи."""
    status_state = StatusState()
    status_port = os.environ.get("NEMEQ_MASSARU_STATUS_PORT", "").strip()
    if status_port:
        try:
            start_status_server(int(status_port), status_state)
        except (OSError, ValueError) as exc:
            log.error("status server disabled: %s", exc)
    # Начальная синхронизация: после рестарта watch-история пуста, а
    # объекты уже на диске — приводим их к Ready через list.
    try:
        controller.sync()
    except (MCPClientError, ValueError, ControllerError) as exc:
        log.error("initial sync failed: %s", exc)
    if once:
        try:
            count = controller.run_once()
            status_state.ok(count, controller.cursor)
        except (MCPClientError, ValueError, ControllerError) as exc:
            status_state.error()
            log.error("serve --once failed: %s", exc)
            return 2
        print(json.dumps({"schema": SCHEMA, "served": True,
                          "processed": count, "revision": controller.cursor},
                         ensure_ascii=False, sort_keys=True), flush=True)
        return 0
    attempt = 0
    deterministic = 0
    max_deterministic = int(os.environ.get("NEMEQ_SERVE_MAX_DETERMINISTIC", "10"))
    while not stop_event.is_set():
        try:
            count = controller.run_once()
            status_state.ok(count, controller.cursor)
            attempt = 0
            deterministic = 0
        except (MCPClientError, ValueError, ControllerError) as exc:
            status_state.error()
            status = getattr(exc, "status", 500)
            if 400 <= status < 500 and status != 410:
                log.error("serve loop fatal: %s", exc)
                return 2
            # ControllerError — детерминированная ошибка данных: бесконечно
            # ретраить нельзя, иначе баг маскируется. transport/MCP — retry.
            if not isinstance(exc, MCPClientError):
                deterministic += 1
                if deterministic >= max_deterministic:
                    log.error("serve loop giving up after %d deterministic "
                              "errors in a row: %s", deterministic, exc)
                    return 2
            delay = min(30.0, 1.0 * (2 ** min(attempt, 5)))
            log.warning("serve loop transient: %s; retry in %.1fs", exc, delay)
            stop_event.wait(delay)
            attempt += 1
            continue
        stop_event.wait(interval)
    return 0


def serve_loop(
    state_root: Path,
    *,
    once: bool = False,
    interval: float = 5.0,
    stop: threading.Event | None = None,
    mcp_sock: str | None = None,
    api_url: str | None = None,
    actor: str | None = None,
) -> int:
    if not isinstance(interval, (int, float)) or isinstance(interval, bool):
        raise ValueError("interval must be a number")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("interval must be finite and > 0")
    stop_event = stop or threading.Event()

    def _term(_signum, _frame):
        stop_event.set()

    # SIGTERM/SIGINT должны работать в любом режиме (loop mcp и snapshot),
    # иначе systemd stop ждёт таймаут и делает SIGKILL.
    try:
        old_term = signal.signal(signal.SIGTERM, _term)
        old_int = signal.signal(signal.SIGINT, _term)
    except ValueError:  # не главный поток — обработчики не ставим
        old_term = old_int = None
    try:
        client = None
        if api_url:
            # store-unify: контроллер читает Epishu через control-plane API,
            # MCP-store не нужен. resolve_actor: --actor > $NEMEQ_ACTOR > default.
            from nqctl.client import resolve_actor
            client = ApiDataClient(api_url,
                                   actor=resolve_actor(actor) or "massaru")
        elif mcp_sock:
            client = McpDataClient(mcp_sock)
        if client is not None:
            controller = Controller(client, state_root)
            return _controller_loop(controller, once=once, interval=interval,
                                    stop_event=stop_event)

        if once:
            print(json.dumps(snapshot(state_root), ensure_ascii=False, sort_keys=True), flush=True)
            return 0
        while not stop_event.is_set():
            print(json.dumps(snapshot(state_root), ensure_ascii=False, sort_keys=True), flush=True)
            stop_event.wait(interval)
        return 0
    finally:
        if old_term is not None:
            signal.signal(signal.SIGTERM, old_term)
        if old_int is not None:
            signal.signal(signal.SIGINT, old_int)
