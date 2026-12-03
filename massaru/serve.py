"""Massaru serve loop с retry/backoff при недоступности mcp-data.

Когда mcp-data перезапускается (systemd restart, crash) — socket
временный недоступен (ECONNREFUSED/ENOENT/timed out). Serve loop:
  - retry с экспоненциальным backoff (1s → 2s → 4s → ... → max 30s)
  - process не exit 2 при transient errors
  - фатальные ошибки (auth/method) → exit 2 по-прежнему
"""

from __future__ import annotations

import logging
import os
import socket
import sys
import time
from typing import Any

from .mcp_client import MCPClientError, McpDataClient

log = logging.getLogger("massaru.serve")

# ── constants ────────────────────────────────────────────────────────────────

DEFAULT_SOCKET_PATH = "/run/nemeq-proto/mcp-data.sock"
DEFAULT_ACTOR = "massaru"
WATCH_COUNT = 100
INITIAL_RETRY_DELAY = 1.0       # 1 секунда
MAX_RETRY_DELAY = 30.0          # макс 30 секунд
RETRY_BACKOFF_FACTOR = 2.0      # экспоненциальный рост
MAX_REVISION_DELTA = 60         # max delta между revisions перед relist

# Ошибки, которые считаются временными → retry с backoff
TRANSIENT_CODES = frozenset({
    "internal",      # socket connection issues
    "gone",          # revision pruned → relist
})

# Фатальные ошибки → exit 2
FATAL_CODES = frozenset({
    "unauthorized",
    "forbidden",
    "method_not_allowed",
    "bad_request",
})


def _is_transient_error(exc: MCPClientError) -> bool:
    """Определить, является ли ошибка временной (retryable)."""
    if exc.code in TRANSIENT_CODES:
        return True
    # Socket-level errors (status 500, code "internal") — transient
    if exc.status == 500 and exc.code == "internal":
        return True
    return False


def _is_fatal_error(exc: MCPClientError) -> bool:
    """Определить, является ли ошибка фатальной (exit 2)."""
    if exc.code in FATAL_CODES:
        return True
    # status 4xx except 410 Gone — fatal
    if 400 <= exc.status < 500 and exc.status != 410:
        return True
    return False


def _compute_retry_delay(attempt: int) -> float:
    """Экспоненциальный backoff с jitter и ceiling."""
    delay = min(INITIAL_RETRY_DELAY * (RETRY_BACKOFF_FACTOR ** attempt), MAX_RETRY_DELAY)
    # Jitter ±20% для предотвращения thundering herd
    jitter = delay * 0.2 * (2 * id(time.monotonic()) % 100 / 100 - 0.5)
    return max(0.1, delay + jitter)


def _do_reconcile(client: McpDataClient) -> None:
    """Выполнить один цикл reconcile (list → watch).

    Временная реализация skeleton:
    1. list — получить snapshot
    2. watch(from) — получить новые изменения
    3. Обновить revision (для next watch)
    """
    log.debug("Starting reconcile cycle")

    # Step 1: list — snapshot всех epishu
    list_result = client.list()
    items = list_result.get("items", [])
    current_rev = list_result.get("revision", 0)
    log.debug("List: %d items, revision=%d", len(items), current_rev)

    # Step 2: watch — получить изменения начиная с current_rev
    # Exclusive cursor: revision > current_rev → ничего нового, если stable
    watch_result = client.watch(revision=current_rev, count=WATCH_COUNT)
    changes = watch_result.get("changes", [])
    new_rev = watch_result.get("revision", current_rev)
    log.debug("Watch: %d changes, revision %d→%d", len(changes), current_rev, new_rev)

    # Step 3: process changes (skeleton — log only)
    for change in changes:
        epishu_id = change.get("epishu_id", "?")
        action = change.get("action", "?")
        log.info("Change: %s %s", action, epishu_id)

        # Step 4: claim + set_observed для изменения
        if action in ("create", "update_spec", "update_status"):
            try:
                claim_result = client.claim(epishu_id, generation=0)
                status = claim_result.get("status", {})
                spec = claim_result.get("spec", {})
                epoch = status.get("epoch", 0)
                resource_version = status.get("resourceVersion", 1)

                client.set_observed(
                    epishu_id,
                    phase=status.get("phase", "Pending"),
                    observed_generation=spec.get("generation", 0),
                    epoch=epoch,
                    resourceVersion=resource_version,
                )
                log.debug("Claimed & observed: %s", epishu_id)
            except MCPClientError as exc:
                log.warning("Claim/observe failed for %s: %s", epishu_id, exc)

    # Update revision for next cycle
    return new_rev


def serve(
    socket_path: str | None = None,
    actor: str = DEFAULT_ACTOR,
) -> int:
    """Serve loop с retry/backoff при недоступности mcp-data.

    Возвращает код выхода:
      0 — graceful shutdown (SIGTERM)
      2 — fatal error (auth, method)
      1 — unexpected error
    """
    socket_path = socket_path or DEFAULT_SOCKET_PATH
    log.info("Massaru serve starting (socket=%s, actor=%s)", socket_path, actor)

    client = McpDataClient(socket_path, actor=actor)
    last_rev: int | None = None
    attempt = 0

    try:
        while True:
            try:
                # Пытаемся выполнить reconcile
                new_rev = _do_reconcile(client)

                if last_rev is not None and new_rev != last_rev:
                    log.info("Reconcile: revision %d→%d", last_rev, new_rev)

                last_rev = new_rev
                # Успех — сбросить счётчик попыток
                attempt = 0

            except MCPClientError as exc:
                if _is_fatal_error(exc):
                    log.error("Fatal error: %s — exiting", exc)
                    return 2

                if _is_transient_error(exc):
                    # Gone (410) → relist нужен (next cycle handles it)
                    # Internal (500) → socket error, retry
                    delay = _compute_retry_delay(attempt)
                    log.warning(
                        "Transient error: %s — retry in %.1fs (attempt %d)",
                        exc, delay, attempt,
                    )
                    time.sleep(delay)
                    attempt += 1
                    continue

                # Unknown error — treat as transient with short delay
                delay = _compute_retry_delay(attempt)
                log.warning("Unknown error: %s — retry in %.1fs", exc, delay)
                time.sleep(delay)
                attempt += 1
                continue

            except (socket.error, OSError) as exc:
                # Socket-level errors: ECONNREFUSED, ENOENT, ETIMEDOUT
                delay = _compute_retry_delay(attempt)
                log.warning(
                    "Socket error: %s — retry in %.1fs (attempt %d)",
                    exc, delay, attempt,
                )
                time.sleep(delay)
                attempt += 1
                continue

            # Small pause between reconciliation cycles
            time.sleep(0.5)

    except KeyboardInterrupt:
        log.info("Massaru serve interrupted")
        return 0
    except SystemExit:
        log.info("Massaru serve system exit")
        return 0
    except Exception as exc:
        log.exception("Unexpected error in serve loop: %s", exc)
        return 1
