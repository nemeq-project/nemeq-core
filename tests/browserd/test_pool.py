"""G22-R2: пул 1–2 browser-сессий и idle-reap."""

from __future__ import annotations

import time

import pytest

from browserd.errors import BrowserError
from browserd.pool import BrowserPool, MAX_POOL_SIZE


class FakeSession:
    next_id = 0

    def __init__(self):
        self.id = FakeSession.next_id
        FakeSession.next_id += 1
        self.closed = False
        self.contexts = []

    def set_context(self, epishu_id, request_id):
        self.contexts.append((epishu_id, request_id))

    def close(self):
        self.closed = True


class FakeEngine:
    def __init__(self, fail=False):
        self.fail = fail
        self.created = []

    def new_session(self):
        if self.fail:
            raise RuntimeError("browser start failed")
        session = FakeSession()
        self.created.append(session)
        return session


def test_pool_size_validation_and_constant():
    assert MAX_POOL_SIZE == 2
    for bad in (0, 3, True, "2"):
        with pytest.raises(ValueError):
            BrowserPool(FakeEngine(), size=bad)  # type: ignore[arg-type]


def test_session_is_reused_and_context_is_set():
    engine = FakeEngine()
    pool = BrowserPool(engine, size=2)
    with pool.session() as session:
        session.set_context("ep-1", "r1")
        assert pool.in_use_count == 1 and pool.idle_count == 0
    assert pool.in_use_count == 0 and pool.idle_count == 1
    with pool.session() as again:
        assert again is session
    assert len(engine.created) == 1
    pool.close()


def test_second_acquire_waits_for_release_and_times_out():
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1, idle_ttl_s=60.0)
    first = pool.acquire()
    started = time.monotonic()
    with pytest.raises(BrowserError) as ei:
        pool.acquire(timeout=0.05)
    assert ei.value.code == "browser_unavailable"
    assert time.monotonic() - started >= 0.04
    pool.release(first)
    second = pool.acquire(timeout=1.0)
    assert second is first
    pool.close()


def test_idle_reap_closes_session_after_ttl():
    now = [0.0]
    engine = FakeEngine()
    pool = BrowserPool(engine, size=2, idle_ttl_s=10.0, clock=lambda: now[0])
    with pool.session() as session:
        pass
    assert pool.idle_count == 1
    now[0] = 5.0
    assert pool.reap() == 0
    now[0] = 11.0
    assert pool.reap() == 1
    assert session.closed is True
    assert pool.idle_count == 0 and pool.created_count == 0
    pool.close()


def test_reap_happens_on_acquire_and_creates_fresh_session():
    now = [0.0]
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1, idle_ttl_s=10.0, clock=lambda: now[0])
    with pool.session() as old:
        pass
    now[0] = 20.0
    with pool.session() as new:
        assert new is not old
        assert old.closed is True
    assert len(engine.created) == 2
    pool.close()


def test_failed_start_does_not_leak_slot():
    engine = FakeEngine(fail=True)
    pool = BrowserPool(engine, size=1)
    with pytest.raises(BrowserError) as ei:
        pool.acquire()
    assert ei.value.code == "browser_unavailable"
    assert pool.created_count == 0 and pool.in_use_count == 0
    engine.fail = False
    with pool.session() as session:
        assert session is not None
    pool.close()


def test_unhealthy_release_closes_session_and_frees_slot():
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1)
    session = pool.acquire()
    pool.release(session, healthy=False)
    assert session.closed is True
    assert pool.created_count == 0 and pool.in_use_count == 0
    with pool.session() as fresh:
        assert fresh is not session
    pool.close()


def test_session_context_marks_broken_on_exception():
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1)
    with pytest.raises(RuntimeError):
        with pool.session() as session:
            raise RuntimeError("boom")
    assert session.closed is True
    assert pool.in_use_count == 0
    pool.close()


def test_close_declines_new_sessions_and_closes_idle():
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1)
    session = pool.acquire()
    pool.release(session)
    pool.close()
    assert session.closed is True
    with pytest.raises(BrowserError) as ei:
        pool.acquire(timeout=0.01)
    assert ei.value.code == "browser_unavailable"


def test_warm_creates_idle_and_is_idempotent():
    now = [0.0]
    engine = FakeEngine()
    pool = BrowserPool(engine, size=1, idle_ttl_s=100.0, clock=lambda: now[0])
    pool.warm()
    pool.warm()
    assert pool.idle_count == 1 and len(engine.created) == 1
    pool.close()
