"""Пул browser-сессий: 1–2 браузера на воркер, idle-reap.

Пул не знает, Firefox это или тестовый движок: ``engine.new_session()``
возвращает объект с методами ``set_context``/``close``. Сессия выдаётся
одному запросу; после ответа возвращается в пул и переиспользуется.
Сессия старше ``idle_ttl_s`` закрывается (reap), чтобы не держать браузер
и его временный профиль бесконечно.
"""

from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from .errors import BrowserError

MAX_POOL_SIZE = 2


class BrowserPool:
    def __init__(self, engine, *, size: int = 1, idle_ttl_s: float = 60.0,
                 clock=time.monotonic) -> None:
        if isinstance(size, bool) or not isinstance(size, int) or not 1 <= size <= MAX_POOL_SIZE:
            raise ValueError(f"pool size must be 1..{MAX_POOL_SIZE}")
        if isinstance(idle_ttl_s, bool) or not isinstance(idle_ttl_s, (int, float)) or idle_ttl_s <= 0:
            raise ValueError("idle_ttl_s must be positive")
        self.engine = engine
        self.size = size
        self.idle_ttl_s = float(idle_ttl_s)
        self.clock = clock
        self._cond = threading.Condition()
        self._idle: list[tuple[object, float]] = []
        self._created = 0
        self._in_use = 0
        self._closed = False

    @property
    def idle_count(self) -> int:
        with self._cond:
            return len(self._idle)

    @property
    def in_use_count(self) -> int:
        with self._cond:
            return self._in_use

    @property
    def created_count(self) -> int:
        with self._cond:
            return self._created

    def _close_locked(self, sessions: list[object]) -> None:
        for session in sessions:
            try:
                session.close()  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001 - закрытие не должно ронять пул
                pass

    def _reap_locked(self) -> int:
        now = self.clock()
        keep: list[tuple[object, float]] = []
        dead: list[object] = []
        for session, last_used in self._idle:
            if now - last_used >= self.idle_ttl_s:
                dead.append(session)
            else:
                keep.append((session, last_used))
        if dead:
            self._idle = keep
            self._created -= len(dead)
            self._close_locked(dead)
        return len(dead)

    def reap(self) -> int:
        with self._cond:
            returned = self._reap_locked()
            if returned:
                self._cond.notify_all()
            return returned

    def warm(self) -> None:
        """Создать одну сессию заранее (по желанию install/health)."""
        with self._cond:
            if self._closed:
                raise BrowserError("browser_unavailable", "pool is closed", http_status=503)
            can = self._created < self.size and not self._idle and self._in_use == 0
            if not can:
                return
            self._created += 1
        try:
            session = self.engine.new_session()
        except Exception as exc:
            with self._cond:
                self._created -= 1
                self._cond.notify_all()
            raise BrowserError("browser_unavailable", "browser start failed",
                               http_status=503) from exc
        with self._cond:
            self._idle.append((session, self.clock()))
            self._cond.notify_all()

    def acquire(self, timeout: float = 10.0) -> object:
        deadline = self.clock() + max(0.0, float(timeout))
        with self._cond:
            while True:
                if self._closed:
                    raise BrowserError("browser_unavailable", "pool is closed",
                                       http_status=503)
                self._reap_locked()
                if self._idle:
                    session, _ = self._idle.pop()
                    self._in_use += 1
                    return session
                if self._created < self.size:
                    self._created += 1
                    self._in_use += 1
                    break
                remaining = deadline - self.clock()
                if remaining <= 0:
                    raise BrowserError("browser_unavailable", "pool timeout",
                                       http_status=503)
                self._cond.wait(remaining)
        try:
            session = self.engine.new_session()
        except Exception as exc:
            with self._cond:
                self._created -= 1
                self._in_use -= 1
                self._cond.notify_all()
            raise BrowserError("browser_unavailable", "browser start failed",
                               http_status=503) from exc
        return session

    def release(self, session: object, *, healthy: bool = True) -> None:
        with self._cond:
            self._in_use = max(0, self._in_use - 1)
            if healthy and not self._closed:
                self._idle.append((session, self.clock()))
                self._cond.notify()
                return
            self._created = max(0, self._created - 1)
            self._close_locked([session])
            self._cond.notify_all()

    @contextmanager
    def session(self, timeout: float = 10.0):
        session = self.acquire(timeout=timeout)
        healthy = True
        try:
            yield session
        except BaseException:
            healthy = False
            raise
        finally:
            self.release(session, healthy=healthy)

    def close(self) -> None:
        with self._cond:
            self._closed = True
            idle = [session for session, _ in self._idle]
            self._idle = []
            self._created -= len(idle)
            self._close_locked(idle)
            self._cond.notify_all()
