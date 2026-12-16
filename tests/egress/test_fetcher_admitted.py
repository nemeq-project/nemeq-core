"""#330: pre-admitted путь EgressFetcher (qatum уже проверен, policy/rate/ledger allow записаны)."""

from __future__ import annotations

import json

import pytest

from egress.fetcher import EgressFetcher, FetchError
from egress.ledger import Admission, EgressLedger


class _SpyPolicy:
    def __init__(self):
        self.calls = 0

    def authorize(self, *a, **k):
        self.calls += 1
        raise AssertionError("policy не должен вызываться в admitted-режиме")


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


def _fetcher(policy, calls):
    return EgressFetcher(
        policy, qatum_verifier=None,
        resolver=lambda host: calls.append(host) or ["93.184.216.34"],
        connection_factory=_Conn,
    )


def test_admitted_skips_qatum_and_policy(tmp_path):
    policy = _SpyPolicy()
    calls = []
    f = _fetcher(policy, calls)
    a = Admission(True, "admitted", max_bytes=4096, timeout_s=5.0, concurrency=2)
    res = f.fetch("awilu-1", "https://example.com/a", admitted=a)
    assert res.status == 200 and res.body == b"ok"
    assert policy.calls == 0
    assert calls == ["example.com"]


def test_admitted_denied_blocks_dns(tmp_path):
    policy = _SpyPolicy()
    calls = []
    f = _fetcher(policy, calls)
    a = Admission(False, "qatum_denied", http_status=403)
    with pytest.raises(FetchError) as ei:
        f.fetch("awilu-1", "https://example.com/", admitted=a)
    assert ei.value.code == "admission_denied"
    assert policy.calls == 0 and calls == []


def test_admitted_result_is_written_to_ledger(tmp_path):
    policy = _SpyPolicy()
    calls = []
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    f = _fetcher(policy, calls)
    a = Admission(True, "admitted", max_bytes=4096, timeout_s=5.0, concurrency=2)
    f.fetch("awilu-1", "https://example.com/a", admitted=a,
            ledger=ledger, request_id="r1")
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["request_id"] == "r1" and row["decision"] == "allow"
    assert row["reason"] == "result:200" and row["status"] == 200
    assert row["ip"] == "93.184.216.34"
