"""Qatum issuer core (nemeq-core / egress)."""
from __future__ import annotations

import base64
import binascii
import math
import os
import secrets
import stat
import time
from collections.abc import Callable

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from .qatum import MAX_SCOPE_LEN, MAX_TTL_S, SCOPE, QatumError, issue_qatum

__all__ = ["IssuerError", "QatumIssuer", "issue_for_request", "load_private_key"]

_MAX_JTI_LEN = 64
_PEM_MARK = b"-----BEGIN"


class IssuerError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        self.code = code
        self.detail = detail or ""
        super().__init__(self.detail or self.code)

    def __str__(self) -> str:
        return self.detail or self.code


def _default_jti() -> str:
    return secrets.token_urlsafe(16)


def _valid_jti(v: object) -> bool:
    return (
        isinstance(v, str)
        and bool(v)
        and len(v) <= _MAX_JTI_LEN
        and not any(c.isspace() for c in v)
    )


def _valid_epoch(v: object) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _valid_scope(v: object) -> bool:
    return (isinstance(v, str) and bool(v) and len(v) <= MAX_SCOPE_LEN
            and not any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in v))


def _validated_ttl(v: object) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise IssuerError("invalid_config", "ttl_s must be a number")
    try:
        ttl = float(v)
    except OverflowError:
        raise IssuerError("invalid_config", "ttl_s out of range") from None
    if not math.isfinite(ttl) or ttl <= 0.0 or ttl > MAX_TTL_S:
        raise IssuerError("invalid_config", "ttl_s out of range")
    return ttl


def load_private_key(path: str | os.PathLike[str]) -> Ed25519PrivateKey:
    """Ed25519 key из файла 0600: PKCS#8 PEM или base64 raw seed/private bytes.

    Fail-closed: права шире 0600 -> bad_key_mode; symlink/не регулярный или
    битый/не-Ed25519 -> bad_key; OSError -> key_unavailable. Без логов.
    """
    # O_NOFOLLOW + fstat/read того же дескриптора: без TOCTOU-окна, подмена
    # файла на symlink между проверкой и чтением невозможна.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        if exc.errno in (getattr(os, "ELOOP", 40), getattr(os, "EMLINK", 31)):
            raise IssuerError("bad_key") from None
        raise IssuerError("key_unavailable") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise IssuerError("bad_key")
        if stat.S_IMODE(st.st_mode) not in (0o600, 0o400):
            raise IssuerError("bad_key_mode")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read()
    except OSError:
        raise IssuerError("key_unavailable") from None
    finally:
        if fd >= 0:
            os.close(fd)
    if data.lstrip().startswith(_PEM_MARK):
        try:
            key = serialization.load_pem_private_key(data, password=None)
        except (ValueError, TypeError):
            raise IssuerError("bad_key") from None
        if not isinstance(key, Ed25519PrivateKey):
            raise IssuerError("bad_key")
        return key
    try:
        raw = base64.b64decode(data.strip(), validate=True)
    except (ValueError, binascii.Error):
        raise IssuerError("bad_key") from None
    if len(raw) == 32:
        return Ed25519PrivateKey.from_private_bytes(raw)
    if len(raw) == 64:
        return Ed25519PrivateKey.from_private_bytes(raw[:32])
    raise IssuerError("bad_key")


class QatumIssuer:
    def __init__(
        self,
        private_key: Ed25519PrivateKey,
        *,
        audience: str,
        current_epoch: Callable[[str], int],
        clock: Callable[[], float] = time.time,
        ttl_s: float = 300.0,
        jti_factory: Callable[[], str] | None = None,
        scope: str = SCOPE,
    ) -> None:
        if not isinstance(private_key, Ed25519PrivateKey):
            raise IssuerError("invalid_config", "private_key must be Ed25519")
        if not isinstance(audience, str) or not audience.strip():
            raise IssuerError("invalid_config", "audience must be a non-empty string")
        if not callable(current_epoch):
            raise IssuerError("invalid_config", "current_epoch must be callable")
        if not callable(clock):
            raise IssuerError("invalid_config", "clock must be callable")
        ttl = _validated_ttl(ttl_s)
        if jti_factory is None:
            jti_factory = _default_jti
        elif not callable(jti_factory):
            raise IssuerError("invalid_config", "jti_factory must be callable")
        if not _valid_scope(scope):
            raise IssuerError("invalid_config", "scope must be a non-empty token")
        self._private_key = private_key
        self.audience = audience
        self.current_epoch = current_epoch
        self.clock = clock
        self.ttl_s = ttl
        self.jti_factory = jti_factory
        self.scope = scope

    def __repr__(self) -> str:
        return f"QatumIssuer(audience={self.audience!r}, ttl_s={self.ttl_s!r})"

    def _resolve_epoch(self, epishu_id: str, override: int | None) -> int:
        if override is not None:
            if _valid_epoch(override):
                return override
            raise IssuerError("epoch_unavailable")
        try:
            epoch = self.current_epoch(epishu_id)
        except Exception:
            raise IssuerError("epoch_unavailable") from None
        if not _valid_epoch(epoch):
            raise IssuerError("epoch_unavailable")
        return epoch

    def issue(
        self,
        epishu_id: str,
        origin: str,
        method: str,
        path: str,
        *,
        incarnation_epoch: int | None = None,
        ttl_s: float | None = None,
        now: float | None = None,
        jti: str | None = None,
    ) -> str:
        now_eff = self.clock() if now is None else now
        ttl_eff = self.ttl_s if ttl_s is None else ttl_s
        if isinstance(ttl_eff, bool) or not isinstance(ttl_eff, (int, float)):
            raise IssuerError("invalid_ttl")
        try:
            ttl_eff = float(ttl_eff)
        except OverflowError:
            raise IssuerError("invalid_ttl") from None
        if not math.isfinite(ttl_eff) or ttl_eff <= 0.0 or ttl_eff > MAX_TTL_S:
            raise IssuerError("invalid_ttl")
        try:
            exp = now_eff + ttl_eff
        except (OverflowError, TypeError):
            raise IssuerError("invalid_ttl") from None
        if not isinstance(exp, (int, float)) or isinstance(exp, bool) or not math.isfinite(exp):
            raise IssuerError("invalid_ttl")
        epoch = self._resolve_epoch(epishu_id, incarnation_epoch)
        use_jti = jti if jti is not None else self.jti_factory()
        if not _valid_jti(use_jti):
            raise IssuerError("bad_jti")
        try:
            return issue_qatum(
                self._private_key,
                epishu_id=epishu_id,
                incarnation_epoch=epoch,
                aud=self.audience,
                exp=exp,
                jti=use_jti,
                method=method,
                origin=origin,
                path=path,
                now=now_eff,
                scope=self.scope,
            )
        except QatumError as exc:
            raise IssuerError(exc.code, getattr(exc, "detail", "")) from None


def issue_for_request(
    issuer: QatumIssuer,
    epishu_id: str,
    *,
    method: str,
    origin: str,
    path: str,
    incarnation_epoch: int | None = None,
    ttl_s: float | None = None,
    now: float | None = None,
    jti: str | None = None,
) -> str:
    return issuer.issue(
        epishu_id, origin, method, path,
        incarnation_epoch=incarnation_epoch,
        ttl_s=ttl_s, now=now, jti=jti,
    )
