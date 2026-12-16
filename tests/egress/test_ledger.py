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
