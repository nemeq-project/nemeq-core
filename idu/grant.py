"""Проверка подписанного grant-токена llm.call.

Токен выпускает controller (Ed25519): `base64url(payload).base64url(sig)`.
Idu проверяет подпись, срок, scope, subject, model, epoch/generation и
привязку к своей регистрации (service_id/fencing_token).
"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import dataclass

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

from .errors import QatumDenied, StaleEpoch


class GrantError(Exception):
    pass


@dataclass(frozen=True)
class GrantClaims:
    subject: str
    scope: str
    model: str
    exp: float
    epoch: int
    runtime_generation: int
    service_id: str
    fencing_token: int
    provider: str


def _b64d(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def verify_grant(
    token: str,
    public_key: Ed25519PublicKey,
    *,
    agent: str,
    model: str,
    provider: str,
    epoch: int,
    runtime_generation: int,
    service_id: str,
    fencing_token: int,
    now: float | None = None,
    capability: str = "llm.call",
) -> GrantClaims:
    try:
        payload_b64, sig_b64 = token.split(".", 1)
        payload = json.loads(_b64d(payload_b64))
        signature = _b64d(sig_b64)
    except (ValueError, TypeError) as exc:
        raise QatumDenied(agent, capability) from exc
    try:
        public_key.verify(signature, payload_b64.encode("ascii"))
    except InvalidSignature as exc:
        raise QatumDenied(agent, capability) from exc

    claims = GrantClaims(
        subject=str(payload.get("subject", "")),
        scope=str(payload.get("scope", "")),
        model=str(payload.get("model", "")),
        exp=float(payload.get("exp", 0)),
        epoch=int(payload.get("epoch", -1)),
        runtime_generation=int(payload.get("runtime_generation", -1)),
        service_id=str(payload.get("service_id", "")),
        fencing_token=int(payload.get("fencing_token", -1)),
        provider=str(payload.get("provider", "")),
    )
    timestamp = time.time() if now is None else now
    if claims.exp < timestamp:
        raise QatumDenied(agent, capability)
    if claims.scope != capability or claims.subject != agent or claims.model != model:
        raise QatumDenied(agent, capability)
    if not claims.provider or claims.provider != provider:
        raise QatumDenied(agent, capability)
    if claims.epoch != epoch or claims.runtime_generation != runtime_generation:
        raise StaleEpoch(epoch)
    if claims.service_id != service_id or claims.fencing_token != fencing_token:
        raise QatumDenied(agent, capability)
    return claims


def load_public_key(path: str) -> Ed25519PublicKey:
    raw = open(path, "rb").read().strip()
    key_bytes = _b64d(raw.decode("ascii")) if not raw.startswith(b"-----") else None
    if key_bytes is None:
        from cryptography.hazmat.primitives.serialization import load_pem_public_key

        return load_pem_public_key(raw)
    return Ed25519PublicKey.from_public_bytes(key_bytes)
