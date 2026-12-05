"""Выбор модели: чистая функция от декларативных данных.

Решения принимаются только по каталогу, профилю, allowlist и бюджету.
Промпт и история не читаются — это граница Mudu (ADDENDUM, п.5).
"""

from __future__ import annotations

import fnmatch
from dataclasses import dataclass

from .config import ModelSpec, Step


@dataclass(frozen=True)
class Selection:
    model: ModelSpec
    reason: str
    estimated_rub: float | None = None

    def to_dict(self) -> dict:
        return {
            "provider": self.model.provider,
            "model": self.model.model,
            "reason": self.reason,
            "estimated_rub": self.estimated_rub,
        }


def _estimate_rub(model: ModelSpec, prompt_tokens: int, max_tokens: int) -> float | None:
    if model.price_in_per_mtok is None or model.price_out_per_mtok is None:
        return None
    return (
        model.price_in_per_mtok * prompt_tokens / 1_000_000
        + model.price_out_per_mtok * max_tokens / 1_000_000
    )


def _allowed(model: ModelSpec, patterns: list[str]) -> bool:
    if not patterns:
        return True
    for pattern in patterns:
        if "/" in pattern:
            # Явный provider/model: матчим только полный ключ, иначе
            # `deepseek/*` ловит routerai-модель `deepseek/...` по имени.
            if fnmatch.fnmatchcase(model.key, pattern):
                return True
        elif fnmatch.fnmatchcase(model.model, pattern) or fnmatch.fnmatchcase(model.provider, pattern):
            return True
    return False


def choose(
    models: tuple[ModelSpec, ...],
    step: Step,
    *,
    allow_models: list[str] | None = None,
    budget_rub: float | None = None,
    prompt_tokens: int = 0,
    max_tokens: int = 1024,
) -> list[Selection]:
    """Возвращает кандидатов по возрастанию цены (детерминированно).

    Первый кандидат — выбор по умолчанию; остальные — допустимый fallback
    (только при явном отказе до исполнения).
    """
    patterns = list(allow_models or [])
    candidates: list[Selection] = []
    for model in models:
        if not model.enabled:
            continue
        if not _allowed(model, patterns):
            continue
        if not set(step.tags).issubset(model.tags):
            continue
        if model.context_window < step.min_context:
            continue
        estimated = _estimate_rub(model, prompt_tokens, max_tokens)
        if budget_rub is not None and estimated is not None and estimated > budget_rub:
            continue
        candidates.append(
            Selection(
                model=model,
                reason="tags+context+budget",
                estimated_rub=estimated,
            )
        )
    candidates.sort(key=lambda s: (s.estimated_rub is None, s.estimated_rub or 0.0, s.model.key))
    return candidates
