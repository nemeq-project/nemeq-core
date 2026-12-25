"""HTTPS-fetcher awilu-egress (G16-R2, Subur Babu).

Шлюз сам клиент (не CONNECT-прокси). Цепочка решения на запрос:

1. canonical URL: https, только host (IP-литералы и userinfo — deny),
   без query/fragment, GET/HEAD только, лимит длины, порт только 443;
2. политика: policy store — единственный источник allow-правил; проверка
   до DNS/соединения;
3. DNS только на шлюзе: резолвим ВСЕ адреса хоста; каждый проходит
   ``classify_ip`` — private/loopback/link-local/metadata/reserved и
   инфраструктурные CIDR (``extra_deny``) отклоняют весь хост;
4. пин IP на соединение: подключаемся к проверенному адресу; TLS verify
   идёт по hostname (``server_hostname``), а не по IP — CDN работает;
5. exchange: без заголовков/cookies/body; redirect (3xx) — deny (MVP);
   ``max_bytes`` ограничивает чтение.

Rate per-awilu/per-group и ledger fail-closed — G16-R4; здесь только
детерминированная часть решения. ``dns``/``connector``/``exchange``
инъектируются: вся цепочка тестируется без сети.
"""

from __future__ import annotations

import http.client
import ipaddress
import socket
import ssl
import threading
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

from .ledger import Admission, EgressGate, EgressLedger, LedgerError
from .policy import Decision, PolicyError, PolicyStore
from .qatum import QatumError, QatumVerifier

MAX_URL_LEN = 2048
DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_TIMEOUT_S = 10.0
DEFAULT_PORT = 443
DEFAULT_DNS_WORKERS = 4
_METHODS = frozenset({"GET", "HEAD"})
_METADATA_IP = ipaddress.ip_address("169.254.169.254")
_DEFAULT_DNS_POOL: ThreadPoolExecutor | None = None
_DNS_POOL_LOCK = threading.Lock()


def _default_dns_pool() -> ThreadPoolExecutor:
    """Общий ограниченный DNS-пул для автономного resolve_public/fetch."""
    global _DEFAULT_DNS_POOL
    with _DNS_POOL_LOCK:
        if _DEFAULT_DNS_POOL is None:
            _DEFAULT_DNS_POOL = ThreadPoolExecutor(
                max_workers=DEFAULT_DNS_WORKERS, thread_name_prefix="babu-dns")
        return _DEFAULT_DNS_POOL

# Инъекты: dns(host) -> все IP строкой; connector(host, ip, port, timeout)
# -> PinnedConnection/HTTP-соединение (бросает при сбое TLS verify);
# exchange(conn, req, max_bytes) -> (status, body, truncated).
DnsFn = Callable[[str], Sequence[str]]
ConnectorFn = Callable[[str, str, int, float], Any]
ExchangeFn = Callable[[Any, "FetchRequest", int], tuple[int, bytes, bool]]


class FetchError(ValueError):
    """Отказ fetcher'а: код machine-readable, detail — для журнала."""

    def __init__(self, code: str, detail: str = "", *, http_status: int | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.http_status = http_status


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
    origin: str = ""
    method: str = ""

    @property
    def ip(self) -> str:
        return self.pinned_ip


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
    # Строгая канонизация: запрещённые разделители отклоняем даже пустыми.
    if "@" in url:
        raise FetchError("userinfo", url)
    if "?" in url:
        raise FetchError("query_forbidden", url)
    if "#" in url:
        raise FetchError("fragment_forbidden", url)
    p = urlsplit(url)
    try:
        hostname = p.hostname
        port = p.port
    except ValueError as exc:
        raise FetchError("bad_url", url) from exc
    if p.scheme != "https" or not hostname:
        raise FetchError("bad_origin", url)
    if p.username or p.password:
        raise FetchError("userinfo", url)
    if p.query or p.fragment:
        raise FetchError("query_forbidden", url)
    if port not in (None, 443):
        raise FetchError("bad_port", url)
    host = hostname.lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or host.endswith(".") or ".." in host or host.startswith("."):
        raise FetchError("bad_host", host)
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise FetchError("bad_host", host) from exc
    host = host.lower()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise FetchError("ip_literal", host)
    if "*" in host or any(c.isspace() for c in host) or "." not in host:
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
    if (addr.is_multicast or addr.is_reserved or addr.is_unspecified
            or not addr.is_global):
        return "reserved"
    return "public"


def resolve_public(
    host: str,
    *,
    dns: DnsFn | None = None,
    extra_deny: Iterable[str] = (),
    timeout_s: float | None = None,
    executor: ThreadPoolExecutor | None = None,
) -> list[str]:
    """Все адреса хоста; любой не-public (или infra-CIDR) отклоняет хост.

    DNS-резолвер только на шлюзе: ``dns`` по умолчанию ``getaddrinfo``;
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

    def _resolve() -> list[str]:
        try:
            return list(resolver(host))
        except OSError as exc:
            raise FetchError("dns_failed", str(exc)) from exc

    if timeout_s is None:
        addresses = _resolve()
    else:
        # DNS-резолв с жёстким пределом времени и ограниченным пулом:
        # зависший resolver не плодит потоки — новых воркеров не больше лимита
        # (для автономного вызова — общий модульный пул DEFAULT_DNS_WORKERS).
        pool = executor if executor is not None else _default_dns_pool()
        future = pool.submit(_resolve)
        try:
            addresses = list(future.result(timeout=timeout_s))
        except FutureTimeoutError as exc:
            future.cancel()
            raise FetchError("dns_timeout", host) from exc
        except FetchError:
            raise
        except Exception as exc:  # noqa: BLE001 - ошибка резолвера -> dns_failed
            raise FetchError("dns_failed", str(exc)) from exc
    public: list[str] = []
    for raw in addresses:
        ip = str(raw)
        code = classify_ip(ip)
        if code != "public":
            raise FetchError(code, ip)
        addr = ipaddress.ip_address(ip)
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if any(addr.version == net.version and addr in net for net in deny_nets):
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
    executor: ThreadPoolExecutor | None = None,
) -> FetchResult:
    """Полная цепочка: DNS → IP-фильтр → пин → TLS → exchange.

    Перебор адресов — только на случай отказа соединения; redirect и
    ошибка сертификата отклоняют запрос сразу (не пробуем следующий IP).
    """
    if max_bytes <= 0:
        raise FetchError("bad_max_bytes", str(max_bytes))
    addresses = resolve_public(request.host, dns=dns, extra_deny=extra_deny,
                               timeout_s=timeout_s, executor=executor)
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
            raise FetchError("redirect_denied", str(status))
        if status < 200 or status >= 300:
            raise FetchError("upstream_status", str(status))
        return FetchResult(status, body, truncated, ip, request.host,
                           request.origin, request.method)
    raise FetchError("connect_failed", str(last) if last else "no ip")


_fetch_chain = fetch


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection, который подключается к проверенному IP и проверяет hostname."""

    def __init__(self, host: str, pinned_ip: str, port: int = DEFAULT_PORT,
                 timeout: float = DEFAULT_TIMEOUT_S,
                 context: ssl.SSLContext | None = None) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._pinned_ip = pinned_ip

    def connect(self) -> None:
        self.sock = socket.create_connection((self._pinned_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(self.sock, server_hostname=self.host)


class EgressFetcher:
    """Policy-integrated HTTPS-fetcher (G16-R2, Subur Babu)."""

    def __init__(self, policy: PolicyStore, *,
                 resolver: DnsFn | None = None,
                 connection_factory: Callable[..., Any] | None = None,
                 timeout: float = DEFAULT_TIMEOUT_S,
                 max_bytes: int = DEFAULT_MAX_BYTES,
                 max_concurrency: int = 2,
                 max_dns_workers: int | None = None,
                 context: ssl.SSLContext | None = None,
                 extra_deny: Iterable[str] = (),
                 qatum_verifier: QatumVerifier | None = None,
                 kill_switch: Any | None = None,
                 kill_switch_poll: float = 0.05) -> None:
        if max_concurrency <= 0:
            raise ValueError("max_concurrency must be positive")
        if max_dns_workers is not None and max_dns_workers <= 0:
            raise ValueError("max_dns_workers must be positive")
        self.policy = policy
        self.resolver = resolver
        self.connection_factory = connection_factory
        self.timeout = timeout
        self.max_bytes = max_bytes
        self.extra_deny = tuple(extra_deny)
        self.qatum_verifier = qatum_verifier
        self.kill_switch = kill_switch
        if kill_switch_poll <= 0:
            raise ValueError("kill_switch_poll must be positive")
        self.kill_switch_poll = kill_switch_poll
        self._active_lock = threading.Lock()
        self._active: dict[int, dict[str, Any]] = {}
        self._tls = threading.local()
        self._stop = threading.Event()
        self._watcher: threading.Thread | None = None
        if kill_switch is not None:
            # Наблюдатель за durable-флагом: включение через CLI в другом
            # процессе отменяет активные запросы этого gateway.
            self._watcher = threading.Thread(
                target=self._watch_kill_switch, name="babu-kill-switch", daemon=True)
            self._watcher.start()
        ctx = context or ssl.create_default_context()
        if ctx.verify_mode != ssl.CERT_REQUIRED or not ctx.check_hostname:
            raise ValueError(
                "SSL context must require certificate and hostname verification")
        self.context = ctx
        self._sem = threading.BoundedSemaphore(max_concurrency)
        self._admission_sems: dict[int, threading.BoundedSemaphore] = {}
        self._admission_sem_lock = threading.Lock()
        self._dns_pool = ThreadPoolExecutor(
            max_workers=max_dns_workers or max(1, max_concurrency),
            thread_name_prefix="babu-dns")

    def _connector(self, host: str, ip: str, port: int, timeout: float) -> Any:
        if self.connection_factory is not None:
            conn = self.connection_factory(
                host=host, ip=ip, port=port, timeout=timeout, context=self.context)
        else:
            conn = _PinnedHTTPSConnection(host, ip, port, timeout, self.context)
            conn.connect()
        event = getattr(self._tls, "cancel_event", None)
        if event is not None:
            with self._active_lock:
                entry = self._active.get(id(event))
                if entry is not None:
                    entry["conn"] = conn
            if event.is_set() or self._kill_switch_enabled():
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
                raise FetchError("kill_switch", "cancelled", http_status=503)
        return conn

    # -- kill switch / in-flight cancellation (G16-R6) ----------------------
    def _kill_switch_enabled(self) -> bool:
        ks = self.kill_switch
        if ks is None:
            return False
        try:
            return bool(ks.is_enabled())
        except Exception:  # noqa: BLE001 - fail-closed
            return True

    def _cancelled(self) -> bool:
        event = getattr(self._tls, "cancel_event", None)
        return bool(event is not None and event.is_set())

    def cancel_active(self) -> int:
        """Cancel in-flight fetches: set cancel events and close connections."""
        with self._active_lock:
            entries = list(self._active.values())
        for entry in entries:
            entry["event"].set()
        for entry in entries:
            conn = entry.get("conn")
            if conn is not None:
                sock = getattr(conn, "sock", None)
                if sock is not None:
                    try:
                        sock.shutdown(socket.SHUT_RDWR)
                    except (OSError, AttributeError):
                        pass
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
        return len(entries)

    def _watch_kill_switch(self) -> None:
        """Poll durable kill switch (file written by CLI in another process)."""
        while not self._stop.wait(self.kill_switch_poll):
            if self._kill_switch_enabled():
                self.cancel_active()

    def _exchange(self, conn: Any, request: FetchRequest, max_bytes: int) -> tuple[int, bytes, bool]:
        try:
            if self._cancelled() or self._kill_switch_enabled():
                raise FetchError("kill_switch", "cancelled", http_status=503)
            conn.putrequest(request.method, request.path,
                            skip_host=True, skip_accept_encoding=True)
            conn.putheader("Host", request.host)
            conn.endheaders()
            resp = conn.getresponse()
            status = resp.status
            if 300 <= status < 400:
                raise FetchError("redirect_denied", str(status))
            if status < 200 or status >= 300:
                raise FetchError("upstream_status", str(status))
            if request.method == "HEAD":
                return status, b"", False
            body = resp.read(max_bytes + 1)
            if len(body) > max_bytes:
                return status, body[:max_bytes], True
            return status, body, False
        except FetchError:
            raise
        except ssl.SSLCertVerificationError as exc:
            raise FetchError("cert", str(exc)) from exc
        except (OSError, http.client.HTTPException) as exc:
            if self._cancelled() or self._kill_switch_enabled():
                raise FetchError("kill_switch", "cancelled", http_status=503) from exc
            raise FetchError("transport_error", str(exc)) from exc

    def _result_row(self, ledger: EgressLedger, request_id: str, epishu_id: str,
                    request: FetchRequest | None, method: str, *, ip: str = "",
                    status: int = 0, bytes_: int = 0, error: str = "") -> None:
        """Записать результат egress в переданный ledger (без shared-состояния)."""
        decision = "deny" if error or not (200 <= status < 300) else "allow"
        reason = f"error:{error}" if error else f"result:{status}"
        origin = request.origin if request is not None else ""
        m = request.method if request is not None else (
            str(method).upper() if str(method).upper().isalpha() else "GET")
        ledger.append(
            request_id=request_id, epishu_id=epishu_id, group="", origin=origin,
            ip=ip, port=443, method=m, status=status, bytes=bytes_,
            policy_version=0, rule_id="", decision=decision, reason=reason[:128])

    def _admission_sem(self, limit: int) -> threading.BoundedSemaphore:
        """Семафор per-admission лимита параллелизма (Admission.concurrency)."""
        limit = max(1, int(limit))
        with self._admission_sem_lock:
            sem = self._admission_sems.get(limit)
            if sem is None:
                sem = threading.BoundedSemaphore(limit)
                self._admission_sems[limit] = sem
            return sem

    def fetch(self, epishu_id: str, url: str, method: str = "GET", *,
              qatum: str | None = None, ledger: EgressLedger | None = None,
              request_id: str | None = None) -> FetchResult:
        """Проверить qatum и политику до DNS и выполнить безопасную цепочку."""
        return self._fetch_impl(epishu_id, url, method, qatum=qatum, ledger=ledger,
                                request_id=request_id, admitted=None)

    def fetch_gated(self, epishu_id: str, url: str, method: str = "GET", *,
                    qatum: str | None, gate: Any,
                    ledger: EgressLedger | None = None,
                    request_id: str | None = None) -> FetchResult:
        """Шлюзовый путь (#330): qatum verify -> gate.admit -> сеть -> result ledger.

        qatum проверяется ЗДЕСЬ и ДО gate/policy/rate/сети; публичного
        pre-admitted API нет — обойти qatum нельзя.
        """
        request = parse_request(url, method)
        if self.qatum_verifier is None:
            raise FetchError("qatum_unavailable", "qatum verifier not configured",
                             http_status=503)
        if not isinstance(qatum, str) or not qatum:
            raise FetchError("qatum_required", "qatum token required", http_status=403)
        try:
            self.qatum_verifier.verify(qatum, epishu_id=epishu_id,
                                       method=request.method,
                                       origin=request.origin, path=request.path)
        except QatumError as exc:
            if ledger is not None and request_id:
                try:
                    self._result_row(ledger, request_id, epishu_id, request, method,
                                     error=f"qatum_denied:{exc.code}")
                except LedgerError as lerr:
                    raise FetchError("ledger_unavailable", lerr.code,
                                     http_status=503) from exc
            raise FetchError("qatum_denied", exc.code, http_status=403) from exc
        if not isinstance(gate, EgressGate):
            raise FetchError("gate_invalid", "EgressGate required", http_status=500)
        admission = gate.admit(epishu_id, request.origin, request.method,
                               request_id=request_id or uuid.uuid4().hex)
        if not admission.allowed:
            raise FetchError(admission.reason or "admission_denied",
                             admission.rule_id, http_status=admission.http_status)
        return self._fetch_impl(epishu_id, url, method, ledger=ledger,
                                request_id=request_id, admitted=admission)

    def _fetch_impl(self, epishu_id: str, url: str, method: str = "GET", *,
                    qatum: str | None = None, ledger: EgressLedger | None = None,
                    request_id: str | None = None,
                    admitted: Admission | None = None) -> FetchResult:
        request: FetchRequest | None = None
        try:
            request = parse_request(url, method)
            if admitted is not None:
                if not admitted.allowed:
                    raise FetchError("admission_denied", admitted.reason)
            else:
                if self.qatum_verifier is None:
                    raise FetchError("qatum_unavailable", "qatum verifier not configured")
                if not isinstance(qatum, str) or not qatum:
                    raise FetchError("qatum_required", "qatum token required")
                try:
                    self.qatum_verifier.verify(qatum, epishu_id=epishu_id,
                                               method=request.method,
                                               origin=request.origin, path=request.path)
                except QatumError as exc:
                    raise FetchError("qatum_denied", exc.code) from exc
                try:
                    decision: Decision = self.policy.authorize(
                        epishu_id, request.origin, request.method)
                except PolicyError as exc:
                    raise FetchError("policy_unavailable", exc.code) from exc
                if not decision.allowed:
                    raise FetchError(decision.reason, decision.rule_id)
            eff_max_bytes = admitted.max_bytes if admitted is not None else self.max_bytes
            eff_timeout = admitted.timeout_s if admitted is not None else self.timeout
            if admitted is not None:
                sem = self._admission_sem(admitted.concurrency)
            else:
                sem = self._sem
            if self._kill_switch_enabled():
                raise FetchError("kill_switch", "kill switch enabled", http_status=503)
            if not sem.acquire(timeout=eff_timeout):
                raise FetchError("concurrency_timeout", "semaphore")
            event = threading.Event()
            self._tls.cancel_event = event
            with self._active_lock:
                self._active[id(event)] = {
                    "event": event, "conn": None, "request_id": request_id or "",
                }
            try:
                if event.is_set() or self._kill_switch_enabled():
                    raise FetchError("kill_switch", "kill switch enabled", http_status=503)
                result = _fetch_chain(
                    request,
                    max_bytes=eff_max_bytes,
                    timeout_s=eff_timeout,
                    dns=self.resolver,
                    connector=self._connector,
                    exchange=self._exchange,
                    extra_deny=self.extra_deny,
                    executor=self._dns_pool,
                )
            finally:
                with self._active_lock:
                    self._active.pop(id(event), None)
                self._tls.cancel_event = None
                sem.release()
            if ledger is not None and request_id:
                try:
                    self._result_row(ledger, request_id, epishu_id, request, method,
                                     ip=result.pinned_ip, status=result.status,
                                     bytes_=len(result.body))
                except LedgerError as exc:
                    raise FetchError("ledger_unavailable", exc.code) from exc
            return result
        except FetchError as exc:
            if ledger is not None and request_id:
                try:
                    self._result_row(ledger, request_id, epishu_id, request, method,
                                     error=str(exc.code))
                except LedgerError as lerr:
                    raise FetchError("ledger_unavailable", lerr.code) from exc
            raise

    def close(self) -> None:
        """Остановить наблюдатель kill switch и DNS-пул (зависшие задачи не ждём)."""
        self._stop.set()
        if self._watcher is not None:
            self._watcher.join(timeout=1.0)
        self._dns_pool.shutdown(wait=False)
