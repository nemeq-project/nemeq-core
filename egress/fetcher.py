"""HTTPS-fetcher awilu-egress (G16-R2, Subur Babu).

Шлюз сам клиент (не CONNECT-прокси). Цепочка решения на запрос:

1. canonical URL: https, только host (IP-литералы и userinfo — deny),
   без query/fragment, GET/HEAD только, лимит длины;
2. DNS только на шлюзе: резолвим ВСЕ адреса хоста; каждый проходит
   ``classify_ip`` — private/loopback/link-local/metadata/reserved и
   инфраструктурные CIDR (``extra_deny``) отклоняют весь хост;
3. пин IP на соединение: подключаемся к проверенному адресу; TLS verify
   идёт по hostname (``server_hostname``), а не по IP — CDN работает;
4. exchange: без заголовков/cookies/body; redirect (3xx) — deny (MVP);
   ``max_bytes`` ограничивает чтение.

Rate per-awilu/per-group и ledger fail-closed — G16-R4; здесь только
детерминированная часть решения. ``dns``/``connector``/``exchange``
инъектируются: вся цепочка тестируется без сети.
"""

from __future__ import annotations

import ipaddress
import socket
import ssl
from dataclasses import dataclass
from typing import Callable, Iterable, Sequence
from urllib.parse import urlsplit

MAX_URL_LEN = 2048
DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 30.0
DEFAULT_PORT = 443
_METHODS = frozenset({"GET", "HEAD"})
_METADATA_IP = ipaddress.ip_address("169.254.169.254")

# Инъекты: dns(host) -> все IP строкой; connector(host, ip, port, timeout)
# -> PinnedConnection (бросает при сбое TLS verify); exchange(conn, req,
# max_bytes) -> (status, body, truncated).
DnsFn = Callable[[str], Sequence[str]]
ConnectorFn = Callable[[str, str, int, float], "PinnedConnection"]
ExchangeFn = Callable[["PinnedConnection", "FetchRequest", int], tuple[int, bytes, bool]]


class FetchError(ValueError):
    """Отказ fetcher'а: код machine-readable, detail — для журнала."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class FetchRequest:
    method: str
    origin: str  # https://host (канонический)
    host: str
    path: str
    url: str


@dataclass(frozen=True)
class FetchResult:
    status: int
    body: bytes
    truncated: bool
    pinned_ip: str
    host: str


@dataclass(frozen=True)
class PinnedConnection:
    """Одно соединение к проверенному IP с TLS verify по hostname."""

    peer_ip: str
    send: Callable[[bytes], None]
    read: Callable[[int], bytes]
    close: Callable[[], None]


def parse_request(url: str, method: str = "GET") -> FetchRequest:
    """Канонический запрос: https + host, без query/fragment/userinfo/IP."""
    m = str(method).upper()
    if m not in _METHODS:
        raise FetchError("method_not_allowed", str(method))
    if not isinstance(url, str) or not url.strip():
        raise FetchError("bad_url", repr(url))
    url = url.strip()
    if len(url) > MAX_URL_LEN:
        raise FetchError("url_too_long", str(len(url)))
    p = urlsplit(url)
    if p.scheme != "https" or not p.hostname:
        raise FetchError("bad_origin", url)
    if p.username or p.password:
        raise FetchError("userinfo", url)
    if p.query or p.fragment:
        raise FetchError("query_forbidden", url)
    host = p.hostname.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FetchError("ip_literal", host)
    if "*" in host or any(c.isspace() for c in host):
        raise FetchError("bad_host", host)
    path = p.path or "/"
    if any(ord(c) < 0x20 for c in path):
        raise FetchError("bad_path", path)
    return FetchRequest(m, f"https://{host}", host, path, f"https://{host}{path}")


def classify_ip(value: str) -> str:
    """``public`` либо код отказа. IPv4-mapped разворачивается до проверок."""
    try:
        addr = ipaddress.ip_address(str(value))
    except ValueError as exc:
        raise FetchError("bad_ip", str(value)) from exc
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr == _METADATA_IP:
        return "metadata"
    if addr.is_loopback:
        return "loopback"
    if addr.is_link_local:
        return "link_local"
    if addr.is_private:
        return "private"
    if addr.is_multicast or addr.is_reserved or addr.is_unspecified:
        return "reserved"
    return "public"


def resolve_public(
    host: str,
    *,
    dns: DnsFn | None = None,
    extra_deny: Iterable[str] = (),
) -> list[str]:
    """Все адреса хоста; любой не-public (или infra-CIDR) отклоняет хост.

    DNS-резолвер только на шлюзе: ``dns`` по умолчанию — ``getaddrinfo``;
    в тестах и при fail-closed инъекция полная.
    """
    resolver: DnsFn
    if dns is None:
        def resolver(h: str) -> list[str]:
            infos = socket.getaddrinfo(h, DEFAULT_PORT, 0, socket.SOCK_STREAM)
            return [str(info[4][0]) for info in infos]
    else:
        resolver = dns
    deny_nets = [ipaddress.ip_network(c) for c in extra_deny]
    try:
        addresses = list(resolver(host))
    except OSError as exc:
        raise FetchError("dns_failed", str(exc)) from exc
    public: list[str] = []
    for raw in addresses:
        ip = str(raw)
        code = classify_ip(ip)
        if code != "public":
            raise FetchError(code, ip)
        addr = ipaddress.ip_address(ip)
        if any(addr in net for net in deny_nets):
            raise FetchError("nemeq_infra", ip)
        if ip not in public:
            public.append(ip)
    if not public:
        raise FetchError("dns_empty", host)
    return public


def fetch(
    request: FetchRequest,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout_s: float = DEFAULT_TIMEOUT_S,
    dns: DnsFn | None = None,
    connector: ConnectorFn,
    exchange: ExchangeFn,
    extra_deny: Iterable[str] = (),
) -> FetchResult:
    """Полная цепочка: DNS → IP-фильтр → пин → TLS → exchange.

    Перебор адресов — только на случай отказа соединения; redirect и
    ошибка сертификата отклоняют запрос сразу (не пробуем следующий IP).
    """
    if max_bytes <= 0:
        raise FetchError("bad_max_bytes", str(max_bytes))
    addresses = resolve_public(request.host, dns=dns, extra_deny=extra_deny)
    last: Exception | None = None
    for ip in addresses:
        try:
            conn = connector(request.host, ip, DEFAULT_PORT, timeout_s)
        except ssl.SSLCertVerificationError as exc:
            raise FetchError("cert", str(exc)) from exc
        except OSError as exc:
            last = exc
            continue
        try:
            status, body, truncated = exchange(conn, request, max_bytes)
        finally:
            conn.close()
        if 300 <= status < 400:
            raise FetchError("redirect", str(status))
        return FetchResult(status, body, truncated, ip, request.host)
    raise FetchError("connect_failed", str(last) if last else "no ip")
