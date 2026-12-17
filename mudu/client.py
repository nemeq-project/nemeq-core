"""Клиент Idu: единственный путь Mudu к провайдерам.

HTTP (`base_url`) или Unix-сокет (`uds`). Ключей провайдеров здесь нет:
их держит Idu, Mudu передаёт только provider/model/messages.
"""

from __future__ import annotations

import http.client
import json
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass


@dataclass
class IduError(Exception):
    code: str
    message: str
    status: int = 0
    retryable: bool = False

    def __str__(self) -> str:
        return f"Idu {self.status} {self.code}: {self.message}"


class IduTimeout(IduError):
    def __init__(self, timeout_s: float) -> None:
        super().__init__(
            code="TimeoutUnknown",
            message=f"idu call timed out after {timeout_s}s; outcome unknown",
            status=504,
            retryable=False,
        )


class _UdsConnection(http.client.HTTPConnection):
    def __init__(self, uds: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._uds = uds

    def connect(self) -> None:  # noqa: D401
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._uds)
        self.sock = sock


class IduClient:
    def __init__(
        self,
        *,
        base_url: str | None = None,
        uds: str | None = None,
        agent: str = "mudu",
        timeout_s: float = 120.0,
    ) -> None:
        if not base_url and not uds:
            raise ValueError("IduClient: base_url or uds is required")
        self.base_url = base_url.rstrip("/") if base_url else None
        self.uds = uds
        self.agent = agent
        self.timeout_s = timeout_s

    def call(
        self,
        *,
        provider: str,
        model: str,
        messages: list[dict],
        idempotency_key: str | None = None,
        initiator: str | None = None,
        max_tokens: int | None = None,
        grant_token: str | None = None,
        agent: str | None = None,
    ) -> dict:
        payload: dict = {
            "agent": agent or self.agent,
            "provider": provider,
            "model": model,
            "messages": messages,
        }
        if initiator:
            payload["initiator"] = initiator
        if idempotency_key:
            payload["idempotency_key"] = idempotency_key
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if grant_token:
            payload["grant_token"] = grant_token
        return self._post("/v1/call", payload)

    def catalog(self) -> dict:
        return self._get("/v1/catalog")

    # ── transport ────────────────────────────────────────────────────────────

    def _post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        if self.base_url:
            request = urllib.request.Request(
                self.base_url + path,
                data=body,
                method="POST",
                headers={"Content-Type": "application/json"},
            )
            try:
                with urllib.request.urlopen(request, timeout=self.timeout_s) as response:
                    return json.loads(response.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as exc:
                raise _error_from(exc.code, exc.read()) from exc
            except (TimeoutError, socket.timeout) as exc:
                raise IduTimeout(self.timeout_s) from exc
        conn = _UdsConnection(self.uds or "", self.timeout_s)
        try:
            conn.request("POST", path, body=body, headers={"Content-Type": "application/json"})
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                raise _error_from(response.status, raw)
            return json.loads(raw.decode("utf-8") or "{}")
        except (TimeoutError, socket.timeout) as exc:
            raise IduTimeout(self.timeout_s) from exc
        finally:
            conn.close()

    def _get(self, path: str) -> dict:
        if self.base_url:
            try:
                with urllib.request.urlopen(self.base_url + path, timeout=self.timeout_s) as response:
                    return json.loads(response.read().decode("utf-8") or "{}")
            except urllib.error.HTTPError as exc:
                raise _error_from(exc.code, exc.read()) from exc
            except (TimeoutError, socket.timeout) as exc:
                raise IduTimeout(self.timeout_s) from exc
        conn = _UdsConnection(self.uds or "", self.timeout_s)
        try:
            conn.request("GET", path)
            response = conn.getresponse()
            raw = response.read()
            if response.status != 200:
                raise _error_from(response.status, raw)
            return json.loads(raw.decode("utf-8") or "{}")
        except (TimeoutError, socket.timeout) as exc:
            raise IduTimeout(self.timeout_s) from exc
        finally:
            conn.close()


def _error_from(status: int, raw: bytes) -> IduError:
    code, message, retryable = "IduError", "", status == 429 or 500 <= status < 600
    try:
        body = json.loads(raw.decode("utf-8") or "{}")
        err = body.get("error") if isinstance(body.get("error"), dict) else body
        code = str(err.get("code") or code)
        message = str(err.get("message") or "")
        if "retryable" in err:
            retryable = bool(err["retryable"])
    except ValueError:
        message = raw.decode("utf-8", errors="replace")[:200]
    return IduError(code=code, message=message, status=status, retryable=retryable)
