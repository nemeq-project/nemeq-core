"""kisib — запечатанное хранение zikru-su (v0.1, срез библиотеки).

Реализует §5–§7 VAULT_v0.1 (envelope):
- KEK: 32-байтный файл вне каталога epishu (0600), crypto-shred = удалить файл;
- DEK: случайный на epishu, обёрнут KEK (AES-256-GCM), лежит в manifest;
- blob: AES-256-GCM(DEK) с nonce в заголовке; AAD = (epishu_id, logical key);
- manifest аутентифицирован: sha256 каждого blob + key_id; при расхождении — отказ.

Наружу — get/put/delete/list; ключи не попадают в логи/манифест открытым.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
from pathlib import Path

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

SCHEMA = "kisib/v1"
BLOB_MAGIC = b"KISIB1"
NONCE_LEN = 12
VAULT_DIR = "zikru-su.vault"


class KisibError(Exception):
    pass


class KisibTampered(KisibError):
    pass


class KisibLocked(KisibError):
    """Ключ уничтожен (crypto-shred) или отсутствует."""


def _sha256(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    try:
        os.write(fd, data)
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp, path)
    os.chmod(path, mode)


class KisibVault:
    """Vault одного epishu-каталога (`<epishu_root>/<id>/zikru-su.vault`)."""

    def __init__(self, epishu_id: str, epishu_root: str | Path, keys_root: str | Path) -> None:
        self.epishu_id = epishu_id
        self.root = Path(epishu_root) / epishu_id / VAULT_DIR
        self.keys_root = Path(keys_root)
        self._manifest_path = self.root / "manifest.json"
        self._blobs = self.root / "blobs"

    # ── keys ────────────────────────────────────────────────────────────────

    def _kek_path(self) -> Path:
        return self.keys_root / "kisib" / f"{self.epishu_id}.key"

    def init(self) -> dict:
        """Создать vault, KEK и DEK (обёрнутый). Идемпотентно."""
        if self._manifest_path.exists():
            return self.manifest()
        kek = secrets.token_bytes(32)
        _atomic_write(self._kek_path(), kek)
        dek = secrets.token_bytes(32)
        key_id = f"k-{secrets.token_hex(6)}"
        dek_nonce = secrets.token_bytes(NONCE_LEN)
        wrapped = AESGCM(kek).encrypt(dek_nonce, dek, key_id.encode())
        manifest = {
            "schema": SCHEMA,
            "key_id": key_id,
            "alg": "AES-256-GCM",
            "kek_id": self.epishu_id,
            "wrapped_dek": wrapped.hex(),
            "dek_nonce": dek_nonce.hex(),
            "entries": {},
        }
        self._blobs.mkdir(parents=True, exist_ok=True)
        self._save(manifest)
        return manifest

    def _load(self) -> dict:
        if not self._manifest_path.exists():
            raise KisibError("vault is not initialized")
        return json.loads(self._manifest_path.read_text(encoding="utf-8"))

    def _save(self, manifest: dict) -> None:
        _atomic_write(
            self._manifest_path,
            json.dumps(manifest, ensure_ascii=False, sort_keys=True).encode(),
            0o600,
        )

    def _dek(self, manifest: dict) -> bytes:
        kek_path = self._kek_path()
        if not kek_path.exists():
            raise KisibLocked("KEK is destroyed (crypto-shred)")
        kek = kek_path.read_bytes()
        try:
            return AESGCM(kek).decrypt(
                bytes.fromhex(manifest["dek_nonce"]),
                bytes.fromhex(manifest["wrapped_dek"]),
                str(manifest["key_id"]).encode(),
            )
        except InvalidTag as exc:
            raise KisibLocked("KEK does not match vault") from exc

    # ── data ────────────────────────────────────────────────────────────────

    def put(self, key: str, plaintext: bytes, aad: bytes = b"") -> dict:
        manifest = self.init()
        dek = self._dek(manifest)
        nonce = secrets.token_bytes(NONCE_LEN)
        ad = self.epishu_id.encode() + b"\x00" + key.encode() + b"\x00" + aad
        blob = BLOB_MAGIC + nonce + AESGCM(dek).encrypt(nonce, plaintext, ad)
        digest = _sha256(blob)
        name = digest.split(":", 1)[1] + ".bin"
        _atomic_write(self._blobs / name, blob, 0o600)
        manifest["entries"][key] = {
            "blob": name,
            "sha256": digest,
            "size": len(plaintext),
            "aad": aad.hex(),
        }
        self._save(manifest)
        return {"key": key, "blob": name, "sha256": digest, "size": len(plaintext)}

    def get(self, key: str) -> bytes:
        manifest = self._load()
        entry = manifest["entries"].get(key)
        if entry is None:
            raise KisibError(f"no such key: {key}")
        path = self._blobs / entry["blob"]
        if not path.exists():
            raise KisibTampered("blob missing")
        blob = path.read_bytes()
        if _sha256(blob) != entry["sha256"]:
            raise KisibTampered("blob hash mismatch")
        if not blob.startswith(BLOB_MAGIC):
            raise KisibTampered("bad blob magic")
        dek = self._dek(manifest)
        nonce = blob[len(BLOB_MAGIC):len(BLOB_MAGIC) + NONCE_LEN]
        ad = self.epishu_id.encode() + b"\x00" + key.encode() + b"\x00" + bytes.fromhex(entry.get("aad", ""))
        try:
            return AESGCM(dek).decrypt(nonce, blob[len(BLOB_MAGIC) + NONCE_LEN:], ad)
        except InvalidTag as exc:
            raise KisibTampered("AEAD tag mismatch") from exc

    def delete(self, key: str) -> bool:
        manifest = self._load()
        entry = manifest["entries"].pop(key, None)
        if entry is None:
            return False
        try:
            (self._blobs / entry["blob"]).unlink()
        except FileNotFoundError:
            pass
        self._save(manifest)
        return True

    def list(self) -> list[str]:
        return sorted(self._load()["entries"].keys())

    def manifest(self) -> dict:
        return self._load()

    # ── crypto-shred ────────────────────────────────────────────────────────

    def shred(self) -> None:
        """Уничтожить KEK: данные становятся нечитаемыми."""
        try:
            self._kek_path().unlink()
        except FileNotFoundError:
            pass
