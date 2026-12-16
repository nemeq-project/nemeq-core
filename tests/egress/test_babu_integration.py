"""#330: BabuService на реальных EgressGate/EgressLedger/QatumVerifier/EgressFetcher."""

from __future__ import annotations

import json

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from egress.babu import BabuError, BabuService
from egress.fetcher import EgressFetcher
from egress.ledger import EgressGate, EgressLedger, LedgerError, WindowLimiter
from egress.policy import PolicyStore
from egress.qatum import JtiRegistry, QatumVerifier, issue_qatum

EPI = "awilu-1"
URL = "https://example.org/api/x"
ORIGIN = "https://example.org"
PATH = "/api/x"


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


def _policy(tmp_path, allow=True):
    p = PolicyStore(tmp_path / "policy.json")
    if allow:
        p.put_group("web", {"allow": [{"origin": ORIGIN, "methods": ["GET"]}],
                            "deny": []}, actor="admin")
        p.assign(EPI, "web", actor="admin")
    return p


def _setup(tmp_path, *, allow=True):
    policy = _policy(tmp_path, allow=allow)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(policy, ledger, WindowLimiter(
        awilu_rpm=100, awilu_per_hour=1000, group_rpm=1000))
    key = Ed25519PrivateKey.generate()
    verifier = QatumVerifier(
        key.public_key(), audience="babu", current_epoch=lambda ep: 1,
        registry=JtiRegistry(tmp_path / "jti.json"), clock=lambda: 1000.0)
    fetcher = EgressFetcher(
        policy, qatum_verifier=verifier,
        resolver=lambda host: ["93.184.216.34"],
        connection_factory=_Conn,
    )
    svc = BabuService(fetcher, gate, verifier, ledger)
    return policy, ledger, key, svc


def _token(key, jti="j1"):
    return issue_qatum(
        key, epishu_id=EPI, incarnation_epoch=1, aud="babu", exp=1100.0,
        jti=jti, method="GET", origin=ORIGIN, path=PATH, now=1000.0)


def _rows(ledger):
    return [json.loads(line) for line in ledger.path.read_text().splitlines()]


def test_real_happy_path_gate_allow_then_result(tmp_path):
    _policy_, ledger, key, svc = _setup(tmp_path)
    res = svc.handle(EPI, URL, "GET", _token(key))
    assert res.status == 200 and res.body == b"ok" and res.untrusted is True
    rows = _rows(ledger)
    assert [r["decision"] for r in rows] == ["allow", "allow"]
    assert rows[0]["reason"] == "admitted"
    assert rows[1]["reason"] == "result:200" and rows[1]["status"] == 200


def test_real_qatum_denied_before_policy(tmp_path):
    policy, ledger, _key, svc = _setup(tmp_path)
    policy.authorize = lambda *a, **k: pytest.fail("policy must not be called")
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI, URL, "GET", "bad")
    assert ei.value.code == "qatum_denied" and ei.value.http_status == 403
    rows = _rows(ledger)
    assert len(rows) == 1 and rows[0]["decision"] == "deny"
    assert rows[0]["reason"].startswith("error:qatum_denied:")


def test_real_missing_policy_denied_no_fetch(tmp_path):
    _policy_, ledger, key, svc = _setup(tmp_path, allow=False)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI, URL, "GET", _token(key))
    assert ei.value.code == "default_deny" and ei.value.http_status == 403
    rows = _rows(ledger)
    assert len(rows) == 1 and rows[0]["decision"] == "deny"


def test_real_ledger_failure_no_fetch(tmp_path, monkeypatch):
    _policy_, ledger, key, svc = _setup(tmp_path)

    def boom(**fields):
        raise LedgerError("disk")

    monkeypatch.setattr(ledger, "append", boom)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI, URL, "GET", _token(key))
    assert ei.value.code.startswith("ledger_unavailable") and ei.value.http_status == 503
