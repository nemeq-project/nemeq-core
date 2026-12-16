"""#330: шлюзовый путь EgressFetcher.fetch_gated — qatum-first, без pre-admitted API."""

from __future__ import annotations

import json
import threading
import time

import pytest

from egress.fetcher import EgressFetcher, FetchError
from egress.ledger import EgressGate, EgressLedger
from egress.policy import Decision
from egress.qatum import QatumError


class _OkVerifier:
    def __init__(self, fail_tokens=()):
        self.fail_tokens = set(fail_tokens)
        self.calls = []

    def verify(self, token, **kw):
        self.calls.append((token, kw))
        if token in self.fail_tokens:
            raise QatumError("bad_signature")
        return None


class _Policy:
    def __init__(self, allow=True):
        self.calls = 0
        self.allow = allow

    def authorize(self, *a, **k):
        self.calls += 1
        if not self.allow:
            return Decision(False, "not_allowed", "web:example.com", 1)
        return Decision(True, "allowed", "web:example.com", 1)

    def assigned_group(self, ep: str) -> str:
        return "web"


class _Response:
    status = 200
    body = b"ok"

    def read(self, n):
        return self.body[:n]


class _Conn:
    def __init__(self, **kw):
        self.closed = False

    def putrequest(self, method, path, **kw):
        pass

    def putheader(self, name, value):
        pass

    def endheaders(self):
        pass

    def getresponse(self):
        return _Response()

    def close(self):
        self.closed = True


def _fetcher(policy, calls, verifier=None, **kw):
    return EgressFetcher(
        policy, qatum_verifier=verifier if verifier is not None else _OkVerifier(),
        resolver=lambda host: calls.append(host) or ["93.184.216.34"],
        connection_factory=kw.pop("connection_factory", _Conn), **kw,
    )


def _gate(tmp_path, policy, **kw):
    return EgressGate(policy, EgressLedger(tmp_path / "ledger.jsonl"), **kw)


def test_no_public_pre_admitted_api():
    assert not hasattr(EgressFetcher, "fetch_admitted")
    assert hasattr(EgressFetcher, "fetch_gated")


def test_gated_qatum_first_denies_before_policy_and_gate(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls, verifier=_OkVerifier(fail_tokens={"bad"}))
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated("awilu-1", "https://example.com/a", qatum="bad",
                      gate=gate, ledger=ledger, request_id="r1")
    assert ei.value.code == "qatum_denied" and ei.value.http_status == 403
    assert policy.calls == 0 and calls == []
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert rows[-1]["decision"] == "deny"
    assert rows[-1]["reason"].startswith("error:qatum_denied:")


def test_gated_happy_path_qatum_then_gate_then_fetch(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    res = f.fetch_gated("awilu-1", "https://example.com/a", qatum="tok",
                        gate=gate, ledger=ledger, request_id="r1")
    assert res.status == 200 and res.body == b"ok"
    assert policy.calls == 1  # policy вызывался только в gate.admit
    assert calls == ["example.com"]
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert [r["reason"] for r in rows] == ["admitted", "result:200"]
    assert rows[-1]["ip"] == "93.184.216.34" and rows[-1]["request_id"] == "r1"


def test_gated_policy_deny_blocks_dns(tmp_path):
    policy = _Policy(allow=False)
    calls = []
    f = _fetcher(policy, calls)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated("awilu-1", "https://example.com/a", qatum="tok",
                      gate=gate, ledger=ledger, request_id="r1")
    assert ei.value.code == "not_allowed" and ei.value.http_status == 403
    assert calls == []


def test_gated_ledger_failure_fail_closed(tmp_path, monkeypatch):
    import os as _os
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    monkeypatch.setattr(_os, "write", lambda fd, data: 0)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated("awilu-1", "https://example.com/a", qatum="tok",
                      gate=gate, ledger=ledger, request_id="r1")
    assert ei.value.code.startswith("ledger_unavailable") and ei.value.http_status == 503
    assert calls == []


def test_gated_requires_verifier_and_qatum(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    with pytest.raises(FetchError) as ei:
        f.fetch_gated("awilu-1", "https://example.com/a", qatum="", gate=gate)
    assert ei.value.code == "qatum_required" and calls == []
    f2 = EgressFetcher(policy, qatum_verifier=None, resolver=lambda h: calls.append(h) or [])
    with pytest.raises(FetchError) as ei:
        f2.fetch_gated("awilu-1", "https://example.com/a", qatum="tok", gate=gate)
    assert ei.value.code == "qatum_unavailable" and ei.value.http_status == 503


def test_gated_admission_concurrency_limit(tmp_path):
    policy = _Policy()
    calls = []
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    class _BlockingConn(_Conn):
        def getresponse(self):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            started.set()
            release.wait(5)
            with lock:
                state["active"] -= 1
            return _Response()

    f = _fetcher(policy, calls, connection_factory=_BlockingConn, max_concurrency=10)
    gate = _gate(tmp_path, policy, max_concurrency=1)  # admission.concurrency=1
    errors = []

    def run(rid):
        try:
            f.fetch_gated("awilu-1", "https://example.com/a", qatum="tok",
                          gate=gate, request_id=rid)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=run, args=("r1",))
    t1.start()
    assert started.wait(5)
    t2 = threading.Thread(target=run, args=("r2",))
    t2.start()
    time.sleep(0.3)
    with lock:
        peak = state["peak"]
    release.set()
    t1.join(10); t2.join(10)
    assert not errors
    assert peak == 1, f"admission.concurrency=1 not enforced, peak={peak}"
