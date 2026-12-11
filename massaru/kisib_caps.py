"""Capability broker для kisib (qatum-подобные гранты, VAULT_v0.1 §2).

Грант: (epishu, ops, expires_at), токен клиенту выдаётся один раз, в журнале
хранится только sha256. Durable JSONL (append + fsync), crypto-shred не нужен —
отзыв гранта мгновенный.

Операции: read (get/list), write (put/delete/init), shred.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import time
from pathlib import Path

OPS = {"read", "write", "shred"}


class CapError(Exception):
    pass


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class CapabilityStore:
    def __init__(self, path: str | Path | None = None) -> None:
        self._path = Path(path) if path else None
        self._caps: dict[str, dict] = {}
        self._mtime: int = -1
        self._size: int = -1
        if self._path is not None:
            self._load()

    def _load(self) -> None:
        assert self._path is not None
        if not self._path.exists():
            return
        try:
            stat = self._path.stat()
            self._mtime = stat.st_mtime_ns
            self._size = stat.st_size
        except OSError:
            self._mtime = -1
            self._size = -1
        for line in self._path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if item.get("op") == "issue" and item.get("cap_id"):
                self._caps[item["cap_id"]] = item
            elif item.get("op") == "revoke" and item.get("cap_id"):
                rec = self._caps.get(item["cap_id"])
                if rec is not None:
                    rec["revoked"] = True

    def _refresh(self) -> None:
        """Подхватить отзывы/выдачи, сделанные другим процессом (CLI).

        Сравниваем (mtime_ns, size): append в пределах одного тика
        часов файловой системы не меняет mtime, но меняет размер — иначе
        отзыв чужого экземпляра невиден до следующего тика.
        """
        if self._path is None:
            return
        try:
            stat = self._path.stat()
        except OSError:
            return
        if (stat.st_mtime_ns, stat.st_size) != (self._mtime, self._size):
            self._caps.clear()
            self._load()

    def _persist(self, item: dict) -> None:
        if self._path is None:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(item, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            stat = self._path.stat()
            self._mtime = stat.st_mtime_ns
            self._size = stat.st_size
        except OSError:
            pass

    def issue(self, epishu: str, ops: list[str] | tuple[str, ...], ttl: int = 3600,
              actor: str = "") -> dict:
        bad = set(ops) - OPS
        if bad:
            raise CapError(f"unknown ops: {sorted(bad)}")
        if not ops:
            raise CapError("ops must be non-empty")
        token = secrets.token_urlsafe(32)
        cap_id = f"cap-{secrets.token_hex(6)}"
        now = time.time()
        record = {
            "op": "issue", "cap_id": cap_id, "epishu": epishu,
            "ops": sorted(set(ops)), "token_hash": _hash(token),
            "created_at": now, "expires_at": now + ttl, "actor": actor,
        }
        self._caps[cap_id] = record
        self._persist(record)
        return {"cap_id": cap_id, "token": token, "epishu": epishu,
                "ops": record["ops"], "expires_at": record["expires_at"]}

    def verify(self, token: str, epishu: str, op: str) -> bool:
        if not token:
            return False
        self._refresh()
        digest = _hash(token)
        now = time.time()
        for rec in self._caps.values():
            if rec.get("token_hash") != digest:
                continue
            if rec.get("revoked"):
                return False
            if rec.get("epishu") != epishu:
                return False
            if rec.get("expires_at", 0) <= now:
                return False
            return op in set(rec.get("ops") or [])
        return False

    def revoke(self, cap_id: str) -> bool:
        rec = self._caps.get(cap_id)
        if rec is None or rec.get("revoked"):
            return False
        rec["revoked"] = True
        self._persist({"op": "revoke", "cap_id": cap_id, "ts": time.time()})
        return True

    def revoke_epishu(self, epishu: str) -> int:
        count = 0
        for cap_id, rec in list(self._caps.items()):
            if rec.get("epishu") == epishu and not rec.get("revoked"):
                if self.revoke(cap_id):
                    count += 1
        return count
