"""Квоты и ledger расхода.

Учёт — на каждом вызове, не в конце сессии (ARCHITECTURE §5, шаг ⑤).
Ledger append-only JSONL: строка на вызов, fsync после записи. Правок нет,
поэтому перезапуск процесса не теряет и не задваивает расход.

`reserve` — предварительная проверка по оценке, `commit` — фактический расход.
Оценка грубая (символы/4), но она нужна, чтобы не начать вызов, который
заведомо выйдет за суточный лимит.
"""

from __future__ import annotations

import fcntl
import json
import os
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from .errors import QuotaExceeded, ReservationExpired, ReservationUnknown


@dataclass
class Reservation:
    """Резерв до вызова: токены держатся до commit/rollback/истечения.

    state: `reserved` (активен), `committed` (исход списан в ledger),
    `rolled_back` (откачен). Истёкший резерв не блокирует квоту.
    """

    reservation_id: str
    agent: str
    tokens: int
    expires_at: float
    state: str = "reserved"


@dataclass(frozen=True)
class Quota:
    max_tokens_per_day: int | None = None
    max_requests_per_day: int | None = None
    max_tokens_per_call: int | None = None


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0

    @property
    def total(self) -> int:
        return self.prompt_tokens + self.completion_tokens + self.reasoning_tokens

    def to_dict(self) -> dict:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total,
        }


def _day_start_utc(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _seconds_to_utc_midnight(now: float) -> float:
    """Секунд до сброса суточного окна (UTC-полночь)."""
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    next_midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return (next_midnight - dt).total_seconds()


class QuotaStore:
    def __init__(
        self,
        ledger_path: str | Path,
        quotas: dict[str, Quota] | None = None,
        *,
        default: Quota | None = None,
        clock=time.time,
        reservation_ttl_s: float = 300.0,
    ) -> None:
        self.ledger_path = Path(ledger_path)
        self.quotas = dict(quotas or {})
        self.default = default
        self.clock = clock
        self.reservation_ttl_s = reservation_ttl_s
        self._lock = threading.Lock()
        self._reservations: dict[str, Reservation] = {}

    def _quota(self, agent: str) -> Quota | None:
        return self.quotas.get(agent, self.default)

    def _active_reservations(self, agent: str) -> list[Reservation]:
        now = self.clock()
        return [
            r for r in self._reservations.values()
            if r.agent == agent and r.state == "reserved" and now < r.expires_at
        ]

    def _entries(self) -> list[dict]:
        try:
            with self.ledger_path.open("r", encoding="utf-8") as handle:
                out = []
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        continue  # битая строка не должна ронять учёт
                return out
        except FileNotFoundError:
            return []

    def usage_since(self, agent: str, since: float) -> tuple[int, int]:
        """(requests, tokens) по агенту за окно."""
        requests = 0
        tokens = 0
        for entry in self._entries():
            if entry.get("agent") != agent:
                continue
            if float(entry.get("ts", 0)) < since:
                continue
            requests += 1
            tokens += int(entry.get("total_tokens", 0))
        return requests, tokens

    def would_deny(self, agent: str, estimated_tokens: int) -> QuotaExceeded | None:
        """Проверить лимиты без создания резерва (перед дедуп-кэшем)."""
        with self._lock:
            quota = self._quota(agent)
            if quota is None:
                return None
            if quota.max_tokens_per_call is not None and estimated_tokens > quota.max_tokens_per_call:
                return QuotaExceeded(agent, "max_tokens_per_call", 0, estimated_tokens)
            now = self.clock()
            retry_after = _seconds_to_utc_midnight(now)
            requests, tokens = self.usage_since(agent, _day_start_utc(now))
            active = self._active_reservations(agent)
            requests += len(active)
            tokens += sum(r.tokens for r in active)
            if quota.max_requests_per_day is not None and requests + 1 > quota.max_requests_per_day:
                return QuotaExceeded(agent, "max_requests_per_day", requests, 1, retry_after)
            if quota.max_tokens_per_day is not None and tokens + estimated_tokens > quota.max_tokens_per_day:
                return QuotaExceeded(agent, "max_tokens_per_day", tokens, estimated_tokens, retry_after)
            return None

    def reserve(self, agent: str, estimated_tokens: int,
                ttl: float | None = None) -> Reservation:
        """Резерв до вызова. Бросает QuotaExceeded при превышении.

        Возвращает резерв: после вызова — `commit_reservation` (факт)
        или `rollback` (отказ). Активные резервы учитываются в квоте,
        истёкшие — нет.
        """
        with self._lock:
            return self._reserve_locked(agent, estimated_tokens, ttl)

    def _reserve_locked(self, agent: str, estimated_tokens: int,
                        ttl: float | None = None) -> Reservation:
        quota = self._quota(agent)
        if quota is not None:
            if quota.max_tokens_per_call is not None and estimated_tokens > quota.max_tokens_per_call:
                raise QuotaExceeded(agent, "max_tokens_per_call", 0, estimated_tokens)

            now = self.clock()
            retry_after = _seconds_to_utc_midnight(now)
            requests, tokens = self.usage_since(agent, _day_start_utc(now))
            active = self._active_reservations(agent)
            requests += len(active)
            tokens += sum(r.tokens for r in active)
            if quota.max_requests_per_day is not None and requests + 1 > quota.max_requests_per_day:
                raise QuotaExceeded(agent, "max_requests_per_day", requests, 1, retry_after)
            if quota.max_tokens_per_day is not None and tokens + estimated_tokens > quota.max_tokens_per_day:
                raise QuotaExceeded(agent, "max_tokens_per_day", tokens, estimated_tokens, retry_after)

        reservation = Reservation(
            reservation_id=f"res_{uuid.uuid4().hex[:16]}",
            agent=agent,
            tokens=estimated_tokens,
            expires_at=self.clock() + (self.reservation_ttl_s if ttl is None else ttl),
        )
        self._reservations[reservation.reservation_id] = reservation
        return reservation

    def commit_reservation(self, reservation_id: str, tokens: int) -> Reservation:
        """Факт вместо оценки. Резерв уходит из активных; учёт ведёт ledger."""
        with self._lock:
            reservation = self._reservations.pop(reservation_id, None)
            if reservation is None or reservation.state != "reserved":
                raise ReservationUnknown(reservation_id)
            if self.clock() >= reservation.expires_at:
                raise ReservationExpired(reservation_id)
            reservation.state = "committed"
            reservation.tokens = tokens
            return reservation

    def rollback(self, reservation_id: str) -> Reservation:
        """Отказ до/без вызова: резерв снят, в квоте не числится."""
        with self._lock:
            reservation = self._reservations.pop(reservation_id, None)
            if reservation is None or reservation.state != "reserved":
                raise ReservationUnknown(reservation_id)
            if self.clock() >= reservation.expires_at:
                raise ReservationExpired(reservation_id)
            reservation.state = "rolled_back"
            return reservation

    def commit(self, record: dict) -> None:
        """Фактический расход. Append + fsync; каталог создаётся заранее."""
        with self._lock:
            self._commit_locked(record)

    def _commit_locked(self, record: dict) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(self.ledger_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
