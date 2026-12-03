"""Ed25519 controller leases (T4.2)."""

from __future__ import annotations

import base64
import fcntl
import json
import os
import time
from pathlib import Path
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


class LeaseStore:
    """Append-only durable lease journal (issue/revoke)."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.path = self.root / "leases.jsonl"

    def _append(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        fd = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            os.write(fd, (line + "\n").encode("utf-8"))
            os.fsync(fd)
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)

    def records(self) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open(encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line:
                    out.append(json.loads(line))
        return out

    def issued(self, request_id: str) -> Lease | None:
        for rec in self.records():
            if rec.get("type") == "issued" and rec.get("lease", {}).get("request_id") == request_id:
                return _lease_from_dict(rec["lease"])
        return None

    def revoked(self, request_id: str) -> bool:
        return any(rec.get("type") == "revoked" and rec.get("request_id") == request_id
                   for rec in self.records())

    def revoke(self, request_id: str, reason: str = "sleep") -> None:
        self._append({"type": "revoked", "request_id": request_id, "reason": reason})


class LeaseReplayError(LeaseError):
    pass


class LeaseService:
    def __init__(self, store: LeaseStore, private_key: Ed25519PrivateKey) -> None:
        self.store = store
        self.private_key = private_key
        self.public_key = private_key.public_key()

    def issue(self, **kwargs: Any) -> Lease:
        request_id = kwargs.get("request_id", "")
        if not isinstance(request_id, str) or not request_id:
            raise InvalidLease("request_id required")
        if self.store.revoked(request_id):
            raise LeaseReplayError("request_id revoked")
        existing = self.store.issued(request_id)
        if existing is not None:
            return existing
        lease = make_lease(self.private_key, **kwargs)
        self.store._append({"type": "issued", "lease": lease.to_dict()})
        return lease

    def verify(self, lease: Lease, *, subject_key: str, epoch: int,
               runtime_generation: int, package_revision: int,
               now: float | None = None) -> Lease:
        verify_lease(lease, self.public_key, subject_key=subject_key, epoch=epoch,
                     runtime_generation=runtime_generation,
                     package_revision=package_revision, now=now)
        if self.store.revoked(lease.request_id):
            raise InvalidLease("lease revoked")
        if self.store.issued(lease.request_id) is None:
            raise InvalidLease("unknown request_id")
        return lease

    def revoke(self, request_id: str, reason: str = "sleep") -> None:
        self.store.revoke(request_id, reason)

    def revoke_session(self, session_id: str, reason: str = "sleep") -> None:
        for rec in self.store.records():
            if rec.get("type") == "issued" and rec.get("lease", {}).get("session_id") == session_id:
                self.store.revoke(rec["lease"]["request_id"], reason)


def _lease_from_dict(data: dict[str, Any]) -> Lease:
    return Lease(
        actor=data["actor"], subject_key=data["subject_key"],
        epishu=data["epishu"], session_id=data["session_id"],
        epoch=data["epoch"], runtime_generation=data["runtime_generation"],
        package_revision=data["package_revision"], issued_at=data["issued_at"],
        expiry=data["expiry"], request_id=data["request_id"],
        signature=base64.b64decode(data["signature"]),
    )
