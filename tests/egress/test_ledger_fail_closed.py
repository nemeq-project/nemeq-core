"""#330: fail-closed #126 ledger/gate fixes (policy-deny+ledger, per-call ledger)."""

from __future__ import annotations

import json
import os
import threading

import pytest

from egress.fetcher import EgressFetcher
from egress.ledger import Admission, EgressGate, EgressLedger
from egress.policy import PolicyStore


def test_policy_deny_with_ledger_failure_returns_503(tmp_path, monkeypatch):
    policy = PolicyStore(tmp_path / "p.json")  # нет назначения -> default_deny
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    assert not a.allowed and a.http_status == 503
    assert a.reason.startswith("ledger_unavailable")


def test_invalid_limits_with_ledger_failure_returns_503(tmp_path, monkeypatch):
    policy = PolicyStore(tmp_path / "p.json")
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1",
                   max_bytes=-1)
    assert not a.allowed and a.http_status == 503
    assert a.reason.startswith("ledger_unavailable")


class _Response:
    status = 200
    body = b"ok"

    def read(self, n):
        return self.body[:n]


class _Conn:
    barrier: threading.Barrier

    def putrequest(self, method, path, **kw):
        pass

    def putheader(self, name, value):
        pass

    def endheaders(self):
        pass

    def getresponse(self):
        self.barrier.wait(5)
        return _Response()

    def close(self):
        pass


class _AllowPolicy:
    """Разрешающая policy для реального EgressGate в admitted-тесте."""

    def __init__(self):
        self.calls = 0

    def authorize(self, *a, **k):
        from egress.policy import Decision
        self.calls += 1
        return Decision(True, "allowed", "web:example.com", 1)

    def assigned_group(self, ep: str) -> str:
        return "web"


def test_result_ledger_is_per_call_under_concurrency(tmp_path):
    barrier = threading.Barrier(2)
    _Conn.barrier = barrier

    def factory(**kw):
        return _Conn()

    policy = _AllowPolicy()
    f = EgressFetcher(
        policy, qatum_verifier=None,
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=factory,
    )
    ledger_a = EgressLedger(tmp_path / "a.jsonl")
    ledger_b = EgressLedger(tmp_path / "b.jsonl")
    gate_a = EgressGate(policy, ledger_a)
    gate_b = EgressGate(policy, ledger_b)
    adm_a = gate_a.admit("awilu-1", "https://example.com", "GET", request_id="ra")
    adm_b = gate_b.admit("awilu-1", "https://example.com", "GET", request_id="rb")
    assert adm_a.allowed and adm_b.allowed
    calls_before = policy.calls
    ledgers = [ledger_a, ledger_b]
    errors = []

    def run(ledger, rid, admission, gate):
        try:
            f.fetch_admitted("awilu-1", "https://example.com/", admission=admission,
                             gate=gate, ledger=ledger, request_id=rid)
        except Exception as exc:  # pragma: no cover - diagnostic
            errors.append(exc)

    t1 = threading.Thread(target=run, args=(ledgers[0], "ra", adm_a, gate_a))
    t2 = threading.Thread(target=run, args=(ledgers[1], "rb", adm_b, gate_b))
    t1.start(); t2.start(); t1.join(10); t2.join(10)
    assert not errors
    assert policy.calls == calls_before  # fetch_admitted не вызывает policy
    for ledger, rid in zip(ledgers, ("ra", "rb")):
        rows = [json.loads(line) for line in ledger.path.read_text().splitlines()]
        # admission-строка + result-строка
        assert [r["request_id"] for r in rows] == [rid, rid]
        assert rows[-1]["reason"] == "result:200"
