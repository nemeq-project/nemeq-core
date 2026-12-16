"""tests/egress/test_babu.py — pytest, tmp_path, без сети.

BabuService — тонкая обвязка: parse -> kill switch -> fetcher.fetch_gated
(qatum-first -> gate.admit -> сеть -> result ledger). qatum/gate внутри fetcher.
"""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from egress.babu import BabuError, BabuResult, BabuService
from egress.fetcher import FetchError
from egress.ledger import LedgerError
from egress.qatum import QatumError, QatumVerifier, issue_qatum

EPI_SHU = "ep-1"
URL = "https://example.org/api/x"
METHOD = "GET"


class FakeLedger:
    def __init__(self, fail: bool = False) -> None:
        self.rows: list[dict] = []
        self.fail = fail

    def append(self, **fields) -> None:
        if self.fail:
            raise LedgerError("disk")
        self.rows.append(fields)


class FakeGate:
    def admit(self, *a, **k):
        raise AssertionError("BabuService не вызывает gate.admit напрямую")


class FakeResult:
    status = 200
    body = b"hello"
    truncated = False
    pinned_ip = "93.184.216.34"
    host = "example.org"
    origin = "https://example.org"
    method = METHOD
    untrusted = True


class FakeFetcher:
    def __init__(self, result=None, error: Exception | None = None) -> None:
        self.result = result or FakeResult()
        self.error = error
        self.calls: list[dict] = []

    def fetch_gated(self, epishu_id, url, method, *, qatum, gate, ledger=None,
                    request_id=None):
        self.calls.append({
            "epishu_id": epishu_id, "url": url, "method": method, "qatum": qatum,
            "gate": gate, "ledger": ledger, "request_id": request_id,
        })
        if self.error is not None:
            raise self.error
        return self.result


def _make_service(*, fetch_result=None, fetch_error=None, kill=None,
                  ledger_fail: bool = False):
    ledger = FakeLedger(fail=ledger_fail)
    gate = FakeGate()
    fetcher = FakeFetcher(fetch_result if fetch_result is not None else FakeResult(),
                          error=fetch_error)
    svc = BabuService(fetcher, gate, object(), ledger, kill_switch=kill)
    return svc, ledger, gate, fetcher


def test_happy_path_passes_qatum_gate_ledger_request_id():
    svc, ledger, gate, fetcher = _make_service(
        fetch_result=FakeResult(),
    )
    res = svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert isinstance(res, BabuResult)
    assert res.status == 200 and res.body == b"hello"
    assert res.host == "example.org" and res.origin == "https://example.org"
    assert res.method == METHOD and res.untrusted is True
    assert len(fetcher.calls) == 1
    call = fetcher.calls[0]
    assert call["epishu_id"] == EPI_SHU and call["qatum"] == "qatum-token"
    assert call["gate"] is gate and call["ledger"] is ledger
    assert call["request_id"]
    assert ledger.rows == []


def test_kill_switch_denies_before_fetcher():
    svc, ledger, _gate, fetcher = _make_service(kill=lambda: True)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert ei.value.code == "kill_switch" and ei.value.http_status == 503
    assert fetcher.calls == []
    assert len(ledger.rows) == 1 and ledger.rows[0]["reason"] == "kill_switch"


def test_kill_switch_ledger_failure_fail_closed():
    svc, _ledger, _gate, fetcher = _make_service(kill=lambda: True, ledger_fail=True)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert ei.value.code == "ledger_unavailable" and ei.value.http_status == 503
    assert fetcher.calls == []


def test_bad_url_400_no_fetcher():
    svc, ledger, _gate, fetcher = _make_service()
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, "http://example.org/x", METHOD, "qatum-token")
    assert ei.value.code == "bad_request" and ei.value.http_status == 400
    assert fetcher.calls == []


@pytest.mark.parametrize("code,http,expected_status", [
    ("qatum_denied", 403, 403),
    ("rate:awilu_rpm", 429, 429),
    ("ledger_unavailable", 503, 503),
    ("default_deny", 403, 403),
    ("upstream_status", None, 502),
    ("redirect_denied", None, 502),
])
def test_fetch_error_mapping(code, http, expected_status):
    err = FetchError(code, "detail", http_status=http)
    svc, _ledger, _gate, _fetcher = _make_service(fetch_error=err)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert ei.value.code == code and ei.value.http_status == expected_status


def test_fetch_error_mapping_without_http_status_known_codes():
    svc, _l, _g, _f = _make_service(fetch_error=FetchError("qatum_denied"))
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "tok")
    assert ei.value.http_status == 403
    svc, _l, _g, _f = _make_service(fetch_error=FetchError("ledger_unavailable"))
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "tok")
    assert ei.value.http_status == 503
    svc, _l, _g, _f = _make_service(fetch_error=FetchError("rate:group_rpm"))
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "tok")
    assert ei.value.http_status == 429


def test_real_qatum_roundtrip_replay():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    now = 1_800_000_000.0
    q = issue_qatum(key, epishu_id=EPI_SHU, incarnation_epoch=1, aud="babu",
                    method=METHOD, origin="https://example.org", path="/api/x",
                    jti=f"jti-{uuid.uuid4().hex}", exp=int(now) + 60, now=now)
    from egress.qatum import JtiRegistry
    verifier = QatumVerifier(key.public_key(), audience="babu",
                             current_epoch=lambda ep: 1,
                             registry=JtiRegistry(Path("/tmp") / f"jti-rt-{uuid.uuid4().hex}.json"),
                             clock=lambda: float(now))
    verifier.verify(q, epishu_id=EPI_SHU, method=METHOD,
                    origin="https://example.org", path="/api/x")
    with pytest.raises(QatumError):
        verifier.verify(q, epishu_id=EPI_SHU, method=METHOD,
                        origin="https://example.org", path="/api/x")
