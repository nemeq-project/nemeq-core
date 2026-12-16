"""G16-R2: canonical URL, DNS-фильтр, цепочка fetcher (без сети)."""

from __future__ import annotations

import ssl
import threading

import pytest

from egress.fetcher import (
    FetchError,
    FetchRequest,
    PinnedConnection,
    classify_ip,
    fetch,
    parse_request,
    resolve_public,
)


def _req(url: str = "https://example.com/page", method: str = "GET") -> FetchRequest:
    return parse_request(url, method)


def test_parse_get_and_head_ok():
    r = parse_request("https://Example.COM/x")
    assert r.method == "GET" and r.host == "example.com" and r.path == "/x"
    assert r.origin == "https://example.com"
    assert parse_request("https://example.com", "head").method == "HEAD"


@pytest.mark.parametrize("url", [
    "https://example.com/?q=secret",
    "https://example.com/#frag",
    "https://user:pass@example.com/",
    "https://1.2.3.4/",
    "http://example.com/",
    "https://exa mple.com/",
    "https://example.com:8443/",
    "https://localhost/",
])
def test_parse_rejects(url):
    with pytest.raises(FetchError):
        parse_request(url)


@pytest.mark.parametrize("url", [
    "https://example.com?",
    "https://example.com#",
    "https://example.com@/",
    "https://@example.com/",
    "https://example.com/path?",
    "https://example.com/a#",
])
def test_parse_rejects_empty_delimiters(url):
    with pytest.raises(FetchError):
        parse_request(url)


def test_parse_canonicalizes_idn_and_trailing_dot():
    assert parse_request("https://\u041f\u0440\u0438\u043c\u0435\u0440.\u0420\u0424/").host == "xn--e1afmkfd.xn--p1ai"
    assert parse_request("https://example.com./a").host == "example.com"
    assert parse_request("https://example.com./a").origin == "https://example.com"


def test_parse_rejects_double_dot_and_leading_dot():
    with pytest.raises(FetchError):
        parse_request("https://example.com../")
    with pytest.raises(FetchError):
        parse_request("https://.example.com/")


def test_resolve_mapped_ipv4_is_checked_against_deny_networks():
    with pytest.raises(FetchError) as ei:
        resolve_public("example.com", dns=lambda h: ["::ffff:8.8.8.8"],
                       extra_deny=["8.8.8.0/24"])
    assert ei.value.code == "nemeq_infra"


def test_resolve_dns_timeout_is_bounded():
    gate = threading.Event()
    try:
        with pytest.raises(FetchError) as ei:
            resolve_public("example.com",
                           dns=lambda h: gate.wait(2) and ["8.8.8.8"],
                           timeout_s=0.05)
        assert ei.value.code == "dns_timeout"
    finally:
        gate.set()


def test_parse_method_and_length():
    with pytest.raises(FetchError) as ei:
        parse_request("https://example.com/", "POST")
    assert ei.value.code == "method_not_allowed"
    with pytest.raises(FetchError) as ei:
        parse_request("https://example.com/" + "a" * 3000)
    assert ei.value.code == "url_too_long"


@pytest.mark.parametrize("ip,code", [
    ("93.184.216.34", "public"),
    ("2606:2800:220:1:248:1893:25c8:1946", "public"),
    ("10.0.0.1", "private"),
    ("172.16.5.5", "private"),
    ("192.168.1.1", "private"),
    ("127.0.0.1", "loopback"),
    ("169.254.169.254", "metadata"),
    ("169.254.1.2", "link_local"),
    ("::1", "loopback"),
    ("fc00::1", "private"),
    ("fe80::1", "link_local"),
    ("::ffff:10.0.0.1", "private"),
    ("::ffff:93.184.216.34", "public"),
])
def test_classify_ip(ip, code):
    assert classify_ip(ip) == code


def test_resolve_returns_only_public():
    ips = resolve_public("example.com", dns=lambda h: ["93.184.216.34", "93.184.216.34"])
    assert ips == ["93.184.216.34"]


def test_resolve_denies_when_any_private():
    with pytest.raises(FetchError) as ei:
        resolve_public("evil.com", dns=lambda h: ["93.184.216.34", "10.0.0.1"])
    assert ei.value.code == "private"


def test_resolve_denies_metadata_and_infra():
    with pytest.raises(FetchError) as ei:
        resolve_public("meta.com", dns=lambda h: ["169.254.169.254"])
    assert ei.value.code == "metadata"
    with pytest.raises(FetchError) as ei:
        resolve_public("infra.nemeq", dns=lambda h: ["93.184.216.34"],
                      extra_deny=["93.184.0.0/16"])
    assert ei.value.code == "nemeq_infra"


def test_resolve_empty_and_failure():
    with pytest.raises(FetchError) as ei:
        resolve_public("nx.com", dns=lambda h: [])
    assert ei.value.code == "dns_empty"
    with pytest.raises(FetchError) as ei:
        resolve_public("nx.com", dns=lambda h: (_ for _ in ()).throw(OSError("down")))
    assert ei.value.code == "dns_failed"


def _conn(ip: str) -> PinnedConnection:
    return PinnedConnection(ip, lambda b: None, lambda n: b"", lambda: None)


def _exchange(status: int = 200, body: bytes = b"ok", truncated: bool = False):
    def ex(conn, req, max_bytes):
        assert req.method in ("GET", "HEAD")
        assert "?" not in req.url
        return status, body, truncated
    return ex


def test_fetch_allow_200_with_pinned_ip():
    req = _req("https://example.com/")
    res = fetch(req, dns=lambda h: ["93.184.216.34"],
                connector=lambda h, ip, port, t: _conn(ip),
                exchange=_exchange(200, b"hello"))
    assert res.status == 200 and res.body == b"hello"
    assert res.pinned_ip == "93.184.216.34" and not res.truncated


def test_fetch_redirect_denied():
    req = _req("https://example.com/")
    with pytest.raises(FetchError) as ei:
        fetch(req, dns=lambda h: ["93.184.216.34"],
              connector=lambda h, ip, port, t: _conn(ip),
              exchange=_exchange(301, b""))
    assert ei.value.code == "redirect_denied"


def test_fetch_non2xx_denied():
    req = _req("https://example.com/")
    with pytest.raises(FetchError) as ei:
        fetch(req, dns=lambda h: ["93.184.216.34"],
              connector=lambda h, ip, port, t: _conn(ip),
              exchange=_exchange(500, b"err"))
    assert ei.value.code == "upstream_status"


def test_fetch_bad_cert_denied():
    req = _req("https://example.com/")

    def bad_conn(h, ip, port, t):
        raise ssl.SSLCertVerificationError("hostname mismatch")

    with pytest.raises(FetchError) as ei:
        fetch(req, dns=lambda h: ["93.184.216.34"], connector=bad_conn,
              exchange=_exchange())
    assert ei.value.code == "cert"


def test_fetch_denies_private_host_before_connect():
    req = _req("https://internal.example/")
    called = []
    with pytest.raises(FetchError) as ei:
        fetch(req, dns=lambda h: ["192.168.0.7"],
              connector=lambda *a: called.append(a),
              exchange=_exchange())
    assert ei.value.code == "private" and called == []


def test_fetch_truncated_flag_passthrough():
    req = _req("https://example.com/big")
    res = fetch(req, max_bytes=10, dns=lambda h: ["93.184.216.34"],
                connector=lambda h, ip, port, t: _conn(ip),
                exchange=_exchange(200, b"0123456789", True))
    assert res.truncated
