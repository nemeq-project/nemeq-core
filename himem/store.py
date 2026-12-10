"""Durable-память Epishu: JSONL append+fsync, ключ `(epishu_id, key)`.

Источник истины — журнал `<root>/<epishu_id>/memory.jsonl`: каждая запись
`{"op": "put"|"delete", ...}` дописывается и fsync'ится; при старте журнал
воспроизводится (последняя op побеждает). Лимиты: key ≤ 128 байт,
value ≤ 4 КиБ, ≤ 1000 ключей на epishu, TTL нет. Атомарность на уровне
одного writer-а на epishu-каталог.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from himem.errors import (
    InvalidEpishu,
    InvalidKey,
    LimitExceeded,
    NotFound,
    ValueTooLarge,
)

MAX_KEY_BYTES = 128
MAX_VALUE_BYTES = 4096
MAX_FACTS_PER_Epishu = 1000
MAX_Epishu_BYTES = 128


@dataclass(frozen=True)
class Fact:
    epishu_id: str
    key: str
    value: str
    source_session_id: str | None
    created_at: str
    updated_at: str

    def to_dict(self) -> dict:
        return {
            "epishu_id": self.epishu_id,
            "key": self.key,
            "value": self.value,
            "source_session_id": self.source_session_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat(timespec="seconds")


def _validate_epishu(epishu_id: str) -> str:
    if (
        not isinstance(epishu_id, str)
        or not epishu_id
        or len(epishu_id.encode("utf-8")) > MAX_Epishu_BYTES
        or "/" in epishu_id
        or any(ord(c) < 0x20 or ord(c) == 0x7F for c in epishu_id)
    ):
        raise InvalidEpishu(epishu_id)
    return epishu_id


def _validate_key(key: str) -> str:
    if not isinstance(key, str) or not key:
        raise InvalidKey(str(key), "empty")
    size = len(key.encode("utf-8"))
    if size > MAX_KEY_BYTES:
        raise InvalidKey(key, f"{size} bytes exceeds limit {MAX_KEY_BYTES}")
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in key):
        raise InvalidKey(key, "control character")
    return key


def _validate_value(value: str) -> str:
    if not isinstance(value, str):
        raise ValueTooLarge(-1, MAX_VALUE_BYTES)
    size = len(value.encode("utf-8"))
    if size > MAX_VALUE_BYTES:
        raise ValueTooLarge(size, MAX_VALUE_BYTES)
    return value


class MemoryStore:
    """Хранилище фактов одного контура Epishu. Один инстанс = один root."""

    def __init__(
        self,
        root: str | Path,
        *,
        audit: Callable[[dict], None] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.root = Path(root)
        self._audit = audit
        self._clock = clock
        self._facts: dict[str, dict[str, Fact]] = {}
        self._replay()

    def _dir(self, epishu_id: str) -> Path:
        return self.root / epishu_id

    def _journal(self, epishu_id: str) -> Path:
        return self._dir(epishu_id) / "memory.jsonl"

    def _replay(self) -> None:
        if not self.root.is_dir():
            return
        for path in sorted(self.root.iterdir()):
            journal = path / "memory.jsonl"
            if not journal.is_file():
                continue
            facts: dict[str, Fact] = {}
            for line in journal.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                op = rec.get("op")
                key = rec.get("key")
                if not isinstance(key, str):
                    continue
                if op == "put":
                    try:
                        facts[key] = Fact(
                            epishu_id=rec["epishu_id"],
                            key=key,
                            value=rec["value"],
                            source_session_id=rec.get("source_session_id"),
                            created_at=rec["created_at"],
                            updated_at=rec["updated_at"],
                        )
                    except (KeyError, TypeError):
                        continue
                elif op == "delete":
                    facts.pop(key, None)
            if facts:
                self._facts[path.name] = facts

    def _append(self, epishu_id: str, rec: dict) -> None:
        directory = self._dir(epishu_id)
        directory.mkdir(parents=True, exist_ok=True)
        line = json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n"
        fd = os.open(
            directory / "memory.jsonl",
            os.O_WRONLY | os.O_CREAT | os.O_APPEND,
            0o600,
        )
        try:
            os.write(fd, line.encode("utf-8"))
            os.fsync(fd)
        finally:
            os.close(fd)

    def _log(self, op: str, epishu_id: str, key: str) -> None:
        if self._audit is not None:
            self._audit(
                {"op": f"memory.{op}", "epishu_id": epishu_id, "key": key}
            )

    def put(
        self,
        epishu_id: str,
        key: str,
        value: str,
        source_session_id: str | None = None,
    ) -> Fact:
        epishu_id = _validate_epishu(epishu_id)
        key = _validate_key(key)
        value = _validate_value(value)
        facts = self._facts.setdefault(epishu_id, {})
        existing = facts.get(key)
        if existing is None and len(facts) >= MAX_FACTS_PER_Epishu:
            raise LimitExceeded(epishu_id, MAX_FACTS_PER_Epishu)
        now = _iso(self._clock())
        fact = Fact(
            epishu_id=epishu_id,
            key=key,
            value=value,
            source_session_id=source_session_id,
            created_at=existing.created_at if existing else now,
            updated_at=now,
        )
        self._append(
            epishu_id,
            {"op": "put", **fact.to_dict()},
        )
        facts[key] = fact
        self._log("put", epishu_id, key)
        return fact

    def get(self, epishu_id: str, key: str) -> Fact | None:
        return self._facts.get(epishu_id, {}).get(key)

    def list(self, epishu_id: str) -> list[Fact]:
        return sorted(self._facts.get(epishu_id, {}).values(), key=lambda f: f.key)

    def delete(self, epishu_id: str, key: str) -> None:
        facts = self._facts.get(epishu_id)
        if facts is None or key not in facts:
            raise NotFound(epishu_id, key)
        del facts[key]
        self._append(
            epishu_id,
            {
                "op": "delete",
                "epishu_id": epishu_id,
                "key": key,
                "updated_at": _iso(self._clock()),
            },
        )
        self._log("delete", epishu_id, key)
