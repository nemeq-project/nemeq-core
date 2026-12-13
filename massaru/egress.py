"""LLM egress: lease, reservation, usage ledger, effect_id и epoch (core#3b).

Инварианты:
- один активный lease на (awilu, provider, model); чужой владелец → 409;
- reservation держит квоту до commit/cancel/expire; commit пишет ledger;
- effect_id детерминирован, повтор не списывает второй раз;
- epoch — fencing: commit со старым epoch → 409;
- ledger не содержит prompt/текста и секретов.
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator


class EgressError(Exception):
    status = 400

    def __init__(self, message: str, **detail: Any) -> None:
        super().__init__(message)
        self.message = message
        self.detail = detail


class Conflict(EgressError):
    status = 409


class QuotaExceeded(Conflict):
    pass


class BudgetExceeded(EgressError):
    """Отказ бюджета/оплаты: превышен лимит стоимости (402)."""

    status = 402


class StaleEpoch(Conflict):
    pass


class LeaseNotFound(EgressError):
    status = 404


class ReservationNotFound(EgressError):
    status = 404


def new_id() -> str:
    return uuid.uuid4().hex


def effect_id(awilu: str, provider: str, model: str, args_digest: str,
              epoch: int) -> str:
    """Детерминированный id вызова (awilu+provider+model+args_digest+epoch)."""
    if not args_digest:
        raise EgressError("args_digest is required")
    payload = "\0".join([awilu, provider, model, args_digest, str(int(epoch))])
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def _now() -> float:
    return time.time()


def _fsync_dir(path: Path) -> None:
    try:
        fd = os.open(str(path), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:
        pass


def _atomic_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("w", encoding="utf-8") as handle:
        json.dump(data, handle, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)
    _fsync_dir(path.parent)


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return default


@dataclass
class Lease:
    lease_id: str
    awilu: str
    provider: str
    model: str
    owner: str
    created_at: float
    expires_at: float
    ttl_s: float

    def active(self, now: float) -> bool:
        return now < self.expires_at

    def to_dict(self) -> dict[str, Any]:
        return {"lease_id": self.lease_id, "awilu": self.awilu,
                "provider": self.provider, "model": self.model, "owner": self.owner,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "ttl_s": self.ttl_s}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Lease":
        return cls(lease_id=data["lease_id"], awilu=data["awilu"],
                   provider=data["provider"], model=data["model"],
                   owner=data["owner"], created_at=float(data["created_at"]),
                   expires_at=float(data["expires_at"]), ttl_s=float(data["ttl_s"]))


@dataclass
class Reservation:
    reservation_id: str
    lease_id: str
    awilu: str
    provider: str
    model: str
    tokens: int
    cost_rub: float
    created_at: float
    expires_at: float
    status: str = "reserved"  # reserved | committed | cancelled | expired
    effect: str | None = None
    overrun: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {"reservation_id": self.reservation_id, "lease_id": self.lease_id,
                "awilu": self.awilu, "provider": self.provider, "model": self.model,
                "tokens": self.tokens, "cost_rub": self.cost_rub,
                "created_at": self.created_at, "expires_at": self.expires_at,
                "status": self.status, "effect": self.effect,
                "overrun": self.overrun}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Reservation":
        return cls(reservation_id=data["reservation_id"],
                   lease_id=data["lease_id"], awilu=data["awilu"],
                   provider=data["provider"], model=data["model"],
                   tokens=int(data["tokens"]), cost_rub=float(data["cost_rub"]),
                   created_at=float(data["created_at"]),
                   expires_at=float(data["expires_at"]),
                   status=str(data.get("status") or "reserved"),
                   effect=data.get("effect"),
                   overrun=bool(data.get("overrun")))


@dataclass
class Usage:
    effect: str
    ts: float
    awilu: str
    provider: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    cost_rub: float
    lease_id: str
    reservation_id: str
    request_id: str
    epoch: int
    overrun: bool = False

    @property
    def tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def to_dict(self) -> dict[str, Any]:
        return {"effect_id": self.effect, "ts": self.ts, "awilu": self.awilu,
                "provider": self.provider, "model": self.model,
                "prompt_tokens": self.prompt_tokens,
                "completion_tokens": self.completion_tokens,
                "cost_rub": self.cost_rub, "lease_id": self.lease_id,
                "reservation_id": self.reservation_id,
                "request_id": self.request_id, "epoch": self.epoch,
                "overrun": self.overrun}


class EgressGateway:
    """Единая точка egress: lease → reservation → ledger."""

    def __init__(self, root: str | os.PathLike[str], *, current_epoch: int,
                 max_tokens: int = 0, max_cost_rub: float = 0.0,
                 reservation_ttl_s: float = 60.0) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.current_epoch = int(current_epoch)
        self.max_tokens = int(max_tokens)
        self.max_cost_rub = float(max_cost_rub)
        self.reservation_ttl_s = float(reservation_ttl_s)
        self.leases_path = self.root / "leases.json"
        self.reservations_path = self.root / "reservations.json"
        self.usage_path = self.root / "usage.json"
        self.ledger_dir = self.root / "usage"
        self.lock_path = self.root / "reservations.lock"
        self._lock_depth = 0
        self._lock_fd: int | None = None

    # ── locking ────────────────────────────────────────────────────────────
    @contextmanager
    def _locked(self) -> Iterator[None]:
        if self._lock_depth:
            self._lock_depth += 1
            try:
                yield
            finally:
                self._lock_depth -= 1
            return
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        self._lock_depth = 1
        self._lock_fd = fd
        try:
            yield
        finally:
            self._lock_depth = 0
            self._lock_fd = None
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def _leases(self) -> dict[str, Any]:
        return _read_json(self.leases_path, {"version": 0, "leases": {}})

    def _reservations(self) -> dict[str, Any]:
        return _read_json(self.reservations_path, {"version": 0, "reservations": {}})

    def _usage(self) -> dict[str, Any]:
        return _read_json(self.usage_path, {"version": 0, "effects": {},
                                            "totals": {"tokens": 0, "cost_rub": 0.0}})

    # ── epoch ──────────────────────────────────────────────────────────────
    def set_epoch(self, epoch: int) -> None:
        if int(epoch) < self.current_epoch:
            raise StaleEpoch("epoch cannot go back")
        self.current_epoch = int(epoch)

    def check_epoch(self, epoch: int) -> None:
        if int(epoch) != self.current_epoch:
            raise StaleEpoch(
                f"stale epoch {epoch}: current {self.current_epoch}")

    # ── leases ─────────────────────────────────────────────────────────────
    def _active_lease(self, data: dict[str, Any], awilu: str, provider: str,
                      model: str, now: float) -> tuple[str, Lease] | None:
        for lease_id, raw in (data.get("leases") or {}).items():
            lease = Lease.from_dict(raw)
            if (lease.awilu, lease.provider, lease.model) == (awilu, provider, model) \
                    and lease.active(now):
                return lease_id, lease
        return None

    def acquire_lease(self, awilu: str, provider: str, model: str, owner: str, *,
                      ttl_s: float = 300.0, now: float | None = None) -> Lease:
        for name, value in (("awilu", awilu), ("provider", provider),
                            ("model", model), ("owner", owner)):
            if not str(value or "").strip():
                raise EgressError(f"{name} is required")
        if ttl_s <= 0:
            raise EgressError("ttl_s must be > 0")
        current = _now() if now is None else now
        with self._locked():
            data = self._leases()
            held = self._active_lease(data, awilu, provider, model, current)
            if held is not None:
                _, lease = held
                raise Conflict(
                    f"lease already held for {awilu}/{provider}/{model} "
                    f"by {lease.owner}", lease_id=lease.lease_id,
                    owner=lease.owner)
            lease = Lease(new_id(), awilu, provider, model, owner, current,
                          current + ttl_s, ttl_s)
            data.setdefault("leases", {})[lease.lease_id] = lease.to_dict()
            data["version"] = int(data.get("version", 0)) + 1
            _atomic_json(self.leases_path, data)
            return lease

    def renew_lease(self, lease_id: str, owner: str, *,
                    ttl_s: float | None = None,
                    now: float | None = None) -> Lease:
        current = _now() if now is None else now
        with self._locked():
            data = self._leases()
            raw = (data.get("leases") or {}).get(lease_id)
            if raw is None:
                raise LeaseNotFound(f"lease {lease_id} not found")
            lease = Lease.from_dict(raw)
            if lease.owner != owner:
                raise Conflict("lease owner mismatch")
            if not lease.active(current):
                raise Conflict("lease expired")
            ttl = lease.ttl_s if ttl_s is None else float(ttl_s)
            if ttl <= 0:
                raise EgressError("ttl_s must be > 0")
            lease = Lease(lease.lease_id, lease.awilu, lease.provider, lease.model,
                          lease.owner, lease.created_at, current + ttl, ttl)
            data["leases"][lease_id] = lease.to_dict()
            data["version"] = int(data.get("version", 0)) + 1
            _atomic_json(self.leases_path, data)
            return lease

    def release_lease(self, lease_id: str, owner: str) -> None:
        with self._locked():
            data = self._leases()
            raw = (data.get("leases") or {}).get(lease_id)
            if raw is None:
                raise LeaseNotFound(f"lease {lease_id} not found")
            lease = Lease.from_dict(raw)
            if lease.owner != owner:
                raise Conflict("lease owner mismatch")
            del data["leases"][lease_id]
            data["version"] = int(data.get("version", 0)) + 1
            _atomic_json(self.leases_path, data)

    # ── reservations ───────────────────────────────────────────────────────
    def _reserved_totals(self, data: dict[str, Any], now: float) -> tuple[int, float]:
        tokens = 0
        cost = 0.0
        for raw in (data.get("reservations") or {}).values():
            reservation = Reservation.from_dict(raw)
            if reservation.status == "reserved" and reservation.expires_at > now:
                tokens += reservation.tokens
                cost += reservation.cost_rub
        return tokens, cost

    def would_deny(self, tokens: int, cost_rub: float = 0.0, *,
                   now: float | None = None) -> EgressError | None:
        """Отказ ДО reserve/дедупа: тот же расчёт, без создания резерва.

        Возвращает QuotaExceeded/BudgetExceeded или None. Нужен, чтобы
        повтор эффекта не возвращал кэш в обход лимита.
        """
        if int(tokens) < 0 or float(cost_rub) < 0:
            raise EgressError("tokens/cost_rub must be >= 0")
        current = _now() if now is None else now
        with self._locked():
            data = self._reservations()
            reserved_tokens, reserved_cost = self._reserved_totals(data, current)
            usage = self._usage()
            totals = usage.get("totals") or {}
            used_tokens = int(totals.get("tokens") or 0)
            used_cost = float(totals.get("cost_rub") or 0.0)
            if self.max_tokens and used_tokens + reserved_tokens + int(tokens) > self.max_tokens:
                return QuotaExceeded(
                    f"token quota exceeded: used {used_tokens} + reserved "
                    f"{reserved_tokens} + request {tokens} > {self.max_tokens}")
            if self.max_cost_rub and used_cost + reserved_cost + float(cost_rub) > self.max_cost_rub:
                return BudgetExceeded(
                    f"cost quota exceeded: used {used_cost} + reserved "
                    f"{reserved_cost} + request {cost_rub} > {self.max_cost_rub}")
            return None

    def reserve(self, lease_id: str, tokens: int, cost_rub: float, *,
                now: float | None = None) -> Reservation:
        if int(tokens) < 0 or float(cost_rub) < 0:
            raise EgressError("tokens/cost_rub must be >= 0")
        current = _now() if now is None else now
        with self._locked():
            leases = self._leases()
            raw = (leases.get("leases") or {}).get(lease_id)
            if raw is None:
                raise LeaseNotFound(f"lease {lease_id} not found")
            lease = Lease.from_dict(raw)
            if not lease.active(current):
                raise Conflict("lease expired")
            data = self._reservations()
            reserved_tokens, reserved_cost = self._reserved_totals(data, current)
            usage = self._usage()
            totals = usage.get("totals") or {}
            used_tokens = int(totals.get("tokens") or 0)
            used_cost = float(totals.get("cost_rub") or 0.0)
            if self.max_tokens and used_tokens + reserved_tokens + int(tokens) > self.max_tokens:
                raise QuotaExceeded(
                    f"token quota exceeded: used {used_tokens} + reserved "
                    f"{reserved_tokens} + request {tokens} > {self.max_tokens}")
            if self.max_cost_rub and used_cost + reserved_cost + float(cost_rub) > self.max_cost_rub:
                raise BudgetExceeded(
                    f"cost quota exceeded: used {used_cost} + reserved "
                    f"{reserved_cost} + request {cost_rub} > {self.max_cost_rub}")
            reservation = Reservation(
                new_id(), lease_id, lease.awilu, lease.provider, lease.model,
                int(tokens), float(cost_rub), current,
                current + self.reservation_ttl_s)
            data.setdefault("reservations", {})[reservation.reservation_id] = \
                reservation.to_dict()
            data["version"] = int(data.get("version", 0)) + 1
            _atomic_json(self.reservations_path, data)
            return reservation

    def _find_reservation(self, data: dict[str, Any], reservation_id: str) -> Reservation:
        raw = (data.get("reservations") or {}).get(reservation_id)
        if raw is None:
            raise ReservationNotFound(f"reservation {reservation_id} not found")
        return Reservation.from_dict(raw)

    def cancel_reservation(self, reservation_id: str, *,
                           now: float | None = None) -> Reservation:
        current = _now() if now is None else now
        with self._locked():
            data = self._reservations()
            reservation = self._find_reservation(data, reservation_id)
            if reservation.status != "reserved":
                raise Conflict(f"reservation is {reservation.status}")
            reservation.status = "cancelled"
            data["reservations"][reservation_id] = reservation.to_dict()
            data["version"] = int(data.get("version", 0)) + 1
            _atomic_json(self.reservations_path, data)
            return reservation

    def expire_reservations(self, *, now: float | None = None) -> int:
        current = _now() if now is None else now
        with self._locked():
            data = self._reservations()
            expired = 0
            for reservation_id, raw in (data.get("reservations") or {}).items():
                reservation = Reservation.from_dict(raw)
                if reservation.status == "reserved" and reservation.expires_at <= current:
                    reservation.status = "expired"
                    data["reservations"][reservation_id] = reservation.to_dict()
                    expired += 1
            if expired:
                data["version"] = int(data.get("version", 0)) + 1
                _atomic_json(self.reservations_path, data)
            return expired

    def reconcile(self, *, now: float | None = None) -> dict[str, int]:
        """Crash recovery: снять истёкшие lease и reservation (T-29)."""
        current = _now() if now is None else now
        leases_expired = 0
        with self._locked():
            leases = self._leases()
            for lease_id, raw in list((leases.get("leases") or {}).items()):
                lease = Lease.from_dict(raw)
                if lease.expires_at <= current:
                    del leases["leases"][lease_id]
                    leases_expired += 1
            if leases_expired:
                leases["version"] = int(leases.get("version", 0)) + 1
                _atomic_json(self.leases_path, leases)
            reservations = self._reservations()
            reservations_expired = 0
            for reservation_id, raw in list((reservations.get("reservations") or {}).items()):
                reservation = Reservation.from_dict(raw)
                if reservation.status == "reserved" and reservation.expires_at <= current:
                    reservation.status = "expired"
                    reservations["reservations"][reservation_id] = reservation.to_dict()
                    reservations_expired += 1
            if reservations_expired:
                reservations["version"] = int(reservations.get("version", 0)) + 1
                _atomic_json(self.reservations_path, reservations)
        return {"leases_expired": leases_expired,
                "reservations_expired": reservations_expired}

    # ── usage / commit ─────────────────────────────────────────────────────
    def _ledger_path(self, now: float) -> Path:
        day = datetime.fromtimestamp(now, tz=timezone.utc).strftime("%Y%m%d")
        return self.ledger_dir / f"{day}.jsonl"

    def _append_ledger(self, usage: Usage) -> None:
        path = self._ledger_path(usage.ts)
        path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(usage.to_dict(), ensure_ascii=False, sort_keys=True,
                          separators=(",", ":"))
        with path.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        _fsync_dir(path.parent)

    def commit(self, reservation_id: str, *, epoch: int, effect: str,
               prompt_tokens: int, completion_tokens: int, cost_rub: float,
               request_id: str, now: float | None = None) -> dict[str, Any]:
        """Commit резерва: epoch → effect dedupe → ledger → totals."""
        self.check_epoch(epoch)
        if not effect:
            raise EgressError("effect_id is required")
        for name, value in (("prompt_tokens", prompt_tokens),
                            ("completion_tokens", completion_tokens)):
            if int(value) < 0:
                raise EgressError(f"{name} must be >= 0")
        current = _now() if now is None else now
        with self._locked():
            data = self._reservations()
            reservation = self._find_reservation(data, reservation_id)
            if reservation.status != "reserved":
                raise Conflict(f"reservation is {reservation.status}")
            if reservation.expires_at <= current:
                reservation.status = "expired"
                data["reservations"][reservation_id] = reservation.to_dict()
                _atomic_json(self.reservations_path, data)
                raise Conflict("reservation expired")
            usage_data = self._usage()
            effects = usage_data.setdefault("effects", {})
            if effect in effects:
                existing = dict(effects[effect])
                existing["duplicate"] = True
                reservation.status = "committed"
                reservation.effect = effect
                data["reservations"][reservation_id] = reservation.to_dict()
                data["version"] = int(data.get("version", 0)) + 1
                _atomic_json(self.reservations_path, data)
                return existing
            actual_tokens = int(prompt_tokens) + int(completion_tokens)
            overrun = (self.max_tokens and actual_tokens > reservation.tokens) or \
                      (self.max_cost_rub and float(cost_rub) > reservation.cost_rub)
            entry = Usage(
                effect=effect, ts=current, awilu=reservation.awilu,
                provider=reservation.provider, model=reservation.model,
                prompt_tokens=int(prompt_tokens),
                completion_tokens=int(completion_tokens),
                cost_rub=float(cost_rub), lease_id=reservation.lease_id,
                reservation_id=reservation_id, request_id=request_id,
                epoch=int(epoch), overrun=bool(overrun))
            reservation.status = "committed"
            reservation.effect = effect
            reservation.overrun = bool(overrun)
            data["reservations"][reservation_id] = reservation.to_dict()
            effects[effect] = entry.to_dict()
            totals = usage_data.setdefault("totals", {"tokens": 0, "cost_rub": 0.0})
            totals["tokens"] = int(totals.get("tokens") or 0) + entry.tokens
            totals["cost_rub"] = float(totals.get("cost_rub") or 0.0) + entry.cost_rub
            usage_data["version"] = int(usage_data.get("version", 0)) + 1
            _atomic_json(self.reservations_path, data)
            _atomic_json(self.usage_path, usage_data)
            self._append_ledger(entry)
            return entry.to_dict()

    def usage(self, effect: str) -> dict[str, Any] | None:
        return (self._usage().get("effects") or {}).get(effect)
