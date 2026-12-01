"""Проверка права на вызов модели.

Источник истины — реестр `capd` (`capd_state.json`), а не декларация агента:
агент не может выдать себе право сам. Gateway только читает реестр, менять
его может лишь `capd grant|revoke`.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Protocol

CAPABILITY = "llm.call"


class Authorizer(Protocol):
    def check(self, agent: str, capability: str = CAPABILITY) -> bool: ...


class CapdFileAuthorizer:
    """Read-only доступ к `capd_state.json`.

    Формат: ``{"grants": {"<agent>": ["llm.call", ...]}}``.
    Файл перечитывается на каждый вызов: отзыв права действует сразу,
    без рестарта gateway.
    """

    def __init__(self, state_path: str | Path) -> None:
        self.state_path = Path(state_path)

    def check(self, agent: str, capability: str = CAPABILITY) -> bool:
        if not agent:
            return False
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        grants = payload.get("grants") if isinstance(payload, dict) else None
        if not isinstance(grants, dict):
            return False
        allowed = grants.get(agent)
        if not isinstance(allowed, list):
            return False
        return capability in allowed


class StaticAuthorizer:
    """Для тестов и для явно заданного allowlist в конфиге."""

    def __init__(self, allowed: dict[str, set[str]] | None = None) -> None:
        self.allowed = {k: set(v) for k, v in (allowed or {}).items()}

    def check(self, agent: str, capability: str = CAPABILITY) -> bool:
        return capability in self.allowed.get(agent, set())


class AllowAll:
    """Только для локальных тестов; в поставке не используется."""

    def check(self, agent: str, capability: str = CAPABILITY) -> bool:  # noqa: ARG002
        return True
