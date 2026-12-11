"""Fencing-эпохи awilu в llm-gateway (core#3b).

У каждого awilu есть текущая эпоха (по умолчанию 0). Вызов со старым
epoch (< текущей) отвергается: `StaleEpoch`, наружу 409. `advance`
поднимает эпоху на 1 (fencing: sleep/revoke/перезапуск awilu) — после
этого старый awilu уже не пройдёт проверку.

Гейт в памяти процесса: эпоха живёт столько же, сколько egress-процесс.
"""

from __future__ import annotations

import threading

from .errors import StaleEpoch


class EpochGate:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._epochs: dict[str, int] = {}

    def current(self, agent: str) -> int:
        with self._lock:
            return self._epochs.get(agent, 0)

    def advance(self, agent: str) -> int:
        with self._lock:
            current = self._epochs.get(agent, 0) + 1
            self._epochs[agent] = current
            return current

    def check(self, agent: str, epoch: int) -> None:
        """Старый epoch → StaleEpoch. Ровный или будущий — проходит."""
        if epoch < self.current(agent):
            raise StaleEpoch(epoch)
