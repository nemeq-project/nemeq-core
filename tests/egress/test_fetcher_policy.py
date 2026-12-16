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


def _fetcher(tmp_path, addresses=("93.184.216.34",), conn=None, **kw):
    return EgressFetcher(_policy(tmp_path), resolver=lambda host: list(addresses),
                         connection_factory=conn or FakeConn, **kw)


def test_default_deny_blocks_before_dns(tmp_path):
    calls = []
    f = EgressFetcher(PolicyStore(tmp_path / "p.json"),
                      resolver=lambda h: calls.append(h) or ["93.184.216.34"])
    with pytest.raises(FetchError) as e:
        f.fetch("unknown", "https://example.com/")
    assert e.value.code == "default_deny"
    assert calls == []


def test_get_and_head_host_only_and_pinned_ip(tmp_path):
    f = _fetcher(tmp_path)
    res = f.fetch("awilu-1", "https://example.com/a")
    assert res.status == 200 and res.body == b"ok" and res.ip == "93.184.216.34"
    assert FakeConn.last.method == "GET" and FakeConn.last.path == "/a"
    assert FakeConn.last.headers == [("Host", "example.com")]
    head = f.fetch("awilu-1", "https://example.com/a", "HEAD")
    assert head.method == "HEAD" and head.body == b""
    assert FakeConn.last.headers == [("Host", "example.com")]


def test_redirect_and_non2xx_denied(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(302)

    f = _fetcher(tmp_path, conn=C)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/")
    assert e.value.code == "redirect_denied"

    class E(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(500)

    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, conn=E).fetch("awilu-1", "https://example.com/")
    assert e.value.code == "upstream_status"


def test_max_bytes_truncates(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(200, b"x" * 11)

    res = _fetcher(tmp_path, conn=C, max_bytes=10).fetch(
        "awilu-1", "https://example.com/")
    assert res.truncated is True and res.body == b"x" * 10


def test_method_guard(tmp_path):
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path).fetch("awilu-1", "https://example.com/", "POST")
    assert e.value.code == "method_not_allowed"


def test_private_and_mixed_answers_are_rejected(tmp_path):
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, addresses=("127.0.0.1",)).fetch(
            "awilu-1", "https://example.com/")
    assert e.value.code == "loopback"
    with pytest.raises(FetchError) as e:
        _fetcher(tmp_path, addresses=("93.184.216.34", "10.0.0.1")).fetch(
            "awilu-1", "https://example.com/")
    assert e.value.code == "private"


def test_bad_certificate_is_denied(tmp_path):
    def bad_conn(**kwargs):
        raise ssl.SSLCertVerificationError("hostname mismatch")

    f = EgressFetcher(_policy(tmp_path), resolver=lambda h: ["93.184.216.34"],
                      connection_factory=bad_conn)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/")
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

    f = EgressFetcher(_policy(tmp_path), max_concurrency=1)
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
            f.fetch("awilu-1", "https://example.com/")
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

    f = EgressFetcher(_policy(tmp_path), max_concurrency=1, timeout=0.1)
    started = threading.Event()
    release = threading.Event()

    def fake_chain(request, **kwargs):
        started.set()
        release.wait(2)
        return FetchResult(200, b"", False, "93.184.216.34", request.host,
                           request.origin, request.method)

    monkeypatch.setattr(fmod, "_fetch_chain", fake_chain)
    first = threading.Thread(target=lambda: f.fetch("awilu-1", "https://example.com/"))
    first.start()
    assert started.wait(2)
    try:
        with pytest.raises(FetchError) as ei:
            f.fetch("awilu-1", "https://example.com/")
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

    f = EgressFetcher(_policy(tmp_path), resolver=slow_dns,
                      max_concurrency=4, max_dns_workers=1, timeout=0.05)
    try:
        for _ in range(4):
            with pytest.raises(FetchError) as ei:
                f.fetch("awilu-1", "https://example.com/")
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
