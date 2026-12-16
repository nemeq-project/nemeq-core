"""Babu admission ledger and rate limits (G16-R4, ADR v1.4).

Decision order is fail-closed: policy -> rate (per awilu and per group) ->
append admission row to the durable ledger. If the ledger cannot be written,
the request is denied. Query and response content are never accepted by the
ledger schema.
"""

from __future__ import annotations

import fcntl
import ipaddress
import json
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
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


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _check_text(name: str, value: Any, max_len: int, *, origin: bool = False) -> None:
    if not isinstance(value, str) or len(value) > max_len:
        raise LedgerError("bad_field", name)
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise LedgerError("bad_field", name)
    if origin and any(c in " ?#@" for c in value):
        raise LedgerError("bad_field", name)


def _validate_field(name: str, value: Any) -> None:
    if name in ("request_id", "epishu_id", "jti", "trace_id"):
        _check_text(name, value, 128)
    elif name == "group":
        _check_text(name, value, 64)
    elif name == "rule_id":
        _check_text(name, value, 256)
    elif name == "reason":
        _check_text(name, value, 128)
    elif name == "origin":
        if value != "":
            _check_text(name, value, 512, origin=True)
            if (not value.startswith("https://") or "/" in value[8:]
                    or ":" in value[8:]):
                raise LedgerError("bad_field", name)
    elif name == "ip":
        if not isinstance(value, str) or len(value) > 64:
            raise LedgerError("bad_field", name)
        if value != "":
            try:
                ipaddress.ip_address(value)
            except ValueError as exc:
                raise LedgerError("bad_field", name) from exc
    elif name == "method":
        if (not isinstance(value, str) or not (1 <= len(value) <= 16)
                or any(c not in "ABCDEFGHIJKLMNOPQRSTUVWXYZ" for c in value)):
            raise LedgerError("bad_field", name)
    elif name == "decision":
        if value not in ("allow", "deny"):
            raise LedgerError("bad_field", name)
    elif name == "port":
        if not _is_int(value) or not (1 <= value <= 65535):
            raise LedgerError("bad_field", name)
    elif name == "status":
        if not _is_int(value) or not (0 <= value <= 599):
            raise LedgerError("bad_field", name)
    elif name == "bytes":
        if not _is_int(value) or value < 0:
            raise LedgerError("bad_field", name)
    elif name == "policy_version":
        if not _is_int(value) or value < 0:
            raise LedgerError("bad_field", name)


def _safe_origin(value: Any) -> str:
    try:
        _validate_field("origin", value)
    except LedgerError:
        return ""
    return value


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
        for key, value in fields.items():
            if key != "ts":
                _validate_field(key, value)
        row = {"ts": self.clock(), **fields}
        line = json.dumps(row, sort_keys=True, separators=(",", ":")) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                fd = os.open(str(self.path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            except OSError as exc:
                raise LedgerError("ledger_unavailable", str(exc)) from exc
            try:
                # частичная запись: дописываем до полного объёма; 0/ошибка → fail-closed
                written = 0
                while written < len(data):
                    n = os.write(fd, data[written:])
                    if not _is_int(n) or n <= 0:
                        raise LedgerError("partial_write")
                    written += n
                os.fsync(fd)
            except OSError as exc:
                raise LedgerError("ledger_unavailable", str(exc)) from exc
            finally:
                os.close(fd)
        return row


class WindowLimiter:
    """Sliding-window limits per key, with independent awilu and group keys.

    Если задан ``path`` — состояние хранится на диске и read-check-write
    сериализуется между процессами через ``fcntl.flock`` на ``<path>.lock``.
    """

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 awilu_rpm: int = 30, awilu_per_hour: int = 300, group_rpm: int = 120,
                 path: str | Path | None = None) -> None:
        self.clock = clock
        self.awilu_rpm, self.awilu_per_hour, self.group_rpm = awilu_rpm, awilu_per_hour, group_rpm
        self.path = Path(path) if path is not None else None
        self.lock_path = (self.path.with_name(self.path.name + ".lock")
                          if self.path is not None else None)
        self._lock = threading.RLock()
        self._events: dict[str, list[float]] = {}

    @contextmanager
    def _locked(self):
        if self.path is None:
            with self._lock:
                yield
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def _load(self) -> dict[str, list[float]]:
        if self.path is None:
            return self._events
        if not self.path.exists():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise RateLimitError("state_corrupt") from exc
        if not isinstance(data, dict):
            raise RateLimitError("state_corrupt")
        out: dict[str, list[float]] = {}
        for key, rows in data.items():
            if not isinstance(key, str) or not isinstance(rows, list):
                raise RateLimitError("state_corrupt")
            if any(not isinstance(t, (int, float)) or isinstance(t, bool) for t in rows):
                raise RateLimitError("state_corrupt")
            out[key] = [float(t) for t in rows]
        return out

    def _save(self, events: dict[str, list[float]]) -> None:
        if self.path is None:
            self._events = events
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(events, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            dfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        except OSError as exc:
            raise RateLimitError("state_unavailable") from exc
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def check(self, awilu_id: str, group: str, *, now: float | None = None) -> None:
        ts = self.clock() if now is None else now
        with self._locked():
            events = self._load()
            a_key, h_key, g_key = f"a:{awilu_id}:m", f"a:{awilu_id}:h", f"g:{group}:m"
            a_min = [t for t in events.get(a_key, []) if ts - t < 60.0]
            a_hour = [t for t in events.get(h_key, []) if ts - t < 3600.0]
            g_min = [t for t in events.get(g_key, []) if ts - t < 60.0]
            if len(a_min) >= self.awilu_rpm:
                raise RateLimitError("awilu_rpm")
            if len(a_hour) >= self.awilu_per_hour:
                raise RateLimitError("awilu_hour")
            if len(g_min) >= self.group_rpm:
                raise RateLimitError("group_rpm")
            events[a_key] = [*a_min, ts]
            events[h_key] = [*a_hour, ts]
            events[g_key] = [*g_min, ts]
            self._save(events)


@dataclass(frozen=True)
class Admission:
    allowed: bool
    reason: str
    rule_id: str = ""
    policy_version: int = 0
    group: str = ""
    http_status: int = 200
    max_bytes: int = 1024 * 1024
    timeout_s: float = 10.0
    concurrency: int = 2
    capability: str = ""
    issuer: Any = field(default=None, repr=False, compare=False)


class EgressGate:
    """Policy + rate + durable ledger admission; no network side effects."""

    def __init__(self, policy: Any, ledger: EgressLedger, limiter: WindowLimiter | None = None,
                 *, max_bytes: int = 1024 * 1024, timeout_s: float = 10.0,
                 max_concurrency: int = 2) -> None:
        if not _is_int(max_bytes) or max_bytes <= 0:
            raise ValueError("max_bytes must be positive int")
        if isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)) or timeout_s <= 0:
            raise ValueError("timeout_s must be positive")
        if not _is_int(max_concurrency) or max_concurrency <= 0:
            raise ValueError("max_concurrency must be positive int")
        self.policy = policy
        self.ledger = ledger
        self.limiter = limiter or WindowLimiter(
            path=ledger.path.with_name("window-limiter.json"))
        self.max_bytes = max_bytes
        self.timeout_s = float(timeout_s)
        self.max_concurrency = max_concurrency
        self._capabilities: set[str] = set()
        self._cap_lock = threading.Lock()

    def verify_admission(self, admission: Admission) -> bool:
        """Одноразовая проверка capability, выданной EgressGate.admit (allowed)."""
        cap = getattr(admission, "capability", "")
        if not isinstance(cap, str) or not cap:
            return False
        with self._cap_lock:
            if cap not in self._capabilities:
                return False
            self._capabilities.discard(cap)
            return True

    def admit(self, epishu_id: str, origin: str, method: str, *, request_id: str,
              now: float | None = None, ip: str = "", port: int = 443,
              status: int = 0, bytes: int = 0, max_bytes: int | None = None,
              timeout_s: float | None = None, concurrency: int | None = None) -> Admission:
        eff_max = self.max_bytes if max_bytes is None else max_bytes
        eff_timeout = self.timeout_s if timeout_s is None else timeout_s
        eff_conc = self.max_concurrency if concurrency is None else concurrency
        if (not _is_int(eff_max) or eff_max <= 0 or isinstance(eff_timeout, bool)
                or not isinstance(eff_timeout, (int, float)) or eff_timeout <= 0
                or not _is_int(eff_conc) or eff_conc <= 0):
            try:
                self._record(epishu_id, origin, method, request_id, "", "deny",
                             "bad_limits", ip=ip, port=port, status=status, bytes=bytes)
            except LedgerError as exc:
                return Admission(False, f"ledger_unavailable:{exc.code}", http_status=503,
                                 max_bytes=eff_max, timeout_s=float(eff_timeout),
                                 concurrency=eff_conc)
            return Admission(False, "bad_limits", http_status=403, max_bytes=eff_max,
                             timeout_s=float(eff_timeout), concurrency=eff_conc)
        try:
            decision = self.policy.authorize(epishu_id, origin, method)
        except Exception as exc:  # noqa: BLE001 - fail-closed: любая ошибка policy → deny
            code = getattr(exc, "code", type(exc).__name__)
            try:
                self._record(epishu_id, origin, method, request_id, "", "deny",
                             f"policy_unavailable:{code}", ip=ip, port=port,
                             status=status, bytes=bytes)
            except LedgerError as lerr:
                return Admission(False, f"ledger_unavailable:{lerr.code}", http_status=503)
            return Admission(False, f"policy_unavailable:{code}", http_status=503)
        if not decision.allowed:
            try:
                self._record_or_fail(epishu_id, origin, method, request_id, decision, "deny",
                                     decision.reason, ip=ip, port=port, status=status,
                                     bytes=bytes)
            except LedgerError as exc:
                return Admission(False, f"ledger_unavailable:{exc.code}",
                                 decision.rule_id, decision.version, http_status=503)
            return Admission(False, decision.reason, decision.rule_id, decision.version,
                             http_status=403)
        try:
            group = self.policy.assigned_group(epishu_id) or ""
        except Exception:  # noqa: BLE001
            group = ""
        try:
            self.limiter.check(epishu_id, group, now=now)
        except RateLimitError as exc:
            try:
                self._record(epishu_id, origin, method, request_id, decision, "deny",
                             f"rate:{exc.scope}", group=group, ip=ip, port=port,
                             status=status, bytes=bytes)
            except LedgerError as lerr:
                return Admission(False, f"ledger_unavailable:{lerr.code}", decision.rule_id,
                                 decision.version, group, http_status=503)
            return Admission(False, f"rate:{exc.scope}", decision.rule_id, decision.version,
                             group, http_status=429, max_bytes=eff_max,
                             timeout_s=float(eff_timeout), concurrency=eff_conc)
        try:
            self._record(epishu_id, origin, method, request_id, decision, "allow", "admitted",
                         group=group, ip=ip, port=port, status=status, bytes=bytes)
        except LedgerError as exc:
            return Admission(False, f"ledger_unavailable:{exc.code}", decision.rule_id,
                             decision.version, group, http_status=503)
        capability = secrets.token_urlsafe(16)
        with self._cap_lock:
            if len(self._capabilities) >= 4096:
                self._capabilities.pop()
            self._capabilities.add(capability)
        return Admission(True, "admitted", decision.rule_id, decision.version, group,
                         http_status=200, max_bytes=eff_max, timeout_s=float(eff_timeout),
                         concurrency=eff_conc, capability=capability, issuer=self)

    def _record_or_fail(self, epishu_id: str, origin: str, method: str, request_id: str,
                        decision: Any, outcome: str, reason: str, *, group: str = "",
                        ip: str = "", port: int = 443, status: int = 0, bytes: int = 0) -> None:
        self._record(epishu_id, origin, method, request_id, decision, outcome, reason,
                     group=group, ip=ip, port=port, status=status, bytes=bytes)

    def _record(self, epishu_id: str, origin: str, method: str, request_id: str,
                decision: Any, outcome: str, reason: str, *, group: str = "",
                ip: str = "", port: int = 443, status: int = 0, bytes: int = 0) -> None:
        version = getattr(decision, "version", 0) if decision != "" else 0
        rule_id = getattr(decision, "rule_id", "") if decision != "" else ""
        self.ledger.append(
            request_id=request_id, epishu_id=epishu_id, group=group,
            origin=_safe_origin(origin), ip=ip, port=port, method=method.upper(),
            status=status, bytes=bytes, policy_version=version, rule_id=rule_id,
            decision=outcome, reason=reason,
        )
