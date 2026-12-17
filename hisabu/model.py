"""Модели Hisabu: scope-иерархия, политики, usage и резервы."""

from __future__ import annotations

import json
import math
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any

from .errors import InvalidConfig, InvalidUsage

SCOPE_KINDS = ("installation", "subsystem", "agent", "incarnation")
MAX_INT = 2**63 - 1
RESERVATION_STATES = (
    "reserved",
    "sent",
    "committed",
    "aborted",
    "expired",
    "unknown",
)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _validate_scope_id(ident: Any) -> str:
    if not isinstance(ident, str) or not ident or len(ident) > 256:
        raise InvalidConfig("scope id must be a non-empty string of at most 256 chars")
    if any(ord(char) < 32 for char in ident):
        raise InvalidConfig("scope id contains a control character")
    return ident


@dataclass(frozen=True)
class Scope:
    """Один уровень иерархии: installation → subsystem → agent → incarnation."""

    kind: str
    id: str

    def __post_init__(self) -> None:
        if self.kind not in SCOPE_KINDS:
            raise InvalidConfig(f"unknown scope kind {self.kind!r}")
        _validate_scope_id(self.id)

    def to_pair(self) -> list[str]:
        return [self.kind, self.id]

    @classmethod
    def from_pair(cls, pair: Any) -> Scope:
        if not isinstance(pair, (list, tuple)) or len(pair) != 2:
            raise InvalidConfig("scope pair must be [kind, id]")
        return cls(str(pair[0]), pair[1])


@dataclass(frozen=True)
class Quota:
    """Лимиты одного scope. None — нет лимита; 0 — лимит ноль."""

    max_tokens_per_day: int | None = None
    max_requests_per_day: int | None = None
    max_tokens_per_call: int | None = None

    def __post_init__(self) -> None:
        for name in ("max_tokens_per_day", "max_requests_per_day", "max_tokens_per_call"):
            value = getattr(self, name)
            if value is None:
                continue
            if not _is_int(value) or value < 0 or value > MAX_INT:
                raise InvalidConfig(f"{name} must be an int in 0..{MAX_INT} or None")


@dataclass(frozen=True)
class Policies:
    """Снапшот лимитов по scope; ключ — Scope, значение — Quota."""

    quotas: Mapping[Scope, Quota]

    def __post_init__(self) -> None:
        if not isinstance(self.quotas, Mapping):
            raise InvalidConfig("policies must be a mapping of Scope to Quota")
        clean: dict[Scope, Quota] = {}
        for scope, quota in self.quotas.items():
            if not isinstance(scope, Scope) or not isinstance(quota, Quota):
                raise InvalidConfig("policies keys must be Scope and values Quota")
            clean[scope] = quota
        object.__setattr__(self, "quotas", MappingProxyType(clean))

    def get(self, scope: Scope, default: Any = None) -> Any:
        return self.quotas.get(scope, default)

    def __getitem__(self, scope: Scope) -> Quota:
        return self.quotas[scope]

    def __contains__(self, scope: object) -> bool:
        return scope in self.quotas

    def __iter__(self) -> Iterator[Scope]:
        return iter(self.quotas)

    def __len__(self) -> int:
        return len(self.quotas)

    def items(self) -> Any:
        return self.quotas.items()


def _usage_int(name: str, value: Any) -> int:
    if not _is_int(value) or value < 0 or value > MAX_INT:
        raise InvalidUsage(f"{name} must be an int in 0..{MAX_INT}")
    return value


@dataclass(frozen=True)
class Usage:
    """Фактический расход вызова. cached не входит в total_tokens."""

    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    cost: float = 0.0
    currency: str = ""

    def __post_init__(self) -> None:
        prompt = _usage_int("prompt_tokens", self.prompt_tokens)
        completion = _usage_int("completion_tokens", self.completion_tokens)
        reasoning = _usage_int("reasoning_tokens", self.reasoning_tokens)
        _usage_int("cached_tokens", self.cached_tokens)
        if prompt + completion + reasoning > MAX_INT:
            raise InvalidUsage("total_tokens is out of range")
        cost = self.cost
        if isinstance(cost, bool) or not isinstance(cost, (int, float)):
            raise InvalidUsage("cost must be a finite non-negative number")
        try:
            cost = float(cost)
        except OverflowError:
            raise InvalidUsage("cost must be a finite non-negative number") from None
        if not math.isfinite(cost) or cost < 0:
            raise InvalidUsage("cost must be a finite non-negative number")
        object.__setattr__(self, "cost", cost)
        if not isinstance(self.currency, str) or any(
            ord(char) < 32 for char in self.currency
        ):
            raise InvalidUsage("currency must be a string without control chars")

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens + self.reasoning_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "cost": self.cost,
            "currency": self.currency,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Usage:
        if not isinstance(data, Mapping):
            raise InvalidUsage("usage must be a mapping")
        return cls(
            prompt_tokens=data.get("prompt_tokens", 0),
            completion_tokens=data.get("completion_tokens", 0),
            reasoning_tokens=data.get("reasoning_tokens", 0),
            cached_tokens=data.get("cached_tokens", 0),
            cost=data.get("cost", 0.0),
            currency=data.get("currency", ""),
        )


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    call_id: str
    attempt_id: int
    scope_chain: tuple[Scope, ...]
    estimated_tokens: int
    state: str
    created_at: float
    sent_at: float | None
    expires_at: float
    policy_version: str

    def __post_init__(self) -> None:
        if self.state not in RESERVATION_STATES:
            raise InvalidConfig(f"unknown reservation state {self.state!r}")

    @property
    def attempt_key(self) -> str:
        return f"{self.call_id}:{self.attempt_id}"

    @property
    def agent(self) -> str | None:
        return next((scope.id for scope in self.scope_chain if scope.kind == "agent"), None)

    @property
    def incarnation(self) -> str | None:
        return next(
            (scope.id for scope in self.scope_chain if scope.kind == "incarnation"), None
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "call_id": self.call_id,
            "attempt_id": self.attempt_id,
            "attempt_key": self.attempt_key,
            "scope_chain": [
                {"kind": scope.kind, "id": scope.id} for scope in self.scope_chain
            ],
            "agent": self.agent,
            "incarnation": self.incarnation,
            "estimated_tokens": self.estimated_tokens,
            "state": self.state,
            "created_at": self.created_at,
            "sent_at": self.sent_at,
            "expires_at": self.expires_at,
            "policy_version": self.policy_version,
        }


@dataclass(frozen=True)
class UsageSummary:
    scope: Scope
    since: float | None
    requests: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    reasoning_tokens: int = 0
    cached_tokens: int = 0
    total_tokens: int = 0
    cost: float = 0.0
    currency: str = ""
    reserved_requests: int = 0
    reserved_tokens: int = 0
    policy_version: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "scope": {"kind": self.scope.kind, "id": self.scope.id},
            "since": self.since,
            "requests": self.requests,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_tokens": self.cached_tokens,
            "total_tokens": self.total_tokens,
            "cost": self.cost,
            "currency": self.currency,
            "reserved_requests": self.reserved_requests,
            "reserved_tokens": self.reserved_tokens,
            "policy_version": self.policy_version,
        }


def validate_scope_chain(chain: Any) -> tuple[Scope, ...]:
    """Проверить цепочку scope и вернуть tuple.

    Цепочка непустая, начинается с installation, уровни идут строго по
    порядку SCOPE_KINDS без повторов. Пропуск промежуточных уровней допустим.
    """
    if not isinstance(chain, (list, tuple)) or not chain:
        raise InvalidConfig("scope_chain must be a non-empty tuple/list of Scope")
    previous = -1
    cleaned: list[Scope] = []
    for scope in chain:
        if not isinstance(scope, Scope):
            raise InvalidConfig("scope_chain must contain only Scope")
        index = SCOPE_KINDS.index(scope.kind)
        if index <= previous:
            raise InvalidConfig("scope_chain levels must be strictly ordered without repeats")
        previous = index
        cleaned.append(scope)
    if cleaned[0].kind != "installation":
        raise InvalidConfig("scope_chain must start with installation")
    return tuple(cleaned)


def encode_scope_chain(chain: tuple[Scope, ...]) -> str:
    cleaned = validate_scope_chain(chain)
    return json.dumps(
        [[scope.kind, scope.id] for scope in cleaned],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def decode_scope_chain(text: str) -> tuple[Scope, ...]:
    if not isinstance(text, str):
        raise InvalidConfig("scope_chain must be a JSON string")
    try:
        payload = json.loads(text)
    except ValueError as exc:
        raise InvalidConfig("scope_chain is not valid JSON") from exc
    if not isinstance(payload, list):
        raise InvalidConfig("scope_chain must be a JSON array")
    scopes = [Scope.from_pair(item) for item in payload]
    return validate_scope_chain(tuple(scopes))
