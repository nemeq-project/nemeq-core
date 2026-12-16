"""egress/babu.py — BabuService: внешний вход egress-контура (G16-R2b / #330, часть 1b).

Порядок обработки: parse_request -> kill switch -> qatum verify -> gate.admit
-> fetcher.fetch. Policy/gate НЕ вызываются при провале qatum.

В ledger пишутся только нечувствительные поля (request_id, epishu_id,
decision, reason, rule_id, policy_version, origin/method/ip, status, bytes);
query, URL, тело и заголовки не логируются нигде.
"""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

from egress.fetcher import FetchError, parse_request
from egress.ledger import LedgerError
from egress.qatum import QatumError

# FetchError-коды, мапящиеся в 503; все прочие — 502.
_503_CODES = frozenset({"ledger_unavailable", "concurrency_timeout"})


@dataclass(frozen=True)
class BabuResult:
    status: int
    body: bytes
    truncated: bool
    pinned_ip: str
    host: str
    origin: str
    method: str
    untrusted: bool = True


class BabuError(Exception):
    def __init__(self, code: str, http_status: int, detail: str = "") -> None:
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.detail = detail

    def __str__(self) -> str:
        return self.detail or self.code


class BabuService:
    """Duck typing: fetcher/gate/verifier/ledger — любые объекты с нужными методами.

    gate = EgressGate (сам пишет admission/deny-строки),
    verifier = QatumVerifier (бросает QatumError(code)).
    """

    def __init__(
        self,
        fetcher,
        gate,
        verifier,
        ledger,
        *,
        kill_switch: Optional[Callable[[], bool]] = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._fetcher = fetcher
        self._gate = gate
        self._verifier = verifier
        self._ledger = ledger
        self._kill_switch = kill_switch
        self._clock = clock

    # -- internals ---------------------------------------------------------

    def _deny(self, request_id: str, epishu_id: str, request, reason: str) -> None:
        """Запись deny-строки в EgressLedger API #126; ошибка ledger fail-closed."""
        try:
            self._ledger.append(
                request_id=request_id,
                epishu_id=epishu_id,
                group="",
                origin=request.origin,
                ip="",
                port=443,
                method=request.method,
                status=0,
                bytes=0,
                policy_version=0,
                rule_id="",
                decision="deny",
                reason=reason[:128],
            )
        except LedgerError as exc:
            raise BabuError("ledger_unavailable", 503) from exc

    # -- public ------------------------------------------------------------

    def ready(self) -> bool:
        """Readiness: qatum verifier есть, policy читается, ledger доступен на запись."""
        try:
            if self._verifier is None:
                return False
            policy = getattr(self._gate, "policy", None)
            if policy is None:
                return False
            export = getattr(policy, "export_view", None)
            if export is not None:
                export()
            ledger_path = getattr(self._ledger, "path", None)
            if ledger_path is None:
                return False
            fd = os.open(str(ledger_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            os.close(fd)
            return True
        except Exception:  # noqa: BLE001 - readiness fail-closed
            return False

    def handle(self, epishu_id: str, url: str, method: str, qatum) -> BabuResult:
        request_id = uuid.uuid4().hex

        try:
            request = parse_request(url, method)
        except FetchError as exc:
            raise BabuError("bad_request", 400, exc.code) from exc

        # Kill switch: deny-строка + 503; ошибка ledger — fail-closed.
        if self._kill_switch is not None and bool(self._kill_switch()):
            self._deny(request_id, epishu_id, request, "kill_switch")
            raise BabuError("kill_switch", 503)

        # qatum строго ДО policy/gate.
        try:
            self._verifier.verify(
                qatum,
                epishu_id=epishu_id,
                method=request.method,
                origin=request.origin,
                path=request.path,
            )
        except QatumError as exc:
            self._deny(request_id, epishu_id, request, f"qatum_denied:{exc.code}")
            raise BabuError("qatum_denied", 403, exc.code) from exc

        # gate сам пишет admission/deny-строку.
        try:
            admission = self._gate.admit(
                epishu_id, request.origin, request.method, request_id=request_id
            )
        except LedgerError as exc:
            raise BabuError("ledger_unavailable", 503) from exc

        if not admission.allowed:
            # deny-строку уже записал gate — только маппинг ответа.
            raise BabuError(admission.reason or "denied", admission.http_status)

        try:
            result = self._fetcher.fetch_admitted(
                epishu_id,
                url,
                method,
                admission=admission,
                gate=self._gate,
                ledger=self._ledger,
                request_id=request_id,
            )
        except FetchError as exc:
            status = 503 if exc.code in _503_CODES else 502
            raise BabuError(exc.code, status, str(exc)) from exc

        return BabuResult(
            status=result.status,
            body=result.body,
            truncated=result.truncated,
            pinned_ip=result.pinned_ip,
            host=result.host,
            origin=result.origin,
            method=result.method,
            untrusted=True,
        )
