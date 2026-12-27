"""Hisabu — единый учёт и резерв LLM-квот на SQLite/WAL.

Модуль импортируется в процесс владельца (Idu / llm-gateway) и не является
сетевым сервисом. На installation один файл БД ``hisabu.sqlite`` и один
append-only ledger. Транзакции ``BEGIN IMMEDIATE`` сериализуют писателей
между процессами; вызов провайдера выполняется вне транзакции.

Контракт и обоснование: docs/architecture/HISABU_ADR.md (nemeq-core).
"""

from __future__ import annotations

import json
import math
import grp
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

from .errors import (
    DbBusy,
    InvalidConfig,
    InvalidUsage,
    PolicyMissing,
    PolicyStale,
    QuotaExceeded,
    ReservationConflict,
    ReservationExpired,
    ReservationUnknown,
)
from .model import (
    MAX_INT,
    Policies,
    Quota,
    Reservation,
    Scope,
    Usage,
    UsageSummary,
    decode_scope_chain,
    encode_scope_chain,
    validate_scope_chain,
)

_SCOPE_TOKEN_CACHE = 1024


@lru_cache(maxsize=_SCOPE_TOKEN_CACHE)
def _scope_token(scope: Scope) -> str:
    """Компактная JSON-пара scope.

    Ledger хранит цепочку как ``[[kind,id],...]`` без пробелов; этот же
    фрагмент используется для точного поиска ``instr`` без парсинга строки.
    """
    return json.dumps([scope.kind, scope.id], ensure_ascii=False, separators=(",", ":"))


def _chain_json(chain: tuple[Scope, ...]) -> str:
    return "[" + ",".join(_scope_token(scope) for scope in chain) + "]"


def _day_start_utc(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def _seconds_to_utc_midnight(now: float) -> float:
    dt = datetime.fromtimestamp(now, tz=timezone.utc)
    next_midnight = dt.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return (next_midnight - dt).total_seconds()


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    code = getattr(exc, "sqlite_errorcode", None)
    if isinstance(code, int) and (code & 0xFF) in (5, 6):  # SQLITE_BUSY / SQLITE_LOCKED
        return True
    text = str(exc).lower()
    return "database is locked" in text or "database table is locked" in text or "busy" in text


def _validate_finite(name: str, value: Any, *, error: type[Exception]) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise error(f"{name} must be a finite number")
    try:
        number = float(value)
    except OverflowError:
        raise error(f"{name} must be a finite number") from None
    if not math.isfinite(number):
        raise error(f"{name} must be a finite number")
    return number


def _validate_int(name: str, value: Any, *, error: type[Exception]) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise error(f"{name} must be an integer")
    if value < 0 or value > MAX_INT:
        raise error(f"{name} out of range 0..{MAX_INT}")
    return value


def _validate_str(
    name: str,
    value: Any,
    *,
    error: type[Exception],
    max_length: int = 512,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise error(f"{name} must be a string")
    if not allow_empty and not value:
        raise error(f"{name} must not be empty")
    if len(value) > max_length:
        raise error(f"{name} is longer than {max_length}")
    if any(ord(char) < 32 for char in value):
        raise error(f"{name} contains a control character")
    return value


def _coerce_policies(value: Policies | Mapping[Scope, Quota] | None) -> Policies | None:
    if value is None:
        return None
    if isinstance(value, Policies):
        return value
    if isinstance(value, Mapping):
        return Policies(value)
    raise InvalidConfig("policies must be Policies or a mapping of Scope to Quota")


def _coerce_policies_required(value: Policies | Mapping[Scope, Quota]) -> Policies:
    policies = _coerce_policies(value)
    if policies is None:
        raise InvalidConfig("policies must not be None")
    return policies


class Hisabu:
    """Единый store + ledger LLM-квот.

    Все методы потокобезопасны. Несколько экземпляров/процессов могут
    открывать одну БД: проверка лимитов и вставка резерва выполняются в
    одной транзакции ``BEGIN IMMEDIATE``. Вызов провайдера — вне транзакции.
    """

    def __init__(
        self,
        path: str | Path,
        *,
        policies: Policies | Mapping[Scope, Quota] | None = None,
        policy_version: str = "",
        clock: Callable[[], float] = time.time,
        default_ttl_s: float = 300.0,
        max_call_timeout_s: float = 120.0,
        busy_timeout_ms: int = 5000,
        file_mode: int | None = None,
        file_group: str | None = None,
    ) -> None:
        if not callable(clock):
            raise InvalidConfig("clock must be callable")
        _validate_str("policy_version", policy_version, error=InvalidConfig, allow_empty=True, max_length=256)
        max_call_timeout = _validate_finite(
            "max_call_timeout_s", max_call_timeout_s, error=InvalidConfig
        )
        default_ttl = _validate_finite("default_ttl_s", default_ttl_s, error=InvalidConfig)
        if max_call_timeout < 0 or default_ttl < 0:
            raise InvalidConfig("ttl values must be non-negative")
        if default_ttl < max_call_timeout:
            raise InvalidConfig("default_ttl_s must be >= max_call_timeout_s")
        _validate_int("busy_timeout_ms", busy_timeout_ms, error=InvalidConfig)

        self.path = Path(path)
        # G19-R4 (#372, рефлексия 27.12): read-доступ apiserver к живой WAL-БД.
        # По умолчанию файл/каталог 0600 (как раньше). Групповой read-only:
        # NEMEQ_HISABU_DB_MODE=0640 + NEMEQ_HISABU_DB_GROUP=nemeq (или параметры):
        # файл и sidecars -wal/-shm получают mode и группу, apiserver (в группе
        # nemeq) читает их через mode=ro без записи.
        raw_mode = file_mode
        if raw_mode is None:
            env_mode = os.environ.get("NEMEQ_HISABU_DB_MODE", "").strip()
            if env_mode:
                try:
                    raw_mode = int(env_mode, 8)
                except ValueError as exc:
                    raise InvalidConfig(f"NEMEQ_HISABU_DB_MODE: {env_mode!r}") from exc
        self._file_mode = 0o600 if raw_mode is None else int(raw_mode)
        # запрет: group-write (020) и любые права для other (007) — читатель
        # получает максимум r-- группы (0640/0440), запись — только у владельца.
        if self._file_mode & 0o027:
            raise InvalidConfig("NEMEQ_HISABU_DB_MODE too broad (group-write/other)")
        group_name = file_group if file_group is not None else os.environ.get("NEMEQ_HISABU_DB_GROUP", "").strip()
        self._file_gid: int | None = None
        if group_name:
            try:
                self._file_gid = grp.getgrnam(str(group_name)).gr_gid
            except KeyError as exc:
                raise InvalidConfig(f"unknown group: {group_name!r}") from exc
        self._clock = clock
        self._policy_version = policy_version
        self._policies = _coerce_policies(policies)
        self.max_call_timeout_s = max_call_timeout
        self.default_ttl_s = default_ttl
        self._busy_timeout_ms = busy_timeout_ms
        self._lock = threading.RLock()
        self._closed = False

        parent = self.path.parent
        if not parent.exists():
            dir_mode = 0o750 if self._file_gid is not None else 0o700
            parent.mkdir(parents=True, mode=dir_mode, exist_ok=True)
            os.chmod(parent, dir_mode)
            if self._file_gid is not None:
                try:
                    os.chown(parent, -1, self._file_gid)
                except OSError:
                    pass

        # Создать файл с нужным режимом ДО открытия: SQLite наследует его режим
        # для WAL/SHM.
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR, self._file_mode)
        os.close(fd)
        os.chmod(self.path, self._file_mode)
        self._apply_group(self.path)

        self._conn = sqlite3.connect(
            str(self.path),
            isolation_level=None,
            check_same_thread=False,
            timeout=busy_timeout_ms / 1000.0,
        )
        self._conn.row_factory = sqlite3.Row
        try:
            self._conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            mode = self._conn.execute("PRAGMA journal_mode").fetchone()
            if mode is None or str(mode[0]).lower() != "wal":
                self._conn.execute("PRAGMA journal_mode = WAL")
            self._conn.execute("PRAGMA synchronous = FULL")
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._secure_sidecars()
            self._init_schema()
            # SQLite создаёт -wal/-shm лениво при первой записи (DDL выше) с
            # ownership процесса (primary gid писателя). Повторно применяем
            # mode+группу ПОСЛЕ появления sidecars — иначе apiserver (группа
            # nemeq, не nemeq-idu) не откроет живую WAL-БД mode=ro.
            self._secure_sidecars()
            self._seed_policy_version()
            self._secure_sidecars()
        except BaseException:
            self._conn.close()
            self._closed = True
            raise

    # ------------------------------------------------------------------ setup

    @property
    def policies(self) -> Policies | None:
        """Текущий in-memory снапшот политик."""
        return self._policies

    @property
    def policy_version(self) -> str:
        """Версия текущего снапшота политик."""
        return self._policy_version

    def _apply_group(self, path: str | os.PathLike[str]) -> None:
        if self._file_gid is None:
            return
        try:
            os.chown(path, -1, self._file_gid)
        except OSError:
            # не в группе/не владелец — не ломаем запуск (режим остаётся 0600-совместимым)
            pass

    def _secure_sidecars(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            target = str(self.path) + suffix
            try:
                os.chmod(target, self._file_mode)
                self._apply_group(target)
            except FileNotFoundError:
                pass

    def _init_schema(self) -> None:
        required = {
            "reservations",
            "ledger",
            "meta",
            "idx_ledger_ts",
            "idx_ledger_reservation",
            "idx_reservations_state",
        }
        present = {
            row[0]
            for row in self._conn.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table', 'index')"
            )
        }
        if required <= present:
            return
        with self._tx():
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS reservations (
                    reservation_id TEXT PRIMARY KEY,
                    call_id TEXT NOT NULL,
                    attempt_id INTEGER NOT NULL,
                    scope_chain TEXT NOT NULL,
                    agent TEXT,
                    incarnation TEXT,
                    estimated_tokens INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    sent_at REAL,
                    expires_at REAL NOT NULL,
                    policy_version TEXT NOT NULL,
                    UNIQUE(call_id, attempt_id)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS ledger (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    reservation_id TEXT NOT NULL,
                    call_id TEXT,
                    attempt_key TEXT,
                    egress_call_id TEXT,
                    legacy_ref TEXT,
                    scope_chain TEXT NOT NULL,
                    tokens_prompt INTEGER NOT NULL,
                    tokens_completion INTEGER NOT NULL,
                    tokens_reasoning INTEGER NOT NULL,
                    tokens_cached INTEGER NOT NULL,
                    total_tokens INTEGER NOT NULL,
                    requests INTEGER NOT NULL,
                    cost REAL NOT NULL,
                    currency TEXT NOT NULL,
                    pricing_version TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    outcome TEXT NOT NULL
                )
                """
            )
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
            )
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_ledger_ts ON ledger(ts)")
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_ledger_reservation ON ledger(reservation_id)"
            )
            self._conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_reservations_state "
                "ON reservations(state, expires_at)"
            )

    def _seed_policy_version(self) -> None:
        if self._policies is None:
            return
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", ("policy_version",)
        ).fetchone()
        if row is not None:
            return
        with self._tx():
            row = self._conn.execute(
                "SELECT value FROM meta WHERE key = ?", ("policy_version",)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                    ("policy_version", self._policy_version),
                )

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._conn.close()
            self._closed = True

    def __enter__(self) -> Hisabu:
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise InvalidConfig("hisabu connection is closed")

    # ------------------------------------------------------------- transaction

    @contextmanager
    def _tx(self) -> Iterator[None]:
        self._ensure_open()
        with self._lock:
            try:
                self._conn.execute("BEGIN IMMEDIATE")
            except sqlite3.OperationalError as exc:
                if _is_busy_error(exc):
                    raise DbBusy(str(exc)) from exc
                raise
            try:
                yield
            except sqlite3.OperationalError as exc:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if _is_busy_error(exc):
                    raise DbBusy(str(exc)) from exc
                raise
            except BaseException:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            else:
                try:
                    self._conn.execute("COMMIT")
                except sqlite3.OperationalError as exc:
                    try:
                        self._conn.execute("ROLLBACK")
                    except sqlite3.Error:
                        pass
                    if _is_busy_error(exc):
                        raise DbBusy(str(exc)) from exc
                    raise

    # ----------------------------------------------------------------- helpers

    def _now(self) -> float:
        return _validate_finite("clock()", self._clock(), error=InvalidConfig)

    def _resolve_ttl(self, ttl_s: float | None) -> float:
        if ttl_s is None:
            ttl = self.default_ttl_s
        else:
            ttl = _validate_finite("ttl_s", ttl_s, error=InvalidConfig)
        if ttl < self.max_call_timeout_s:
            raise InvalidConfig("ttl_s must be >= max_call_timeout_s")
        return ttl

    def _row_to_reservation(self, row: sqlite3.Row) -> Reservation:
        return Reservation(
            reservation_id=row["reservation_id"],
            call_id=row["call_id"],
            attempt_id=int(row["attempt_id"]),
            scope_chain=decode_scope_chain(row["scope_chain"]),
            estimated_tokens=int(row["estimated_tokens"]),
            state=row["state"],
            created_at=float(row["created_at"]),
            sent_at=None if row["sent_at"] is None else float(row["sent_at"]),
            expires_at=float(row["expires_at"]),
            policy_version=row["policy_version"] or "",
        )

    def _reservation_row(self, reservation_id: str) -> sqlite3.Row | None:
        return self._conn.execute(
            "SELECT * FROM reservations WHERE reservation_id = ?", (reservation_id,)
        ).fetchone()

    def _check_policy_version(self) -> None:
        row = self._conn.execute(
            "SELECT value FROM meta WHERE key = ?", ("policy_version",)
        ).fetchone()
        if row is None:
            self._conn.execute(
                "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                ("policy_version", self._policy_version),
            )
            return
        if row["value"] != self._policy_version:
            raise PolicyStale(self._policy_version, row["value"])

    def _used_for_scope(self, scope: Scope, day_start: float, now: float) -> tuple[int, int]:
        token = _scope_token(scope)
        ledger = self._conn.execute(
            "SELECT COALESCE(SUM(total_tokens), 0) AS tokens, "
            "COALESCE(SUM(requests), 0) AS requests "
            "FROM ledger WHERE ts >= ? AND instr(scope_chain, ?) > 0",
            (day_start, token),
        ).fetchone()
        reservations = self._conn.execute(
            "SELECT COALESCE(SUM(estimated_tokens), 0) AS tokens, COUNT(*) AS requests "
            "FROM reservations WHERE instr(scope_chain, ?) > 0 "
            "AND (state IN ('sent', 'unknown') "
            "     OR (state = 'reserved' AND expires_at > ?))",
            (token, now),
        ).fetchone()
        used_tokens = int(ledger["tokens"] or 0) + int(reservations["tokens"] or 0)
        used_requests = int(ledger["requests"] or 0) + int(reservations["requests"] or 0)
        return used_tokens, used_requests

    def _insert_ledger(
        self,
        reservation_row: sqlite3.Row,
        usage: Usage,
        pricing_version: str,
        outcome: str,
        now: float,
        *,
        egress_call_id: str | None = None,
        legacy_ref: str | None = None,
    ) -> None:
        attempt_key = f"{reservation_row['call_id']}:{int(reservation_row['attempt_id'])}"
        self._conn.execute(
            """
            INSERT INTO ledger(
                ts, reservation_id, call_id, attempt_key, egress_call_id, legacy_ref,
                scope_chain, tokens_prompt, tokens_completion, tokens_reasoning,
                tokens_cached, total_tokens, requests, cost, currency,
                pricing_version, policy_version, outcome
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                now,
                reservation_row["reservation_id"],
                reservation_row["call_id"],
                attempt_key,
                egress_call_id,
                legacy_ref,
                reservation_row["scope_chain"],
                int(usage.prompt_tokens),
                int(usage.completion_tokens),
                int(usage.reasoning_tokens),
                int(usage.cached_tokens),
                int(usage.total_tokens),
                1,
                float(usage.cost),
                usage.currency,
                pricing_version,
                reservation_row["policy_version"] or "",
                outcome,
            ),
        )

    def _ledger_result_matches(
        self,
        reservation_id: str,
        usage: Usage,
        *,
        pricing_version: str | None = None,
    ) -> bool:
        row = self._conn.execute(
            "SELECT * FROM ledger WHERE reservation_id = ? ORDER BY seq DESC LIMIT 1",
            (reservation_id,),
        ).fetchone()
        if row is None:
            return False
        if (
            int(row["tokens_prompt"]) != int(usage.prompt_tokens)
            or int(row["tokens_completion"]) != int(usage.completion_tokens)
            or int(row["tokens_reasoning"]) != int(usage.reasoning_tokens)
            or int(row["tokens_cached"]) != int(usage.cached_tokens)
            or int(row["total_tokens"]) != int(usage.total_tokens)
            or float(row["cost"]) != float(usage.cost)
            or (row["currency"] or "") != usage.currency
        ):
            return False
        if pricing_version is not None and (row["pricing_version"] or "") != pricing_version:
            return False
        return True

    def _commit_outcome(self, state: str, late: bool, usage: Usage) -> str:
        if late or state == "unknown":
            return "reconciled"
        if usage.total_tokens == 0 and usage.cached_tokens > 0:
            return "cached"
        return "ok"

    # -------------------------------------------------------------------- API

    def reserve(
        self,
        *,
        call_id: str,
        attempt_id: int = 0,
        scope_chain: tuple[Scope, ...],
        estimated_tokens: int,
        ttl_s: float | None = None,
    ) -> Reservation:
        """Создать резерв или вернуть существующий по (call_id, attempt_id).

        Проверка ``used + reserved + estimate`` по всей цепочке и вставка
        резерва выполняются в одной транзакции ``BEGIN IMMEDIATE``. Повтор с
        той же парой возвращает существующий резерв (в т.ч. уже закрытый).
        Новая платная попытка — ``attempt_id + 1``.
        """
        _validate_str("call_id", call_id, error=InvalidUsage)
        _validate_int("attempt_id", attempt_id, error=InvalidUsage)
        _validate_int("estimated_tokens", estimated_tokens, error=InvalidUsage)
        chain = validate_scope_chain(scope_chain)
        ttl = self._resolve_ttl(ttl_s)
        now = self._now()
        expires_at = now + ttl
        if not math.isfinite(expires_at):
            raise InvalidConfig("expires_at is not finite")

        with self._tx():
            existing = self._conn.execute(
                "SELECT * FROM reservations WHERE call_id = ? AND attempt_id = ?",
                (call_id, attempt_id),
            ).fetchone()
            if existing is not None:
                saved = self._row_to_reservation(existing)
                # Повтор с той же парой (call_id, attempt_id) должен совпадать по
                # параметрам: иначе это конфликт (нельзя обойти квоту, подменив
                # estimate/scope и получив прежний резерв).
                if saved.estimated_tokens != estimated_tokens or encode_scope_chain(saved.scope_chain) != encode_scope_chain(chain):
                    raise ReservationConflict(
                        saved.reservation_id,
                        "reserve parameters mismatch for (call_id, attempt_id)",
                    )
                return saved

            if self._policies is None:
                raise PolicyMissing(None)
            self._check_policy_version()

            quotas: list[tuple[Scope, Quota]] = []
            for scope in chain:
                quota = self._policies.get(scope)
                if quota is None:
                    raise PolicyMissing(scope)
                quotas.append((scope, quota))

            day_start = _day_start_utc(now)
            retry_after = _seconds_to_utc_midnight(now)
            for scope, quota in quotas:
                if (
                    quota.max_tokens_per_call is not None
                    and estimated_tokens > quota.max_tokens_per_call
                ):
                    raise QuotaExceeded(scope, "max_tokens_per_call", 0, estimated_tokens)
                used_tokens, used_requests = self._used_for_scope(scope, day_start, now)
                if (
                    quota.max_requests_per_day is not None
                    and used_requests + 1 > quota.max_requests_per_day
                ):
                    raise QuotaExceeded(scope, "requests_per_day", used_requests, 1, retry_after)
                if (
                    quota.max_tokens_per_day is not None
                    and used_tokens + estimated_tokens > quota.max_tokens_per_day
                ):
                    raise QuotaExceeded(
                        scope, "tokens_per_day", used_tokens, estimated_tokens, retry_after
                    )

            reservation_id = f"res_{uuid.uuid4().hex}"
            agent = next((scope.id for scope in chain if scope.kind == "agent"), None)
            incarnation = next((scope.id for scope in chain if scope.kind == "incarnation"), None)
            self._conn.execute(
                """
                INSERT INTO reservations(
                    reservation_id, call_id, attempt_id, scope_chain, agent, incarnation,
                    estimated_tokens, state, created_at, sent_at, expires_at, policy_version
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'reserved', ?, NULL, ?, ?)
                """,
                (
                    reservation_id,
                    call_id,
                    attempt_id,
                    _chain_json(chain),
                    agent,
                    incarnation,
                    estimated_tokens,
                    now,
                    expires_at,
                    self._policy_version,
                ),
            )
            row = self._reservation_row(reservation_id)
            assert row is not None
            return self._row_to_reservation(row)

    def mark_sent(self, reservation_id: str) -> None:
        """Зафиксировать намерение отправить вызов провайдеру.

        Вызывается ДО отправки. Повторный ``mark_sent`` для sent/unknown —
        no-op. Резерв с истёкшим TTL переводится в expired (ReservationExpired).
        """
        _validate_str("reservation_id", reservation_id, error=InvalidUsage)
        now = self._now()
        pending: ReservationExpired | None = None
        with self._tx():
            row = self._reservation_row(reservation_id)
            if row is None:
                raise ReservationUnknown(reservation_id)
            state = row["state"]
            if state == "reserved":
                if now >= float(row["expires_at"]):
                    self._conn.execute(
                        "UPDATE reservations SET state = 'expired' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                    pending = ReservationExpired(reservation_id)
                else:
                    self._conn.execute(
                        "UPDATE reservations SET state = 'sent', sent_at = ? "
                        "WHERE reservation_id = ?",
                        (now, reservation_id),
                    )
            elif state in ("sent", "unknown"):
                return
            elif state == "expired":
                raise ReservationExpired(reservation_id)
            else:
                raise ReservationConflict(
                    reservation_id, f"mark_sent is not allowed from state {state}"
                )
        if pending is not None:
            raise pending

    def commit(
        self,
        reservation_id: str,
        *,
        usage: Usage,
        pricing_version: str = "",
        outcome: str | None = None,
        egress_call_id: str | None = None,
    ) -> None:
        """Записать факт расхода и закрыть резерв.

        Допустимо из reserved/sent/unknown. Повтор с тем же результатом —
        no-op, с другим — ReservationConflict. Поздний commit после TTL для
        sent/unknown пишет ledger с outcome=reconciled; для expired — отказ.
        """
        _validate_str("reservation_id", reservation_id, error=InvalidUsage)
        if not isinstance(usage, Usage):
            raise InvalidUsage("usage must be a Usage instance")
        _validate_str(
            "pricing_version", pricing_version, error=InvalidConfig, allow_empty=True, max_length=256
        )
        if outcome is not None and outcome not in {
            "ok", "failed", "cached", "reconciled",
        }:
            raise InvalidConfig("outcome must be ok|failed|cached|reconciled")
        if egress_call_id is not None:
            _validate_str("egress_call_id", egress_call_id, error=InvalidConfig, max_length=512)
        now = self._now()
        pending: ReservationExpired | None = None
        with self._tx():
            row = self._reservation_row(reservation_id)
            if row is None:
                raise ReservationUnknown(reservation_id)
            state = row["state"]
            if state == "committed":
                if self._ledger_result_matches(
                    reservation_id, usage, pricing_version=pricing_version
                ):
                    return
                raise ReservationConflict(
                    reservation_id, "repeat commit differs from the recorded result"
                )
            if state == "aborted":
                raise ReservationConflict(reservation_id, "reservation was aborted")
            if state == "expired":
                raise ReservationExpired(reservation_id)
            if state == "reserved":
                if now >= float(row["expires_at"]):
                    self._conn.execute(
                        "UPDATE reservations SET state = 'expired' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                    pending = ReservationExpired(reservation_id)
                else:
                    final_outcome = outcome or self._commit_outcome(state, False, usage)
                    self._insert_ledger(
                        row, usage, pricing_version, final_outcome, now,
                        egress_call_id=egress_call_id,
                    )
                    self._conn.execute(
                        "UPDATE reservations SET state = 'committed' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
            elif state in ("sent", "unknown"):
                late = state == "unknown" or now >= float(row["expires_at"])
                final_outcome = "reconciled" if late else (
                    outcome or self._commit_outcome(state, late, usage)
                )
                self._insert_ledger(
                    row, usage, pricing_version, final_outcome, now,
                    egress_call_id=egress_call_id,
                )
                self._conn.execute(
                    "UPDATE reservations SET state = 'committed' WHERE reservation_id = ?",
                    (reservation_id,),
                )
            else:
                raise ReservationConflict(
                    reservation_id, f"commit is not allowed from state {state}"
                )
        if pending is not None:
            raise pending

    def abort(self, reservation_id: str, reason: str = "") -> None:
        """Отменить резерв, только если отправки точно не было (state=reserved).

        Повторный abort идемпотентен. После mark_sent — ReservationConflict.
        """
        _validate_str("reservation_id", reservation_id, error=InvalidUsage)
        _validate_str("reason", reason, error=InvalidConfig, allow_empty=True)
        now = self._now()
        pending: ReservationExpired | None = None
        with self._tx():
            row = self._reservation_row(reservation_id)
            if row is None:
                raise ReservationUnknown(reservation_id)
            state = row["state"]
            if state == "aborted":
                return
            if state == "reserved":
                if now >= float(row["expires_at"]):
                    self._conn.execute(
                        "UPDATE reservations SET state = 'expired' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                    pending = ReservationExpired(reservation_id)
                else:
                    self._conn.execute(
                        "UPDATE reservations SET state = 'aborted' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
            elif state in ("sent", "unknown"):
                raise ReservationConflict(
                    reservation_id, "abort is not allowed after mark_sent"
                )
            elif state == "expired":
                raise ReservationExpired(reservation_id)
            else:
                raise ReservationConflict(
                    reservation_id, f"abort is not allowed from state {state}"
                )
        if pending is not None:
            raise pending

    def sweep(self, now: float | None = None) -> list[Reservation]:
        """Истёкшие резервы: reserved→expired, sent→unknown.

        unknown не освобождает слот до reconcile: неизвестно, был ли расход.
        """
        current = self._now() if now is None else _validate_finite("now", now, error=InvalidConfig)
        transitioned: list[Reservation] = []
        with self._tx():
            rows = self._conn.execute(
                "SELECT * FROM reservations WHERE expires_at <= ? "
                "AND state IN ('reserved', 'sent') "
                "ORDER BY expires_at, reservation_id",
                (current,),
            ).fetchall()
            for row in rows:
                if row["state"] == "reserved" and row["sent_at"] is None:
                    new_state = "expired"
                else:
                    new_state = "unknown"
                self._conn.execute(
                    "UPDATE reservations SET state = ? WHERE reservation_id = ?",
                    (new_state, row["reservation_id"]),
                )
                transitioned.append(
                    replace(self._row_to_reservation(row), state=new_state)
                )
        return transitioned

    def reconcile(
        self,
        reservation_id: str,
        *,
        outcome: str,
        usage: Usage | None = None,
    ) -> None:
        """Сверка неизвестного исхода (unknown): consumed или not_consumed.

        consumed требует usage и пишет ledger (outcome=reconciled);
        not_consumed освобождает слот (state=expired). Повтор идемпотентен,
        расход при этом не удваивается.
        """
        _validate_str("reservation_id", reservation_id, error=InvalidUsage)
        if outcome not in ("consumed", "not_consumed"):
            raise InvalidConfig("outcome must be 'consumed' or 'not_consumed'")
        if outcome == "consumed":
            if usage is None:
                raise InvalidUsage("usage is required when outcome is 'consumed'")
            if not isinstance(usage, Usage):
                raise InvalidUsage("usage must be a Usage instance")
        else:
            if usage is not None:
                if not isinstance(usage, Usage):
                    raise InvalidUsage("usage must be a Usage instance")
                if usage.total_tokens != 0 or usage.cached_tokens != 0 or usage.cost != 0:
                    raise InvalidUsage("usage must be empty when outcome is 'not_consumed'")

        now = self._now()
        pending: ReservationExpired | None = None
        with self._tx():
            row = self._reservation_row(reservation_id)
            if row is None:
                raise ReservationUnknown(reservation_id)
            state = row["state"]

            if state == "committed":
                if outcome == "consumed" and self._ledger_result_matches(
                    reservation_id, usage  # type: ignore[arg-type]
                ):
                    return
                raise ReservationConflict(
                    reservation_id, "reservation is already committed"
                )
            if state == "aborted":
                raise ReservationConflict(reservation_id, "reservation was aborted")
            if state == "expired":
                if outcome == "not_consumed":
                    return
                raise ReservationExpired(reservation_id)

            if state == "unknown" or (
                state == "sent" and now >= float(row["expires_at"])
            ):
                if outcome == "consumed":
                    self._insert_ledger(
                        row, usage, "", "reconciled", now  # type: ignore[arg-type]
                    )
                    self._conn.execute(
                        "UPDATE reservations SET state = 'committed' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                else:
                    self._conn.execute(
                        "UPDATE reservations SET state = 'expired' WHERE reservation_id = ?",
                        (reservation_id,),
                    )
                return

            if state == "reserved" and now >= float(row["expires_at"]):
                self._conn.execute(
                    "UPDATE reservations SET state = 'expired' WHERE reservation_id = ?",
                    (reservation_id,),
                )
                if outcome == "not_consumed":
                    return
                pending = ReservationExpired(reservation_id)
            elif state in ("reserved", "sent"):
                raise ReservationConflict(
                    reservation_id, f"reconcile is not allowed from state {state}"
                )
            else:
                raise ReservationConflict(
                    reservation_id, f"reconcile is not allowed from state {state}"
                )
        if pending is not None:
            raise pending

    def usage(self, scope: Scope, *, since: float | None = None) -> UsageSummary:
        """Сводка фактов ledger по scope.

        ``since`` фильтрует только строки ledger. ``reserved_*`` — текущие
        активные резервы (reserved с неистёкшим TTL, sent, unknown) и от
        ``since`` не зависят: это состояние слота прямо сейчас.
        """
        if not isinstance(scope, Scope):
            raise InvalidConfig("scope must be a Scope")
        since_value: float | None = None
        if since is not None:
            since_value = _validate_finite("since", since, error=InvalidConfig)
        now = self._now()
        token = _scope_token(scope)
        where = "instr(scope_chain, ?) > 0"
        params: list[Any] = [token]
        if since_value is not None:
            where += " AND ts >= ?"
            params.append(since_value)

        with self._lock:
            self._ensure_open()
            row = self._conn.execute(
                "SELECT COALESCE(SUM(tokens_prompt), 0) AS prompt_tokens, "
                "COALESCE(SUM(tokens_completion), 0) AS completion_tokens, "
                "COALESCE(SUM(tokens_reasoning), 0) AS reasoning_tokens, "
                "COALESCE(SUM(tokens_cached), 0) AS cached_tokens, "
                "COALESCE(SUM(total_tokens), 0) AS total_tokens, "
                "COALESCE(SUM(requests), 0) AS requests, "
                "COALESCE(SUM(cost), 0) AS cost "
                f"FROM ledger WHERE {where}",
                params,
            ).fetchone()
            currencies = {
                item["currency"]
                for item in self._conn.execute(
                    f"SELECT DISTINCT currency FROM ledger WHERE {where}", params
                ).fetchall()
                if item["currency"]
            }
            reservations = self._conn.execute(
                "SELECT COALESCE(SUM(estimated_tokens), 0) AS tokens, COUNT(*) AS requests "
                "FROM reservations WHERE instr(scope_chain, ?) > 0 "
                "AND (state IN ('sent', 'unknown') "
                "     OR (state = 'reserved' AND expires_at > ?))",
                (token, now),
            ).fetchone()
            currency = next(iter(currencies)) if len(currencies) == 1 else ""

        return UsageSummary(
            scope=scope,
            since=since_value,
            requests=int(row["requests"] or 0),
            prompt_tokens=int(row["prompt_tokens"] or 0),
            completion_tokens=int(row["completion_tokens"] or 0),
            reasoning_tokens=int(row["reasoning_tokens"] or 0),
            cached_tokens=int(row["cached_tokens"] or 0),
            total_tokens=int(row["total_tokens"] or 0),
            cost=float(row["cost"] or 0.0),
            currency=currency,
            reserved_requests=int(reservations["requests"] or 0),
            reserved_tokens=int(reservations["tokens"] or 0),
            policy_version=self._policy_version,
        )

    def set_policies(self, policies: Policies | Mapping[Scope, Quota], *, version: str) -> None:
        """Зафиксировать новый снапшот политик и его version в БД.

        Действующие резервы не отменяются; новые reserve видят новый лимит.
        Другой экземпляр/процесс со старой версией получит PolicyStale.
        """
        policy_set = _coerce_policies_required(policies)
        _validate_str("version", version, error=InvalidConfig, allow_empty=True, max_length=256)
        with self._lock:
            self._ensure_open()
            with self._tx():
                self._conn.execute(
                    "INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)",
                    ("policy_version", version),
                )
            self._policies = policy_set
            self._policy_version = version
