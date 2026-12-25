"""Durable kill switch for Subur Babu (G16-R6, ADR v1.4).

State is kept in a JSON file next to the policy store and rewritten atomically
(fsync + replace).  Reads are fail-closed: a missing file means "off", while an
unreadable or malformed file is treated as "on" so the gateway denies traffic
instead of silently ignoring the switch.  Every toggle appends an audit row.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable


class KillSwitchError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


def _now() -> float:
    return time.time()


def _atomic_write(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
        dfd = os.open(str(path.parent), os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class KillSwitch:
    """Durable on/off switch.  ``is_enabled`` never raises: corrupt state == on."""

    def __init__(self, path: str | Path, *, audit_path: str | Path | None = None,
                 clock: Callable[[], float] = _now) -> None:
        self.path = Path(path)
        self.audit_path = (
            Path(audit_path) if audit_path else self.path.with_name("killswitch-audit.jsonl")
        )
        self.clock = clock
        self._lock = threading.RLock()
        self._listeners: list[Callable[[bool], None]] = []

    # ---------- persistence ----------
    def _load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"enabled": False, "version": 0}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise KillSwitchError("kill_switch_unavailable", str(exc)) from exc
        if not isinstance(data, dict) or not isinstance(data.get("enabled"), bool):
            raise KillSwitchError("kill_switch_corrupt", "bad kill switch state")
        return data

    def _audit(self, actor: str, action: str, **fields: Any) -> None:
        row = {"ts": self.clock(), "actor": actor or "unknown", "action": action, **fields}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _set(self, enabled: bool, actor: str, reason: str) -> int:
        with self._lock:
            try:
                cur = self._load()
            except KillSwitchError:
                # Перезапись нечитаемого состояния — явное админ-действие
                # (disable тоже должен уметь восстановить файл).
                cur = {"version": 0}
            new = {
                "enabled": bool(enabled),
                "version": int(cur.get("version", 0)) + 1,
                "actor": actor or "unknown",
                "reason": reason or "",
                "updated_at": self.clock(),
            }
            prior = self.path.read_bytes() if self.path.exists() else None
            prior_audit_size = (
                self.audit_path.stat().st_size if self.audit_path.exists() else None
            )
            try:
                _atomic_write(self.path, new)
            except OSError as exc:
                raise KillSwitchError("kill_switch_unavailable", str(exc)) from exc
            try:
                self._audit(actor, "kill_switch." + ("on" if enabled else "off"),
                            version=new["version"], reason=reason or "")
            except OSError as exc:
                # Аудит обязателен: без строки аудита состояние не меняем.
                try:
                    if prior is None:
                        if self.path.exists():
                            self.path.unlink()
                    else:
                        self.path.write_bytes(prior)
                except OSError:
                    pass
                raise KillSwitchError("audit_failed", str(exc)) from exc
            if prior_audit_size is None:
                pass
            return new["version"]

    # ---------- public API ----------
    def is_enabled(self) -> bool:
        """Fail-closed: unreadable/corrupt state is treated as ON."""
        try:
            return bool(self._load()["enabled"])
        except KillSwitchError:
            return True

    def state(self) -> dict[str, Any]:
        try:
            data = self._load()
        except KillSwitchError as exc:
            return {"enabled": True, "version": 0, "actor": "", "reason":
                    f"unreadable:{exc.code}", "updated_at": 0, "readable": False}
        return {
            "enabled": bool(data["enabled"]),
            "version": int(data.get("version", 0)),
            "actor": str(data.get("actor", "")),
            "reason": str(data.get("reason", "")),
            "updated_at": data.get("updated_at", 0),
            "readable": True,
        }

    def enable(self, actor: str, reason: str = "") -> int:
        version = self._set(True, actor, reason)
        self._notify(True)
        return version

    def disable(self, actor: str, reason: str = "") -> int:
        version = self._set(False, actor, reason)
        self._notify(False)
        return version

    def add_listener(self, callback: Callable[[bool], None]) -> None:
        self._listeners.append(callback)

    def _notify(self, enabled: bool) -> None:
        for callback in list(self._listeners):
            try:
                callback(enabled)
            except Exception:  # noqa: BLE001 - слушатель не отменяет переключение
                pass

    def audit(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        rows = [
            json.loads(x)
            for x in self.audit_path.read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        return rows[-limit:]
