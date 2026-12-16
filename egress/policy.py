"""Flat-group egress policy store (G16-R1, ADR v1.4, Subur Babu).

Source of truth for web_fetch allow rules. The gateway reads this store
read-only; the awilu card is never modified. Every mutation bumps the policy
version, appends an audit row and atomically rewrites the store and the
derived SDD `state/installation/egress.json` allowlist.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

METHODS = frozenset({"GET", "HEAD"})
DEFAULT_MAX_BYTES = 1024 * 1024
DEFAULT_GROUP = {
    "allow": [], "deny": [], "rate": {"rpm": 30, "per_hour": 300, "concurrent": 2},
}


class PolicyError(Exception):
    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reason: str
    rule_id: str = ""
    version: int = 0


def _now() -> float:
    return time.time()


def _origin(value: str) -> tuple[str, str]:
    """Validate https origin; return (normalized origin, host)."""
    if not isinstance(value, str) or not value.strip():
        raise PolicyError("invalid_origin", "empty origin")
    raw = value.strip()
    if raw == "*" or raw.startswith("*"):
        raise PolicyError("wildcard_origin", "wildcards are forbidden")
    p = urlsplit(raw)
    if p.scheme != "https" or not p.hostname:
        raise PolicyError("invalid_origin", "https origin required")
    if p.path not in ("", "/") or p.query or p.fragment or p.username or p.password:
        raise PolicyError("invalid_origin", "origin must not include path/query/userinfo")
    if p.port not in (None, 443):
        raise PolicyError("invalid_origin", "only default HTTPS port 443 is allowed")
    host = p.hostname.lower()
    if not host or "*" in host or any(c.isspace() for c in host):
        raise PolicyError("wildcard_origin" if "*" in host else "invalid_origin", "bad hostname")
    return f"https://{host}", host


def _restore_bytes(path: Path, data: bytes | None) -> None:
    """Вернуть прежнее содержимое файла (или удалить, если файла не было)."""
    try:
        if data is None:
            if path.exists():
                path.unlink()
            return
        tmp = tempfile.NamedTemporaryFile(prefix=path.name + ".", dir=str(path.parent),
                                         delete=False)
        try:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp.close()
            os.replace(tmp.name, path)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)
    except OSError:
        pass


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


class PolicyStore:
    def __init__(self, path: str | Path, *, egress_path: str | Path | None = None,
                 clock: Callable[[], float] = _now) -> None:
        self.path = Path(path)
        self.egress_path = Path(egress_path) if egress_path else self.path.parent / "egress.json"
        self.audit_path = self.path.with_name("policy-audit.jsonl")
        self.clock = clock
        self._state: dict[str, Any] | None = None
        self._sig: tuple[int, int] | None = None

    # ---------- persistence ----------
    def _file_sig(self) -> tuple[int, int] | None:
        try:
            st = self.path.stat()
        except OSError:
            return None
        return (st.st_mtime_ns, st.st_size)

    def _load(self) -> dict[str, Any]:
        sig = self._file_sig()
        if self._state is not None and sig == self._sig:
            return self._state
        if sig is None:
            state = {"version": 0, "groups": {}, "assignments": {}, "history": []}
            self._state, self._sig = state, None
            return state
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise PolicyError("policy_unavailable", str(exc)) from exc
        if not isinstance(state, dict) or not isinstance(state.get("groups"), dict):
            raise PolicyError("policy_corrupt", "bad policy shape")
        self._state, self._sig = state, sig
        return state

    def _save(self, state: dict[str, Any]) -> None:
        state["version"] = int(state.get("version", 0)) + 1
        old_policy = self.path.read_bytes() if self.path.exists() else None
        old_egress = self.egress_path.read_bytes() if self.egress_path.exists() else None
        try:
            _atomic_write(self.path, state)
            self._sync_egress(state)
        except Exception:
            # сбой на любом шаге (включая пост-замену policy.json) — откатываем
            # и политику, и egress в общем rollback
            _restore_bytes(self.path, old_policy)
            _restore_bytes(self.egress_path, old_egress)
            self._state = None
            self._sig = None
            raise
        self._state, self._sig = state, self._file_sig()

    def _audit(self, actor: str, action: str, **fields: Any) -> None:
        row = {"ts": self.clock(), "actor": actor or "unknown", "action": action, **fields}
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        with self.audit_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())

    def _audit_rollback(self, prior_size: int | None) -> None:
        if prior_size is None:
            try:
                if self.audit_path.exists():
                    self.audit_path.unlink()
            except OSError:
                pass
            return
        try:
            with self.audit_path.open("r+b") as fh:
                fh.truncate(prior_size)
        except OSError:
            pass

    def _commit(self, state: dict[str, Any], actor: str, action: str,
                **fields: Any) -> int:
        """Атомарность политики и аудита: либо оба, либо ничего.

        Аудит пишется до сохранения политики; при сбое записи аудита политика
        не сохраняется; при сбое сохранения политики строка аудита откатывается.
        """
        new_version = int(state.get("version", 0)) + 1
        prior_size = self.audit_path.stat().st_size if self.audit_path.exists() else None
        try:
            self._audit(actor, action, version=new_version, **fields)
        except OSError as exc:
            self._state = None
            raise PolicyError("audit_failed", str(exc)) from exc
        try:
            self._save(state)
        except Exception:
            self._audit_rollback(prior_size)
            self._state = None
            raise
        return state["version"]

    def _sync_egress(self, state: dict[str, Any]) -> None:
        hosts = sorted({
            h for g in state["groups"].values() for h in g.get("hosts", [])
        })
        allow = [f"{h}:443/tcp" for h in hosts]
        _atomic_write(self.egress_path, {
            "version": state["version"], "source": "policy-store",
            "allow": allow, "deny": [], "policy_sha256": self._digest(state),
        })

    def _digest(self, state: dict[str, Any]) -> str:
        blob = json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(blob).hexdigest()

    # ---------- reads ----------
    def export_view(self) -> dict[str, Any]:
        """Read-only view for the gateway; never exposes mutation methods."""
        state = self._load()
        return json.loads(json.dumps({
            "version": state["version"],
            "groups": state["groups"],
            "assignments": state["assignments"],
        }))

    def group(self, name: str) -> dict[str, Any] | None:
        g = self._load()["groups"].get(name)
        return json.loads(json.dumps(g)) if g is not None else None

    def assigned_group(self, epishu_id: str) -> str | None:
        return self._load()["assignments"].get(epishu_id)

    def authorize(self, epishu_id: str, origin: str, method: str) -> Decision:
        try:
            state = self._load()
        except PolicyError as exc:
            return Decision(False, f"policy_unavailable:{exc.code}")
        gname = state["assignments"].get(epishu_id)
        if not gname:
            return Decision(False, "default_deny", version=state["version"])
        grp = state["groups"].get(gname)
        if not grp:
            return Decision(False, "group_missing", version=state["version"])
        try:
            norm, host = _origin(origin)
        except PolicyError as exc:
            return Decision(False, f"invalid_origin:{exc.code}", version=state["version"])
        if method.upper() not in METHODS:
            return Decision(False, "method_not_allowed", version=state["version"])
        if host in grp.get("deny", []):
            return Decision(False, "explicit_deny", f"deny:{gname}", state["version"])
        for rule in grp.get("allow", []):
            if rule["host"] == host and method.upper() in rule["methods"]:
                return Decision(True, "allowed", f"{gname}:{host}", state["version"])
        return Decision(False, "not_allowed", version=state["version"])

    # ---------- mutations ----------
    def _validate_rule(self, rule: dict[str, Any]) -> dict[str, Any]:
        norm, host = _origin(rule.get("origin", ""))
        methods = [m.upper() for m in rule.get("methods", ["GET"])]
        if not methods or any(m not in METHODS for m in methods):
            raise PolicyError("invalid_method", "only GET/HEAD")
        max_bytes = int(rule.get("max_bytes", DEFAULT_MAX_BYTES))
        if max_bytes <= 0 or max_bytes > 16 * 1024 * 1024:
            raise PolicyError("invalid_max_bytes", "1..16 MiB")
        return {"origin": norm, "host": host, "methods": sorted(set(methods)),
                "max_bytes": max_bytes}

    def _validate_group(self, group: dict[str, Any]) -> dict[str, Any]:
        allow = group.get("allow", [])
        deny = group.get("deny", [])
        if not isinstance(allow, list) or not isinstance(deny, list):
            raise PolicyError("invalid_group", "allow/deny must be lists")
        if any(str(x).strip() == "*" for x in deny):
            raise PolicyError("deny_wildcard_forbidden", "deny:['*'] is forbidden")
        rules = [self._validate_rule(r) for r in allow]
        deny_hosts = [_origin(str(x))[1] for x in deny]
        hosts = sorted({r["host"] for r in rules})
        rate = group.get("rate", DEFAULT_GROUP["rate"])
        if not isinstance(rate, dict):
            raise PolicyError("invalid_rate", "rate must be an object")
        norm_rate: dict[str, int] = {}
        for key, default in DEFAULT_GROUP["rate"].items():
            val = rate.get(key, default)
            if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
                raise PolicyError("invalid_rate", f"{key} must be a positive int")
            norm_rate[key] = val
        return {"allow": rules, "deny": sorted(set(deny_hosts)),
                "hosts": hosts, "rate": norm_rate}

    def _remember(self, state: dict[str, Any]) -> None:
        history = state.setdefault("history", [])
        history.append({
            "version": int(state.get("version", 0)),
            "snapshot": {
                "groups": json.loads(json.dumps(state["groups"])),
                "assignments": dict(state["assignments"]),
            },
        })
        del history[:-50]

    def put_group(self, name: str, group: dict[str, Any], *, actor: str) -> int:
        if not name or any(c.isspace() for c in name) or len(name) > 64:
            raise PolicyError("invalid_group_name", name)
        validated = self._validate_group(group)
        state = self._load()
        self._remember(state)
        state["groups"][name] = validated
        self._commit(state, actor or "unknown", "group.put", group=name)
        return state["version"]

    def assign(self, epishu_id: str, group: str, *, actor: str) -> int:
        state = self._load()
        if group not in state["groups"]:
            raise PolicyError("group_missing", group)
        if not epishu_id:
            raise PolicyError("invalid_epishu", "empty")
        self._remember(state)
        state["assignments"][epishu_id] = group
        self._commit(state, actor or "unknown", "assign", epishu=epishu_id, group=group)
        return state["version"]

    def unassign(self, epishu_id: str, *, actor: str) -> int:
        state = self._load()
        if epishu_id not in state["assignments"]:
            raise PolicyError("not_assigned", epishu_id)
        self._remember(state)
        del state["assignments"][epishu_id]
        self._commit(state, actor or "unknown", "unassign", epishu=epishu_id)
        return state["version"]

    def rollback(self, version: int, *, actor: str) -> int:
        state = self._load()
        snapshots = {int(h["version"]): h["snapshot"] for h in state.get("history", [])}
        if version not in snapshots:
            raise PolicyError("version_missing", str(version))
        snap = snapshots[version]
        self._remember(state)
        state = {"version": state["version"], "groups": snap["groups"],
                 "assignments": snap["assignments"], "history": state.get("history", [])}
        self._commit(state, actor or "unknown", "rollback", target_version=version)
        return state["version"]

    def audit(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        rows = [json.loads(x) for x in self.audit_path.read_text().splitlines() if x.strip()]
        return rows[-limit:]
