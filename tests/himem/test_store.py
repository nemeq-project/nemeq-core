"""Тесты himem: put/get/list/delete, лимиты, изоляция, рестарт, audit."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from himem.errors import (
    InvalidEpishu,
    InvalidKey,
    LimitExceeded,
    NotFound,
    ValueTooLarge,
)
from himem.store import (
    MAX_FACTS_PER_Epishu,
    MAX_KEY_BYTES,
    MAX_VALUE_BYTES,
    Fact,
    MemoryStore,
)

T0 = 1_700_000_000.0
T1 = 1_700_000_100.0


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> float:
        return self.t

    def advance(self, dt: float) -> None:
        self.t += dt


class Audit:
    def __init__(self) -> None:
        self.records: list[dict] = []

    def __call__(self, rec: dict) -> None:
        self.records.append(rec)


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def audit():
    return Audit()


@pytest.fixture
def store(tmp_path, clock, audit):
    return MemoryStore(tmp_path / "mem", audit=audit, clock=clock)


def test_put_then_get_roundtrip(store, clock):
    fact = store.put("ep-1", "callsign", "Кобальт-7", source_session_id="s1")
    assert fact.value == "Кобальт-7"
    assert fact.source_session_id == "s1"
    assert fact.created_at == fact.updated_at
    got = store.get("ep-1", "callsign")
    assert got is not None
    assert got.value == "Кобальт-7"
    assert got.epishu_id == "ep-1"


def test_update_keeps_created_at_and_moves_updated_at(store, clock):
    store.put("ep-1", "k", "v1")
    clock.advance(100)
    updated = store.put("ep-1", "k", "v2")
    assert updated.value == "v2"
    assert updated.created_at != updated.updated_at
    got = store.get("ep-1", "k")
    assert got is not None and got.value == "v2"


def test_get_missing_returns_none(store):
    assert store.get("ep-1", "absent") is None


def test_list_sorted_and_empty_for_unknown(store):
    store.put("ep-1", "b", "2")
    store.put("ep-1", "a", "1")
    assert [f.key for f in store.list("ep-1")] == ["a", "b"]
    assert store.list("ep-unknown") == []


def test_delete_removes_fact(store, audit):
    store.put("ep-1", "k", "v")
    store.delete("ep-1", "k")
    assert store.get("ep-1", "k") is None
    assert store.list("ep-1") == []
    assert any(r["op"] == "memory.delete" for r in audit.records)


def test_delete_missing_raises_notfound(store):
    with pytest.raises(NotFound) as exc_info:
        store.delete("ep-1", "absent")
    assert exc_info.value.code == "NotFound"


def test_key_limit_128_bytes(store):
    ok_key = "k" * MAX_KEY_BYTES
    store.put("ep-1", ok_key, "v")
    assert store.get("ep-1", ok_key) is not None
    with pytest.raises(InvalidKey) as exc_info:
        store.put("ep-1", "k" * (MAX_KEY_BYTES + 1), "v")
    assert exc_info.value.code == "InvalidKey"


def test_key_rejects_empty_and_control(store):
    with pytest.raises(InvalidKey):
        store.put("ep-1", "", "v")
    with pytest.raises(InvalidKey):
        store.put("ep-1", "a\nb", "v")


def test_value_limit_4kib(store):
    ok_value = "x" * MAX_VALUE_BYTES
    store.put("ep-1", "k", ok_value)
    with pytest.raises(ValueTooLarge) as exc_info:
        store.put("ep-1", "k", "x" * (MAX_VALUE_BYTES + 1))
    assert exc_info.value.code == "ValueTooLarge"


def test_multibyte_value_counted_in_bytes(store):
    value = "ю" * (MAX_VALUE_BYTES // 2 + 1)
    with pytest.raises(ValueTooLarge):
        store.put("ep-1", "k", value)


def test_fact_cap_1000_per_epishu(store):
    for i in range(MAX_FACTS_PER_Epishu):
        store.put("ep-1", f"k{i}", "v")
    assert len(store.list("ep-1")) == MAX_FACTS_PER_Epishu
    with pytest.raises(LimitExceeded) as exc_info:
        store.put("ep-1", "overflow", "v")
    assert exc_info.value.code == "LimitExceeded"


def test_cap_allows_update_not_new_key(store):
    for i in range(MAX_FACTS_PER_Epishu):
        store.put("ep-1", f"k{i}", "v")
    store.put("ep-1", "k0", "updated")
    assert store.get("ep-1", "k0").value == "updated"
    with pytest.raises(LimitExceeded):
        store.put("ep-1", "k-new", "v")


def test_cap_is_per_epishu(store):
    for i in range(MAX_FACTS_PER_Epishu):
        store.put("ep-1", f"k{i}", "v")
    store.put("ep-2", "k0", "v")
    assert store.get("ep-2", "k0") is not None


def test_isolation_cross_epishu_read(store):
    store.put("ep-1", "secret", "value-1")
    store.put("ep-2", "secret", "value-2")
    assert store.get("ep-1", "secret").value == "value-1"
    assert store.get("ep-2", "secret").value == "value-2"
    assert store.get("ep-3", "secret") is None
    assert store.list("ep-3") == []


def test_isolation_cross_epishu_delete(store):
    store.put("ep-1", "k", "v")
    with pytest.raises(NotFound):
        store.delete("ep-2", "k")
    assert store.get("ep-1", "k") is not None


def test_invalid_epishu_rejected(store):
    for bad in ("", "a/b", "../x", "a" * 129, "a\nb"):
        with pytest.raises(InvalidEpishu):
            store.put(bad, "k", "v")


def test_survives_restart(tmp_path, clock, audit):
    root = tmp_path / "mem"
    first = MemoryStore(root, audit=audit, clock=clock)
    first.put("ep-1", "callsign", "Кобальт-7", source_session_id="s1")
    first.put("ep-1", "temp", "v")
    first.delete("ep-1", "temp")

    clock.advance(50)
    second = MemoryStore(root, audit=audit, clock=clock)
    got = second.get("ep-1", "callsign")
    assert got is not None
    assert got.value == "Кобальт-7"
    assert got.source_session_id == "s1"
    assert second.get("ep-1", "temp") is None


def test_restart_keeps_update_semantics(tmp_path, clock):
    root = tmp_path / "mem"
    first = MemoryStore(root, clock=clock)
    first.put("ep-1", "k", "v1")
    clock.advance(100)
    first.put("ep-1", "k", "v2")
    second = MemoryStore(root, clock=clock)
    got = second.get("ep-1", "k")
    assert got.value == "v2"
    assert got.created_at != got.updated_at


def test_corrupt_journal_line_skipped(tmp_path, clock):
    root = tmp_path / "mem"
    first = MemoryStore(root, clock=clock)
    first.put("ep-1", "k", "v")
    journal = root / "ep-1" / "memory.jsonl"
    journal.write_text(journal.read_text() + "{broken\n", encoding="utf-8")
    second = MemoryStore(root, clock=clock)
    assert second.get("ep-1", "k") is not None


def test_audit_records_ops_without_value(store, audit):
    store.put("ep-1", "callsign", "SEKRET-значение")
    store.delete("ep-1", "callsign")
    assert len(audit.records) == 2
    for rec in audit.records:
        assert "SEKRET-значение" not in json.dumps(rec, ensure_ascii=False)
    assert audit.records[0] == {
        "op": "memory.put",
        "epishu_id": "ep-1",
        "key": "callsign",
    }
    assert audit.records[1]["op"] == "memory.delete"


def test_journal_is_append_only_jsonl(tmp_path, clock):
    root = tmp_path / "mem"
    store = MemoryStore(root, clock=clock)
    store.put("ep-1", "k", "v1")
    store.put("ep-1", "k", "v2")
    lines = (root / "ep-1" / "memory.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    rec = json.loads(lines[-1])
    assert rec["op"] == "put"
    assert rec["value"] == "v2"
    assert rec["epishu_id"] == "ep-1"


def test_fact_dataclass_serializable():
    fact = Fact("ep", "k", "v", None, "2026-01-01T00:00:00+00:00", "2026-01-01T00:00:00+00:00")
    assert fact.to_dict()["key"] == "k"
