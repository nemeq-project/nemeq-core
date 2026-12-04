"""Lease API controller for apiserver (T4.2)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import load_pem_private_key

from massaru.lease import LeaseService, LeaseStore


class LeaseConfigError(Exception):
    pass


def _load_key(path: str) -> Ed25519PrivateKey:
    raw = Path(path).read_bytes()
    if raw.startswith(b"-----BEGIN"):
        key = load_pem_private_key(raw, password=None)
        if not isinstance(key, Ed25519PrivateKey):
            raise LeaseConfigError("lease key is not Ed25519")
        return key
    if len(raw) != 32:
        raise LeaseConfigError("lease key must be 32 raw bytes or PEM")
    return Ed25519PrivateKey.from_private_bytes(raw)


class LeaseController:
    def __init__(self, store: Any, root: str | os.PathLike[str],
                 key_path: str | None = None) -> None:
        self.store = store
        self.root = Path(root)
        self.key_path = key_path or os.environ.get("NEMEQ_LEASE_KEY", "")
        self._service: LeaseService | None = None

    def _svc(self) -> LeaseService:
        if self._service is None:
            if not self.key_path:
                raise LeaseConfigError("NEMEQ_LEASE_KEY is not set")
            self._service = LeaseService(
                LeaseStore(self.root / "leases"),
                _load_key(self.key_path),
            )
        return self._service

    def issue(self, name: str, spec: dict[str, Any]) -> dict[str, Any]:
        svc = self._svc()
        lease = svc.issue(
            actor=spec["actor"], subject_key=spec["subject_key"],
            epishu=spec["epishu"], session_id=spec["session_id"],
            epoch=spec["epoch"], runtime_generation=spec["runtime_generation"],
            package_revision=spec["package_revision"],
            request_id=name, ttl_s=float(spec.get("ttl_s", 300.0)),
        )
        status = {
            "request_id": lease.request_id, "issued_at": lease.issued_at,
            "expiry": lease.expiry, "revoked": False, "resourceVersion": "1",
        }
        return {"name": name, "spec": spec, "status": status}

    def revoke(self, name: str, reason: str = "sleep") -> dict[str, Any]:
        svc = self._svc()
        svc.revoke(name, reason)
        existing = self.store.get(f"leases/{name}") or {
            "name": name, "spec": {}, "status": {},
        }
        status = dict(existing.get("status") or {})
        status.update({"revoked": True, "reason": reason, "resourceVersion": "1"})
        return {"name": name, "spec": existing.get("spec") or {}, "status": status}
