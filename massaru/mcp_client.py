"""Tонкий MCP-клиент для epishu handlers.

Использует Unix domain socket, HTTP POST + MCP framing (9-byte header).
Повторяет протокол nemeq-harness mcp_server.py:
  - encode: MCP-header (4 bytes) + length (4 bytes BE) + JSON body
  - response: same framing, wrapped in {"result": ...} or {"error": ..., "code": ...}
"""

from __future__ import annotations

import json
import socket
import struct
from typing import Any


MCP_HEADER = b"MCP\x01"  # version byte


class MCPClientError(Exception):
    """Ошибка MCP-клиента."""

    def __init__(self, status: int, code: str, message: str) -> None:
        self.status = status
        self.code = code
        self.message = message
        super().__init__(f"{code}: {message}")


def _encode(payload: dict) -> bytes:
    """MCP-фрейм: 4-byte magic + 4-byte BE length + JSON body."""
    body = json.dumps(payload, ensure_ascii=False).encode()
    return MCP_HEADER + len(body).to_bytes(4, "big") + body


def _decode(raw: bytes) -> dict | None:
    """Разобрать MCP-фрейм или plain JSON."""
    if len(raw) < 9 or raw[:4] != MCP_HEADER:
        try:
            return json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None
    length = int.from_bytes(raw[4:8], "big")
    return json.loads(raw[8:8 + length])


class McpDataClient:
    """Тонкий MCP-клиент для epishu handlers.

    Подключается к Unix domain socket, шлёт HTTP POST с MCP-фреймом.
    """

    def __init__(self, socket_path: str, actor: str = "massaru") -> None:
        self.socket_path = socket_path
        self.actor = actor

    def _request(self, method: str, params: dict) -> dict:
        """Отправить MCP-запрос через UDS и вернуть result."""
        payload = {"method": method, "params": params}
        framed = _encode(payload)

        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(10)
        try:
            sock.connect(self.socket_path)
            # HTTP POST + MCP framing
            header = (
                f"POST / HTTP/1.1\r\n"
                f"Host: localhost\r\n"
                f"Content-Type: application/nemeq-mcp\r\n"
                f"Content-Length: {len(framed)}\r\n"
                f"Connection: close\r\n"
                f"\r\n"
            ).encode()
            sock.sendall(header + framed)

            # Read HTTP headers
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = sock.recv(4096)
                if not chunk:
                    raise MCPClientError(500, "internal", "connection closed")
                buf += chunk
                if len(buf) > 65536:
                    break

            if b"\r\n\r\n" not in buf:
                raise MCPClientError(500, "internal", "no headers end")

            header_end = buf.index(b"\r\n\r\n")
            headers_text = buf[:header_end].decode("utf-8", errors="replace")
            status_line = headers_text.split("\r\n")[0]
            status = int(status_line.split(" ")[1]) if " " in status_line else 500

            # Read Content-Length body
            cl = 0
            for line in headers_text.split("\r\n"):
                if line.lower().startswith("content-length:"):
                    cl = int(line.split(":", 1)[1].strip())
                    break

            body = buf[header_end + 4:]
            while len(body) < cl:
                chunk = sock.recv(cl - len(body))
                if not chunk:
                    break
                body += chunk
            body = body[:cl]
            sock.close()

            # Parse MCP frame or plain JSON
            data = _decode(body)
            if data is None:
                raise MCPClientError(500, "internal", "decode error")
            if status >= 400:
                code = data.get("code") or (
                    "stale_revision" if status == 410 else "http_error"
                )
                message = data.get("error") or data.get("message") or f"HTTP {status}"
                raise MCPClientError(status, str(code), str(message))
            if "error" in data:
                raise MCPClientError(status, data.get("code", "unknown"), data["error"])
            return data.get("result", data)
        except MCPClientError:
            sock.close()
            raise
        except Exception as exc:
            sock.close()
            raise MCPClientError(500, "internal", str(exc)) from exc

    # ── Public API (core McpDataClient contract) ───────────────────────

    def list(self) -> dict:
        """Снимок всех epishu: {items: [...], revision: int}."""
        return self._request("epishu.list", {"actor": self.actor})

    def create(self, epishu: str, spec: dict) -> dict:
        """Создать epishu через data-plane: объект (generation=1, status.epoch=1).

        Дубликат → MCPClientError 409.
        """
        return self._request("epishu.create", {
            "actor": self.actor, "epishu": epishu, "spec": spec,
        })

    def watch(self, revision: int = 0, count: int = 100) -> dict:
        """Потоковые изменения: {changes: [...], revision: int}."""
        return self._request("epishu.watch", {
            "actor": self.actor, "revision": revision, "count": count,
        })

    def claim(self, epishu: str, generation: int, epoch: int = 1) -> dict:
        """Взять epishu под reconcile: {status: {...}, spec: {...}}.

        epoch (int >= 1) фиксируется в status.epoch на стороне harness;
        контроллер проверяет его сразу после claim (T3.1b2b).
        """
        return self._request("epishu.claim", {
            "actor": self.actor, "epishu": epishu, "generation": generation,
            "epoch": epoch,
        })

    def set_observed(
        self, epishu: str, phase: str,
        observed_generation: int = 0, epoch: int = 0, resourceVersion: int = 1,
    ) -> dict:
        """Обновить observed state: {status: {...}}."""
        return self._request("epishu.set_observed", {
            "actor": self.actor, "epishu": epishu,
            "phase": phase, "observed_generation": observed_generation,
            "epoch": epoch, "resourceVersion": resourceVersion,
        })
