"""HTTP-транспорт gateway.

Вынесен за протокол, чтобы тесты не ходили в сеть. Реализация — stdlib urllib:
никаких зависимостей в ядре gateway.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Protocol


class Transport(Protocol):
    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict,
        timeout: float,
    ) -> tuple[int, dict]: ...


class UrllibTransport:
    def post_json(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict,
        timeout: float,
    ) -> tuple[int, dict]:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        request = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", **headers},
        )
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                raw = response.read()
                return response.status, json.loads(raw or b"{}")
        except urllib.error.HTTPError as exc:
            raw = exc.read()[:2000]
            try:
                parsed = json.loads(raw or b"{}")
            except ValueError:
                parsed = {"raw": raw.decode("utf-8", "replace")}
            return exc.code, parsed
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                raise TimeoutError("provider timeout") from exc
            raise
