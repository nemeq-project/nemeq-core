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


class _SpyPolicy:
    def authorize(self, *a, **k):
        raise AssertionError("admitted-режим не должен вызывать policy")


class _GateStub:
    """Trusted gate (проверка capability отдельно покрыта в test_fetcher_admitted)."""

    def verify_admission(self, admission) -> bool:
        return True


def test_result_ledger_is_per_call_under_concurrency(tmp_path):
    barrier = threading.Barrier(2)
    _Conn.barrier = barrier

    def factory(**kw):
        return _Conn()

    f = EgressFetcher(
        _SpyPolicy(), qatum_verifier=None,
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=factory,
    )
    ledgers = [EgressLedger(tmp_path / "a.jsonl"), EgressLedger(tmp_path / "b.jsonl")]
    admission = Admission(True, "admitted", max_bytes=4096, timeout_s=5.0,
                          concurrency=2)
    errors = []

    def run(ledger, rid):
        try:
            f.fetch_admitted("awilu-1", "https://example.com/", admission=admission,
                             gate=_GateStub(), ledger=ledger, request_id=rid)
        except Exception as exc:  # pragma: no cover - diagnostic
            errors.append(exc)

    t1 = threading.Thread(target=run, args=(ledgers[0], "ra"))
    t2 = threading.Thread(target=run, args=(ledgers[1], "rb"))
    t1.start(); t2.start(); t1.join(10); t2.join(10)
    assert not errors
    for ledger, rid in zip(ledgers, ("ra", "rb")):
        rows = [json.loads(line) for line in ledger.path.read_text().splitlines()]
        assert len(rows) == 1 and rows[0]["request_id"] == rid
