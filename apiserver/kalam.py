"""Per-Kalam изоляция сессий (W2-1): счётчики пар `(kalam, epishu)`.

Инварианты:
- счётчик независим на каждую пару (kalam, epishu): другой Kalam не видит
  и не блокируется чужим расходом;
- лимит 100 сессий на пару (MVP_BOUNDARY §4): при превышении — 429
  `SessionLimit`; частичного эффекта нет (отказ ДО записи в стор);
- лимит освобождается удалением сессии (окно = время жизни сессии).

Состояние — в памяти процесса (как ui-api в MVP: на диске только
checkpoints; после рестарта счётчики обнуляются вместе с сессиями).
"""

from __future__ import annotations

DEFAULT_SESSION_LIMIT: int = 100


class SessionLimitError(Exception):
    """Превышение лимита сессий пары (kalam, epishu)."""

    def __init__(self, kalam: str, epishu: str, count: int, limit: int) -> None:
        self.kalam = kalam
        self.epishu = epishu
        self.count = count
        self.limit = limit
        super().__init__(
            f"session limit for ({kalam}, {epishu}) reached: {count}/{limit}"
        )


class SessionLimitStore:
    """Независимые счётчики сессий на пару (kalam, epishu)."""

    def __init__(self, limit: int = DEFAULT_SESSION_LIMIT) -> None:
        self.limit = int(limit)
        self._counts: dict[tuple[str, str], int] = {}

    def acquire(self, kalam: str, epishu: str) -> int:
        """Занять место под сессию. Превышение → SessionLimitError (429)."""
        key = (kalam, epishu)
        count = self._counts.get(key, 0)
        if count >= self.limit:
            raise SessionLimitError(kalam, epishu, count, self.limit)
        self._counts[key] = count + 1
        return count + 1

    def release(self, kalam: str, epishu: str) -> None:
        """Освободить место (удаление сессии). Безопасен к двойному вызову."""
        key = (kalam, epishu)
        count = self._counts.get(key, 0)
        if count <= 1:
            self._counts.pop(key, None)
        else:
            self._counts[key] = count - 1

    def count(self, kalam: str, epishu: str) -> int:
        return self._counts.get((kalam, epishu), 0)
