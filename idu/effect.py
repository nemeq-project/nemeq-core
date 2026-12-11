"""Детерминированный effect_id вызова модели (core#3b).

Ключ эффекта = `sha256(домен || канон({awilu, provider, model,
args_digest, epoch}))`. Содержимое аргументов входит через `args_digest`
(sha256 от канонического JSON), поэтому ключ воспроизводим побайтово и
не зависит от порядка ключей в исходном dict.

Дедупликация: повтор того же эффекта (тот же ключ) не выполняется
второй раз — gateway возвращает известный исход. Эпоха входит в ключ:
повтор со старым epoch — это другой ключ, и старый epoch отдельно
отвергается проверкой эпохи (409 StaleEpoch).
"""

from __future__ import annotations

import hashlib
import json
import threading
from typing import Any

EFFECT_DOMAIN = b"nemeq.idu.effect.v1\x00"


def canonical_digest(payload: Any) -> str:
    """sha256 канонического JSON: sort_keys + ensure_ascii=False, UTF-8."""
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def args_digest(messages: list[dict], tools: list[dict] | None,
                max_tokens: int | None) -> str:
    return canonical_digest({
        "messages": messages,
        "tools": tools,
        "max_tokens": max_tokens,
    })


def effect_id(agent: str, provider: str, model: str,
              messages: list[dict], tools: list[dict] | None,
              max_tokens: int | None, epoch: int) -> str:
    digest = canonical_digest({
        "awilu": agent,
        "provider": provider,
        "model": model,
        "args_digest": args_digest(messages, tools, max_tokens),
        "epoch": epoch,
    })
    return hashlib.sha256(EFFECT_DOMAIN + digest.encode("ascii")).hexdigest()


class EffectStore:
    """effect_id → исход. pending — вызов ещё идёт.

    Потокобезопасно: gateway обслуживает несколько агентов одновременно.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[str, dict] = {}

    def get(self, key: str) -> dict | None:
        with self._lock:
            return self._entries.get(key)

    def put_pending(self, key: str) -> None:
        with self._lock:
            self._entries[key] = {"pending": True}

    def put(self, key: str, payload: dict) -> None:
        with self._lock:
            self._entries[key] = payload

    def discard(self, key: str) -> None:
        """Снять ключ (транзиентный исход: повтор должен исполниться)."""
        with self._lock:
            self._entries.pop(key, None)
