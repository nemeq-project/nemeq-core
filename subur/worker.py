"""Subur-worker (subagent) contract on top of Libbu Spawn/reap (G22-R3, #391).

The worker is a service identity, not an Awilu: it has no zi/zikru/style/goals,
no mint/settle/confirm, no delegation and no irreversible effects.  Its result
is an uncommitted claim for the parent; the manager never writes memory.

The contract is deliberately small: one worker is one OS process started via
``Kernel.spawn`` and reaped via ``Kernel.reap``.  Budget reservation is delegated
to the Hisabu port (G19 R1 is implemented separately); the manager only reserves
under the parent/task identity and commits or aborts the reservation.
"""

from __future__ import annotations

import copy
import hashlib
import json
import math
import os
import re
import shutil
import signal
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from pathlib import Path
from typing import Any, Protocol

from kernel.libbu import ReapTimeout, ReapUnknown

WORKER_KIND = "subur-worker"
BUDGET_KEYS = ("tokens", "steps", "seconds")
FORBIDDEN_CONTEXT_KEYS = frozenset(
    {"zi", "zikru", "style", "goals", "anima", "persona"}
)
FORBIDDEN_CAPABILITIES = frozenset(
    {
        "mint",
        "settle",
        "confirm",
        "delegate",
        "spawn",
        "subagent",
        "zikru",
        "zikru-zi",
        "zikru-su",
        "memory.write",
        "effect.irreversible",
    }
)
ACTIVE_STATES = frozenset({"running", "cancelling"})
TERMINAL_STATES = frozenset({"completed", "failed", "cancelled", "orphaned"})
RESULT_STATUSES = frozenset({"completed", "failed", "cancelled"})
DEFAULT_MAX_WORKERS_PER_PARENT = 4
DEFAULT_TTL_S = 300.0
DEFAULT_MAX_CONTEXT_BYTES = 65536
DEFAULT_KILL_GRACE_S = 0.2
_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class WorkerError(Exception):
    """Base error for the Subur-worker contract."""

    code = "worker_error"


class WorkerContractError(WorkerError):
    """Invalid worker request, result or field."""

    code = "worker_contract"


class WorkerRightsError(WorkerContractError):
    """Requested qatum is outside the parent qatum or the task allowlist."""

    code = "worker_rights"


class ForbiddenCapability(WorkerRightsError):
    """Worker asked for mint/settle/delegation/irreversible capability."""

    code = "forbidden_capability"


class ForbiddenWorkerField(WorkerContractError):
    """Context snapshot carries a zi/zikru/style/goals field."""

    code = "forbidden_worker_field"


class WorkerLimitExceeded(WorkerError):
    """Per-parent worker limit is exhausted."""

    code = "worker_limit"


class WorkerNotFound(WorkerError):
    """Unknown worker_id."""

    code = "worker_not_found"


class WorkerStateError(WorkerError):
    """Operation is invalid in the current worker state."""

    code = "worker_state"


class HisabuPort(Protocol):
    """Budget port reserved under the parent/task identity.

    The concrete G19 Hisabu adapter implements this protocol; it is not part of
    R3.  Reserve/commit/abort are keyed by ``worker_id``; the parent and the
    task are passed explicitly so the ledger can enforce both scopes.
    """

    def reserve(
        self,
        *,
        worker_id: str,
        parent_epishu: str,
        task: str,
        budget: dict[str, int],
        ttl_s: float,
    ) -> str: ...

    def commit(
        self, reservation_id: str, *, usage: dict[str, int] | None = None
    ) -> None: ...

    def abort(self, reservation_id: str, *, reason: str = "") -> None: ...


def _safe_id(value: Any, label: str) -> str:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise WorkerContractError(
            f"{label} must match {_SAFE_ID.pattern}"
        )
    return value


def _as_capabilities(value: Iterable[str], label: str) -> frozenset[str]:
    if isinstance(value, (str, bytes)):
        raise WorkerContractError(
            f"{label} must be an iterable of str, not str/bytes"
        )
    try:
        items = list(value)
    except TypeError:
        raise WorkerContractError(f"{label} must be an iterable of str") from None
    result: set[str] = set()
    for item in items:
        if not isinstance(item, str) or not item:
            raise WorkerContractError(
                f"{label} contains invalid capability: {item!r}"
            )
        result.add(item)
    return frozenset(result)


def _normalize_budget(budget: Mapping[str, int]) -> dict[str, int]:
    if not isinstance(budget, Mapping):
        raise WorkerContractError("budget must be a mapping")
    normalized: dict[str, int] = {}
    for key, value in budget.items():
        if key not in BUDGET_KEYS:
            raise WorkerContractError(f"budget has unknown key: {key!r}")
        if (
            isinstance(value, bool)
            or not isinstance(value, int)
            or value < 0
        ):
            raise WorkerContractError(
                f"budget[{key!r}] must be int >= 0, got {value!r}"
            )
        normalized[key] = value
    return {key: normalized.get(key, 0) for key in BUDGET_KEYS}


def validate_claim(claim: Any) -> dict[str, Any]:
    """Validate a worker result and return a normalized copy."""
    if not isinstance(claim, Mapping):
        raise WorkerContractError("result claim must be a dict")
    status = claim.get("status")
    if status not in RESULT_STATUSES:
        raise WorkerContractError(
            f"result status must be one of {sorted(RESULT_STATUSES)!r}, "
            f"got {status!r}"
        )
    summary = claim.get("summary")
    if not isinstance(summary, str) or not summary:
        raise WorkerContractError("result summary must be a non-empty str")
    sources = claim.get("sources", [])
    if not isinstance(sources, list) or not all(
        isinstance(item, str) and item for item in sources
    ):
        raise WorkerContractError(
            "result sources must be a list of non-empty str"
        )
    if status == "completed" and not sources:
        raise WorkerContractError("completed result requires non-empty sources")
    reason = claim.get("reason", "")
    if not isinstance(reason, str):
        raise WorkerContractError("result reason must be a str")
    if status in ("failed", "cancelled") and not reason:
        raise WorkerContractError(
            f"result status {status!r} requires non-empty reason"
        )
    normalized: dict[str, Any] = {
        "status": status,
        "summary": summary,
        "sources": list(sources),
        "reason": reason,
    }
    if "usage" in claim:
        usage = claim["usage"]
        if not isinstance(usage, Mapping):
            raise WorkerContractError("result usage must be a dict")
        usage_out: dict[str, int] = {}
        for key, value in usage.items():
            if key not in BUDGET_KEYS:
                raise WorkerContractError(
                    f"result usage has unknown key: {key!r}"
                )
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 0
            ):
                raise WorkerContractError(
                    f"result usage[{key!r}] must be int >= 0, got {value!r}"
                )
            usage_out[key] = value
        normalized["usage"] = usage_out
    return normalized


def validate_context(
    context: Mapping[str, Any] | None = None,
    *,
    max_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
) -> tuple[dict[str, Any], str]:
    """Validate and snapshot the limited context given to a worker.

    Returns a deep copy and the sha256 of canonical JSON.  Any key named
    zi/zikru/style/goals/anima/persona (case-insensitive, recursively) is
    rejected: a worker is a service identity, not an Awilu.
    """
    if context is None:
        context = {}
    if not isinstance(context, Mapping):
        raise WorkerContractError("context must be a mapping")
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise WorkerContractError("max_bytes must be positive int")

    def check(value: Any) -> None:
        if isinstance(value, Mapping):
            for key, item in value.items():
                if not isinstance(key, str):
                    raise WorkerContractError("context keys must be str")
                lowered = key.lower()
                if lowered in FORBIDDEN_CONTEXT_KEYS or lowered.startswith("zikru"):
                    raise ForbiddenWorkerField(
                        f"worker context must not contain {key!r}"
                    )
                check(item)
        elif isinstance(value, (list, tuple)):
            for item in value:
                check(item)

    check(context)
    try:
        snapshot = copy.deepcopy(dict(context))
    except Exception as exc:  # noqa: BLE001 - report as contract error
        raise WorkerContractError(f"context is not copyable: {exc}") from None
    try:
        canonical = json.dumps(
            snapshot,
            ensure_ascii=False,
            sort_keys=True,
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise WorkerContractError(f"context is not JSON-serializable: {exc}") from None
    raw = canonical.encode("utf-8")
    if len(raw) > max_bytes:
        raise WorkerContractError(
            f"context snapshot is {len(raw)} bytes, limit is {max_bytes}"
        )
    return snapshot, hashlib.sha256(raw).hexdigest()


class SuburWorkerManager:
    """Spawn/reap lifecycle and contract for Subur workers."""

    def __init__(
        self,
        kernel: Any,
        hisabu: HisabuPort,
        *,
        max_workers_per_parent: int = DEFAULT_MAX_WORKERS_PER_PARENT,
        default_ttl_s: float = DEFAULT_TTL_S,
        scratch_root: str | Path | None = None,
        audit_sink: Callable[[dict[str, Any]], None] | None = None,
        clock: Callable[[], float] = time.time,
        max_context_bytes: int = DEFAULT_MAX_CONTEXT_BYTES,
        kill_grace_s: float = DEFAULT_KILL_GRACE_S,
    ) -> None:
        if (
            isinstance(max_workers_per_parent, bool)
            or not isinstance(max_workers_per_parent, int)
            or max_workers_per_parent < 1
        ):
            raise ValueError("max_workers_per_parent must be int >= 1")
        for label, value in (
            ("default_ttl_s", default_ttl_s),
            ("kill_grace_s", kill_grace_s),
        ):
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError(f"{label} must be a positive finite number")
        if (
            isinstance(max_context_bytes, bool)
            or not isinstance(max_context_bytes, int)
            or max_context_bytes <= 0
        ):
            raise ValueError("max_context_bytes must be a positive int")
        if not callable(getattr(kernel, "spawn", None)) or not callable(
            getattr(kernel, "reap", None)
        ):
            raise ValueError("kernel must provide spawn() and reap()")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.kernel = kernel
        self.hisabu = hisabu
        self.max_workers_per_parent = max_workers_per_parent
        self.default_ttl_s = float(default_ttl_s)
        self.scratch_root = None if scratch_root is None else Path(scratch_root)
        self.audit_sink = audit_sink
        self.clock = clock
        self.max_context_bytes = max_context_bytes
        self.kill_grace_s = float(kill_grace_s)
        self.audit: list[dict[str, Any]] = []
        self._lock = threading.RLock()
        self._workers: dict[str, dict[str, Any]] = {}
        self._lost_parents: set[str] = set()

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------
    def _emit(self, event: str, **fields: Any) -> None:
        record = {"ts": self.clock(), "event": event}
        record.update(fields)
        self.audit.append(record)
        if self.audit_sink is not None:
            self.audit_sink(copy.deepcopy(record))

    @staticmethod
    def _snapshot(worker: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "worker_id": worker["worker_id"],
            "parent_epishu": worker["parent_epishu"],
            "task": worker["task"],
            "task_sha256": worker["task_sha256"],
            "trace_id": worker["trace_id"],
            "state": worker["state"],
            "qatum": sorted(worker["qatum"]),
            "budget": dict(worker["budget"]),
            "context_sha256": worker["context_sha256"],
            "pid": worker["pid"],
            "created_at": worker["created_at"],
            "expires_at": worker["expires_at"],
            "reservation_id": worker["reservation_id"],
            "exit_code": worker["exit_code"],
            "claim": copy.deepcopy(worker["claim"]),
            "claim_committed": False,
            "reason": worker["reason"],
            "error": worker["error"],
            "scratch": worker["scratch"],
        }

    @staticmethod
    def _signal(pid: int | None, signum: int) -> None:
        if not pid:
            return
        try:
            pgid = os.getpgid(pid)
            os.killpg(pgid, signum)
        except ProcessLookupError:
            return

    def _child_env(
        self,
        *,
        worker_id: str,
        parent_epishu: str,
        task: str,
        trace_id: str,
        scratch: str,
        context_path: str,
        result_path: str,
        qatum: frozenset[str],
        extra: Mapping[str, str] | None,
    ) -> dict[str, str]:
        env: dict[str, str] = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin")
        }
        for key in ("LANG", "LC_ALL", "LD_LIBRARY_PATH", "PYTHONHOME"):
            if key in os.environ:
                env[key] = os.environ[key]
        if extra is not None:
            if not isinstance(extra, Mapping):
                raise WorkerContractError("env must be a mapping")
            for key, value in extra.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    raise WorkerContractError("env keys and values must be str")
                env[key] = value
        env.update(
            {
                "NEMEQ_WORKER_KIND": WORKER_KIND,
                "NEMEQ_WORKER_ID": worker_id,
                "NEMEQ_PARENT_EPISHU": parent_epishu,
                "NEMEQ_WORKER_TASK": task,
                "NEMEQ_WORKER_TRACE_ID": trace_id,
                "NEMEQ_WORKER_SCRATCH": scratch,
                "NEMEQ_WORKER_CONTEXT_PATH": context_path,
                "NEMEQ_WORKER_RESULT_PATH": result_path,
                "NEMEQ_WORKER_QATUM": ",".join(sorted(qatum)),
            }
        )
        return env

    def _remove_scratch(self, worker: Mapping[str, Any]) -> None:
        scratch = worker.get("scratch")
        if scratch:
            shutil.rmtree(scratch, ignore_errors=True)

    def _lookup(self, worker_id: str) -> dict[str, Any]:
        worker = self._workers.get(worker_id)
        if worker is None:
            raise WorkerNotFound(f"unknown worker: {worker_id!r}")
        return worker

    # ------------------------------------------------------------------
    # Public contract
    # ------------------------------------------------------------------
    def spawn(
        self,
        *,
        worker_id: str,
        parent_epishu: str,
        task: str,
        command: Sequence[str],
        parent_qatum: Iterable[str],
        allowlist: Iterable[str],
        budget: Mapping[str, int],
        context: Mapping[str, Any] | None = None,
        qatum: Iterable[str] | None = None,
        ttl_s: float | None = None,
        trace_id: str | None = None,
        env: Mapping[str, str] | None = None,
    ) -> dict[str, Any]:
        _safe_id(worker_id, "worker_id")
        _safe_id(parent_epishu, "parent_epishu")
        if not isinstance(task, str) or not task:
            raise WorkerContractError("task must be a non-empty str")
        if isinstance(command, (str, bytes)):
            raise WorkerContractError("command must be a sequence of str")
        try:
            cmd = list(command)
        except TypeError:
            raise WorkerContractError("command must be a sequence of str") from None
        if not cmd or not all(isinstance(item, str) and item for item in cmd):
            raise WorkerContractError("command must be non-empty list[str]")
        if ttl_s is None:
            ttl = self.default_ttl_s
        else:
            if (
                isinstance(ttl_s, bool)
                or not isinstance(ttl_s, (int, float))
                or not math.isfinite(ttl_s)
                or ttl_s <= 0
            ):
                raise WorkerContractError("ttl_s must be a positive finite number")
            ttl = float(ttl_s)
        if trace_id is None:
            trace = uuid.uuid4().hex
        else:
            if not isinstance(trace_id, str) or not trace_id:
                raise WorkerContractError("trace_id must be a non-empty str")
            trace = trace_id

        parent_caps = _as_capabilities(parent_qatum, "parent_qatum")
        allowed = _as_capabilities(allowlist, "allowlist")
        ceiling = parent_caps & allowed
        if qatum is None:
            effective = ceiling - FORBIDDEN_CAPABILITIES
        else:
            requested = _as_capabilities(qatum, "qatum")
            extra = sorted(requested - ceiling)
            if extra:
                raise WorkerRightsError(
                    "qatum exceeds parent qatum or task allowlist: "
                    + ",".join(extra)
                )
            forbidden = sorted(requested & FORBIDDEN_CAPABILITIES)
            if forbidden:
                raise ForbiddenCapability(
                    "worker qatum contains forbidden capabilities: "
                    + ",".join(forbidden)
                )
            effective = requested
        budget_norm = _normalize_budget(budget)
        context_snapshot, context_sha = validate_context(
            context, max_bytes=self.max_context_bytes
        )
        task_sha = hashlib.sha256(task.encode("utf-8")).hexdigest()

        with self._lock:
            if parent_epishu in self._lost_parents:
                raise WorkerStateError(
                    f"parent {parent_epishu!r} is marked lost"
                )
            if worker_id in self._workers:
                raise WorkerContractError(
                    f"worker_id already exists: {worker_id!r}"
                )
            active = sum(
                1
                for worker in self._workers.values()
                if worker["parent_epishu"] == parent_epishu
                and worker["state"] in ACTIVE_STATES
            )
            if active >= self.max_workers_per_parent:
                raise WorkerLimitExceeded(
                    f"parent {parent_epishu!r} already has "
                    f"{active} active workers (limit "
                    f"{self.max_workers_per_parent})"
                )

            reservation_id = self.hisabu.reserve(
                worker_id=worker_id,
                parent_epishu=parent_epishu,
                task=task,
                budget=dict(budget_norm),
                ttl_s=ttl,
            )
            scratch = ""
            try:
                if self.scratch_root is not None:
                    self.scratch_root.mkdir(parents=True, exist_ok=True)
                scratch = tempfile.mkdtemp(
                    prefix=f"nemeq-worker-{worker_id}-",
                    dir=None if self.scratch_root is None else str(self.scratch_root),
                )
                os.chmod(scratch, 0o700)
                context_path = Path(scratch) / "context.json"
                context_path.write_text(
                    json.dumps(
                        context_snapshot,
                        ensure_ascii=False,
                        sort_keys=True,
                        allow_nan=False,
                    ),
                    encoding="utf-8",
                )
                os.chmod(context_path, 0o600)
                result_path = Path(scratch) / "result.json"
                child_env = self._child_env(
                    worker_id=worker_id,
                    parent_epishu=parent_epishu,
                    task=task,
                    trace_id=trace,
                    scratch=scratch,
                    context_path=str(context_path),
                    result_path=str(result_path),
                    qatum=effective,
                    extra=env,
                )
                pid = self.kernel.spawn(cmd, env=child_env, cwd=scratch)
            except BaseException:
                try:
                    self.hisabu.abort(reservation_id, reason="spawn_failed")
                except Exception:
                    pass
                if scratch:
                    shutil.rmtree(scratch, ignore_errors=True)
                raise

            created = self.clock()
            worker: dict[str, Any] = {
                "worker_id": worker_id,
                "parent_epishu": parent_epishu,
                "task": task,
                "task_sha256": task_sha,
                "trace_id": trace,
                "state": "running",
                "qatum": effective,
                "budget": budget_norm,
                "context_sha256": context_sha,
                "pid": pid,
                "created_at": created,
                "expires_at": created + ttl,
                "reservation_id": reservation_id,
                "exit_code": None,
                "claim": None,
                "reason": None,
                "error": None,
                "scratch": scratch,
                "result_path": str(result_path),
            }
            self._workers[worker_id] = worker
            self._emit(
                "spawn",
                worker_id=worker_id,
                parent_epishu=parent_epishu,
                trace_id=trace,
                qatum=sorted(effective),
                task_sha256=task_sha,
                context_sha256=context_sha,
                reservation_id=reservation_id,
                state="running",
            )
            return self._snapshot(worker)

    def get(self, worker_id: str) -> dict[str, Any] | None:
        with self._lock:
            worker = self._workers.get(worker_id)
            return None if worker is None else self._snapshot(worker)

    def list(
        self, *, parent_epishu: str | None = None, active_only: bool = False
    ) -> list[dict[str, Any]]:
        with self._lock:
            result: list[dict[str, Any]] = []
            for worker in self._workers.values():
                if parent_epishu is not None and worker["parent_epishu"] != parent_epishu:
                    continue
                if active_only and worker["state"] not in ACTIVE_STATES:
                    continue
                result.append(self._snapshot(worker))
            return result

    def can(self, worker_id: str, capability: str) -> bool:
        with self._lock:
            worker = self._lookup(worker_id)
            if capability in FORBIDDEN_CAPABILITIES:
                return False
            return capability in worker["qatum"]

    def cancel(
        self, worker_id: str, *, reason: str = "cancelled by parent"
    ) -> dict[str, Any]:
        with self._lock:
            worker = self._lookup(worker_id)
            if worker["state"] in TERMINAL_STATES or worker["state"] == "cancelling":
                return self._snapshot(worker)
            if worker["state"] != "running":
                raise WorkerStateError(
                    f"cancel is invalid for state {worker['state']!r}"
                )
            worker["state"] = "cancelling"
            worker["reason"] = reason
            self._signal(worker["pid"], signal.SIGTERM)
            self._emit(
                "cancel",
                worker_id=worker_id,
                parent_epishu=worker["parent_epishu"],
                trace_id=worker["trace_id"],
                reason=reason,
                state="cancelling",
            )
            return self._snapshot(worker)

    def reap(
        self, worker_id: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        with self._lock:
            worker = self._lookup(worker_id)
            if worker["state"] in TERMINAL_STATES:
                return self._snapshot(worker)
            if worker["state"] not in ACTIVE_STATES:
                raise WorkerStateError(
                    f"reap is invalid for state {worker['state']!r}"
                )
            try:
                reaped = self.kernel.reap(worker["pid"], timeout=timeout)
            except ReapTimeout:
                raise
            except ReapUnknown:
                raise WorkerStateError(
                    f"kernel does not know pid of worker {worker_id!r}"
                ) from None
            exit_code = reaped.get("exit_code")
            claim: dict[str, Any] | None = None
            error: str | None = None
            if worker["state"] != "cancelling":
                result_path = Path(worker["result_path"])
                if result_path.exists():
                    try:
                        claim = validate_claim(
                            json.loads(result_path.read_text(encoding="utf-8"))
                        )
                    except (OSError, ValueError, WorkerContractError) as exc:
                        error = f"invalid result claim: {exc}"
                        claim = None
            if worker["state"] == "cancelling":
                terminal = "cancelled"
                reason = worker["reason"] or "cancel requested"
            elif claim is not None:
                if claim["status"] == "completed" and exit_code != 0:
                    terminal = "failed"
                    reason = (
                        "completed claim with nonzero exit code "
                        f"{exit_code!r}"
                    )
                else:
                    terminal = claim["status"]
                    reason = claim["reason"] if terminal != "completed" else None
            else:
                terminal = "failed"
                if error is not None:
                    reason = error
                elif exit_code == 0:
                    reason = "worker exited without result claim"
                else:
                    reason = f"worker exited with code {exit_code!r}"

            worker["state"] = terminal
            worker["exit_code"] = exit_code
            worker["claim"] = claim
            worker["reason"] = reason
            worker["error"] = error
            usage = claim.get("usage") if claim is not None else None
            try:
                if terminal == "completed" or usage is not None:
                    self.hisabu.commit(
                        worker["reservation_id"], usage=usage
                    )
                else:
                    self.hisabu.abort(
                        worker["reservation_id"], reason=terminal
                    )
            finally:
                self._remove_scratch(worker)
                self._emit(
                    "result",
                    worker_id=worker_id,
                    parent_epishu=worker["parent_epishu"],
                    trace_id=worker["trace_id"],
                    state=terminal,
                    exit_code=exit_code,
                    claim=claim is not None,
                    claim_committed=False,
                )
            return self._snapshot(worker)

    def notify_parent_lost(self, parent_epishu: str) -> None:
        _safe_id(parent_epishu, "parent_epishu")
        with self._lock:
            self._lost_parents.add(parent_epishu)

    def sweep(self, *, now: float | None = None) -> list[dict[str, Any]]:
        with self._lock:
            moment = self.clock() if now is None else now
            candidates = [
                worker
                for worker in self._workers.values()
                if worker["state"] in ACTIVE_STATES
                and (
                    worker["expires_at"] <= moment
                    or worker["parent_epishu"] in self._lost_parents
                )
            ]
            orphaned: list[dict[str, Any]] = []
            for worker in candidates:
                exit_code: int | None = None
                self._signal(worker["pid"], signal.SIGTERM)
                try:
                    reaped = self.kernel.reap(
                        worker["pid"], timeout=self.kill_grace_s
                    )
                except ReapTimeout:
                    self._signal(worker["pid"], signal.SIGKILL)
                    try:
                        reaped = self.kernel.reap(
                            worker["pid"], timeout=self.kill_grace_s
                        )
                    except ReapTimeout:
                        raise WorkerStateError(
                            f"orphan reap timeout for worker "
                            f"{worker['worker_id']!r}"
                        ) from None
                except ReapUnknown:
                    reaped = {}
                exit_code = reaped.get("exit_code")
                reason = (
                    "parent_lost"
                    if worker["parent_epishu"] in self._lost_parents
                    else "ttl_expired"
                )
                worker["state"] = "orphaned"
                worker["exit_code"] = exit_code
                worker["reason"] = reason
                worker["claim"] = None
                worker["error"] = None
                try:
                    self.hisabu.abort(
                        worker["reservation_id"], reason=reason
                    )
                finally:
                    self._remove_scratch(worker)
                    self._emit(
                        "orphan_reap",
                        worker_id=worker["worker_id"],
                        parent_epishu=worker["parent_epishu"],
                        trace_id=worker["trace_id"],
                        reason=reason,
                        exit_code=exit_code,
                    )
                orphaned.append(self._snapshot(worker))
            return orphaned
