"""Лизы llm-gateway/awilu-egress (core#3b).

Один лиз = пара (provider, model), занятая одним awilu (агентом) на ttl.
Гарантия: пока лиз жив, другой awilu на ту же пару его не возьмёт —
конфликт 409 (`LeaseConflict`). Продление (`renew`) продлевает текущий
лиз того же владельца; освобождение (`release`) снимает его. Истёкший
лиз не блокирует: пару может занять любой.

Хранилище в памяти процесса gateway: лиз держит один egress-процесс,
дублировать его во внешнем журнале не нужно (рестарт = новые лизы).
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable

from .errors import GatewayError


class LeaseConflict(GatewayError):
    """Пару (provider, model) держит другой awilu: конфликт, 409."""

    def __init__(self, provider: str, model: str, holder: str) -> None:
        super().__init__(
            code="LeaseConflict",
            message=(
                f"lease on {provider}/{model} held by {holder!r}"
            ),
            retryable=False,
        )
        self.provider = provider
        self.model = model
        self.holder = holder


class LeaseUnknown(GatewayError):
    """Лиз не найден (уже освобождён или истёк)."""

    def __init__(self, lease_id: str) -> None:
        super().__init__(
            code="LeaseUnknown",
            message=f"lease {lease_id!r} is not held",
            retryable=False,
        )
        self.lease_id = lease_id


@dataclass(frozen=True)
class Lease:
    lease_id: str
    agent: str
    provider: str
    model: str
    issued_at: float
    expires_at: float

    def to_dict(self) -> dict:
        return {
            "lease_id": self.lease_id,
            "agent": self.agent,
            "provider": self.provider,
            "model": self.model,
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
        }


class LeaseStore:
    """Лизы по (provider, model). Потокобезопасно (lock на всё)."""

    def __init__(self, *, clock: Callable[[], float] = time.time,
                 default_ttl_s: float = 30.0) -> None:
        self.clock = clock
        self.default_ttl_s = default_ttl_s
        self._lock = threading.Lock()
        self._by_pair: dict[tuple[str, str], Lease] = {}
        self._by_id: dict[str, Lease] = {}

    def _ttl(self, ttl: float | None) -> float:
        return self.default_ttl_s if ttl is None else ttl

    def _live(self, lease: Lease) -> bool:
        return self.clock() < lease.expires_at

    def acquire(self, agent: str, provider: str, model: str,
                ttl: float | None = None) -> Lease:
        """Занять пару. Свой лиз — продление; чужой живой — LeaseConflict."""
        with self._lock:
            current = self._by_pair.get((provider, model))
            if current is not None and self._live(current):
                if current.agent == agent:
                    return self._renew_locked(current.lease_id, ttl)
                raise LeaseConflict(provider, model, current.agent)
            lease = Lease(
                lease_id=f"lease_{uuid.uuid4().hex[:16]}",
                agent=agent,
                provider=provider,
                model=model,
                issued_at=self.clock(),
                expires_at=self.clock() + self._ttl(ttl),
            )
            self._by_pair[(provider, model)] = lease
            self._by_id[lease.lease_id] = lease
            return lease

    def renew(self, lease_id: str, ttl: float | None = None) -> Lease:
        with self._lock:
            return self._renew_locked(lease_id, ttl)

    def _renew_locked(self, lease_id: str, ttl: float | None) -> Lease:
        lease = self._by_id.get(lease_id)
        if lease is None or not self._live(lease):
            raise LeaseUnknown(lease_id)
        renewed = Lease(
            lease_id=lease.lease_id,
            agent=lease.agent,
            provider=lease.provider,
            model=lease.model,
            issued_at=lease.issued_at,
            expires_at=self.clock() + self._ttl(ttl),
        )
        self._by_pair[(lease.provider, lease.model)] = renewed
        self._by_id[lease.lease_id] = renewed
        return renewed

    def release(self, lease_id: str) -> bool:
        """Снять лиз. Повторное освобождение — no-op (False)."""
        with self._lock:
            lease = self._by_id.pop(lease_id, None)
            if lease is None:
                return False
            pair = (lease.provider, lease.model)
            if self._by_pair.get(pair) is lease:
                del self._by_pair[pair]
            return True

    def get(self, lease_id: str) -> Lease | None:
        with self._lock:
            lease = self._by_id.get(lease_id)
            if lease is None or not self._live(lease):
                return None
            return lease

    def active(self, provider: str, model: str) -> Lease | None:
        with self._lock:
            lease = self._by_pair.get((provider, model))
            if lease is None or not self._live(lease):
                return None
            return lease
