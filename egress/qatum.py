"""Ed25519 web:fetch qatum for Subur Babu (G16-R3, ADR v1.4).

The runtime/capd issues a short-lived one-time capability; the gateway verifies
it before any policy/DNS/network step. The private key never lives in awilu.
"""

from __future__ import annotations

import base64
import fcntl
import hashlib
import ipaddress
import json
import math
import os
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

SCOPE = "web:fetch"
BROWSER_SCOPE = "web.browser.fetch"
MAX_TTL_S = 3600.0
MAX_SCOPE_LEN = 128
MAX_JTI_LEN = 128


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


def canonical_origin(origin: str) -> str:
    """Канонический origin: https://<host>, нижний регистр, IDNA, без порта/пути."""
    if not isinstance(origin, str) or not origin or origin != origin.strip():
        raise QatumError("bad_origin")
    if not origin.startswith("https://"):
        raise QatumError("bad_origin")
    host = origin[len("https://"):]
    if (not host or "/" in host or "?" in host or "#" in host or "@" in host
            or ":" in host):
        raise QatumError("bad_origin")
    host = host.lower()
    if host.endswith("."):
        host = host[:-1]
    if not host or host.endswith(".") or ".." in host or host.startswith("."):
        raise QatumError("bad_origin")
    if not host.isascii():
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError as exc:
            raise QatumError("bad_origin") from exc
    host = host.lower()
    if "*" in host or any(c.isspace() for c in host) or "." not in host:
        raise QatumError("bad_origin")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        raise QatumError("bad_origin")
    return f"https://{host}"


def canonical_path(path: str) -> str:
    """Канонический путь: /…, без query/fragment/управляющих символов."""
    if not isinstance(path, str):
        raise QatumError("bad_path")
    p = path or "/"
    if (not p.startswith("/") or "?" in p or "#" in p
            or any(ord(c) < 0x20 or ord(c) == 0x7F or c == " " for c in p)):
        raise QatumError("bad_path")
    return p


def request_hash(method: str, origin: str, path: str) -> str:
    """Bind a qatum to the exact canonical GET/HEAD request (no query)."""
    m = str(method).upper()
    if m not in ("GET", "HEAD"):
        raise QatumError("bad_request")
    o = canonical_origin(origin)
    p = canonical_path(path)
    return hashlib.sha256(f"{m}\n{o}\n{p}".encode("utf-8")).hexdigest()


def _claim_str(payload: dict, key: str, *, max_len: int | None = None,
               no_space: bool = False) -> str:
    value = payload.get(key)
    if not isinstance(value, str) or not value:
        raise QatumError("malformed")
    if max_len is not None and len(value) > max_len:
        raise QatumError("malformed")
    if no_space and any(c.isspace() or ord(c) < 0x20 for c in value):
        raise QatumError("malformed")
    return value


def _claims(payload: dict) -> QatumClaims:
    if not isinstance(payload, dict):
        raise QatumError("malformed")
    epishu_id = _claim_str(payload, "epishu_id")
    aud = _claim_str(payload, "aud")
    jti = _claim_str(payload, "jti", max_len=MAX_JTI_LEN, no_space=True)
    scope = _claim_str(payload, "scope")
    method = _claim_str(payload, "method").upper()
    origin = _claim_str(payload, "origin")
    rhash = _claim_str(payload, "request_hash")
    epoch = payload.get("incarnation_epoch")
    if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
        raise QatumError("malformed")
    raw_exp = payload.get("exp")
    if isinstance(raw_exp, bool) or not isinstance(raw_exp, (int, float)):
        raise QatumError("malformed")
    exp = float(raw_exp)
    if not math.isfinite(exp):
        raise QatumError("malformed")
    if method not in ("GET", "HEAD"):
        raise QatumError("bad_method")
    if canonical_origin(origin) != origin:
        raise QatumError("bad_origin")
    return QatumClaims(
        epishu_id=epishu_id,
        incarnation_epoch=epoch,
        aud=aud,
        exp=exp,
        jti=jti,
        scope=scope,
        method=method,
        origin=origin,
        request_hash=rhash,
    )


def issue_qatum(private_key: Ed25519PrivateKey, *, epishu_id: str, incarnation_epoch: int,
                aud: str, exp: float, jti: str, method: str, origin: str,
                path: str, now: float | None = None, scope: str = SCOPE) -> str:
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        raise QatumError("bad_exp")
    exp = float(exp)
    if not math.isfinite(exp):
        raise QatumError("bad_exp")
    now_eff = time.time() if now is None else now
    if exp <= now_eff:
        raise QatumError("expired")
    if exp - now_eff > MAX_TTL_S:
        raise QatumError("ttl_too_long")
    if not isinstance(jti, str) or not jti or len(jti) > MAX_JTI_LEN or any(
            c.isspace() or ord(c) < 0x20 for c in jti):
        raise QatumError("missing_claim")
    if not isinstance(epishu_id, str) or not epishu_id or not isinstance(aud, str) or not aud:
        raise QatumError("missing_claim")
    if isinstance(incarnation_epoch, bool) or not isinstance(incarnation_epoch, int) or incarnation_epoch < 0:
        raise QatumError("bad_epoch")
    if str(method).upper() not in ("GET", "HEAD"):
        raise QatumError("bad_method")
    origin = canonical_origin(origin)
    if (not isinstance(scope, str) or not scope or len(scope) > MAX_SCOPE_LEN
            or any(c.isspace() or ord(c) < 0x20 or ord(c) == 0x7F for c in scope)):
        raise QatumError("bad_scope")
    payload = {
        "epishu_id": epishu_id, "incarnation_epoch": incarnation_epoch, "aud": aud,
        "exp": exp, "jti": jti, "scope": scope, "method": method.upper(),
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
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock = threading.RLock()
        self._used: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            self._used = set()
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise QatumError("registry_unavailable") from exc
        if not isinstance(data, dict) or not isinstance(data.get("used"), list):
            raise QatumError("registry_corrupt")
        if any(not isinstance(x, str) or not x for x in data["used"]):
            raise QatumError("registry_corrupt")
        self._used = set(data["used"])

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

    @contextmanager
    def _locked(self):
        """Межпроцессная сериализация read-check-write (flock + RLock)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def use(self, jti: str) -> None:
        with self._locked():
            self._load()
            if jti in self._used:
                raise QatumError("replay")
            self._used.add(jti)
            self._save()


class QatumVerifier:
    def __init__(self, public_key: Ed25519PublicKey, *, audience: str,
                 current_epoch: Callable[[str], int],
                 registry: JtiRegistry, revoked_jti: set[str] | None = None,
                 scope: str = SCOPE,
                 clock: Callable[[], float] = time.time) -> None:
        self.public_key = public_key
        self.audience = audience
        self.current_epoch = current_epoch
        self.registry = registry
        self.revoked_jti = set(revoked_jti or ())
        self.scope = scope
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
        now = self.clock()
        if claims.jti in self.revoked_jti:
            raise QatumError("revoked")
        if claims.aud != self.audience:
            raise QatumError("bad_audience")
        if claims.exp <= now:
            raise QatumError("expired")
        if claims.exp - now > MAX_TTL_S:
            raise QatumError("ttl_too_long")
        if claims.scope != self.scope or claims.method != method.upper():
            raise QatumError("bad_scope")
        canon_origin = canonical_origin(origin)
        canon_path = canonical_path(path)
        if claims.origin != canon_origin or claims.method != method.upper():
            raise QatumError("bad_binding")
        try:
            current = self.current_epoch(epishu_id)
        except Exception as exc:
            raise QatumError("epoch_unavailable") from exc
        if claims.incarnation_epoch < current:
            raise QatumError("stale_epoch")
        if claims.epishu_id != epishu_id:
            raise QatumError("bad_epishu")
        if claims.request_hash != request_hash(method, canon_origin, canon_path):
            raise QatumError("bad_request_hash")
        self.registry.use(claims.jti)
        return claims
