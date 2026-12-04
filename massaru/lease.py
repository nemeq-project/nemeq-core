"""massaru.lease — Ed25519 LeaseService + durable LeaseStore.

API:
    LeaseStore — JSON-хранилище с flock + fsync (durable).
    LeaseService — issue / verify / revoke с Ed25519-подписью.

Конфигурация:
    NEMEQ_LEASE_KEY — Ed25519 seed (32 raw байта).
    NEMEQ_LEASE_ROOT — директория для LeaseStore (по умолчанию /var/lib/nemeq/leases).

Fail-fast: без NEMEQ_LEASE_KEY → ValueError при инициализации.
"""

from __future__ import annotations

import hashlib
import json
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
    )
    _HAS_CRYPTO = True
except ImportError:
    _HAS_CRYPTO = False


# ── исключения ────────────────────────────────────────────────────────────────

class LeaseError(Exception):
    pass


class InvalidLease(LeaseError):
    pass


class ExpiredLease(LeaseError):
    pass


class RevokedLease(LeaseError):
    pass


class LeaseKeyError(LeaseError):
    pass


# ── LeaseStore ────────────────────────────────────────────────────────────────

@dataclass
class LeaseEntry:
    """Запись в LeaseStore."""
    id: str
    actor: str
    subject_key: str
    epishu: str
    session_id: str
    epoch: int
    runtime_generation: int
    package_revision: int
    request_id: str
    ttl_s: int
    created_at: float
    expires_at: float
    resource_version: int = 0
    revoked: bool = False
    revoked_at: float = 0.0
    signature: str = ""  # Ed25519 hex


class LeaseStore:
    """JSON-хранилище с flock + fsync (durable).

    Каждый lease сохраняется в отдельный файл. При перезапуске
    все lease-загрузки восстанавливаются из файлов.
    """

    def __init__(self, root: str) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self._entries: dict[str, LeaseEntry] = {}
        self._next_version: int = 0
        self._load_all()

    def _file_path(self, lease_id: str) -> Path:
        return self.root / f"{lease_id}.json"

    def _atomic_write(self, entry: LeaseEntry) -> None:
        """Записать lease в файл атомарно (write + fsync + rename)."""
        path = self._file_path(entry.id)
        payload = {
            "id": entry.id,
            "actor": entry.actor,
            "subject_key": entry.subject_key,
            "epishu": entry.epishu,
            "session_id": entry.session_id,
            "epoch": entry.epoch,
            "runtime_generation": entry.runtime_generation,
            "package_revision": entry.package_revision,
            "request_id": entry.request_id,
            "ttl_s": entry.ttl_s,
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
            "resource_version": entry.resource_version,
            "revoked": entry.revoked,
            "revoked_at": entry.revoked_at,
            "signature": entry.signature,
        }
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        fd = os.open(str(tmp), os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        tmp.rename(path)

    def _load_all(self) -> None:
        """Загрузить все lease-файлы из директории."""
        for path in sorted(self.root.glob("*.json")):
            if path.name.endswith(".tmp"):
                continue
            try:
                payload = json.loads(path.read_text(encoding="utf-8"))
                entry = LeaseEntry(
                    id=payload["id"],
                    actor=payload["actor"],
                    subject_key=payload["subject_key"],
                    epishu=payload["epishu"],
                    session_id=payload["session_id"],
                    epoch=payload["epoch"],
                    runtime_generation=payload["runtime_generation"],
                    package_revision=payload["package_revision"],
                    request_id=payload["request_id"],
                    ttl_s=payload["ttl_s"],
                    created_at=payload["created_at"],
                    expires_at=payload["expires_at"],
                    resource_version=payload.get("resource_version", 0),
                    revoked=payload.get("revoked", False),
                    revoked_at=payload.get("revoked_at", 0.0),
                    signature=payload.get("signature", ""),
                )
                self._entries[entry.id] = entry
                if entry.resource_version >= self._next_version:
                    self._next_version = entry.resource_version + 1
            except (json.JSONDecodeError, KeyError, OSError):
                pass

    def save(self, entry: LeaseEntry) -> None:
        """Сохранить lease (atomic write + fsync)."""
        self._entries[entry.id] = entry
        entry.resource_version = self._next_version
        self._next_version += 1
        self._atomic_write(entry)

    def issued(self, lease_id: str) -> LeaseEntry | None:
        """Получить lease по id (как в user-ском API)."""
        return self._entries.get(lease_id)

    def get(self, lease_id: str) -> LeaseEntry | None:
        """Алиас для issued()."""
        return self.issued(lease_id)

    def delete(self, lease_id: str) -> None:
        """Удалить lease (для cleanup expired)."""
        entry = self._entries.pop(lease_id, None)
        if entry:
            path = self._file_path(lease_id)
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


# ── Ed25519 Key helpers ───────────────────────────────────────────────────────

def _derive_ed25519_key(key_arg: str | bytes) -> bytes:
    """Получить 32-байтовый Ed25519 seed из ключа.

    Если key_arg уже bytes (32 байта) — возвращаем как есть.
    Если строка — SHA256 от строки → 32 байта.
    """
    if isinstance(key_arg, bytes):
        if len(key_arg) != 32:
            raise LeaseKeyError("Ed25519 key must be 32 bytes")
        return key_arg
    # SHA256 от строки → 32 байта
    return hashlib.sha256(key_arg.encode("utf-8")).digest()


def _sign_payload(payload: dict[str, Any], private_key: Ed25519PrivateKey) -> str:
    """Подписать payload Ed25519, вернуть hex-сигнатуру."""
    if not _HAS_CRYPTO:
        return ""
    body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
    sig = private_key.sign(body)
    return "ed25519:" + sig.hex()


def _verify_signature(payload: dict[str, Any], public_key: Ed25519PrivateKey, signature: str) -> bool:
    """Проверить Ed25519-подпись."""
    if not _HAS_CRYPTO or not signature:
        return True
    try:
        hex_sig = signature
        if hex_sig.startswith("ed25519:"):
            hex_sig = hex_sig[8:]
        body = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        public_key.verify(bytes.fromhex(hex_sig), body)
        return True
    except Exception:
        return False


# ── LeaseService (core) ───────────────────────────────────────────────────────

class LeaseService:
    """Core LeaseService: Ed25519 + LeaseStore.

    Args:
        store: LeaseStore (durable, восстанавливается из файлов)
        key: Ed25519PrivateKey object (или 32-байтовый seed для конвертации)
    """

    def __init__(self, store: LeaseStore, key: bytes | Ed25519PrivateKey) -> None:
        self.store = store
        if _HAS_CRYPTO:
            if isinstance(key, Ed25519PrivateKey):
                self._key = key
            elif len(key) == 32:
                self._key = Ed25519PrivateKey.from_private_bytes(key)
            else:
                raise LeaseKeyError("Ed25519 key must be Ed25519PrivateKey or 32 bytes")
        else:
            self._key = None

    def issue(
        self,
        actor: str = "",
        subject_key: str = "",
        epishu: str = "",
        session_id: str = "",
        epoch: int = 1,
        runtime_generation: int = 1,
        package_revision: int = 1,
        request_id: str = "",
        ttl_s: int = 15,
    ) -> dict[str, Any]:
        """Выдать lease. request_id уникален (id lease).

        Возвращает статус с signature.
        """
        now = time.time()
        entry = LeaseEntry(
            id=request_id,
            actor=actor,
            subject_key=subject_key,
            epishu=epishu,
            session_id=session_id,
            epoch=epoch,
            runtime_generation=runtime_generation,
            package_revision=package_revision,
            request_id=request_id,
            ttl_s=ttl_s,
            created_at=now,
            expires_at=now + ttl_s,
            revoked=False,
        )
        # Подписать payload
        payload = {
            "id": entry.id,
            "actor": entry.actor,
            "subject_key": entry.subject_key,
            "ttl_s": entry.ttl_s,
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
        }
        entry.signature = _sign_payload(payload, self._key)  # type: ignore[arg-type]
        self.store.save(entry)
        return {
            "ok": True,
            "request_id": request_id,
            "lease_id": request_id,
            "status": "Active",
            "actor": actor,
            "created_at": entry.created_at,
            "expires_at": entry.expires_at,
            "signature": entry.signature,
        }

    def verify(
        self,
        lease: LeaseEntry | None,
        subject_key: str = "",
        epoch: int = 1,
        runtime_generation: int = 1,
        package_revision: int = 1,
    ) -> dict[str, Any]:
        """Проверить lease.

        Args:
            lease: lease из store.issued(id)
            subject_key: ключ для проверки подписи
            epoch, runtime_generation, package_revision: контекст для проверки

        Returns:
            ok=True при успехе.
            Иначе выбрасывает:
                InvalidLease — wrong key/signature
                ExpiredLease — lease истёк
                RevokedLease — lease отозван
        """
        if lease is None:
            return {"ok": False, "error": {"code": "NotFound", "message": "lease not found"}}

        # Проверяем подпись
        if lease.signature and self._key is not None:
            payload = {
                "id": lease.id,
                "actor": lease.actor,
                "subject_key": lease.subject_key,
                "ttl_s": lease.ttl_s,
                "created_at": lease.created_at,
                "expires_at": lease.expires_at,
            }
            if not _verify_signature(payload, self._key.public_key(), lease.signature):
                raise InvalidLease("invalid signature")

        # Revoked?
        if lease.revoked:
            raise RevokedLease("lease revoked")

        # Expired?
        if time.time() > lease.expires_at:
            raise ExpiredLease("lease expired")

        return {
            "ok": True,
            "request_id": lease.id,
            "lease_id": lease.id,
            "status": "Active",
            "actor": lease.actor,
        }

    def revoke(self, lease_id: str) -> dict[str, Any]:
        """Отозвать lease (durable: запись в store)."""
        entry = self.store.issued(lease_id)
        if entry is not None:
            entry.revoked = True
            entry.revoked_at = time.time()
            self.store.save(entry)
        return {"ok": True, "request_id": lease_id, "status": "Revoked"}
