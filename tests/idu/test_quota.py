"""Квоты Idu через Hisabu: per-call/суточные лимиты, общий ledger, идемпотентность."""

from __future__ import annotations

import pytest

from conftest import read_reservations
from idu.errors import QuotaExceeded
from idu.quota import Quota, QuotaStore
from hisabu import Usage

DAY = 1_800_000_000.0  # фиксированная метка внутри суток UTC


class Clock:
    def __init__(self, now: float = DAY) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _store(tmp_path, quotas=None, *, clock=None, default=None):
    return QuotaStore(
        tmp_path / "hisabu.sqlite",
        quotas,
        default=default,
        clock=clock or (lambda: DAY),
        max_call_timeout_s=1.0,
    )


def test_reserve_blocks_per_call(tmp_path):
    store = _store(tmp_path, {"vera": Quota(max_tokens_per_call=100)})
    with pytest.raises(QuotaExceeded) as exc_info:
        store.reserve("vera", 101, ttl=10, call_id="c1")
    assert exc_info.value.limit == "max_tokens_per_call"
    store.reserve("vera", 100, ttl=10, call_id="c2")  # ровно лимит — можно


def test_reserve_counts_today(tmp_path):
    store = _store(tmp_path, {"vera": Quota(max_requests_per_day=2)})
    first = store.reserve("vera", 1, ttl=10, call_id="c1")
    store.commit(first.reservation_id, usage=Usage(prompt_tokens=5))
    second = store.reserve("vera", 1, ttl=10, call_id="c2")
    store.commit(second.reservation_id, usage=Usage(prompt_tokens=5))
    with pytest.raises(QuotaExceeded):
        store.reserve("vera", 1, ttl=10, call_id="c3")


def test_old_entries_do_not_count(tmp_path):
    clock = Clock(DAY)
    store = _store(tmp_path, {"vera": Quota(max_requests_per_day=1)}, clock=clock)
    first = store.reserve("vera", 1, ttl=10, call_id="c1")
    store.commit(first.reservation_id, usage=Usage(prompt_tokens=5))
    clock.now = DAY + 86_400
    store.reserve("vera", 1, ttl=10, call_id="c2")  # новое окно UTC


def test_two_stores_share_one_reservation_ledger(tmp_path):
    """Два процесса (два соединения) видят резерв друг друга: гонки нет."""
    path = tmp_path / "hisabu.sqlite"
    clock = lambda: DAY  # noqa: E731
    first = QuotaStore(path, {"vera": Quota(max_requests_per_day=1)},
                       clock=clock, max_call_timeout_s=1.0)
    second = QuotaStore(path, {"vera": Quota(max_requests_per_day=1)},
                        clock=clock, max_call_timeout_s=1.0)
    first.reserve("vera", 10, ttl=10, call_id="same-call")
    with pytest.raises(QuotaExceeded):
        second.reserve("vera", 10, ttl=10, call_id="another-call")
    assert first.usage("vera").requests == 0  # резерв ещё не факт
    reservations = read_reservations(path)
    assert len(reservations) == 1
    assert reservations[0]["state"] == "reserved"


def test_idempotent_attempt_key_returns_same_reservation(tmp_path):
    store = _store(tmp_path, {"vera": Quota(max_requests_per_day=10)})
    one = store.reserve("vera", 10, ttl=10, call_id="req-1", attempt_id=0)
    same = store.reserve("vera", 10, ttl=10, call_id="req-1", attempt_id=0)
    assert same.reservation_id == one.reservation_id
    next_attempt = store.reserve("vera", 10, ttl=10, call_id="req-1", attempt_id=1)
    assert next_attempt.reservation_id != one.reservation_id
    assert len(read_reservations(tmp_path / "hisabu.sqlite")) == 2


def test_no_quota_means_unlimited(tmp_path):
    store = _store(tmp_path)
    store.reserve("anyone", 10**9, call_id="c1")


def test_usage_since_counts_committed_calls_only(tmp_path):
    store = _store(tmp_path, {"vera": Quota(max_requests_per_day=100)})
    reservation = store.reserve("vera", 10, ttl=10, call_id="req-1")
    store.commit(reservation.reservation_id, usage=Usage(prompt_tokens=4, completion_tokens=6))
    assert store.usage_since("vera", DAY - 1) == (1, 10)
    assert store.usage_since("pavel", DAY - 1) == (0, 0)
