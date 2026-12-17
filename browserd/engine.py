"""Контракт browser-движка для browserd (G22-R2, #390).

Реальный движок (Playwright/Firefox) и тестовый фейк реализуют один
интерфейс. Воркер не знает деталей браузера: он проверяет qatum, выдаёт
задание и применяет content-политику.

``on_request(method, url)`` вызывается ПЕРЕД каждым сетевым запросом
страницы (документ, редирект, подресурс, fetch). Исключение из callback —
запрос не должен уходить в сеть (движок обязан прервать его). Прокси
дополнительно проверяет каждое соединение (policy + DNS + pinned IP).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Protocol


@dataclass(frozen=True)
class PageData:
    status: int
    final_url: str
    content_type: str
    body: bytes
    title: str = ""


RequestGuard = Callable[[str, str], None]


class BrowserSession(Protocol):
    def set_context(self, epishu_id: str, request_id: str) -> None: ...

    def fetch(self, url: str, *, on_request: RequestGuard, max_bytes: int,
              timeout_s: float) -> PageData: ...

    def close(self) -> None: ...


class BrowserEngine(Protocol):
    def new_session(self) -> BrowserSession: ...
