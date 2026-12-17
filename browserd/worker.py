"""Subur browser worker (browserd): qatum → policy/DNS → браузер → content.

Порядок пилота:
1. qatum (scope ``web.browser.fetch``) проверяется до запуска браузера;
2. каждый запрос страницы проходит ``on_request`` (policy + DNS + журнал);
   прокси дополнительно проверяет каждое CONNECT-соединение и пинит IP;
3. тело ограничивается size-cap; капча → ``captcha_required``;
4. PDF/zip проверяются как недоверенный ввод (лимиты, без исполнения);
5. итог пишется в тот же ``EgressLedger``, что и ``web_fetch``.

v1 read-only: наружу уходят только GET/HEAD; форм, POST и логинов нет.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from egress.fetcher import FetchError, parse_request
from egress.qatum import QatumError

from .content import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ZIP_MEMBERS,
    DEFAULT_MAX_ZIP_UNCOMPRESSED,
    UntrustedInfo,
    cap_body,
    detect_captcha,
    inspect_untrusted,
)
from .engine import PageData
from .errors import BrowserError
from .guard import DestinationGuard, is_network_url

MAX_REQUEST_ID_LEN = 128


@dataclass(frozen=True)
class BrowserFetchResult:
    status: int
    final_url: str
    origin: str
    content_type: str
    body: bytes
    truncated: bool
    title: str
    untrusted: UntrustedInfo


def _rid(value: object) -> str:
    if value is None:
        return "br-" + uuid.uuid4().hex
    if not isinstance(value, str) or not value or len(value) > MAX_REQUEST_ID_LEN:
        raise BrowserError("bad_request_id", "request_id: 1..128 chars")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise BrowserError("bad_request_id", "request_id has control chars")
    return value


class BrowserWorker:
    def __init__(
        self,
        guard: DestinationGuard,
        pool,
        qatum_verifier=None,
        *,
        max_bytes: int = DEFAULT_MAX_BYTES,
        timeout_s: float = 15.0,
        max_zip_members: int = DEFAULT_MAX_ZIP_MEMBERS,
        max_zip_uncompressed_bytes: int = DEFAULT_MAX_ZIP_UNCOMPRESSED,
    ) -> None:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes <= 0:
            raise ValueError("max_bytes must be int > 0")
        if (isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float))
                or timeout_s <= 0):
            raise ValueError("timeout_s must be positive")
        self.guard = guard
        self.pool = pool
        self.qatum_verifier = qatum_verifier
        self.max_bytes = max_bytes
        self.timeout_s = float(timeout_s)
        self.max_zip_members = max_zip_members
        self.max_zip_uncompressed_bytes = max_zip_uncompressed_bytes

    def _verify_qatum(self, epishu_id: str, qatum: object, request) -> None:
        if self.qatum_verifier is None:
            raise BrowserError("qatum_unavailable", "qatum verifier is not configured",
                               http_status=503)
        if not isinstance(qatum, str) or not qatum:
            raise BrowserError("qatum_required", "qatum token is required")
        try:
            self.qatum_verifier.verify(
                qatum, epishu_id=epishu_id, method=request.method,
                origin=request.origin, path=request.path,
            )
        except QatumError as exc:
            raise BrowserError("qatum_denied", exc.code) from exc

    def _record(self, epishu_id: str, rid: str, request, *, status: int,
                bytes_: int = 0, error: str = "") -> None:
        self.guard.record_result(
            epishu_id=epishu_id, request_id=rid, origin=request.origin,
            method=request.method, status=status, bytes_=bytes_, error=error,
        )

    def fetch(
        self,
        epishu_id: str,
        url: str,
        qatum: object,
        *,
        request_id: object = None,
        method: str = "GET",
    ) -> BrowserFetchResult:
        rid = _rid(request_id)
        try:
            request = parse_request(url, method)
        except FetchError as exc:
            if exc.code == "method_not_allowed":
                raise BrowserError("read_only", exc.code) from exc
            raise BrowserError("bad_url", exc.code) from exc
        try:
            self._verify_qatum(epishu_id, qatum, request)
        except BrowserError as exc:
            try:
                self._record(epishu_id, rid, request, status=0,
                             error=f"{exc.code}:{exc.detail or 'denied'}")
            except Exception:  # noqa: BLE001 - исходный отказ важнее сбоя записи
                pass
            raise

        def on_request(req_method: str, req_url: str) -> None:
            m = str(req_method).upper()
            if m not in ("GET", "HEAD"):
                raise BrowserError("read_only", f"method {m!r} is not allowed")
            if not is_network_url(req_url):
                return
            self.guard.check_url(
                epishu_id, rid, req_url, method=m, kind="request",
                allow_query=True, record=True,
            )

        try:
            with self.pool.session(timeout=self.timeout_s) as session:
                setter = getattr(session, "set_context", None)
                if callable(setter):
                    setter(epishu_id, rid)
                page: PageData = session.fetch(
                    request.url, on_request=on_request, max_bytes=self.max_bytes,
                    timeout_s=self.timeout_s,
                )
        except BrowserError:
            raise
        except Exception as exc:  # noqa: BLE001 - движок/браузер упал
            raise BrowserError("browser_failed", type(exc).__name__,
                               http_status=502) from exc

        if detect_captcha(page.body, page.status):
            try:
                self._record(epishu_id, rid, request, status=0,
                             error="captcha_required")
            except Exception:  # noqa: BLE001
                pass
            raise BrowserError("captcha_required", "captcha detected", http_status=409)

        try:
            body, truncated = cap_body(page.body, self.max_bytes)
        except BrowserError:
            raise
        try:
            info = inspect_untrusted(
                body, page.content_type, max_bytes=self.max_bytes,
                max_zip_members=self.max_zip_members,
                max_zip_uncompressed_bytes=self.max_zip_uncompressed_bytes,
            )
        except BrowserError:
            try:
                self._record(epishu_id, rid, request, status=0,
                             error="untrusted_content")
            except Exception:  # noqa: BLE001
                pass
            raise

        origin = request.origin
        self._record(epishu_id, rid, request, status=page.status,
                     bytes_=len(body))
        return BrowserFetchResult(
            status=page.status,
            final_url=page.final_url or request.url,
            origin=origin,
            content_type=page.content_type,
            body=body,
            truncated=truncated,
            title=page.title,
            untrusted=info,
        )


__all__ = ["BrowserFetchResult", "BrowserWorker"]
