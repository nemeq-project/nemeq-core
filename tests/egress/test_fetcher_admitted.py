"""#330: pre-admitted путь EgressFetcher — только с capability от EgressGate.admit."""

from __future__ import annotations

import json
import threading

import pytest

from egress.fetcher import EgressFetcher, FetchError
from egress.ledger import Admission, EgressGate, EgressLedger
from egress.policy import Decision


class _Policy:
    def __init__(self):
        self.calls = 0

    def authorize(self, *a, **k):
        self.calls += 1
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


def _fetcher(policy, calls, **kw):
    return EgressFetcher(
        policy, qatum_verifier=None,
        resolver=lambda host: calls.append(host) or ["93.184.216.34"],
        connection_factory=kw.pop("connection_factory", _Conn), **kw,
    )


def _gate(tmp_path, policy, **kw):
    return EgressGate(policy, EgressLedger(tmp_path / "ledger.jsonl"), **kw)


def test_admitted_skips_qatum_and_policy(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    gate = _gate(tmp_path, policy)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    assert a.allowed and a.capability
    before = policy.calls
    res = f.fetch_admitted("awilu-1", "https://example.com/a", admission=a, gate=gate)
    assert res.status == 200 and res.body == b"ok"
    assert policy.calls == before == 1  # policy вызывался только в gate.admit
    assert calls == ["example.com"]


def test_forged_admission_rejected(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    gate = _gate(tmp_path, policy)

    class _FakeGate:
        def verify_admission(self, admission) -> bool:
            return True

    for forged, g in (
        (Admission(True, "admitted", max_bytes=4096, timeout_s=5.0, concurrency=2), gate),
        (Admission(True, "admitted", capability="fake-capability"), gate),
        (Admission(True, "admitted", capability="fake-capability", issuer=gate), gate),
        (Admission(True, "admitted", capability="fake-capability", issuer=None), _FakeGate()),
    ):
        with pytest.raises(FetchError) as ei:
            f.fetch_admitted("awilu-1", "https://example.com/", admission=forged, gate=g)
        assert ei.value.code == "admission_invalid"
    assert calls == []


def test_admission_capability_is_one_time(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    gate = _gate(tmp_path, policy)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    f.fetch_admitted("awilu-1", "https://example.com/a", admission=a, gate=gate)
    with pytest.raises(FetchError) as ei:
        f.fetch_admitted("awilu-1", "https://example.com/a", admission=a, gate=gate)
    assert ei.value.code == "admission_invalid"


def test_admitted_denied_blocks_dns(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    a = Admission(False, "qatum_denied", http_status=403)
    with pytest.raises(FetchError) as ei:
        f.fetch_admitted("awilu-1", "https://example.com/", admission=a, gate=None)
    assert ei.value.code == "admission_denied"
    assert policy.calls == 0 and calls == []


def test_admitted_result_is_written_to_ledger(tmp_path):
    policy = _Policy()
    calls = []
    f = _fetcher(policy, calls)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    f.fetch_admitted("awilu-1", "https://example.com/a", admission=a, gate=gate,
                     ledger=ledger, request_id="r1")
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    assert len(rows) == 2 and rows[0]["reason"] == "admitted"
    result = rows[-1]
    assert result["request_id"] == "r1" and result["decision"] == "allow"
    assert result["reason"] == "result:200" and result["status"] == 200
    assert result["ip"] == "93.184.216.34"


def test_admitted_concurrency_limit_is_enforced(tmp_path):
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
    gate = _gate(tmp_path, policy, max_concurrency=10)
    a1 = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1", concurrency=1)
    a2 = gate.admit("awilu-1", "https://example.com", "GET", request_id="r2", concurrency=1)
    assert a1.concurrency == 1 and a2.concurrency == 1
    errors = []

    def run(adm):
        try:
            f.fetch_admitted("awilu-1", "https://example.com/a", admission=adm, gate=gate)
        except Exception as exc:  # pragma: no cover
            errors.append(exc)

    t1 = threading.Thread(target=run, args=(a1,))
    t1.start()
    assert started.wait(5)
    t2 = threading.Thread(target=run, args=(a2,))
    t2.start()
    import time as _time
    _time.sleep(0.3)
    with lock:
        peak = state["peak"]
    release.set()
    t1.join(10); t2.join(10)
    assert not errors
    assert peak == 1, f"per-admission concurrency=1 not enforced, peak={peak}"
