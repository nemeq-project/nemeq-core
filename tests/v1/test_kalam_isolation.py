"""W2-1: Multi-Kalam изоляция — токены per-Kalam, независимые счётчики
сессий, 429 SessionLimit без частичного эффекта, fuzz 2-Kalam (0 cross-leaks).

Fuzz: 200 случайных операций create/delete на две Kalam; инварианты:
- счётчик пары (kalam, epishu) никогда не превышает лимит;
- расход одной Kalam не влияет на другую (0 cross-leaks состояния);
- сессии одной Kalam не видны другой (раздельные сторы).
"""

from __future__ import annotations

import random

import pytest

from apiserver.bff_auth import AuthError, TokenStore, authenticate
from apiserver.errors import Problem
from apiserver.handlers import Api
from apiserver.kalam import SessionLimitStore, SessionLimitError
from massaru.store import Store

ADMIN = {"name": "admin",
         "spec": {"subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]}}


def _api(tmp_path, name, limit=3):
    store = Store(tmp_path / name)
    store.put("grants/admin", ADMIN, expected_rev=0)
    limits = SessionLimitStore(limit=limit)
    api = Api(store, lambda: store.list("grants/")[0], session_limits=limits)
    return api, store, limits


def _session(name, epishu):
    return {"name": name, "spec": {"epishuRef": epishu, "principal": "p1"}}


# ── счётчики независимы per-Kalam ─────────────────────────────────────────────


def test_counters_independent_per_kalam():
    limits = SessionLimitStore(limit=2)
    limits.acquire("k1", "e1")
    limits.acquire("k1", "e1")
    limits.acquire("k2", "e1")  # другая Kalam — свой счётчик
    with pytest.raises(SessionLimitError):
        limits.acquire("k1", "e1")
    assert limits.count("k1", "e1") == 2
    assert limits.count("k2", "e1") == 1
    limits.release("k1", "e1")
    limits.acquire("k1", "e1")  # удаление освободило место


def test_session_limit_429_no_partial_effect(tmp_path):
    api, store, limits = _api(tmp_path, "s", limit=1)
    api.create("sessions", _session("s1", "e1"), actor="root", kalam="k1")
    with pytest.raises(Problem) as exc:
        api.create("sessions", _session("s2", "e1"), actor="root", kalam="k1")
    assert exc.value.status == 429
    assert exc.value.reason == "SessionLimit"
    items, _ = store.list("sessions/")
    assert len(items) == 1  # частичного эффекта нет
    # Освобождение удалением — снова можно.
    api.delete("sessions", "s1", actor="root", kalam="k1")
    api.create("sessions", _session("s2", "e1"), actor="root", kalam="k1")
    items, _ = store.list("sessions/")
    assert len(items) == 1


def test_kalam_limit_does_not_block_other_kalam(tmp_path):
    api, _, _ = _api(tmp_path, "x", limit=1)
    api.create("sessions", _session("a1", "e1"), actor="root", kalam="k1")
    with pytest.raises(Problem):
        api.create("sessions", _session("a2", "e1"), actor="root", kalam="k1")
    # Другая Kalam создаёт сессию в той же epishu — не блокируется.
    api.create("sessions", _session("b1", "e1"), actor="root", kalam="k2")


# ── токены per-Kalam ─────────────────────────────────────────────────────────


def test_tokens_per_kalam_isolated():
    tokens = TokenStore()
    tokens.add("t1", kalam_id="k1", actor="root")
    tokens.add("t2", kalam_id="k2", actor="root")
    rec = authenticate({"Authorization": "Bearer t1"}, tokens,
                       kalam_id="k1", actor="root")
    assert rec.kalam_id == "k1"
    with pytest.raises(AuthError):
        authenticate({"Authorization": "Bearer t1"}, tokens,
                     kalam_id="k2", actor="root")
    with pytest.raises(AuthError):
        authenticate({"Authorization": "Bearer t2"}, tokens,
                     kalam_id="k1", actor="root")


# ── fuzz 2-Kalam: 0 cross-leaks ──────────────────────────────────────────────


def test_fuzz_two_kalams_zero_cross_leaks(tmp_path):
    rnd = random.Random(1717)
    api_a, store_a, _ = _api(tmp_path, "a", limit=4)
    api_b, store_b, _ = _api(tmp_path, "b", limit=4)
    shared = SessionLimitStore(limit=4)
    api_a.session_limits = shared
    api_b.session_limits = shared

    epishus = ["e1", "e2"]
    expected: dict[tuple[str, str], int] = {}
    live: dict[str, list[tuple[str, str]]] = {"k1": [], "k2": []}  # kalam → [(name, epishu)]
    seq = 0
    limit = 4

    for _ in range(200):
        kalam = rnd.choice(["k1", "k2"])
        api = api_a if kalam == "k1" else api_b
        epishu = rnd.choice(epishus)
        op = rnd.random()
        if op < 0.65:
            seq += 1
            name = f"s{seq}"
            key = (kalam, epishu)
            try:
                api.create("sessions", _session(name, epishu),
                           actor="root", kalam=kalam)
            except Problem as exc:
                assert exc.status == 429 and exc.reason == "SessionLimit"
                assert expected.get(key, 0) >= limit
            else:
                expected[key] = expected.get(key, 0) + 1
                live[kalam].append((name, epishu))
        elif op < 0.9 and live[kalam]:
            name, sess_epishu = live[kalam].pop(rnd.randrange(len(live[kalam])))
            api.delete("sessions", name, actor="root", kalam=kalam)
            key = (kalam, sess_epishu)
            expected[key] -= 1
        # else: noop

    # Счётчики сходятся с ожидаемыми; cross-leak = расхождение.
    for key, count in expected.items():
        assert shared.count(*key) == count, f"cross-leak at {key}"
    for kalam in ("k1", "k2"):
        for epishu in epishus:
            if (kalam, epishu) not in expected:
                assert shared.count(kalam, epishu) == 0
    # Данные не пересекаются: каждая Kalam видит только свои сессии.
    assert len(store_a.list("sessions/")[0]) == len(live["k1"])
    assert len(store_b.list("sessions/")[0]) == len(live["k2"])
    for name, _ in live["k1"]:
        assert store_b.get(f"sessions/{name}") is None  # чужих сессий нет
