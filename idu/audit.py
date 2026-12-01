"""Аудит вызовов модели.

Пишем факт вызова, но не содержимое: ни промптов, ни ответов, ни ключей.
От промпта остаётся только sha256 — этого достаточно, чтобы связать вызов
с записью в других журналах, не раскрывая текст (P-01: секреты не пишутся;
MET-02: без ПД и промптов).
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path


def prompt_digest(messages: list[dict]) -> str:
    canonical = json.dumps(messages, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class AuditLog:
    def __init__(self, path: str | Path | None, *, clock=time.time) -> None:
        self.path = Path(path) if path else None
        self.clock = clock

    def write(self, record: dict) -> None:
        if self.path is None:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = dict(record)
        payload.setdefault("ts", self.clock())
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)
