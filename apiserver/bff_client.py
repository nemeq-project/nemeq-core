"""BFF HTTPS client for Kalam (D3): CA/hostname, no redirects, canary."""

from __future__ import annotations

import http.client
import json
import ssl
from typing import Any
from urllib.parse import urlsplit

from .bff_auth import AuthError, validate_kalam_url


class BffClient:
    def __init__(
        self,
        base_url: str,
        token: str,
        *,
        allowed_hosts: set[str],
        actor: str = "root",
        ca_file: str | None = None,
        canary: str | None = None,
        timeout: float = 10.0,
    ) -> None:
        if not token:
            raise AuthError(401, "Unauthorized", "BFF token required")
        self.base_url = validate_kalam_url(base_url, allowed_hosts)
        self.token = token
        self.actor = actor
        self.canary = canary
        self.timeout = timeout
        self.context = ssl.create_default_context(cafile=ca_file)
        self.context.check_hostname = True
        self.context.verify_mode = ssl.CERT_REQUIRED
        parts = urlsplit(self.base_url)
        self.host = parts.hostname or ""
        self.port = parts.port or 443
        self.prefix = parts.path.rstrip("/")

    def request(self, method: str, path: str, body: dict[str, Any] | None = None) -> tuple[int, dict[str, Any]]:
        headers = {
            "Authorization": f"Bearer {self.token}",
            "X-Nemeq-Actor": self.actor,
            "Content-Type": "application/json",
        }
        if self.canary:
            headers["X-Nemeq-Canary"] = self.canary
        payload = None if body is None else json.dumps(body).encode()
        conn = http.client.HTTPSConnection(
            self.host, self.port, timeout=self.timeout, context=self.context,
        )
        try:
            conn.request(method, self.prefix + path, body=payload, headers=headers)
            resp = conn.getresponse()
            raw = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise AuthError(502, "BadGateway", str(exc)) from exc
        finally:
            conn.close()
        if 300 <= resp.status < 400:
            raise AuthError(403, "Forbidden", "Kalam redirect is not allowed")
        try:
            data = json.loads(raw or b"{}")
        except ValueError as exc:
            raise AuthError(502, "BadGateway", "invalid Kalam JSON") from exc
        if not isinstance(data, dict):
            raise AuthError(502, "BadGateway", "Kalam response is not an object")
        return resp.status, data
