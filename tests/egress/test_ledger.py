"""G16-R4: fail-closed ledger and per-awilu/per-group limits."""

from __future__ import annotations

import json
import os

import pytest

from egress.ledger import EgressGate, EgressLedger, LedgerError, WindowLimiter
from egress.policy import PolicyStore


def _policy(tmp_path):
    s = PolicyStore(tmp_path / "policy.json")
    s.put_group("web", {"allow": [{"origin": "https://example.com", "methods": ["GET"]}], "deny": []}, actor="admin")
    s.assign("awilu-1", "web", actor="admin")
    return s


def test_allow_is_written_before_network_without_query_or_content(tmp_path):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(s, ledger)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    assert a.allowed and a.reason == "admitted"
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["decision"] == "allow" and "origin" in row
    assert "content" not in row and "query" not in row


def test_ledger_rejects_sensitive_fields(tmp_path):
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    for bad in ({"query": "x"}, {"content": "body"}, {"path": "/secret"}):
        with pytest.raises(LedgerError):
            ledger.append(**bad)


def test_policy_deny_records_deny(tmp_path):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    a = EgressGate(s, ledger).admit("awilu-2", "https://example.com", "GET", request_id="r2")
    assert not a.allowed and a.reason == "default_deny"
    assert json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])["decision"] == "deny"


def test_ledger_failure_is_fail_closed(tmp_path, monkeypatch):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    monkeypatch.setattr(os, "write", lambda *a, **k: (_ for _ in ()).throw(OSError("disk full")))
    a = EgressGate(s, ledger).admit("awilu-1", "https://example.com", "GET", request_id="r3")
    assert not a.allowed and a.reason.startswith("ledger_unavailable")


def test_rate_per_awilu_and_group(tmp_path):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(s, ledger, WindowLimiter(awilu_rpm=1, awilu_per_hour=10, group_rpm=2))
    assert gate.admit("awilu-1", "https://example.com", "GET", request_id="r1").allowed
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r2")
    assert not a.allowed and a.reason == "rate:awilu_rpm"
    # second awilu hits the group limit
    s.put_group("web2", {"allow": [{"origin": "https://example.com", "methods": ["GET"]}], "deny": []}, actor="admin")
    s.assign("awilu-2", "web2", actor="admin")
    s.assign("awilu-3", "web2", actor="admin")
    gate2 = EgressGate(s, EgressLedger(tmp_path / "ledger2.jsonl"), WindowLimiter(awilu_rpm=10, group_rpm=1))
    assert gate2.admit("awilu-2", "https://example.com", "GET", request_id="r3").allowed
    b = gate2.admit("awilu-3", "https://example.com", "GET", request_id="r4")
    assert not b.allowed and b.reason == "rate:group_rpm"


import threading
import time


def test_ledger_row_has_ip_port_status_bytes_and_bounded_fields(tmp_path):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(s, ledger)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1",
                   ip="93.184.216.34", port=443, status=200, bytes=1234)
    assert a.allowed
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["ip"] == "93.184.216.34" and row["port"] == 443
    assert row["status"] == 200 and row["bytes"] == 1234
    for bad in ({"ip": "999.1.1.1"}, {"origin": "https://example.com/?q=x"},
                {"origin": "https://example.com/path"}, {"epishu_id": "x" * 300},
                {"port": 70000}, {"status": 600}, {"bytes": -1},
                {"request_id": "a\nb"}, {"decision": "maybe"}):
        with pytest.raises(LedgerError):
            ledger.append(**bad)


def test_policy_exception_is_deny_and_recorded(tmp_path):
    from egress.policy import PolicyError

    class BrokenPolicy:
        def authorize(self, *a, **k):
            raise PolicyError("corrupt", "boom")

    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(BrokenPolicy(), ledger)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="rp")
    assert not a.allowed and a.reason == "policy_unavailable:corrupt"
    assert a.http_status == 503
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["decision"] == "deny" and row["reason"] == "policy_unavailable:corrupt"


def test_partial_write_loops_until_full(tmp_path, monkeypatch):
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    real_write = os.write
    calls = []

    def short_write(fd, data):
        calls.append(len(data))
        return real_write(fd, data[:3])

    monkeypatch.setattr(os, "write", short_write)
    ledger.append(epishu_id="awilu-1", origin="https://example.com", ip="93.184.216.34",
                  port=443, method="GET", status=200, bytes=10, policy_version=1,
                  rule_id="web:example.com", decision="allow", reason="admitted")
    assert len(calls) > 3
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["bytes"] == 10 and row["decision"] == "allow"


def test_zero_write_and_fsync_and_open_errors_fail_closed(tmp_path, monkeypatch):
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    s = _policy(tmp_path)
    gate = EgressGate(s, ledger)
    monkeypatch.setattr(os, "write", lambda fd, data: 0)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1")
    assert not a.allowed and a.reason == "ledger_unavailable:partial_write"
    monkeypatch.undo()
    monkeypatch.setattr(os, "fsync", lambda fd: (_ for _ in ()).throw(OSError("fsync fail")))
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r2")
    assert not a.allowed and a.reason.startswith("ledger_unavailable")
    monkeypatch.undo()
    monkeypatch.setattr(os, "open", lambda *a, **k: (_ for _ in ()).throw(OSError("open fail")))
    with pytest.raises(LedgerError) as ei:
        ledger.append(request_id="r3", epishu_id="awilu-1", group="", origin="https://example.com",
                      ip="", port=443, method="GET", status=0, bytes=0, policy_version=1,
                      rule_id="", decision="deny", reason="x")
    assert ei.value.code == "ledger_unavailable"


def test_rate_limit_http_429_and_window_boundaries(tmp_path):
    s = _policy(tmp_path)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(s, ledger, WindowLimiter(awilu_rpm=1, awilu_per_hour=10, group_rpm=10))
    assert gate.admit("awilu-1", "https://example.com", "GET", request_id="r1", now=0.0).allowed
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r2", now=59.0)
    assert not a.allowed and a.reason == "rate:awilu_rpm" and a.http_status == 429
    assert gate.admit("awilu-1", "https://example.com", "GET", request_id="r3", now=60.0).allowed
    # hour window
    lim = WindowLimiter(awilu_rpm=10, awilu_per_hour=1, group_rpm=10, clock=lambda: 0.0)
    lim.check("awilu-1", "web", now=0.0)
    with pytest.raises(Exception, match="awilu_hour"):
        lim.check("awilu-1", "web", now=59.0)
    lim.check("awilu-1", "web", now=3600.0)


def test_window_limiter_cross_process_atomic(tmp_path):
    p = tmp_path / "rate-window.json"
    a = WindowLimiter(awilu_rpm=1, awilu_per_hour=10, group_rpm=10, path=p)
    b = WindowLimiter(awilu_rpm=1, awilu_per_hour=10, group_rpm=10, path=p)
    barrier = threading.Barrier(2)
    res = []

    def worker(lim):
        barrier.wait(2)
        try:
            lim.check("awilu-1", "web", now=10.0)
            res.append("ok")
        except Exception as exc:
            res.append(str(exc))

    t1 = threading.Thread(target=worker, args=(a,))
    t2 = threading.Thread(target=worker, args=(b,))
    t1.start(); t2.start(); t1.join(5); t2.join(5)
    assert sorted(res) == ["awilu_rpm", "ok"], res


def test_admission_limits_and_admin_audit(tmp_path):
    s = _policy(tmp_path)   # put_group + assign пишут аудит админ-изменений
    actions = [r["action"] for r in s.audit()]
    assert actions == ["group.put", "assign"], actions
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(s, ledger)
    a = gate.admit("awilu-1", "https://example.com", "GET", request_id="r1",
                   max_bytes=2048, timeout_s=5.0, concurrency=3)
    assert a.allowed and (a.max_bytes, a.timeout_s, a.concurrency) == (2048, 5.0, 3)
    bad = gate.admit("awilu-1", "https://example.com", "GET", request_id="r2", max_bytes=-1)
    assert not bad.allowed and bad.reason == "bad_limits"
