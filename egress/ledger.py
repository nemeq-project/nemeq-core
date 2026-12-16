"""Babu admission ledger and rate limits (G16-R4, ADR v1.4).

Decision order is fail-closed: policy -> rate (per awilu and per group) ->
append admission row to the durable ledger. If the ledger cannot be written,
the request is denied. Query and response content are never accepted by the
ledger schema.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable


class LedgerError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


class RateLimitError(Exception):
    def __init__(self, scope: str) -> None:
        super().__init__(scope)
        self.scope = scope


# only non-sensitive, bounded fields are allowed in ledger rows
_ALLOWED = frozenset({
    "ts", "request_id", "epishu_id", "group", "origin", "ip", "port",
    "method", "status", "bytes", "policy_version", "rule_id", "decision",
    "reason", "jti", "trace_id",
})
_FORBIDDEN = frozenset({"query", "content", "body", "url", "path", "headers", "cookie"})


class EgressLedger:
    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._lock = threading.Lock()

    def append(self, **fields: Any) -> dict[str, Any]:
        if any(k in _FORBIDDEN for k in fields):
            raise LedgerError("forbidden_field")
        unknown = set(fields) - _ALLOWED
        if unknown:
            raise LedgerError("unknown_field", ",".join(sorted(unknown)))
        row = {"ts": self.clock(), **fields}
        line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                os.write(fd, line.encode("utf-8"))
                os.fsync(fd)
            except OSError as exc:
                raise LedgerError("ledger_unavailable", str(exc)) from exc
            finally:
                os.close(fd)
        return row


class WindowLimiter:
    """Sliding-window limits per key, with independent awilu and group keys."""

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 awilu_rpm: int = 30, awilu_per_hour: int = 300, group_rpm: int = 120) -> None:
        self.clock = clock
        self.awilu_rpm, self.awilu_per_hour, self.group_rpm = awilu_rpm, awilu_per_hour, group_rpm
        self._events: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float, window: float) -> list[float]:
        rows = [t for t in self._events.get(key, []) if now - t < window]
        self._events[key] = rows
        return rows

    def check(self, awilu_id: str, group: str, *, now: float | None = None) -> None:
        ts = self.clock() if now is None else now
        with self._lock:
            a_min = self._prune(f"a:{awilu_id}:m", ts, 60.0)
            a_hour = self._prune(f"a:{awilu_id}:h", ts, 3600.0)
            g_min = self._prune(f"g:{group}:m", ts, 60.0)
            if len(a_min) >= self.awilu_rpm:
                raise RateLimitError("awilu_rpm")
            if len(a_hour) >= self.awilu_per_hour:
                raise RateLimitError("awilu_hour")
            if len(g_min) >= self.group_rpm:
                raise RateLimitError("group_rpm")
            a_min.append(ts)
            a_hour.append(ts)
            g_min.append(ts)
            self._events[f"a:{awilu_id}:m"] = a_min
            self._events[f"a:{awilu_id}:h"] = a_hour
            self._events[f"g:{group}:m"] = g_min


@dataclass(frozen=True)
class Admission:
    allowed: bool
    reason: str
    rule_id: str = ""
    policy_version: int = 0
    group: str = ""


class EgressGate:
    """Policy + rate + durable ledger admission; no network side effects."""

    def __init__(self, policy: Any, ledger: EgressLedger, limiter: WindowLimiter | None = None) -> None:
        self.policy = policy
        self.ledger = ledger
        self.limiter = limiter or WindowLimiter()

    def admit(self, epishu_id: str, origin: str, method: str, *, request_id: str,
              now: float | None = None) -> Admission:
        decision = self.policy.authorize(epishu_id, origin, method)
        if not decision.allowed:
            self._record(epishu_id, origin, method, request_id, decision, "deny", decision.reason)
            return Admission(False, decision.reason, decision.rule_id, decision.version)
        group = self.policy.assigned_group(epishu_id) or ""
        try:
            self.limiter.check(epishu_id, group, now=now)
        except RateLimitError as exc:
            self._record(epishu_id, origin, method, request_id, decision, "deny", f"rate:{exc.scope}", group=group)
            return Admission(False, f"rate:{exc.scope}", decision.rule_id, decision.version, group)
        try:
            self._record(epishu_id, origin, method, request_id, decision, "allow", "admitted", group=group)
        except LedgerError as exc:
            return Admission(False, f"ledger_unavailable:{exc.code}", decision.rule_id, decision.version, group)
        return Admission(True, "admitted", decision.rule_id, decision.version, group)

    def _record(self, epishu_id: str, origin: str, method: str, request_id: str,
                decision: Any, outcome: str, reason: str, *, group: str = "") -> None:
        self.ledger.append(
            request_id=request_id, epishu_id=epishu_id, group=group, origin=origin,
            method=method.upper(), policy_version=decision.version,
            rule_id=decision.rule_id, decision=outcome, reason=reason,
        )
