"""Admin surface for Subur Babu (G16-R6, ADR v1.4) — CLI + JSON API, no UI.

Only actors with the owner/admin role may mutate policy or toggle the kill
switch; the role list comes from a JSON file (no identity is hard-coded).
Every mutating call (and every denied call) appends an audit row.  The kill
switch is delegated to :class:`egress.killswitch.KillSwitch`: enabling it
blocks new requests immediately and cancels in-flight fetches.
"""

from __future__ import annotations

import argparse
import json
import os
import pwd
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from egress.admin_uds import uds_call
from egress.killswitch import KillSwitch, KillSwitchError
from egress.policy import PolicyError, PolicyStore

ADMIN_ROLES = frozenset({"owner", "admin"})


class AdminError(Exception):
    def __init__(self, code: str, http_status: int = 400, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.http_status = http_status
        self.detail = detail

    def __str__(self) -> str:
        return self.detail or self.code


def _now() -> float:
    return time.time()


class RoleRegistry:
    """Roles read from a JSON file: {"admins": [...], "roles": {"id": "owner"|...}}."""

    def __init__(self, path: str | Path) -> None:
        self.path = Path(path)

    def _load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def role(self, actor: str | None) -> str | None:
        if not actor:
            return None
        data = self._load()
        roles = data.get("roles")
        if isinstance(roles, dict):
            value = roles.get(actor)
            if isinstance(value, str):
                return value
        admins = data.get("admins")
        if isinstance(admins, list) and actor in admins:
            return "admin"
        return None

    def is_admin(self, actor: str | None) -> bool:
        return self.role(actor) in ADMIN_ROLES


class AdminService:
    """Admin operations over PolicyStore + KillSwitch (roles are never bypassed)."""

    def __init__(self, policy: PolicyStore, kill_switch: KillSwitch, roles: RoleRegistry,
                 *, fetcher: Any | None = None, audit_path: str | Path | None = None,
                 clock: Callable[[], float] = _now) -> None:
        self.policy = policy
        self.kill_switch = kill_switch
        self.roles = roles
        self.fetcher = fetcher
        self.audit_path = (
            Path(audit_path) if audit_path else policy.path.with_name("admin-audit.jsonl")
        )
        self.clock = clock
        self._lock = threading.Lock()

    # ---------- audit ----------
    def _record(self, actor: str, action: str, result: str, detail: str = "",
                **fields: Any) -> None:
        row = {"ts": self.clock(), "actor": actor or "unknown", "action": action,
               "result": result, **fields}
        if detail:
            row["detail"] = detail[:200]
        with self._lock:
            try:
                self.audit_path.parent.mkdir(parents=True, exist_ok=True)
                with self.audit_path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            except OSError as exc:
                raise AdminError("audit_failed", 503, str(exc)) from exc

    def _require_admin(self, actor: str, action: str) -> str:
        role = self.roles.role(actor)
        if role not in ADMIN_ROLES:
            self._record(actor, action, "deny", "admin role required")
            raise AdminError("forbidden", 403, "admin role required")
        return role

    def admin_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        if not self.audit_path.exists():
            return []
        rows = [
            json.loads(x)
            for x in self.audit_path.read_text(encoding="utf-8").splitlines()
            if x.strip()
        ]
        return rows[-limit:]

    # ---------- reads ----------
    def status(self, actor: str) -> dict[str, Any]:
        role = self._require_admin(actor, "status")
        view = self.policy.export_view()
        result = {
            "actor": actor, "role": role, "policy_version": view["version"],
            "groups": sorted(view["groups"]), "assignments": view["assignments"],
            "kill_switch": self.kill_switch.state(),
        }
        self._record(actor, "status", "ok")
        return result

    def show_policy(self, actor: str) -> dict[str, Any]:
        self._require_admin(actor, "policy.show")
        view = self.policy.export_view()
        result = {"version": view["version"], "groups": view["groups"],
                  "assignments": view["assignments"],
                  "kill_switch": self.kill_switch.is_enabled()}
        self._record(actor, "policy.show", "ok", version=view["version"])
        return result

    def group_show(self, actor: str, name: str) -> dict[str, Any] | None:
        self._require_admin(actor, "group.show")
        result = self.policy.group(name)
        self._record(actor, "group.show", "ok", group=name)
        return result

    def list_audit(self, actor: str, limit: int = 100) -> list[dict[str, Any]]:
        self._require_admin(actor, "audit.list")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise AdminError("invalid_limit", 400, "limit must be positive int")
        rows: list[dict[str, Any]] = []
        rows.extend(self.policy.audit(limit * 2))
        rows.extend(self.kill_switch.audit(limit * 2))
        rows.extend(self.admin_audit(limit * 2))
        rows.sort(key=lambda r: float(r.get("ts", 0)))
        result = rows[-limit:]
        self._record(actor, "audit.list", "ok", limit=limit)
        return result

    # ---------- policy mutations ----------
    def put_group(self, actor: str, name: str, group: dict[str, Any]) -> dict[str, Any]:
        self._require_admin(actor, "group.put")
        version = self.policy.put_group(name, group, actor=actor)
        self._record(actor, "group.put", "ok", group=name, version=version)
        return {"version": version, "group": name}

    def assign(self, actor: str, epishu_id: str, group: str) -> dict[str, Any]:
        self._require_admin(actor, "assign")
        version = self.policy.assign(epishu_id, group, actor=actor)
        self._record(actor, "assign", "ok", epishu=epishu_id, group=group, version=version)
        return {"version": version, "epishu_id": epishu_id, "group": group}

    def unassign(self, actor: str, epishu_id: str) -> dict[str, Any]:
        self._require_admin(actor, "unassign")
        version = self.policy.unassign(epishu_id, actor=actor)
        self._record(actor, "unassign", "ok", epishu=epishu_id, version=version)
        return {"version": version, "epishu_id": epishu_id}

    # ---------- kill switch ----------
    def kill_switch_on(self, actor: str, reason: str = "") -> dict[str, Any]:
        self._require_admin(actor, "kill_switch.on")
        version = self.kill_switch.enable(actor, reason)
        cancelled = 0
        cancel = getattr(self.fetcher, "cancel_active", None)
        if callable(cancel):
            cancelled = int(cancel() or 0)
        self._record(actor, "kill_switch.on", "ok", version=version,
                     reason=reason[:200], cancelled=cancelled)
        return {"enabled": True, "version": version, "cancelled": cancelled}

    def kill_switch_off(self, actor: str, reason: str = "") -> dict[str, Any]:
        self._require_admin(actor, "kill_switch.off")
        version = self.kill_switch.disable(actor, reason)
        self._record(actor, "kill_switch.off", "ok", version=version,
                     reason=reason[:200])
        return {"enabled": False, "version": version}


class AdminAPI:
    """JSON-facing API: call(actor, action, **params) -> {"ok": bool, ...}."""

    def __init__(self, service: AdminService) -> None:
        self.service = service
        self._actions: dict[str, Callable[..., Any]] = {
            "status": service.status,
            "policy.show": service.show_policy,
            "group.show": service.group_show,
            "group.put": service.put_group,
            "assign": service.assign,
            "unassign": service.unassign,
            "audit.list": service.list_audit,
            "kill_switch.on": service.kill_switch_on,
            "kill_switch.off": service.kill_switch_off,
        }

    def _safe_record(self, actor: str, action: str, result: str, detail: str = "") -> None:
        try:
            self.service._record(actor, action, result, detail)
        except AdminError:
            pass

    def call(self, actor: str, action: str, **params: Any) -> dict[str, Any]:
        fn = self._actions.get(action)
        if fn is None:
            self._safe_record(actor, action, "error", "unknown_action")
            return {"ok": False, "code": "unknown_action", "http_status": 404,
                    "message": action}
        try:
            result = fn(actor, **params)
            return {"ok": True, "result": result}
        except AdminError as exc:
            if exc.code != "forbidden":
                self._safe_record(actor, action, "error", exc.code)
            return {"ok": False, "code": exc.code, "http_status": exc.http_status,
                    "message": str(exc)}
        except PolicyError as exc:
            self._safe_record(actor, action, "error", exc.code)
            status = 400
            if exc.code in ("group_missing", "not_assigned", "version_missing"):
                status = 404
            return {"ok": False, "code": exc.code, "http_status": status,
                    "message": str(exc)}
        except KillSwitchError as exc:
            self._safe_record(actor, action, "error", exc.code)
            return {"ok": False, "code": exc.code, "http_status": 503,
                    "message": str(exc)}
        except TypeError as exc:
            self._safe_record(actor, action, "error", "bad_params")
            return {"ok": False, "code": "bad_params", "http_status": 400,
                    "message": str(exc)}


# ---------- CLI ----------
def os_actor() -> str:
    """Trusted OS identity for the CLI process (never taken from user input)."""
    try:
        return pwd.getpwuid(os.getuid()).pw_name
    except (KeyError, OSError):  # pragma: no cover - экзотическое окружение
        raise AdminError("no_os_identity", 503, "cannot resolve process user")


def _build_service(args: argparse.Namespace) -> AdminService:
    policy_path = args.policy or os.environ.get("NEMEQ_EGRESS_POLICY", "")
    roles_path = args.roles or os.environ.get("NEMEQ_EGRESS_ROLES", "")
    ks_path = args.kill_switch or os.environ.get("NEMEQ_EGRESS_KILLSWITCH", "")
    if not policy_path:
        raise AdminError("no_policy_path", 400,
                         "--policy or NEMEQ_EGRESS_POLICY required")
    if not roles_path:
        raise AdminError("no_roles_path", 400,
                         "--roles or NEMEQ_EGRESS_ROLES required")
    policy = PolicyStore(policy_path)
    kill_switch = KillSwitch(ks_path or (Path(policy_path).parent / "kill_switch.json"))
    return AdminService(policy, kill_switch, RoleRegistry(roles_path))


def _load_group(args: argparse.Namespace) -> dict[str, Any]:
    raw: str | None = args.json
    if args.file:
        raw = Path(args.file).read_text(encoding="utf-8")
    if raw is None:
        raise AdminError("bad_group", 400, "--json or --file required")
    try:
        data = json.loads(raw)
    except ValueError as exc:
        raise AdminError("bad_group", 400, str(exc)) from exc
    if not isinstance(data, dict):
        raise AdminError("bad_group", 400, "group must be a JSON object")
    return data


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="egress.admin",
                                     description="Subur Babu admin CLI (G16-R6)")
    parser.add_argument("--policy", default=None, help="path to policy.json")
    parser.add_argument("--roles", default=None, help="path to roles JSON")
    parser.add_argument("--kill-switch", dest="kill_switch", default=None,
                        help="path to kill_switch.json")
    parser.add_argument("--sock", default=os.environ.get("NEMEQ_ADMIN_SOCK", ""),
                        help="admin UDS socket; actor from SO_PEERCRED")
    # Идентичность CLI берётся из ОС (passwd по uid процесса); --actor нет.
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status")
    sub.add_parser("policy")

    p_group = sub.add_parser("group")
    g_sub = p_group.add_subparsers(dest="group_cmd", required=True)
    g_put = g_sub.add_parser("put")
    g_put.add_argument("name")
    g_put.add_argument("--json", default=None)
    g_put.add_argument("--file", default=None)
    g_show = g_sub.add_parser("show")
    g_show.add_argument("name")

    p_assign = sub.add_parser("assign")
    p_assign.add_argument("epishu_id")
    p_assign.add_argument("group")

    p_unassign = sub.add_parser("unassign")
    p_unassign.add_argument("epishu_id")

    p_audit = sub.add_parser("audit")
    a_sub = p_audit.add_subparsers(dest="audit_cmd", required=True)
    a_list = a_sub.add_parser("list")
    a_list.add_argument("--limit", type=int, default=100)

    p_ks = sub.add_parser("kill-switch")
    p_ks.add_argument("state", choices=["on", "off"])
    p_ks.add_argument("--reason", default="")

    return parser


def _action_args(args: argparse.Namespace) -> tuple[str, dict[str, Any]]:
    if args.cmd == "status":
        return "status", {}
    if args.cmd == "policy":
        return "policy.show", {}
    if args.cmd == "group":
        if args.group_cmd == "put":
            return "group.put", {"name": args.name, "group": _load_group(args)}
        return "group.show", {"name": args.name}
    if args.cmd == "assign":
        return "assign", {"epishu_id": args.epishu_id, "group": args.group}
    if args.cmd == "unassign":
        return "unassign", {"epishu_id": args.epishu_id}
    if args.cmd == "audit":
        return "audit.list", {"limit": args.limit}
    if args.cmd == "kill-switch":
        if args.state == "on":
            return "kill_switch.on", {"reason": args.reason}
        return "kill_switch.off", {"reason": args.reason}
    raise AdminError("unknown_action", 400, args.cmd)


def _dispatch(args: argparse.Namespace, api: AdminAPI | None) -> dict[str, Any]:
    action, params = _action_args(args)
    if getattr(args, "sock", ""):
        return uds_call(args.sock, action, params)
    if api is None:  # pragma: no cover - защита от неверной сборки
        raise AdminError("no_api", 500, "api is not configured")
    return api.call(args.actor, action, **params)


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        args.actor = os_actor()
        if getattr(args, "sock", ""):
            out = _dispatch(args, None)
        else:
            service = _build_service(args)
            out = _dispatch(args, AdminAPI(service))
    except AdminError as exc:
        out = {"ok": False, "code": exc.code, "http_status": exc.http_status,
               "message": str(exc)}
    print(json.dumps(out, ensure_ascii=False, sort_keys=True))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
