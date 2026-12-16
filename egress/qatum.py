"""Ed25519 web:fetch qatum for Subur Babu (G16-R3, ADR v1.4).

The runtime/capd issues a short-lived one-time capability; the gateway verifies
it before any policy/DNS/network step. The private key never lives in awilu.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

SCOPE = "web:fetch"


class QatumError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class QatumClaims:
    epishu_id: str
    incarnation_epoch: int
    aud: str
    exp: float
    jti: str
    scope: str
    method: str
    origin: str
    request_hash: str


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(value: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
    except Exception as exc:
        raise QatumError("malformed") from exc


def request_hash(method: str, origin: str, path: str) -> str:
    """Bind a qatum to the exact canonical GET/HEAD request (no query)."""
    m = method.upper()
    if m not in ("GET", "HEAD") or "?" in path or "#" in path:
        raise QatumError("bad_request")
    return hashlib.sha256(f"{m}\n{origin}\n{path}".encode("utf-8")).hexdigest()


def _claims(payload: dict) -> QatumClaims:
    try:
        return QatumClaims(
            epishu_id=str(payload["epishu_id"]),
            incarnation_epoch=int(payload["incarnation_epoch"]),
            aud=str(payload["aud"]),
            exp=float(payload["exp"]),
            jti=str(payload["jti"]),
            scope=str(payload["scope"]),
            method=str(payload["method"]).upper(),
            origin=str(payload["origin"]),
            request_hash=str(payload["request_hash"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise QatumError("malformed") from exc


def issue_qatum(private_key: Ed25519PrivateKey, *, epishu_id: str, incarnation_epoch: int,
                aud: str, exp: float, jti: str, method: str, origin: str,
                path: str, now: float | None = None) -> str:
    if now is not None and exp <= now:
        raise QatumError("expired")
    if not jti or not epishu_id or not aud:
        raise QatumError("missing_claim")
    if method.upper() not in ("GET", "HEAD"):
        raise QatumError("bad_method")
    payload = {
        "epishu_id": epishu_id, "incarnation_epoch": incarnation_epoch, "aud": aud,
        "exp": exp, "jti": jti, "scope": SCOPE, "method": method.upper(),
        "origin": origin, "request_hash": request_hash(method, origin, path),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return f"{_b64e(raw)}.{_b64e(private_key.sign(raw))}"


def load_public_key(path: str | Path) -> Ed25519PublicKey:
    raw = Path(path).read_bytes().strip()
    if raw.startswith(b"-----"):
        from cryptography.hazmat.primitives.serialization import load_pem_public_key
        key = load_pem_public_key(raw)
        if not isinstance(key, Ed25519PublicKey):
            raise QatumError("bad_key")
        return key
    try:
        return Ed25519PublicKey.from_public_bytes(_b64d(raw.decode("ascii")))
    except Exception as exc:
        raise QatumError("bad_key") from exc


class JtiRegistry:
    """Durable one-time jti set; fail-closed if the registry is unreadable."""

    def __init__(self, path: str | Path, *, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.clock = clock
        self._used: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise QatumError("registry_unavailable") from exc
        if not isinstance(data, dict) or not isinstance(data.get("used"), list):
            raise QatumError("registry_corrupt")
        self._used = {str(x) for x in data["used"]}

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=self.path.name + ".", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump({"used": sorted(self._used)}, fh)
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
            dfd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(dfd)
            finally:
                os.close(dfd)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)

    def use(self, jti: str) -> None:
        if jti in self._used:
            raise QatumError("replay")
        self._used.add(jti)
        self._save()


class QatumVerifier:
    def __init__(self, public_key: Ed25519PublicKey, *, audience: str,
                 current_epoch: Callable[[str], int],
                 registry: JtiRegistry, revoked_jti: set[str] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.public_key = public_key
        self.audience = audience
        self.current_epoch = current_epoch
        self.registry = registry
        self.revoked_jti = set(revoked_jti or ())
        self.clock = clock

    def verify(self, token: str, *, epishu_id: str, method: str, origin: str,
               path: str) -> QatumClaims:
        if not isinstance(token, str) or token.count(".") != 1:
            raise QatumError("malformed")
        payload_b64, sig_b64 = token.split(".", 1)
        try:
            raw = _b64d(payload_b64)
            payload = json.loads(raw)
            self.public_key.verify(_b64d(sig_b64), raw)
        except QatumError:
            raise
        except (InvalidSignature, ValueError, TypeError) as exc:
            raise QatumError("bad_signature") from exc
        claims = _claims(payload)
        if claims.jti in self.revoked_jti:
            raise QatumError("revoked")
        if claims.aud != self.audience:
            raise QatumError("bad_audience")
        if claims.exp <= self.clock():
            raise QatumError("expired")
        if claims.scope != SCOPE or claims.method != method.upper():
            raise QatumError("bad_scope")
        if claims.origin != origin or claims.method != method.upper():
            raise QatumError("bad_binding")
        try:
            current = self.current_epoch(epishu_id)
        except Exception as exc:
            raise QatumError("epoch_unavailable") from exc
        if claims.incarnation_epoch < current:
            raise QatumError("stale_epoch")
        if claims.epishu_id != epishu_id:
            raise QatumError("bad_epishu")
        if claims.request_hash != request_hash(method, origin, path):
            raise QatumError("bad_request_hash")
        self.registry.use(claims.jti)
        return claims
