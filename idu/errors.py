"""Типизированные ошибки llm-gateway.

Наружу не вылетает ни одно исключение: каждый отказ — значение `GatewayError`
с машинным `code`. Это требование MCP-03 (типизированная ошибка) и INVARIANTS
инварианта 10 (timeout = unknown).
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class GatewayError(Exception):
    """Базовый отказ gateway. `code` — стабильный машинный идентификатор."""

    code: str
    message: str
    retryable: bool = False

    def __str__(self) -> str:  # pragma: no cover - тривиально
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict:
        return {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }


class QatumDenied(GatewayError):
    def __init__(self, agent: str, capability: str = "llm.call") -> None:
        super().__init__(
            code="QatumDenied",
            message=f"agent {agent!r} has no capability {capability!r}",
            retryable=False,
        )
        self.agent = agent
        self.capability = capability


class QuotaExceeded(GatewayError):
    def __init__(
        self,
        agent: str,
        limit: str,
        used: int,
        requested: int,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(
            code="QuotaExceeded",
            message=(
                f"agent {agent!r} exceeded {limit}: used={used}, "
                f"requested={requested}"
            ),
            retryable=False,
        )
        self.agent = agent
        self.limit = limit
        # Секунд до сброса окна квоты; None — окно не суточное.
        self.retry_after = retry_after

    def to_dict(self) -> dict:
        payload = super().to_dict()
        if self.retry_after is not None:
            payload["retry_after"] = self.retry_after
        return payload


class BudgetDenied(GatewayError):
    """Отказ оплаты/бюджета: стоимость вне бюджета провайдера (402)."""

    def __init__(self, agent: str, detail: str) -> None:
        super().__init__(
            code="BudgetDenied",
            message=f"agent {agent!r} budget rejected: {detail}",
            retryable=False,
        )
        self.agent = agent


class LLMError(GatewayError):
    """Провайдер вернул ошибку. 5xx/429 помечаются как retryable."""

    def __init__(self, status: int, message: str, retryable: bool | None = None) -> None:
        if retryable is None:
            retryable = status == 429 or 500 <= status < 600
        super().__init__(
            code="LLMError",
            message=f"provider status {status}: {message}",
            retryable=retryable,
        )
        self.status = status


class TimeoutUnknown(GatewayError):
    """Таймаут вызова. Исход неизвестен: провайдер мог списать токены.

    Инвариант 10: это не «нет ответа» и не повод для безусловного повтора.
    Повтор допустим только с явным idempotency key на стороне вызывающего.
    """

    def __init__(self, timeout_s: float) -> None:
        super().__init__(
            code="TimeoutUnknown",
            message=f"no reply within {timeout_s:g}s; outcome unknown",
            retryable=False,
        )
        self.timeout_s = timeout_s


class IdempotencyConflict(GatewayError):
    """Тот же idempotency_key, но другой запрос: не перезапись, а конфликт."""

    def __init__(self, key: str) -> None:
        super().__init__(
            code="IdempotencyConflict",
            message=f"idempotency key {key!r} reused with different request",
            retryable=False,
        )
        self.key = key


class StaleEpoch(GatewayError):
    def __init__(self, epoch: int) -> None:
        super().__init__(
            code="StaleEpoch",
            message=f"stale epoch {epoch}",
            retryable=False,
        )
        self.epoch = epoch


class ReservationUnknown(GatewayError):
    """Резерв не найден (уже закоммичен, откачен или истёк)."""

    def __init__(self, reservation_id: str) -> None:
        super().__init__(
            code="ReservationUnknown",
            message=f"reservation {reservation_id!r} is not active",
            retryable=False,
        )
        self.reservation_id = reservation_id


class ReservationExpired(GatewayError):
    """Резерв истёк до commit/rollback: исход вызова неизвестен."""

    def __init__(self, reservation_id: str) -> None:
        super().__init__(
            code="ReservationExpired",
            message=f"reservation {reservation_id!r} expired before commit",
            retryable=False,
        )
        self.reservation_id = reservation_id


class ReservationConflict(GatewayError):
    """Повтор операции с другим исходом или запрещённый переход состояния."""

    def __init__(self, reservation_id: str, reason: str = "") -> None:
        detail = f": {reason}" if reason else ""
        super().__init__(
            code="ReservationConflict",
            message=f"reservation {reservation_id!r} conflict{detail}",
            retryable=False,
        )
        self.reservation_id = reservation_id
        self.reason = reason


class QuotaStoreUnavailable(GatewayError):
    """Hisabu/политики недоступны: новые платные вызовы запрещены (fail-closed)."""

    def __init__(self, detail: str = "") -> None:
        super().__init__(
            code="QuotaStoreUnavailable",
            message=f"quota store unavailable: {detail}" if detail else "quota store unavailable",
            retryable=True,
        )
        self.detail = detail
