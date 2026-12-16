"""Babu HTTPS fetcher (G16-R2, ADR v1.4).

The fetcher is deliberately smaller than an HTTP client: exact-origin GET/HEAD,
no user headers/cookies/body/query, no redirects, DNS on the gateway, every
resolved address checked before connect, and the chosen IP pinned for TLS.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
from dataclasses import dataclass
from typing import Any, Callable, Iterable
from urllib.parse import urlsplit

from .policy import Decision, PolicyError, PolicyStore

MAX_URL = 2048
MAX_HEADER_BYTES = 16 * 1024
DEFAULT_TIMEOUT = 10.0
DEFAULT_MAX_BYTES = 1024 * 1024


class FetchError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class FetchResult:
    status: int
    body: bytes
    ip: str
    origin: str
    method: str


def _canonical_url(url: str) -> tuple[str, str, str, str]:
    """Return (origin, host, path, full_url); reject query/userinfo/IP literals."""
    if not isinstance(url, str) or not url or len(url) > MAX_URL:
        raise FetchError("invalid_url")
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise FetchError("invalid_url")
    if p.username or p.password or p.query or p.fragment:
        raise FetchError("url_component_forbidden")
    if p.port not in (None, 443):
        raise FetchError("invalid_port")
    host = p.hostname.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FetchError("ip_literal_forbidden")
    if "*" in host or any(c.isspace() for c in host) or "." not in host:
        raise FetchError("invalid_host")
    path = p.path or "/"
    origin = f"https://{host}"
    return origin, host, path, f"{origin}{path}"


def _public_ip(value: str) -> str:
    try:
        ip = ipaddress.ip_address(value)
    except ValueError as exc:
        raise FetchError("dns_bad_address", value) from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (ip.is_private or ip.is_loopback or ip.is_link_local or
            ip.is_multicast or ip.is_reserved or ip.is_unspecified or
            not ip.is_global):
        raise FetchError("private_or_special_ip", str(ip))
    return str(ip)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pre-validated IP, verifying hostname."""

    def __init__(self, host: str, pinned_ip: str, port: int = 443,
                 timeout: float = DEFAULT_TIMEOUT,
                 context: ssl.SSLContext | None = None) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


def _default_resolve(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise FetchError("dns_failed", str(exc)) from exc
    seen: list[str] = []
    for info in infos:
        addr = info[4][0]
        if addr not in seen:
            seen.append(addr)
    return seen


class EgressFetcher:
    def __init__(self, policy: PolicyStore, *, resolver: Callable[[str], Iterable[str]] = _default_resolve,
                 connection_factory: Callable[..., Any] | None = None,
                 timeout: float = DEFAULT_TIMEOUT, max_bytes: int = DEFAULT_MAX_BYTES,
                 max_concurrency: int = 2, context: ssl.SSLContext | None = None) -> None:
        self.policy = policy
        self.resolver = resolver
        self.connection_factory = connection_factory
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.context = context or ssl.create_default_context()
        self._sem = threading.BoundedSemaphore(max_concurrency)

    def fetch(self, epishu_id: str, url: str, method: str = "GET") -> FetchResult:
        method = method.upper()
        if method not in ("GET", "HEAD"):
            raise FetchError("method_not_allowed")
        origin, host, path, full = _canonical_url(url)
        try:
            decision: Decision = self.policy.authorize(epishu_id, origin, method)
        except PolicyError as exc:
            raise FetchError("policy_unavailable", exc.code) from exc
        if not decision.allowed:
            raise FetchError(decision.reason, decision.rule_id)
        try:
            addresses = list(self.resolver(host))
        except FetchError:
            raise
        if not addresses:
            raise FetchError("dns_empty")
        # all answers must be public: a mixed answer is an SSRF/rebinding signal
        checked = [_public_ip(a) for a in addresses]
        pinned = checked[0]
        if self.connection_factory is None:
            conn = _PinnedHTTPSConnection(host, pinned, 443, self.timeout, self.context)
        else:
            conn = self.connection_factory(host=host, ip=pinned, port=443,
                                           timeout=self.timeout, context=self.context)
        with self._sem:
            try:
                conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
                conn.putheader("Host", host)
                conn.endheaders()
                resp = conn.getresponse()
                status = resp.status
                if 300 <= status < 400:
                    raise FetchError("redirect_denied", str(status))
                if status < 200 or status >= 300:
                    raise FetchError("upstream_status", str(status))
                body = b"" if method == "HEAD" else resp.read(self.max_bytes + 1)
                if len(body) > self.max_bytes:
                    raise FetchError("max_bytes_exceeded")
                return FetchResult(status, body, pinned, origin, method)
            except FetchError:
                raise
            except (OSError, http.client.HTTPException) as exc:
                raise FetchError("transport_error", str(exc)) from exc
            finally:
                try:
                    conn.close()
                except Exception:
                    pass
