"""Адаптер Idu → Hisabu (G19-R2).

Собственного JSONL-ledger и in-memory резервов у Idu больше нет: источник
истины один — `hisabu.Hisabu` (SQLite/WAL, один ledger). Здесь только:
- per-agent `Quota` Idu → снапшот политик `Policies` для scope-иерархии
  `installation → subsystem(idu) → agent`;
- маппинг ошибок Hisabu в ошибки gateway (`QuotaExceeded` → 429,
  `QuotaStoreUnavailable` → 503);
- стабильный ключ попытки: `call_id = request_id`, `attempt_id` — номер
  платной попытки (0, 1, …), поэтому повтор не создаёт второй резерв.

Снапшот политик фиксируется при старте; агент без явной квоты получает
`default` (или «без лимита») в момент первого обращения. `policy_version`
выводится из конфигурации квот, поэтому одинаковые конфиги разных процессов
дают одну версию, а расхождение конфигов — fail-closed `PolicyStale`.
"""

from __future__ import annotations

import hashlib
import json
import math
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Mapping

from hisabu import (
    DbBusy,
    Hisabu,
    InvalidConfig as HisabuInvalidConfig,
    InvalidUsage as HisabuInvalidUsage,
    Policies,
    PolicyMissing,
    PolicyStale,
    Quota,
    QuotaExceeded as HisabuQuotaExceeded,
    Reservation as HisabuReservation,
    ReservationConflict as HisabuReservationConflict,
    ReservationExpired as HisabuReservationExpired,
    ReservationUnknown as HisabuReservationUnknown,
    Scope,
    Usage,
    UsageSummary,
)
from hisabu.snapshot import read_policy_snapshot

from .errors import (
    GatewayError,
    QuotaExceeded,
    QuotaStoreUnavailable,
    ReservationConflict,
    ReservationExpired,
    ReservationUnknown,
)


def _day_start_utc(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _seconds_to_utc_midnight(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    next_midnight = dt.replace(
        hour=0, minute=0, second=0, microsecond=0
    ) + timedelta(days=1)
    return max(0.0, (next_midnight - dt).total_seconds())


class QuotaStore:
    """Per-agent квоты Idu поверх единого Hisabu ledger.

    Конструктор сохраняет старую сигнатуру Idu (quotas/default/clock), но
    `db_path` — это SQLite-файл Hisabu, а не JSONL-ledger.
    """

    def __init__(
        self,
        db_path: str | Path,
        quotas: Mapping[str, Quota] | None = None,
        *,
        default: Quota | None = None,
        clock=time.time,
        installation: str = "nemeq",
        subsystem: str = "idu",
        policy_version: str = "",
        default_ttl_s: float = 300.0,
        max_call_timeout_s: float = 120.0,
        policy_snapshot: str | Path | None = None,
    ) -> None:
        if default is not None and not isinstance(default, Quota):
            raise ValueError("default quota must be Quota")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self.quotas: dict[str, Quota] = dict(quotas or {})
        for agent, quota in self.quotas.items():
            if not isinstance(agent, str) or not agent:
                raise ValueError("quota agent must be a non-empty string")
            if not isinstance(quota, Quota):
                raise ValueError(f"quota for {agent!r} must be Quota")
        self.default = default
        self.installation = str(installation)
        self.subsystem = str(subsystem)
        self._base_policy_version = str(policy_version or "idu")
        self._clock = clock
        self._lock = threading.RLock()
        self._known_agents: set[str] = set()
        self._snapshot: tuple | None = None
        self._policies_by_scope: dict[Scope, Quota] = {}
        self._current_version = ""
        self.db_path = Path(db_path)
        self._installation_scope = Scope("installation", self.installation)
        self._subsystem_scope = Scope("subsystem", self.subsystem)
        self._policy_snapshot = Path(policy_snapshot) if policy_snapshot else None
        if self._policy_snapshot is not None:
            policies, version = read_policy_snapshot(self._policy_snapshot)
            self._current_version = version
            self._policies_by_scope = dict(policies.quotas)
            self._snapshot = None
        else:
            self._build_initial_policies()
        self._hisabu = Hisabu(
            self.db_path,
            policies=Policies(dict(self._policies_by_scope)),
            policy_version=self._current_version,
            clock=clock,
            default_ttl_s=default_ttl_s,
            max_call_timeout_s=max_call_timeout_s,
            busy_timeout_ms=5000,
        )

    # ------------------------------------------------------------------
    # scope и снапшот политик
    # ------------------------------------------------------------------

    @staticmethod
    def _quota_tuple(quota: Quota | None) -> tuple | None:
        if quota is None:
            return None
        return (
            quota.max_tokens_per_day,
            quota.max_requests_per_day,
            quota.max_tokens_per_call,
        )

    def _base_snapshot(self) -> tuple:
        return (
            self.installation,
            self.subsystem,
            tuple(
                sorted(
                    (name, self._quota_tuple(quota))
                    for name, quota in self.quotas.items()
                )
            ),
            self._quota_tuple(self.default),
            self._base_policy_version,
        )

    def _version_for(self, base: tuple) -> str:
        compact = json.dumps(base, ensure_ascii=False, sort_keys=True)
        digest = hashlib.sha256(compact.encode("utf-8")).hexdigest()[:16]
        prefix = self._base_policy_version[:200]
        return f"{prefix}:{digest}"

    def _build_initial_policies(self) -> None:
        base = self._base_snapshot()
        self._current_version = self._version_for(base)
        self._policies_by_scope = self._build_policy_map()
        self._snapshot = (base, tuple(sorted(self._known_agents)))

    def _build_policy_map(self) -> dict[Scope, Quota]:
        policies: dict[Scope, Quota] = {
            self._installation_scope: Quota(),
            self._subsystem_scope: Quota(),
        }
        for agent, quota in self.quotas.items():
            policies[Scope("agent", agent)] = quota
        for agent in self._known_agents:
            if agent not in self.quotas:
                policies[Scope("agent", agent)] = self.default or Quota()
        return policies

    def _db_policy_version(self) -> str | None:
        try:
            connection = sqlite3.connect(str(self.db_path), timeout=5.0)
            try:
                row = connection.execute(
                    "SELECT value FROM meta WHERE key = 'policy_version'"
                ).fetchone()
                return None if row is None else str(row[0])
            finally:
                connection.close()
        except sqlite3.Error:
            return None

    def _sync_policies(self, agent: str) -> tuple[Scope, ...]:
        with self._lock:
            if self._policy_snapshot is not None:
                # read-only client: the snapshot is the single policy source
                return (
                    self._installation_scope,
                    self._subsystem_scope,
                    Scope("agent", agent),
                )
            self._known_agents.add(agent)
            base = self._base_snapshot()
            snapshot = (base, tuple(sorted(self._known_agents)))
            if snapshot != self._snapshot:
                new_version = self._version_for(base)
                if new_version == self._current_version:
                    # Меняется только набор известных агентов (политика
                    # выводится из base-снапшота). Чужой процесс с другой
                    # версией политик не должен быть перезаписан нами.
                    db_version = self._db_policy_version()
                    if db_version is not None and db_version != new_version:
                        raise PolicyStale(new_version, db_version)
                self._current_version = new_version
                self._policies_by_scope = self._build_policy_map()
                self._hisabu.set_policies(
                    Policies(dict(self._policies_by_scope)),
                    version=self._current_version,
                )
                self._snapshot = snapshot
            return (
                self._installation_scope,
                self._subsystem_scope,
                Scope("agent", agent),
            )

    def scope_chain(self, agent: str) -> tuple[Scope, Scope, Scope]:
        if not isinstance(agent, str) or not agent:
            raise ValueError("agent must be a non-empty string")
        return (
            self._installation_scope,
            self._subsystem_scope,
            Scope("agent", agent),
        )

    # ------------------------------------------------------------------
    # вспомогательное
    # ------------------------------------------------------------------

    def _now(self) -> float:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise QuotaStoreUnavailable("clock returned non-number")
        number = float(value)
        if not math.isfinite(number):
            raise QuotaStoreUnavailable("clock returned non-finite number")
        return number

    @staticmethod
    def _scope_name(scope: object) -> str | None:
        if isinstance(scope, Scope):
            return f"{scope.kind}:{scope.id}"
        return None

    def _map_quota_error(
        self, exc: HisabuQuotaExceeded, agent: str
    ) -> QuotaExceeded:
        error = QuotaExceeded(
            agent,
            exc.metric,
            exc.used,
            exc.requested,
            exc.retry_after,
        )
        scope = self._scope_name(exc.scope)
        if scope is not None:
            error.scope = scope
        return error

    @staticmethod
    def _unavailable(exc: Exception) -> QuotaStoreUnavailable:
        return QuotaStoreUnavailable(str(exc))

    @staticmethod
    def _map_reservation_error(exc: Exception) -> GatewayError:
        if isinstance(exc, HisabuReservationExpired):
            return ReservationExpired(exc.reservation_id)
        if isinstance(exc, HisabuReservationUnknown):
            return ReservationUnknown(exc.reservation_id)
        if isinstance(exc, HisabuReservationConflict):
            return ReservationConflict(exc.reservation_id, exc.detail)
        if isinstance(exc, (HisabuInvalidConfig, HisabuInvalidUsage)):
            return GatewayError(code=exc.code, message=exc.message)
        if isinstance(exc, DbBusy):
            return QuotaStoreUnavailable(str(exc))
        return QuotaStoreUnavailable(str(exc))

    # ------------------------------------------------------------------
    # API, используемое Gateway
    # ------------------------------------------------------------------

    def would_deny(self, agent: str, estimated_tokens: int) -> GatewayError | None:
        try:
            chain = self._sync_policies(agent)
            now = self._now()
            day_start = _day_start_utc(now)
            retry_after = _seconds_to_utc_midnight(now)
            for scope in chain:
                quota = self._policies_by_scope.get(scope)
                if quota is None:
                    return QuotaStoreUnavailable(
                        f"no policy for scope {scope.kind}:{scope.id}"
                    )
                if (
                    quota.max_tokens_per_call is not None
                    and estimated_tokens > quota.max_tokens_per_call
                ):
                    return self._quota_error(
                        agent, scope, "max_tokens_per_call", 0,
                        estimated_tokens, None,
                    )
                summary = self._hisabu.usage(scope, since=day_start)
                used_requests = summary.requests + summary.reserved_requests
                used_tokens = summary.total_tokens + summary.reserved_tokens
                if (
                    quota.max_requests_per_day is not None
                    and used_requests + 1 > quota.max_requests_per_day
                ):
                    return self._quota_error(
                        agent, scope, "requests_per_day",
                        used_requests, 1, retry_after,
                    )
                if (
                    quota.max_tokens_per_day is not None
                    and used_tokens + estimated_tokens > quota.max_tokens_per_day
                ):
                    return self._quota_error(
                        agent, scope, "tokens_per_day",
                        used_tokens, estimated_tokens, retry_after,
                    )
        except (PolicyMissing, PolicyStale, DbBusy) as exc:
            return self._unavailable(exc)
        except (HisabuInvalidConfig, HisabuInvalidUsage) as exc:
            return self._unavailable(exc)
        except sqlite3.Error as exc:
            return QuotaStoreUnavailable(str(exc))
        return None

    @staticmethod
    def _quota_error(
        agent: str,
        scope: Scope,
        metric: str,
        used: int,
        requested: int,
        retry_after: float | None,
    ) -> QuotaExceeded:
        error = QuotaExceeded(agent, metric, used, requested, retry_after)
        error.scope = f"{scope.kind}:{scope.id}"
        return error

    def reserve(
        self,
        agent: str,
        estimated_tokens: int,
        ttl: float | None = None,
        *,
        call_id: str | None = None,
        attempt_id: int = 0,
    ) -> HisabuReservation:
        try:
            chain = self._sync_policies(agent)
        except (PolicyMissing, PolicyStale, DbBusy) as exc:
            raise self._unavailable(exc) from exc
        if call_id is None:
            call_id = f"idu_{uuid.uuid4().hex}"
        ttl_value: float | None
        if ttl is None:
            ttl_value = None
        else:
            if isinstance(ttl, bool) or not isinstance(ttl, (int, float)):
                raise ValueError("ttl must be a number")
            ttl_value = max(float(ttl), self._hisabu.max_call_timeout_s)
        try:
            return self._hisabu.reserve(
                call_id=call_id,
                attempt_id=attempt_id,
                scope_chain=chain,
                estimated_tokens=estimated_tokens,
                ttl_s=ttl_value,
            )
        except HisabuQuotaExceeded as exc:
            raise self._map_quota_error(exc, agent) from exc
        except (PolicyMissing, PolicyStale, DbBusy) as exc:
            raise self._unavailable(exc) from exc
        except (HisabuInvalidConfig, HisabuInvalidUsage) as exc:
            raise self._unavailable(exc) from exc
        except HisabuReservationConflict as exc:
            raise self._map_reservation_error(exc) from exc

    def mark_sent(self, reservation_id: str) -> None:
        try:
            self._hisabu.mark_sent(reservation_id)
        except (
            HisabuReservationExpired,
            HisabuReservationUnknown,
            HisabuReservationConflict,
            DbBusy,
            HisabuInvalidConfig,
            HisabuInvalidUsage,
        ) as exc:
            raise self._map_reservation_error(exc) from exc

    def commit(
        self,
        reservation_id: str,
        *,
        usage: Usage,
        outcome: str | None = None,
        cost: float = 0.0,
        currency: str = "RUB",
        pricing_version: str = "",
        egress_call_id: str | None = None,
    ) -> None:
        try:
            usage_with_cost = Usage(
                prompt_tokens=usage.prompt_tokens,
                completion_tokens=usage.completion_tokens,
                reasoning_tokens=usage.reasoning_tokens,
                cached_tokens=usage.cached_tokens,
                cost=cost,
                currency=currency,
            )
            self._hisabu.commit(
                reservation_id,
                usage=usage_with_cost,
                pricing_version=pricing_version,
                outcome=outcome,
                egress_call_id=egress_call_id,
            )
        except (
            HisabuReservationExpired,
            HisabuReservationUnknown,
            HisabuReservationConflict,
            DbBusy,
            HisabuInvalidConfig,
            HisabuInvalidUsage,
        ) as exc:
            raise self._map_reservation_error(exc) from exc

    def abort(self, reservation_id: str, reason: str = "") -> None:
        try:
            self._hisabu.abort(reservation_id, reason=reason)
        except (
            HisabuReservationExpired,
            HisabuReservationUnknown,
            HisabuReservationConflict,
            DbBusy,
            HisabuInvalidConfig,
            HisabuInvalidUsage,
        ) as exc:
            raise self._map_reservation_error(exc) from exc

    def rollback(self, reservation_id: str) -> None:
        """Легаси-имя abort (оставлено для внешних вызывающих)."""
        self.abort(reservation_id)

    def sweep(self, now: float | None = None) -> list[HisabuReservation]:
        return self._hisabu.sweep(now=now)

    def reconcile(
        self,
        reservation_id: str,
        *,
        outcome: str,
        usage: Usage | None = None,
    ) -> None:
        try:
            self._hisabu.reconcile(reservation_id, outcome=outcome, usage=usage)
        except (
            HisabuReservationExpired,
            HisabuReservationUnknown,
            HisabuReservationConflict,
            DbBusy,
            HisabuInvalidConfig,
            HisabuInvalidUsage,
        ) as exc:
            raise self._map_reservation_error(exc) from exc

    def usage(self, agent_or_scope: str | Scope, *, since: float | None = None) -> UsageSummary:
        if isinstance(agent_or_scope, Scope):
            scope = agent_or_scope
        elif isinstance(agent_or_scope, str):
            scope = Scope("agent", agent_or_scope)
        else:
            raise ValueError("scope must be a Scope or agent name")
        return self._hisabu.usage(scope, since=since)

    def usage_since(self, agent: str, since: float) -> tuple[int, int]:
        summary = self.usage(agent, since=since)
        return summary.requests, summary.total_tokens

    def import_legacy(self, path: str | Path, *,
                      source_id: str | None = None):
        """Импорт старого Idu JSONL-ledger в единый Hisabu ledger."""
        from hisabu.legacy import import_legacy as _import_legacy

        # Idu — приоритетный источник при кросс-ledger дедупе (ADR §5).
        return _import_legacy(
            self._hisabu,
            path,
            source_id=source_id,
            scope_chain_for=lambda agent, _entry: self.scope_chain(agent or "legacy"),
            prefer_new=True,
        )

    def close(self) -> None:
        self._hisabu.close()
