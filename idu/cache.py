"""Кэш результатов llm.call.

Два бэкенда: в памяти (тесты) и durable JSONL (стенд, переживает рестарт).
Ключ — `(agent, idempotency_key)`; значение — fingerprint запроса и результат
в виде dict (сериализацию делает gateway). TTL и лимит записей ограничивают рост.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Protocol


class ResultCache(Protocol):
    def get(self, key: tuple[str, str]) -> tuple[str, dict] | None: ...

    def put(self, key: tuple[str, str], fingerprint: str, payload: dict) -> None: ...


class MemoryCache:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._data: dict[tuple[str, str], tuple[str, dict]] = {}

    def get(self, key: tuple[str, str]) -> tuple[str, dict] | None:
        with self._lock:
            return self._data.get(key)

    def put_pending(self, key: tuple[str, str], fingerprint: str) -> None:
        self.put(key, fingerprint, {"pending": True})

    def put(self, key: tuple[str, str], fingerprint: str, payload: dict) -> None:
        with self._lock:
            self._data[key] = (fingerprint, payload)


class FileCache:
    def __init__(self, path: str | Path, *, ttl_s: float = 86_400, max_entries: int = 10_000, clock=time.time) -> None:
        self.path = Path(path)
        self.ttl_s = ttl_s
        self.max_entries = max_entries
        self.clock = clock
        self._lock = threading.Lock()
        self._data: dict[tuple[str, str], tuple[float, str, dict]] = {}
        self._load()

    def _load(self) -> None:
        try:
            raw = self.path.read_text(encoding="utf-8").splitlines()
        except FileNotFoundError:
            return
        now = self.clock()
        for line in raw:
            if not line.strip():
                continue
            try:
                entry = json.loads(line)
                key = (entry["agent"], entry["key"])
                ts = float(entry["ts"])
                if now - ts > self.ttl_s:
                    continue
                self._data[key] = (ts, entry["fingerprint"], entry["result"])
            except (ValueError, KeyError, TypeError):
                continue

    def get(self, key: tuple[str, str]) -> tuple[str, dict] | None:
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            ts, fingerprint, payload = entry
            if self.clock() - ts > self.ttl_s:
                self._data.pop(key, None)
                return None
            return fingerprint, payload

    def put_pending(self, key: tuple[str, str], fingerprint: str) -> None:
        self.put(key, fingerprint, {"pending": True})

    def put(self, key: tuple[str, str], fingerprint: str, payload: dict) -> None:
        with self._lock:
            self._data[key] = (self.clock(), fingerprint, payload)
            if len(self._data) > self.max_entries:
                ordered = sorted(self._data.items(), key=lambda kv: kv[1][0], reverse=True)
                self._data = dict(ordered[: self.max_entries])
            self._rewrite()

    def _rewrite(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            for (agent, key), (ts, fingerprint, payload) in self._data.items():
                handle.write(
                    json.dumps(
                        {"agent": agent, "key": key, "ts": ts, "fingerprint": fingerprint, "result": payload},
                        ensure_ascii=False,
                        sort_keys=True,
                    )
                    + "\n"
                )
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, self.path)
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
