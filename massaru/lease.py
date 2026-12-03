"""Ed25519 controller leases (T4.2)."""

from __future__ import annotations

import base64
import time
from dataclasses import dataclass, replace
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)

from .awilu_package import canonical_json


class LeaseError(Exception):
    pass


class StaleEpoch(LeaseError):
    pass


class StaleGeneration(LeaseError):
    pass


class StalePackage(LeaseError):
    pass


class InvalidLease(LeaseError):
    pass


class ExpiredLease(LeaseError):
    pass


@dataclass(frozen=True)
class Lease:
    actor: str
    subject_key: str
    epishu: str
    session_id: str
    epoch: int
    runtime_generation: int
    package_revision: int
    issued_at: float
    expiry: float
    request_id: str
    signature: bytes = b""

    def body(self) -> dict[str, Any]:
        return {
            "actor": self.actor,
            "subject_key": self.subject_key,
            "epishu": self.epishu,
            "session_id": self.session_id,
            "epoch": self.epoch,
            "runtime_generation": self.runtime_generation,
            "package_revision": self.package_revision,
            "issued_at": self.issued_at,
            "expiry": self.expiry,
            "request_id": self.request_id,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.body()
        payload["signature"] = base64.b64encode(self.signature).decode()
        return payload


def make_lease(
    private_key: Ed25519PrivateKey,
    *,
    actor: str,
    subject_key: str,
    epishu: str,
    session_id: str,
    epoch: int,
    runtime_generation: int,
    package_revision: int,
    request_id: str,
    ttl_s: float = 300.0,
    now: float | None = None,
) -> Lease:
    if ttl_s <= 0:
        raise InvalidLease("ttl must be > 0")
    for name, value in (("actor", actor), ("subject_key", subject_key),
                        ("epishu", epishu), ("session_id", session_id),
                        ("request_id", request_id)):
        if not isinstance(value, str) or not value:
            raise InvalidLease(f"{name} must be non-empty")
    for name, value in (("epoch", epoch), ("runtime_generation", runtime_generation),
                        ("package_revision", package_revision)):
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise InvalidLease(f"{name} must be int >= 1")
    issued = time.time() if now is None else now
    lease = Lease(
        actor=actor, subject_key=subject_key, epishu=epishu,
        session_id=session_id, epoch=epoch,
        runtime_generation=runtime_generation,
        package_revision=package_revision,
        issued_at=issued, expiry=issued + ttl_s, request_id=request_id,
    )
    sig = private_key.sign(b"nemeq-lease-v1\x00" + canonical_json(lease.body()))
    return replace(lease, signature=sig)


def verify_lease(
    lease: Lease,
    public_key: Ed25519PublicKey,
    *,
    subject_key: str,
    epoch: int,
    runtime_generation: int,
    package_revision: int,
    now: float | None = None,
) -> Lease:
    if not lease.signature:
        raise InvalidLease("missing signature")
    try:
        public_key.verify(
            lease.signature,
            b"nemeq-lease-v1\x00" + canonical_json(lease.body()),
        )
    except InvalidSignature as exc:
        raise InvalidLease("bad signature") from exc
    if lease.subject_key != subject_key:
        raise InvalidLease("subject mismatch")
    if lease.epoch != epoch:
        raise StaleEpoch(f"epoch {lease.epoch} != {epoch}")
    if lease.runtime_generation != runtime_generation:
        raise StaleGeneration(
            f"generation {lease.runtime_generation} != {runtime_generation}"
        )
    if lease.package_revision != package_revision:
        raise StalePackage(
            f"package revision {lease.package_revision} != {package_revision}"
        )
    current = time.time() if now is None else now
    if current >= lease.expiry:
        raise ExpiredLease("lease expired")
    return lease
