"""BFF token/TLS contract helpers (D3)."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit


class AuthError(Exception):
    def __init__(self, status: int, reason: str, detail: str = "") -> None:
        super().__init__(detail or reason)
        self.status = status
        self.reason = reason
        self.detail = detail


@dataclass(frozen=True)
class TokenRecord:
    token_hash: str
    kalam_id: str
    actor: str
    expires_at: float = 0.0
    revoked: bool = False


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class TokenStore:
    def __init__(self, records: list[TokenRecord] | None = None) -> None:
        self._records = list(records or [])

    @classmethod
    def from_file(cls, path: str | Path) -> "TokenStore":
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise AuthError(500, "ConfigError", "token file must be a list")
        return cls([TokenRecord(**item) for item in data])

    def add(self, token: str, *, kalam_id: str, actor: str,
            expires_at: float = 0.0) -> None:
        self._records.append(TokenRecord(_hash(token), kalam_id, actor, expires_at))

    def revoke(self, token: str) -> None:
        h = _hash(token)
        self._records = [
            TokenRecord(r.token_hash, r.kalam_id, r.actor, r.expires_at, True)
            if r.token_hash == h else r for r in self._records
        ]

    def authenticate(self, token: str, *, kalam_id: str, actor: str,
                     now: float | None = None) -> TokenRecord:
        if not token:
            raise AuthError(401, "Unauthorized", "missing bearer token")
        current = time.time() if now is None else now
        h = _hash(token)
        for rec in self._records:
            if hmac.compare_digest(rec.token_hash, h):
                if rec.revoked:
                    raise AuthError(401, "Unauthorized", "token revoked")
                if rec.expires_at and current >= rec.expires_at:
                    raise AuthError(401, "Unauthorized", "token expired")
                if rec.kalam_id != kalam_id:
                    raise AuthError(403, "Forbidden", "token belongs to another Kalam")
                if not actor or rec.actor != actor:
                    raise AuthError(403, "Forbidden", "actor mismatch")
                return rec
        raise AuthError(401, "Unauthorized", "invalid token")


def bearer(headers: dict[str, str]) -> str:
    value = headers.get("Authorization", "")
    if not value.startswith("Bearer "):
        raise AuthError(401, "Unauthorized", "missing bearer token")
    return value[7:].strip()


def authenticate(headers: dict[str, str], store: TokenStore, *,
                 kalam_id: str, actor: str, now: float | None = None) -> TokenRecord:
    return store.authenticate(bearer(headers), kalam_id=kalam_id, actor=actor, now=now)


def validate_kalam_url(url: str, allowed_hosts: set[str]) -> str:
    parts = urlsplit(url)
    if parts.scheme != "https":
        raise AuthError(403, "Forbidden", "Kalam URL must be https")
    if not parts.hostname or parts.hostname not in allowed_hosts:
        raise AuthError(403, "Forbidden", "hostname not allowed")
    if parts.username or parts.password:
        raise AuthError(403, "Forbidden", "credentials in URL are forbidden")
    if "token" in parts.query.lower():
        raise AuthError(403, "Forbidden", "token in URL is forbidden")
    return f"https://{parts.netloc}{parts.path.rstrip('/')}"


def redact(value: str) -> str:
    import re
    value = re.sub(r"Bearer\s+[^\s]+", "Bearer ***", value, flags=re.I)
    return re.sub(r"(?i)(token|key|password)=([^&\s]+)", r"\1=***", value)
