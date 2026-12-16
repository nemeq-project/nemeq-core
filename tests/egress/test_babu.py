"""tests/egress/test_babu.py — pytest, tmp_path, без сети.

Gate/verifier/fetcher/ledger — duck-typed фейки с контрактами из ТЗ
(gate сам пишет deny-строки; fetcher получает admitted/ledger/request_id).
Реальные Ed25519-qatum: issue_qatum + свежий jti на каждый вызов,
QatumVerifier(current_epoch/clock) — отдельный roundtrip-тест.
"""
from __future__ import annotations

import uuid
from pathlib import Path
from typing import List, Optional

import pytest

from egress.babu import BabuError, BabuResult, BabuService
from egress.fetcher import FetchError
from egress.ledger import Admission, LedgerError
from egress.qatum import QatumError, QatumVerifier, issue_qatum

EPI_SHU = "ep-1"
URL = "https://example.org/api/x"
METHOD = "GET"


# ---------- фейки ----------

class FakeLedger:
    """Копит deny-строки; admission/result пишутся реальными gate/fetcher."""

    def __init__(self) -> None:
        self.rows: List[dict] = []

    def append(self, **fields) -> None:
        self.rows.append(fields)

    def deny(self, **fields) -> None:
        self.append(**fields)


def _admission(
    allowed: bool = True,
    reason: str = "admit",
    rule_id: str = "allow-web",
    policy_version: int = 1,
    http_status: int = 200,
    max_bytes: int = 4096,
) -> Admission:
    # позиционный порядок из ТЗ:
    # (allowed, reason, rule_id, policy_version, group, http_status,
    #  max_bytes, timeout_s, concurrency)
    return Admission(
        allowed, reason, rule_id, policy_version, "web",
        http_status, max_bytes, 10, 2,
    )


class FakeGate:
    """Повторяет EgressGate: сам пишет deny-строку при allowed=False."""

    def __init__(self, ledger, admission: Optional[Admission] = None,
                 error: Optional[Exception] = None) -> None:
        self.ledger = ledger
        self.admission = admission
        self.error = error
        self.calls: List[tuple] = []

    def verify_admission(self, admission) -> bool:
        return True

    def admit(self, epishu_id, origin, method, *, request_id, **kwargs):
        self.calls.append((epishu_id, origin, method, request_id))
        if self.error is not None:
            raise self.error
        adm = self.admission
        assert adm is not None, "тест не задал Admission"
        if not adm.allowed:
            self.ledger.append(
                request_id=request_id,
                epishu_id=epishu_id,
                group="",
                decision="deny",
                reason=adm.reason,
                rule_id=adm.rule_id,
                policy_version=adm.policy_version,
                origin=origin,
                method=method,
                ip="",
                port=443,
                status=0,
                bytes=0,
            )
        return adm


class FakeVerifier:
    """errors — список QatumError, бросаемых по очереди."""

    def __init__(self, errors=()) -> None:
        self.errors = list(errors)
        self.calls: List[tuple] = []

    def verify(self, qatum, *, epishu_id, method, origin, path):
        self.calls.append((epishu_id, method, origin, path))
        if self.errors:
            err = self.errors.pop(0)
            if err is not None:
                raise err


class FetchResult:
    """Аналог результата EgressFetcher.fetch."""

    def __init__(self, status=200, body=b"ok", truncated=False,
                 pinned_ip="10.0.0.1", host="example.org",
                 origin="https://example.org", method="GET") -> None:
        self.status = status
        self.body = body
        self.truncated = truncated
        self.pinned_ip = pinned_ip
        self.host = host
        self.origin = origin
        self.method = method


class FakeFetcher:
    def __init__(self, result=None, error=None) -> None:
        self.result = result
        self.error = error
        self.calls: List[dict] = []

    def fetch_admitted(self, epishu_id, url, method, *, admission, gate,
                       ledger=None, request_id=None):
        self.calls.append({
            "epishu_id": epishu_id, "url": url, "method": method,
            "admitted": admission, "gate": gate, "request_id": request_id,
        })
        if self.error is not None:
            raise self.error
        return self.result


# ---------- реальные Ed25519-qatum ----------

_jti_counter = 0


def _fresh_qatum(keypair, epishu, method, origin, path, now, ttl=60):
    """issue_qatum со свежим jti (уникальным на каждый вызов)."""
    global _jti_counter
    _jti_counter += 1
    return issue_qatum(
        keypair,
        epishu_id=epishu,
        incarnation_epoch=1,
        aud="babu",
        method=method,
        origin=origin,
        path=path,
        jti=f"jti-{uuid.uuid4().hex}-{_jti_counter}",
        exp=int(now) + ttl,
        now=now,
    )


@pytest.fixture
def keypair():
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    return Ed25519PrivateKey.generate()


@pytest.fixture
def clock():
    return lambda: 1_800_000_000.0


def test_real_qatum_roundtrip(keypair, clock):
    """Валидный qatum проходит verify один раз; повторный — replay."""
    now = clock()
    q = _fresh_qatum(keypair, EPI_SHU, METHOD, "https://example.org", "/api/x", now)
    from egress.qatum import JtiRegistry
    verifier = QatumVerifier(keypair.public_key(), audience="babu",
                             current_epoch=lambda ep: 1,
                             registry=JtiRegistry(Path("/tmp") / f"jti-rt-{uuid.uuid4().hex}.json"),
                             clock=lambda: float(now))
    # один вызов — OK
    verifier.verify(q, epishu_id=EPI_SHU, method=METHOD,
                    origin="https://example.org", path="/api/x")
    # тот же qatum повторно — отказ (jti потреблён)
    with pytest.raises(QatumError):
        verifier.verify(q, epishu_id=EPI_SHU, method=METHOD,
                        origin="https://example.org", path="/api/x")


# ---------- сборка сервиса ----------

def _make_service(*, verifier=None, gate_admission=None, gate_error=None,
                  fetch_result=None, fetch_error=None, kill=None):
    ledger = FakeLedger()
    verifier = verifier if verifier is not None else FakeVerifier()
    admission = gate_admission if gate_admission is not None else _admission()
    gate = FakeGate(ledger, admission, error=gate_error)
    fetcher = FakeFetcher(fetch_result if fetch_result is not None
                          else FetchResult(), error=fetch_error)
    svc = BabuService(fetcher, gate, verifier, ledger, kill_switch=kill)
    return svc, ledger, gate, fetcher, verifier


# ---------- тесты ----------

def test_happy_path():
    svc, ledger, gate, fetcher, verifier = _make_service(
        fetch_result=FetchResult(status=200, body=b"hello", truncated=False),
    )
    res = svc.handle(EPI_SHU, URL, METHOD, "qatum-token")

    assert isinstance(res, BabuResult)
    assert res.status == 200
    assert res.body == b"hello"
    assert res.truncated is False
    assert res.host == "example.org"
    assert res.origin == "https://example.org"
    assert res.method == METHOD
    assert res.untrusted is True  # всегда

    # qatum проверен один раз (не потреблён дважды на уровне сервиса)
    assert len(verifier.calls) == 1
    # gate вызван с request_id
    assert len(gate.calls) == 1
    assert gate.calls[0][0] == EPI_SHU
    assert gate.calls[0][3]  # непустой request_id
    # fetcher получил admitted/ledger/request_id, qatum не передавался
    assert len(fetcher.calls) == 1
    call = fetcher.calls[0]
    assert call["admitted"].allowed is True
    assert call["request_id"] == gate.calls[0][3]
    # deny-строк нет (admission/result пишут gate/fetcher)
    assert ledger.rows == []


def test_qatum_denied_skips_policy_and_gate():
    svc, ledger, gate, fetcher, verifier = _make_service(
        verifier=FakeVerifier([QatumError("bad_sig")]),
    )
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")

    exc = ei.value
    assert exc.code == "qatum_denied"
    assert exc.http_status == 403
    assert exc.detail == "bad_sig"

    assert verifier.calls  # verify всё же был
    assert gate.calls == []      # policy/gate НЕ вызван
    assert fetcher.calls == []   # fetcher НЕ вызван

    assert len(ledger.rows) == 1
    row = ledger.rows[0]
    assert row["reason"] == "qatum_denied:bad_sig"
    assert row["policy_version"] == 0
    assert row["rule_id"] == ""
    assert row["origin"] == "https://example.org" and row["method"] == "GET"
    assert row["ip"] == "" and row["status"] == 0


def test_qatum_not_consumed_twice():
    """Повторный handle с тем же qatum -> replay -> 403."""
    svc, ledger, gate, fetcher, verifier = _make_service(
        verifier=FakeVerifier([None, QatumError("replay")]),
    )
    # первый вызов: verifier без ошибки (None в списке = успех)
    svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert ei.value.code == "qatum_denied"
    assert ei.value.http_status == 403
    assert len(fetcher.calls) == 1  # второй fetch не состоялся


def test_missing_policy_denied():
    """Валидный qatum, пустой policy store -> gate deny, 403, fetcher не вызван."""
    svc, ledger, gate, fetcher, verifier = _make_service(
        gate_admission=_admission(
            allowed=False, reason="policy_missing", rule_id="",
            policy_version=0, http_status=403, max_bytes=0,
        ),
    )
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")

    assert ei.value.http_status == 403
    assert fetcher.calls == []
    assert len(ledger.rows) == 1
    assert ledger.rows[0]["reason"] == "policy_missing"
    assert ledger.rows[0]["status"] == 0


def test_ledger_failure_at_gate():
    svc, ledger, gate, fetcher, verifier = _make_service(
        gate_admission=_admission(),
        gate_error=LedgerError("ledger down"),
    )
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")

    exc = ei.value
    assert exc.code == "ledger_unavailable"
    assert exc.http_status == 503
    assert fetcher.calls == []


def test_kill_switch():
    svc, ledger, gate, fetcher, verifier = _make_service(kill=lambda: True)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")

    exc = ei.value
    assert exc.code == "kill_switch"
    assert exc.http_status == 503
    assert verifier.calls == []
    assert gate.calls == []
    assert fetcher.calls == []
    assert len(ledger.rows) == 1
    row = ledger.rows[0]
    assert row["reason"] == "kill_switch"
    assert row["policy_version"] == 0
    assert row["rule_id"] == ""
    assert row["origin"] == "https://example.org" and row["method"] == "GET"
    assert row["ip"] == "" and row["status"] == 0


def test_kill_switch_ledger_failure_fail_closed():
    """Ошибка ledger при записи deny — fail-closed 503."""
    class BrokenLedger(FakeLedger):
        def append(self, **fields):
            raise LedgerError("ledger down")

    ledger = BrokenLedger()
    gate = FakeGate(ledger, _admission())
    fetcher = FakeFetcher(FetchResult())
    svc = BabuService(fetcher, gate, FakeVerifier(), ledger,
                      kill_switch=lambda: True)
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    assert ei.value.code == "ledger_unavailable"
    assert ei.value.http_status == 503
    assert gate.calls == [] and fetcher.calls == []


def test_bad_url_400_no_network():
    svc, ledger, gate, fetcher, verifier = _make_service()
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, "not-a-url", METHOD, "qatum-token")
    exc = ei.value
    assert exc.code == "bad_request"
    assert exc.http_status == 400
    assert verifier.calls == []
    assert gate.calls == []
    assert fetcher.calls == []
    assert ledger.rows == []


@pytest.mark.parametrize("code,expected_status", [
    ("concurrency_timeout", 503),
    ("ledger_unavailable", 503),
    ("upstream", 502),
    ("dns", 502),
    ("cert", 502),
    ("redirect", 502),
])
def test_fetch_error_mapping(code, expected_status):
    svc, ledger, gate, fetcher, verifier = _make_service(
        fetch_error=FetchError(code=code, detail="boom"),
    )
    with pytest.raises(BabuError) as ei:
        svc.handle(EPI_SHU, URL, METHOD, "qatum-token")
    exc = ei.value
    assert exc.code == code
    assert exc.http_status == expected_status
    assert exc.detail == "boom"
