"""SSRF/allowlist guard для Subur browser worker (G22-R2, #390).

Проверка выполняется на КАЖДОЕ сетевое назначение: основной документ,
редирект, подресурс, WebSocket (в v1 WebSocket не разрешён). Для каждого
назначения:

1. origin сверяется с policy store (источник allow-правил web_fetch);
2. все адреса имени резолвятся заново и классифицируются: loopback/private/
   link-local/metadata/reserved/``nemeq_infra`` и IPv4-mapped IPv6 → deny;
3. решение и проверенный IP пишутся в тот же ``EgressLedger``, что и
   ``web_fetch`` (единый egress-журнал);
4. возвращается pinned-IP: соединяться можно только с ним, без повторного
   свободного резолва.

Повторный резолв на каждом новом соединении ловит DNS rebinding: смена
A/AAAA-записи на закрытый адрес даёт deny до установления соединения.
"""

from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass
from urllib.parse import urlsplit, urlunsplit

from egress.fetcher import FetchError, parse_request, resolve_public
from egress.ledger import EgressLedger, LedgerError
from egress.policy import Decision, PolicyError

from .errors import BrowserError

MAX_URL_LEN = 2048
DEFAULT_PORT = 443
_READ_METHODS = frozenset({"GET", "HEAD"})
_INTERNAL_SCHEMES = frozenset({"about", "data", "blob"})
_SSRF_CODES = frozenset({
    "metadata", "loopback", "link_local", "private", "reserved", "bad_ip",
    "nemeq_infra",
})
_DNS_CODES = frozenset({"dns_failed", "dns_empty", "dns_timeout"})


def is_network_url(url: str) -> bool:
    """True для URL, создающего сетевое назначение; about/data/blob — нет."""
    try:
        scheme = urlsplit(str(url)).scheme.lower()
    except ValueError:
        return True
    return scheme not in _INTERNAL_SCHEMES


def _now() -> float:
    return time.time()


@dataclass(frozen=True)
class BrowserTarget:
    """Канонизированная цель без query/fragment в логируемых полях."""

    method: str
    origin: str
    host: str
    path: str
    url: str
    kind: str = "request"


@dataclass(frozen=True)
class Destination:
    """Проверенное сетевое назначение с pinned IP."""

    origin: str
    host: str
    ip: str
    addresses: tuple[str, ...]
    method: str
    kind: str
    policy_version: int = 0
    rule_id: str = ""
    group: str = ""


def _clean_text(value: object, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    text = "".join(ch for ch in value if ord(ch) >= 0x20 and ord(ch) != 0x7F)
    return text[:limit]


def _request_id(value: object) -> str:
    if value is None:
        return "br-" + uuid.uuid4().hex
    if not isinstance(value, str) or not value or len(value) > 128:
        raise BrowserError("bad_request_id", "request_id: 1..128 chars")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise BrowserError("bad_request_id", "request_id has control chars")
    return value


def _epishu_id(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 128:
        raise BrowserError("bad_epishu", "epishu_id: 1..128 chars")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise BrowserError("bad_epishu", "epishu_id has control chars")
    return value


def _method(value: object) -> str:
    m = str(value or "GET").upper()
    if m not in _READ_METHODS:
        raise BrowserError("read_only", f"method {m!r} is not allowed")
    return m


def _target_from_url(url: object, method: str, *, allow_query: bool) -> BrowserTarget:
    if not isinstance(url, str) or not url.strip():
        raise BrowserError("bad_url", "empty url")
    raw = url.strip()
    if len(raw) > MAX_URL_LEN:
        raise BrowserError("bad_url", "url too long")
    try:
        parts = urlsplit(raw)
    except ValueError as exc:
        raise BrowserError("bad_url", "malformed url") from exc
    scheme = parts.scheme.lower()
    if scheme in _INTERNAL_SCHEMES:
        raise BrowserError("internal_url", scheme)
    if not allow_query and parts.query:
        raise BrowserError("query_forbidden", "query is not allowed")
    # parse_request — единая канонизация web_fetch: https, host, порт 443,
    # без userinfo/IP-литералов; query/fragment в него не передаём.
    base = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    try:
        request = parse_request(base, method)
    except FetchError as exc:
        if exc.code == "method_not_allowed":
            raise BrowserError("read_only", exc.code) from exc
        raise BrowserError("bad_url", exc.code) from exc
    return BrowserTarget(request.method, request.origin, request.host,
                         request.path, raw, "request")


def _target_from_host(host: object) -> BrowserTarget:
    if not isinstance(host, str) or not host:
        raise BrowserError("bad_url", "empty host")
    if host.startswith("[") or host.endswith("]"):
        raise BrowserError("bad_url", "ip_literal")
    try:
        request = parse_request(f"https://{host}/", "GET")
    except FetchError as exc:
        raise BrowserError("bad_url", exc.code) from exc
    return BrowserTarget("GET", request.origin, request.host, "/", request.url,
                         "connect")


class DestinationGuard:
    """Policy + DNS-фильтр + egress-журнал для browser worker."""

    def __init__(
        self,
        policy,
        ledger: EgressLedger,
        *,
        dns=None,
        extra_deny=(),
        dns_timeout_s: float | None = 5.0,
        executor=None,
        clock=_now,
    ) -> None:
        if policy is None:
            raise ValueError("policy is required")
        if ledger is None:
            raise ValueError("ledger is required")
        self.policy = policy
        self.ledger = ledger
        self.dns = dns
        self.extra_deny = tuple(extra_deny)
        self.dns_timeout_s = dns_timeout_s
        self.executor = executor
        self.clock = clock
        self._lock = threading.Lock()

    # -- журнал ---------------------------------------------------------
    def _group(self, epishu_id: str) -> str:
        try:
            return self.policy.assigned_group(epishu_id) or ""
        except Exception:  # noqa: BLE001 - группа не влияет на решение
            return ""

    def _record(
        self,
        *,
        epishu_id: str,
        request_id: str,
        origin: str,
        method: str,
        decision: str,
        reason: str,
        ip: str = "",
        port: int = DEFAULT_PORT,
        status: int = 0,
        bytes_: int = 0,
        policy_version: int = 0,
        rule_id: str = "",
        group: str = "",
    ) -> None:
        if not self.ledger is not None:
            return
        try:
            self.ledger.append(
                request_id=request_id,
                epishu_id=epishu_id,
                group=_clean_text(group, 64),
                origin=origin,
                ip=ip,
                port=int(port),
                method=method.upper(),
                status=int(status),
                bytes=int(bytes_),
                policy_version=max(0, int(policy_version)),
                rule_id=_clean_text(rule_id, 256),
                decision=decision,
                reason=_clean_text(reason, 128),
            )
        except (LedgerError, ValueError, TypeError) as exc:
            if decision == "allow":
                raise BrowserError("ledger_unavailable", "egress ledger append failed",
                                   http_status=503) from exc
            # Отказ уже случился; сбой журнала не превращает deny в allow.

    def record_result(
        self,
        *,
        epishu_id: str,
        request_id: str,
        origin: str,
        method: str,
        status: int,
        bytes_: int = 0,
        error: str = "",
        ip: str = "",
        policy_version: int = 0,
        rule_id: str = "",
    ) -> None:
        """Записать итог fetch в тот же журнал (как это делает web_fetch)."""
        epishu = _epishu_id(epishu_id)
        rid = _request_id(request_id)
        ok = not error and 200 <= int(status) < 300
        self._record(
            epishu_id=epishu,
            request_id=rid,
            origin=origin if isinstance(origin, str) and origin else "",
            method=_clean_text(method, 16).upper() or "GET",
            decision="allow" if ok else "deny",
            reason=f"result:{error or int(status)}",
            ip=ip,
            port=DEFAULT_PORT,
            status=status,
            bytes_=bytes_,
            policy_version=policy_version,
            rule_id=rule_id,
            group=self._group(epishu),
        )

    def _deny(
        self,
        *,
        epishu_id: str,
        request_id: str,
        origin: str,
        method: str,
        reason: str,
        kind: str,
        policy_version: int = 0,
        rule_id: str = "",
        record: bool = True,
    ) -> None:
        if record:
            self._record(
                epishu_id=epishu_id,
                request_id=request_id,
                origin=origin,
                method=method,
                decision="deny",
                reason=reason,
                policy_version=policy_version,
                rule_id=rule_id,
                group=self._group(epishu_id),
            )

    def _check_target(
        self,
        target: BrowserTarget,
        *,
        epishu_id: str,
        request_id: str,
        method: str,
        kind: str,
        record: bool,
        ledger_method: str,
    ) -> Destination:
        try:
            decision: Decision = self.policy.authorize(epishu_id, target.origin, method)
        except PolicyError as exc:
            self._deny(
                epishu_id=epishu_id, request_id=request_id, origin=target.origin,
                method=ledger_method, reason=f"policy_unavailable:{exc.code}",
                kind=kind, record=record,
            )
            raise BrowserError("policy_unavailable", exc.code, http_status=503) from exc
        except Exception as exc:  # noqa: BLE001 - fail-closed
            code = type(exc).__name__
            self._deny(
                epishu_id=epishu_id, request_id=request_id, origin=target.origin,
                method=ledger_method, reason=f"policy_unavailable:{code}",
                kind=kind, record=record,
            )
            raise BrowserError("policy_unavailable", code, http_status=503) from exc
        if not decision.allowed:
            self._deny(
                epishu_id=epishu_id, request_id=request_id, origin=target.origin,
                method=ledger_method, reason=f"forbidden:{decision.reason}",
                kind=kind, policy_version=decision.version,
                rule_id=decision.rule_id, record=record,
            )
            raise BrowserError("forbidden_origin", decision.reason)
        try:
            addresses = resolve_public(
                target.host,
                dns=self.dns,
                extra_deny=self.extra_deny,
                timeout_s=self.dns_timeout_s,
                executor=self.executor,
            )
        except FetchError as exc:
            reason = (f"ssrf:{exc.code}" if exc.code in _SSRF_CODES
                      else f"dns:{exc.code}")
            self._deny(
                epishu_id=epishu_id, request_id=request_id, origin=target.origin,
                method=ledger_method, reason=reason, kind=kind,
                policy_version=decision.version, rule_id=decision.rule_id,
                record=record,
            )
            if exc.code in _SSRF_CODES:
                raise BrowserError("ssrf_denied", exc.code, http_status=403) from exc
            if exc.code in _DNS_CODES:
                raise BrowserError(exc.code, "DNS resolution failed",
                                   http_status=502) from exc
            raise BrowserError("dns_failed", exc.code, http_status=502) from exc
        if not addresses:
            self._deny(
                epishu_id=epishu_id, request_id=request_id, origin=target.origin,
                method=ledger_method, reason="dns:dns_empty", kind=kind,
                policy_version=decision.version, rule_id=decision.rule_id,
                record=record,
            )
            raise BrowserError("dns_empty", "no addresses", http_status=502)
        pinned = str(addresses[0])
        group = self._group(epishu_id)
        if record:
            self._record(
                epishu_id=epishu_id,
                request_id=request_id,
                origin=target.origin,
                method=ledger_method,
                decision="allow",
                reason=f"browser:{kind}:admitted",
                ip=pinned,
                port=DEFAULT_PORT,
                policy_version=decision.version,
                rule_id=decision.rule_id,
                group=group,
            )
        return Destination(
            origin=target.origin,
            host=target.host,
            ip=pinned,
            addresses=tuple(str(a) for a in addresses),
            method=method,
            kind=kind,
            policy_version=decision.version,
            rule_id=decision.rule_id,
            group=group,
        )

    # -- публичный API --------------------------------------------------
    def check_url(
        self,
        epishu_id: str,
        request_id: str | None,
        url: str,
        *,
        method: str = "GET",
        kind: str = "request",
        allow_query: bool = True,
        record: bool = True,
    ) -> Destination:
        """Проверить HTTP(S)-назначение: policy → DNS → журнал → pinned IP."""
        epishu = _epishu_id(epishu_id)
        rid = _request_id(request_id)
        m = _method(method)
        try:
            target = _target_from_url(url, m, allow_query=allow_query)
        except BrowserError as exc:
            self._deny(
                epishu_id=epishu, request_id=rid, origin="", method=m,
                reason=f"bad_url:{exc.detail or exc.code}", kind=kind,
                record=record,
            )
            raise
        return self._check_target(
            target, epishu_id=epishu, request_id=rid, method=m, kind=kind,
            record=record, ledger_method=m,
        )

    def check_origin(
        self,
        epishu_id: str,
        request_id: str | None,
        host: str,
        *,
        port: int = DEFAULT_PORT,
        kind: str = "connect",
        record: bool = True,
    ) -> Destination:
        """Проверить CONNECT-назначение прокси (host:443) на каждое соединение."""
        epishu = _epishu_id(epishu_id)
        rid = _request_id(request_id)
        try:
            target = _target_from_host(host)
        except BrowserError as exc:
            self._deny(
                epishu_id=epishu, request_id=rid, origin="", method="CONNECT",
                reason=f"bad_host:{exc.detail or exc.code}", kind=kind,
                record=record,
            )
            raise BrowserError("bad_host", exc.detail or exc.code) from exc
        if port != DEFAULT_PORT:
            self._deny(
                epishu_id=epishu, request_id=rid, origin=target.origin,
                method="CONNECT", reason="bad_port", kind=kind, record=record,
            )
            raise BrowserError("bad_port", f"port {port} is not allowed")
        return self._check_target(
            target, epishu_id=epishu, request_id=rid, method="GET", kind=kind,
            record=record, ledger_method="CONNECT",
        )
