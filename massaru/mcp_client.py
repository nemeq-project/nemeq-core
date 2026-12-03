"""Thin MCP data-plane client for the massaru controller (T3.1b1).

Transport is UDS + HTTP POST with the MCP frame used by
``nemeq_harness.mcp_server``.  REST is intentionally not used.
"""

from __future__ import annotations

import http.client
import json
import socket
from typing import Any

MCP_HEADER = b"MCP\x01"


class McpError(Exception):
    pass


class StaleRevisionError(McpError):
    """410 from watch: the cursor is stale; caller must relist."""
    code = 410

    def __init__(self, message: str = "stale revision") -> None:
        super().__init__(message)
        self.status = 410


class _UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self.path)
        self.sock = sock


def _encode(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return MCP_HEADER + len(body).to_bytes(4, "big") + body


def _decode(raw: bytes) -> dict[str, Any]:
    if len(raw) < 8 or raw[:4] != MCP_HEADER:
        raise McpError("bad MCP frame")
    length = int.from_bytes(raw[4:8], "big")
    body = raw[8:8 + length]
    if len(raw) != 8 + length:
        raise McpError("MCP frame has trailing bytes")
    try:
        payload = json.loads(body)
    except ValueError as exc:
        raise McpError("invalid MCP JSON") from exc
    if not isinstance(payload, dict):
        raise McpError("MCP payload is not an object")
    return payload


class McpDataClient:
    def __init__(
        self,
        sock: str = "/run/nemeq-proto/mcp-data.sock",
        *,
        actor: str = "massaru",
        grant: str | None = None,
        timeout: float = 30.0,
    ) -> None:
        self.sock = sock
        self.actor = actor
        self.grant = grant
        self.timeout = timeout
        self._claims: dict[tuple[str, int, int], dict[str, Any]] = {}

    def call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        headers = {"Content-Type": "application/nemeq-mcp", "X-Nemeq-Actor": self.actor}
        if self.grant:
            headers["X-Nemeq-Grant"] = self.grant
        call_params = dict(params or {})
        call_params["actor"] = self.actor
        body = _encode({"method": method, "params": call_params})
        conn = _UnixHTTPConnection(self.sock, self.timeout)
        try:
            conn.request("POST", "/", body=body, headers=headers)
            response = conn.getresponse()
            raw = response.read()
        except (OSError, socket.timeout, http.client.HTTPException) as exc:
            raise McpError(f"MCP unavailable: {exc}") from exc
        finally:
            conn.close()
        if response.status == 410:
            raise StaleRevisionError(f"MCP HTTP 410 for {method}")
        if response.status != 200:
            raise McpError(f"MCP HTTP {response.status}")
        payload = _decode(raw)
        result = payload.get("result")
        if not isinstance(result, dict):
            raise McpError("MCP response missing result object")
        return result

    def watch(self, *, revision: int = 1,
              count: int = 100) -> tuple[list[dict[str, Any]], int]:
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise McpError("revision must be int >= 1")
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise McpError("count must be int >= 1")
        result = self.call("epishu.watch", {"revision": revision, "count": count})
        changes = result.get("changes")
        new_rev = result.get("revision")
        if not isinstance(changes, list):
            raise McpError("watch response missing changes")
        if not isinstance(new_rev, int) or isinstance(new_rev, bool) or new_rev < 0:
            raise McpError("watch response missing revision")
        return changes, new_rev

    def list(self) -> tuple[list[dict[str, Any]], int]:
        result = self.call("epishu.list", {})
        items = result.get("items")
        revision = result.get("revision")
        if not isinstance(items, list):
            raise McpError("list response missing items")
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 0:
            raise McpError("list response missing revision")
        return items, revision

    def claim(self, epishu: str, *, generation: int) -> dict[str, Any]:
        key = (epishu, generation)
        if key in self._claims:
            return self._claims[key]
        result = self.call("epishu.claim", {
            "epishu": epishu, "generation": generation,
        })
        self._claims[key] = result
        return result

    def set_observed(self, epishu: str, *, phase: str,
                     observed_generation: int, epoch: int,
                     resource_version: int) -> dict[str, Any]:
        return self.call("epishu.set_observed", {
            "epishu": epishu, "phase": phase,
            "observed_generation": observed_generation,
            "epoch": epoch, "resourceVersion": resource_version,
        })


def watch_or_relist(client: McpDataClient, *, revision: int = 1,
                    count: int = 100) -> tuple[list[dict[str, Any]], int, bool]:
    """F15: 410 means unknown cursor -> full relist, never continue stale."""
    try:
        changes, new_rev = client.watch(revision=revision, count=count)
        return changes, new_rev, False
    except StaleRevisionError:
        # watch() is incremental; a stale cursor requires a full snapshot/list
        # and its consistent revision, not cursor 0.
        items, revision = client.list()
        return items, revision, True
