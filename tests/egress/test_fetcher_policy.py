"""G16-R2: policy-integrated fetcher and final TLS/IP safety properties."""

from __future__ import annotations

import ssl
import threading
import time

import pytest

from egress.fetcher import (
    EgressFetcher,
    FetchError,
    FetchResult,
    _PinnedHTTPSConnection,
)
from egress.policy import PolicyStore


class _FakeQatumVerifier:
    """Пропускает только токен 'tok' (G16-R3: qatum обязателен до сети)."""

    def verify(self, token, **kwargs):
        if token != "tok":
            from egress.qatum import QatumError
            raise QatumError("malformed")
        return None


def _policy(tmp_path, origin="https://example.com"):
    s = PolicyStore(tmp_path / "policy.json")
    s.put_group("web", {"allow": [{"origin": origin, "methods": ["GET", "HEAD"]}],
                        "deny": []}, actor="admin")
    s.assign("awilu-1", "web", actor="admin")
    return s


class FakeResponse:
    def __init__(self, status=200, body=b"ok"):
        self.status = status
        self.body = body

    def read(self, n):
        return self.body[:n]


class FakeConn:
    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.headers = []
        self.method = None
        self.path = None
        self.closed = False
        self.response = FakeResponse()
        FakeConn.last = self

    def putrequest(self, method, path, **kw):
        self.method, self.path = method, path

    def putheader(self, name, value):
        self.headers.append((name, value))

    def endheaders(self):
        pass

    def getresponse(self):
        return self.response

    def close(self):
        self.closed = True


def _make_fetcher(policy, **kw):
    kw.setdefault("qatum_verifier", _FakeQatumVerifier())
    return EgressFetcher(policy, **kw)


def _fetcher(tmp_path, addresses=("93.184.216.34",), conn=None, **kw):
    kw.setdefault("qatum_verifier", _FakeQatumVerifier())
    return EgressFetcher(_policy(tmp_path), resolver=lambda host: list(addresses),
                         connection_factory=conn or FakeConn, **kw)


def test_default_deny_blocks_before_dns(tmp_path):
    calls = []
    f = _make_fetcher(PolicyStore(tmp_path / "p.json"),
                      resolver=lambda h: calls.append(h) or ["93.184.216.34"])
    with pytest.raises(FetchError) as e:
        f.fetch("unknown", "https://example.com/", qatum="tok")
    assert e.value.code == "default_deny"
    assert calls == []


def test_get_and_head_host_only_and_pinned_ip(tmp_path):
    f = _fetcher(tmp_path)
    res = f.fetch("awilu-1", "https://example.com/a", qatum="tok")
    assert res.status == 200 and res.body == b"ok" and res.ip == "93.184.216.34"
    assert FakeConn.last.method == "GET" and FakeConn.last.path == "/a"
    assert FakeConn.last.headers == [("Host", "example.com")]
    head = f.fetch("awilu-1", "https://example.com/a", "HEAD", qatum="tok")
    assert head.method == "HEAD" and head.body == b""
    assert FakeConn.last.headers == [("Host", "example.com")]


def test_redirect_and_non2xx_denied(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(302)

    f = _fetcher(tmp_path, conn=C)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/", qatum="tok")
    assert e.value.code == "redirect_denied"

    class E(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(500)

    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, conn=E).fetch("awilu-1", "https://example.com/", qatum="tok")
    assert e.value.code == "upstream_status"


def test_max_bytes_truncates(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(200, b"x" * 11)

    res = _fetcher(tmp_path, conn=C, max_bytes=10).fetch(
        "awilu-1", "https://example.com/", qatum="tok")
    assert res.truncated is True and res.body == b"x" * 10


def test_method_guard(tmp_path):
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path).fetch("awilu-1", "https://example.com/", "POST", qatum="tok")
    assert e.value.code == "method_not_allowed"


def test_private_and_mixed_answers_are_rejected(tmp_path):
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, addresses=("127.0.0.1",)).fetch(
            "awilu-1", "https://example.com/", qatum="tok")
    assert e.value.code == "loopback"
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, addresses=("93.184.216.34", "10.0.0.1")).fetch(
            "awilu-1", "https://example.com/", qatum="tok")
    assert e.value.code == "private"


def test_bad_certificate_is_denied(tmp_path):
    def bad_conn(**kwargs):
        raise ssl.SSLCertVerificationError("hostname mismatch")

    f = _make_fetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                      connection_factory=bad_conn)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/", qatum="tok")
    assert e.value.code == "cert"


def test_tls_pin_uses_validated_ip_and_hostname(monkeypatch):
    seen = {}

    def fake_create(addr, timeout):
        seen["addr"] = addr
        seen["timeout"] = timeout
        return object()

    class Ctx:
        def wrap_socket(self, sock, server_hostname=None):
            seen["server_hostname"] = server_hostname
            return object()

    monkeypatch.setattr("egress.fetcher.socket.create_connection", fake_create)
    conn = _PinnedHTTPSConnection("example.com", "93.184.216.34", 443, 10.0, Ctx())
    conn.connect()
    assert seen["addr"] == ("93.184.216.34", 443)
    assert seen["server_hostname"] == "example.com"


def test_max_concurrency_is_enforced(tmp_path, monkeypatch):
    import egress.fetcher as fmod

    f = _make_fetcher(_policy(tmp_path), max_concurrency=1)
    active = 0
    peak = 0
    started = threading.Event()
    release = threading.Event()
    lock = threading.Lock()
    errors = []

    def fake_chain(request, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        started.set()
        release.wait(2)
        with lock:
            active -= 1
        return FetchResult(200, b"", False, "93.184.216.34", request.host,
                           request.origin, request.method)

    monkeypatch.setattr(fmod, "_fetch_chain", fake_chain)

    def run():
        try:
            f.fetch("awilu-1", "https://example.com/", qatum="tok")
        except Exception as exc:  # pragma: no cover - diagnostic
            errors.append(exc)

    first = threading.Thread(target=run)
    first.start()
    assert started.wait(2)
    second = threading.Thread(target=run)
    second.start()
    time.sleep(0.1)
    assert peak == 1
    release.set()
    first.join(2)
    second.join(2)
    assert not errors


def test_insecure_ssl_context_rejected(tmp_path):
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    with pytest.raises(ValueError):
        _fetcher(tmp_path, context=ctx)
    ctx2 = ssl.create_default_context()
    ctx2.check_hostname = False
    with pytest.raises(ValueError):
        _fetcher(tmp_path, context=ctx2)


def test_semaphore_wait_is_bounded_by_timeout(tmp_path, monkeypatch):
    import egress.fetcher as fmod

    f = _make_fetcher(_policy(tmp_path), max_concurrency=1, timeout=0.1)
    started = threading.Event()
    release = threading.Event()

    def fake_chain(request, **kwargs):
        started.set()
        release.wait(2)
        return FetchResult(200, b"", False, "93.184.216.34", request.host,
                           request.origin, request.method)

    monkeypatch.setattr(fmod, "_fetch_chain", fake_chain)
    first = threading.Thread(target=lambda: f.fetch("awilu-1", "https://example.com/", qatum="tok"))
    first.start()
    assert started.wait(2)
    try:
        with pytest.raises(FetchError) as ei:
            f.fetch("awilu-1", "https://example.com/", qatum="tok")
        assert ei.value.code == "concurrency_timeout"
    finally:
        release.set()
        first.join(2)


def test_repeated_dns_timeouts_do_not_grow_resolver_threads(tmp_path):
    """Повторные DNS-таймауты не плодят resolver-потоки сверх лимита пула."""
    active = 0
    peak = 0
    lock = threading.Lock()
    gate = threading.Event()
    calls = 0

    def slow_dns(host):
        nonlocal active, peak, calls
        with lock:
            active += 1
            calls += 1
            peak = max(peak, active)
        gate.wait(5)
        with lock:
            active -= 1
        return ["93.184.216.34"]

    f = _make_fetcher(_policy(tmp_path), resolver=slow_dns,
                      max_concurrency=4, max_dns_workers=1, timeout=0.05)
    try:
        for _ in range(4):
            with pytest.raises(FetchError) as ei:
                f.fetch("awilu-1", "https://example.com/", qatum="tok")
            assert ei.value.code == "dns_timeout"
        with lock:
            assert peak <= 1, f"peak resolver threads {peak} > 1"
            assert calls == 1, f"queued dns calls started: {calls}"
    finally:
        gate.set()
        f.close()


def test_autonomous_resolve_repeated_timeouts_bounded_by_default_pool():
    """Автономный resolve_public: повторные таймауты не накапливают потоки."""
    import egress.fetcher as fmod

    active = 0
    peak = 0
    lock = threading.Lock()
    gate = threading.Event()

    def slow_dns(host):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        gate.wait(5)
        with lock:
            active -= 1
        return ["93.184.216.34"]

    try:
        for _ in range(fmod.DEFAULT_DNS_WORKERS + 3):
            with pytest.raises(FetchError) as ei:
                fmod.resolve_public("example.com", dns=slow_dns, timeout_s=0.05)
            assert ei.value.code == "dns_timeout"
        with lock:
            assert peak <= fmod.DEFAULT_DNS_WORKERS, (
                f"peak resolver threads {peak} > {fmod.DEFAULT_DNS_WORKERS}")
    finally:
        gate.set()


def test_gateway_requires_valid_qatum_before_network(tmp_path):
    """G16-R3: без валидного qatum шлюз не выходит в DNS/сеть."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from egress.qatum import JtiRegistry, QatumVerifier, issue_qatum

    key = Ed25519PrivateKey.generate()
    verifier = QatumVerifier(key.public_key(), audience="babu",
                             current_epoch=lambda ep: 1,
                             registry=JtiRegistry(tmp_path / "jti.json"),
                             clock=lambda: 1000.0)
    calls = []
    f = EgressFetcher(_policy(tmp_path), resolver=lambda h: calls.append(h) or ["93.184.216.34"],
                      connection_factory=FakeConn, qatum_verifier=verifier)
    # без qatum — отказ до DNS
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/a")
    assert e.value.code == "qatum_required" and calls == []
    # qatum на другой путь (подмена URL) — отказ до DNS
    token = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=1, aud="babu",
                        exp=1100.0, jti="j1", method="GET",
                        origin="https://example.com", path="/b", now=1000.0)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/a", qatum=token)
    assert e.value.code == "qatum_denied" and calls == []
    # валидный qatum — запрос проходит
    good = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=1, aud="babu",
                       exp=1100.0, jti="j2", method="GET",
                       origin="https://example.com", path="/a", now=1000.0)
    res = f.fetch("awilu-1", "https://example.com/a", qatum=good)
    assert res.status == 200 and calls == ["example.com"]


def _qatum_gateway(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from egress.ledger import EgressGate, EgressLedger
    from egress.qatum import JtiRegistry, QatumVerifier, issue_qatum

    key = Ed25519PrivateKey.generate()
    verifier = QatumVerifier(key.public_key(), audience="babu",
                             current_epoch=lambda ep: 1,
                             registry=JtiRegistry(tmp_path / "jti.json"),
                             clock=lambda: 1000.0)
    ledger = EgressLedger(tmp_path / "ledger.jsonl")
    gate = EgressGate(_policy(tmp_path), ledger)
    return key, verifier, ledger, gate


def test_fetcher_records_success_result_in_ledger(tmp_path):
    import json
    from egress.qatum import issue_qatum

    key, verifier, ledger, gate = _qatum_gateway(tmp_path)
    f = EgressFetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                      connection_factory=FakeConn, qatum_verifier=verifier)
    assert gate.admit("awilu-1", "https://example.com", "GET", request_id="r1").allowed
    token = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=1, aud="babu",
                        exp=1100.0, jti="j1", method="GET",
                        origin="https://example.com", path="/a", now=1000.0)
    res = f.fetch("awilu-1", "https://example.com/a", qatum=token,
                  ledger=ledger, request_id="r1")
    assert res.status == 200
    rows = [json.loads(x) for x in (tmp_path / "ledger.jsonl").read_text().splitlines()]
    result = rows[-1]
    assert result["decision"] == "allow" and result["reason"] == "result:200"
    assert result["status"] == 200 and result["bytes"] == len(res.body)
    assert result["ip"] == "93.184.216.34" and result["origin"] == "https://example.com"


def test_fetcher_records_error_and_redirect_in_ledger(tmp_path):
    import json
    from egress.qatum import issue_qatum

    key, verifier, ledger, gate = _qatum_gateway(tmp_path)
    f = EgressFetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                      connection_factory=FakeConn, qatum_verifier=verifier)
    with pytest.raises(FetchError):
        f.fetch("awilu-1", "https://example.com/a", qatum="bad",
                ledger=ledger, request_id="r-bad")
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["decision"] == "deny" and row["reason"] == "error:qatum_denied"
    assert row["status"] == 0 and row["bytes"] == 0

    class RedirectConn(FakeConn):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.response = FakeResponse(status=302)
    token = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=1, aud="babu",
                        exp=1100.0, jti="j2", method="GET",
                        origin="https://example.com", path="/a", now=1000.0)
    f2 = EgressFetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                       connection_factory=RedirectConn, qatum_verifier=verifier)
    with pytest.raises(FetchError):
        f2.fetch("awilu-1", "https://example.com/a", qatum=token,
                 ledger=ledger, request_id="r-redir")
    row = json.loads((tmp_path / "ledger.jsonl").read_text().splitlines()[-1])
    assert row["decision"] == "deny" and row["reason"] == "error:redirect_denied"


def test_result_ledger_failure_is_fail_closed(tmp_path, monkeypatch):
    import os as _os
    from egress.qatum import issue_qatum

    key, verifier, ledger, gate = _qatum_gateway(tmp_path)
    f = EgressFetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                      connection_factory=FakeConn, qatum_verifier=verifier)
    token = issue_qatum(key, epishu_id="awilu-1", incarnation_epoch=1, aud="babu",
                        exp=1100.0, jti="j1", method="GET",
                        origin="https://example.com", path="/a", now=1000.0)
    monkeypatch.setattr(_os, "write", lambda fd, data: 0)
    with pytest.raises(FetchError) as ei:
        f.fetch("awilu-1", "https://example.com/a", qatum=token,
                ledger=ledger, request_id="r1")
    assert ei.value.code == "ledger_unavailable"
