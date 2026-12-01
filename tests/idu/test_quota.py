"""Тесты квот и ledger."""

from __future__ import annotations

import json

import pytest

from idu.errors import QuotaExceeded
from idu.quota import Quota, QuotaStore

DAY = 1_800_000_000.0  # фиксированная метка внутри суток UTC


def test_reserve_blocks_per_call(tmp_path):
    store = QuotaStore(
        tmp_path / "ledger.jsonl",
        {"vera": Quota(max_tokens_per_call=100)},
        clock=lambda: DAY,
    )
    with pytest.raises(QuotaExceeded):
        store.reserve("vera", 101)
    store.reserve("vera", 100)  # ровно лимит — можно


def test_reserve_counts_today(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    store = QuotaStore(
        ledger,
        {"vera": Quota(max_requests_per_day=2)},
        clock=lambda: DAY,
    )
    store.commit({"ts": DAY, "agent": "vera", "total_tokens": 5})
    store.commit({"ts": DAY, "agent": "vera", "total_tokens": 5})
    with pytest.raises(QuotaExceeded):
        store.reserve("vera", 1)


def test_old_entries_do_not_count(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    store = QuotaStore(
        ledger,
        {"vera": Quota(max_requests_per_day=1)},
        clock=lambda: DAY,
    )
    store.commit({"ts": DAY - 86_400 * 2, "agent": "vera", "total_tokens": 5})
    store.reserve("vera", 1)  # старая запись вне окна суток


def test_ledger_append_only_and_durable(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    store = QuotaStore(ledger, clock=lambda: DAY)
    store.commit({"ts": DAY, "agent": "vera", "total_tokens": 3})
    store.commit({"ts": DAY, "agent": "vera", "total_tokens": 4})
    rows = [json.loads(x) for x in ledger.read_text(encoding="utf-8").splitlines()]
    assert [r["total_tokens"] for r in rows] == [3, 4]


def test_broken_line_does_not_crash(tmp_path):
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text("{broken\n" + json.dumps({"ts": DAY, "agent": "vera", "total_tokens": 7}) + "\n", encoding="utf-8")
    store = QuotaStore(ledger, clock=lambda: DAY)
    assert store.usage_since("vera", DAY - 1) == (1, 7)


def test_no_quota_means_unlimited(tmp_path):
    store = QuotaStore(tmp_path / "ledger.jsonl", clock=lambda: DAY)
    store.reserve("anyone", 10**9)  # не бросает
