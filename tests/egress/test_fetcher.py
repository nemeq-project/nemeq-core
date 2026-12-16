"""G16-R2: HTTPS fetcher safety properties (no real network)."""

from __future__ import annotations

import pytest

from egress.fetcher import EgressFetcher, FetchError, _canonical_url, _public_ip
from egress.policy import PolicyStore


def _policy(tmp_path, origin="https://example.com"):
    s = PolicyStore(tmp_path / "policy.json")
    s.put_group("web", {"allow": [{"origin": origin, "methods": ["GET", "HEAD"]}], "deny": []}, actor="admin")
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


def test_canonical_url_rejects_query_userinfo_ip_literal():
    assert _canonical_url("https://example.com/a")[0] == "https://example.com"
    for bad in ("http://example.com/", "https://user:pw@example.com/",
                "https://example.com/?q=x", "https://93.184.216.34/",
                "https://example.com:8443/"):
        with pytest.raises(FetchError):
            _canonical_url(bad)


def test_default_deny_blocks_before_dns(tmp_path):
    f = EgressFetcher(PolicyStore(tmp_path / "p.json"), resolver=lambda h: ["93.184.216.34"])
    with pytest.raises(FetchError) as e:
        f.fetch("unknown", "https://example.com/")
    assert e.value.code == "default_deny"


def test_private_ip_and_mixed_answers_are_rejected(tmp_path):
    f = _fetcher(tmp_path, addresses=("127.0.0.1",))
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/")
    assert e.value.code == "private_or_special_ip"
    f2 = _fetcher(tmp_path, addresses=("93.184.216.34", "10.0.0.1"))
    with pytest.raises(FetchError):
        f2.fetch("awilu-1", "https://example.com/")
    with pytest.raises(FetchError):
        _public_ip("::ffff:127.0.0.1")


def test_get_has_only_host_and_no_query(tmp_path):
    f = _fetcher(tmp_path)
    res = f.fetch("awilu-1", "https://example.com/a")
    assert res.status == 200 and res.body == b"ok" and res.ip == "93.184.216.34"
    assert FakeConn.last.method == "GET" and FakeConn.last.path == "/a"
    assert FakeConn.last.headers == [("Host", "example.com")]
    f.fetch("awilu-1", "https://example.com/a", "HEAD")


def test_redirect_and_non2xx_denied(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(302)
    f = _fetcher(tmp_path, conn=C)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/")
    assert e.value.code == "redirect_denied"


def test_max_bytes_and_method_guard(tmp_path):
    class C(FakeConn):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.response = FakeResponse(200, b"x" * 11)
    f = _fetcher(tmp_path, conn=C, max_bytes=10)
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/")
    assert e.value.code == "max_bytes_exceeded"
    with pytest.raises(FetchError) as e:
        f.fetch("awilu-1", "https://example.com/", "POST")
    assert e.value.code == "method_not_allowed"
