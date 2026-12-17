"""Типизированные ошибки Hisabu.

Каждый отказ — значение с машинным ``code``. Наружу не вылетает
необработанных ошибок хранилища: ``DbBusy`` — таймаут ``busy_timeout``,
остальные — нарушения контракта/политики. Секреты и тексты запросов в
сообщения не попадают.
"""

from __future__ import annotations

from typing import Any


def _scope_dict(scope: Any) -> Any:
    if scope is None:
        return None
    kind = getattr(scope, "kind", None)
    ident = getattr(scope, "id", None)
    if kind is not None and ident is not None:
        return {"kind": kind, "id": ident}
    return scope


class HisabuError(Exception):
    """Базовый отказ Hisabu."""

    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable

    def __str__(self) -> str:
        return self.message

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }


class QuotaExceeded(HisabuError):
    """Лимит одного из scope цепочки не позволяет создать резерв."""

    def __init__(
        self,
        scope: Any,
        metric: str,
        used: int,
        requested: int,
        retry_after: float | None = None,
    ) -> None:
        self.scope = scope
        self.metric = metric
        self.used = used
        self.requested = requested
        self.retry_after = retry_after
        super().__init__(
            "QuotaExceeded",
            f"scope {_scope_dict(scope)!r} exceeded {metric}: "
            f"used={used}, requested={requested}",
            retryable=False,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.update(
            {
                "scope": _scope_dict(self.scope),
                "metric": self.metric,
                "used": self.used,
                "requested": self.requested,
                "retry_after": self.retry_after,
            }
        )
        return payload


class ReservationExpired(HisabuError):
    def __init__(self, reservation_id: str) -> None:
        self.reservation_id = reservation_id
        super().__init__(
            "ReservationExpired",
            f"reservation {reservation_id!r} expired",
            retryable=False,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload["reservation_id"] = self.reservation_id
        return payload


class ReservationUnknown(HisabuError):
    def __init__(self, reservation_id: str) -> None:
        self.reservation_id = reservation_id
        super().__init__(
            "ReservationUnknown",
            f"reservation {reservation_id!r} is unknown",
            retryable=False,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload["reservation_id"] = self.reservation_id
        return payload


class ReservationConflict(HisabuError):
    def __init__(self, reservation_id: str, detail: str = "") -> None:
        self.reservation_id = reservation_id
        self.detail = detail
        message = f"reservation {reservation_id!r} conflict"
        if detail:
            message += f": {detail}"
        super().__init__("ReservationConflict", message, retryable=False)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload["reservation_id"] = self.reservation_id
        if self.detail:
            payload["detail"] = self.detail
        return payload


class PolicyMissing(HisabuError):
    def __init__(self, scope: Any = None) -> None:
        self.scope = scope
        message = "no policy for paid call"
        if scope is not None:
            message += f": scope {_scope_dict(scope)!r}"
        super().__init__("PolicyMissing", message, retryable=False)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload["scope"] = _scope_dict(self.scope)
        return payload


class PolicyStale(HisabuError):
    def __init__(self, current: str, expected: str) -> None:
        self.current = current
        self.expected = expected
        super().__init__(
            "PolicyStale",
            f"policy snapshot {current!r} is stale; current db version is {expected!r}",
            retryable=False,
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        payload.update({"current": self.current, "expected": self.expected})
        return payload


class DbBusy(HisabuError):
    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        message = "database is busy"
        if detail:
            message += f": {detail}"
        super().__init__("DbBusy", message, retryable=True)

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        if self.detail:
            payload["detail"] = self.detail
        return payload


class InvalidUsage(HisabuError):
    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        super().__init__(
            "InvalidUsage", detail or "invalid usage", retryable=False
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        if self.detail:
            payload["detail"] = self.detail
        return payload


class InvalidConfig(HisabuError):
    def __init__(self, detail: str = "") -> None:
        self.detail = detail
        super().__init__(
            "InvalidConfig", detail or "invalid configuration", retryable=False
        )

    def to_dict(self) -> dict[str, Any]:
        payload = super().to_dict()
        if self.detail:
            payload["detail"] = self.detail
        return payload
