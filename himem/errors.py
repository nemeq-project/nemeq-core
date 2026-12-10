"""Типизированные ошибки memory store (core#100a).

Наружу не вылетает ни одно сырое исключение: каждый отказ — значение
`MemoryError` с машинным `code`. Коды стабильны и маппятся наружу
(400/404/409/413) вызывающим слоем.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass
class MemoryError(Exception):
    """Базовый отказ store. `code` — стабильный машинный идентификатор."""

    code: str
    message: str

    def __str__(self) -> str:  # pragma: no cover - тривиально
        return f"{self.code}: {self.message}"

    def to_dict(self) -> dict:
        return {"code": self.code, "message": self.message}


class InvalidEpishu(MemoryError):
    def __init__(self, epishu_id: str) -> None:
        super().__init__(
            code="InvalidEpishu",
            message=f"epishu id {epishu_id!r} is empty, too long or has '/'",
        )
        self.epishu_id = epishu_id


class InvalidKey(MemoryError):
    def __init__(self, key: str, reason: str) -> None:
        super().__init__(
            code="InvalidKey",
            message=f"key {key!r}: {reason}",
        )
        self.key = key
        self.reason = reason


class ValueTooLarge(MemoryError):
    def __init__(self, size: int, limit: int) -> None:
        super().__init__(
            code="ValueTooLarge",
            message=f"value {size} bytes exceeds limit {limit}",
        )
        self.size = size
        self.limit = limit


class LimitExceeded(MemoryError):
    def __init__(self, epishu_id: str, limit: int) -> None:
        super().__init__(
            code="LimitExceeded",
            message=f"epishu {epishu_id!r} already holds {limit} facts",
        )
        self.epishu_id = epishu_id
        self.limit = limit


class NotFound(MemoryError):
    def __init__(self, epishu_id: str, key: str) -> None:
        super().__init__(
            code="NotFound",
            message=f"no fact {key!r} in epishu {epishu_id!r}",
        )
        self.epishu_id = epishu_id
        self.key = key
