from __future__ import annotations

import os
import time
from collections.abc import Callable
from contextlib import nullcontext
from pathlib import Path
from typing import Any

from .errors import Problem

# Акторы-контроллеры: им разрешено писать status.phase/packageDigest
# (store-unify: massaru serve --api-url). Список — env, дефолт massaru.
CONTROLLER_ACTORS = {
    a.strip() for a in os.environ.get("NEMEQ_CONTROLLER_ACTORS", "massaru").split(",")
    if a.strip()
}
from .resources import RESOURCES, STATUS_SUBRESOURCE, key_for, Reject
from .envelope import to_envelope, from_envelope, to_list, status_envelope
from .admission import admit
from .rbac import scope_for
from .skills import SkillError, normalize_tool_catalog
from .authz import (
    STATUS_VERB,
    allows_collection,
    audit_target,
    require_actor,
    visible,
    audit_lifecycle,
)
from .pagination import page_list
from .watchpage import page_events
from .kalam import SessionLimitError, SessionLimitStore
from massaru.staging import ACTIVE_PHASES, STOPPED_PHASES, staged_package_present, staging_lock
from .leases import LeaseConfigError, LeaseController


def _resource_version(body: dict) -> str | None:
    """Извлечь resourceVersion из тела запроса."""
    meta = body.get("metadata", {}) if isinstance(body, dict) else {}
    rv = meta.get("resourceVersion") if isinstance(meta, dict) else None
    return rv if isinstance(rv, str) and rv else None


class ConflictError(Exception):
    """T4.1: duplicate key — store возвращает 409."""
    def __init__(self, message: str = ""):
        self.message = message
        super().__init__(message)


class Api:
    def __init__(
        self,
        store: Any,
        grants_provider: Any,
        staging_root: str | Path | None = None,
        lease_root: str | Path | None = None,
        session_limits: SessionLimitStore | None = None,
        tools_provider: Any = None,
        hisabu_db: str | Path | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.store = store
        self.grants_provider = grants_provider
        self.staging_root = Path(staging_root) if staging_root else None
        self.lease_root = Path(lease_root) if lease_root else self.staging_root
        self.session_limits = session_limits
        self.tools_provider = tools_provider
        self.hisabu_db = Path(hisabu_db) if hisabu_db else None
        self._clock = clock or time.time
        self._lease_ctl: LeaseController | None = None
        self._deny_seq: int = 0

    def _lease_controller(self) -> LeaseController:
        if self.lease_root is None:
            raise Problem(503, "LeaseUnavailable", "lease storage is not configured")
        if self._lease_ctl is None:
            try:
                self._lease_ctl = LeaseController(self.store, self.lease_root)
            except LeaseConfigError as exc:
                raise Problem(503, "LeaseUnavailable", str(exc)) from exc
        return self._lease_ctl

    def _staging_guard(self):
        """Server-side lock shared with ``nqctl staging remove/gc``.

        Epishu link creation/update/delete is the operation that makes a
        package referenced.  It must hold the same filesystem lock as the
        staging snapshot + deletion; a CLI-only lock cannot close that race.
        """
        if self.staging_root is None:
            return nullcontext()
        return staging_lock(self.staging_root)

    @staticmethod
    def _check_reinstall(old: dict[str, Any], new_spec: dict[str, Any]) -> tuple[int, str, str] | None:
        """Server-side install policy for a digest change on an Epishu."""
        old_spec = old.get("spec") or {}
        old_pkg = bool(old_spec.get("packageRef")) and bool(old_spec.get("packageDigest"))
        new_pkg = bool(new_spec.get("packageRef")) and bool(new_spec.get("packageDigest"))
        old_rev = old_spec.get("packageRevision", 1)
        new_rev = new_spec.get("packageRevision", 1)
        if not isinstance(old_rev, int) or isinstance(old_rev, bool):
            old_rev = 1
        if not isinstance(new_rev, int) or isinstance(new_rev, bool):
            return 422, "Invalid", "packageRevision must be int"
        if old_pkg != new_pkg:
            return 422, "SpecTypeChange", (
                "legacy zi/su and package-backed Epishu are not interchangeable "
                "via update; delete/recreate"
            )
        if not old_pkg and not new_pkg:
            if new_rev != old_rev:
                return 422, "RevisionChangeWithoutPackage", (
                    "packageRevision cannot change without a package change"
                )
            return None
        old_digest = old_spec.get("packageDigest")
        new_digest = new_spec.get("packageDigest")
        if old_digest == new_digest:
            if new_rev != old_rev:
                return 422, "RevisionChangeWithoutPackage", (
                    "packageRevision cannot change without a package change"
                )
            return None
        phase = (old.get("status") or {}).get("phase")
        if phase in ACTIVE_PHASES:
            return 409, "ReinstallRequiresStop", (
                f"cannot change package on {phase} Epishu"
            )
        if phase not in STOPPED_PHASES:
            return 409, "StateUnknown", f"cannot safely reinstall in phase {phase!r}"
        if new_rev != old_rev + 1:
            return 422, "PackageRevisionMustIncrease", (
                f"packageRevision must be exactly {old_rev + 1}"
            )
        return None

    def _require_staged(self, spec: dict[str, Any]) -> None:
        """Inside the staging lock: the referenced digest must still exist.

        GC/remove cannot delete it until we release the lock; after our
        store.put() the reference protects it from the next GC snapshot.
        """
        if self.staging_root is None:
            return
        digest = spec.get("packageDigest") or spec.get("package_digest")
        if not digest:
            if os.environ.get("NEMEQ_STAGING_REQUIRE_DIGEST") == "1":
                raise Problem(
                    409, "PackageNotStaged",
                    "Epishu has no packageDigest; staging cannot be verified",
                )
            return
        if not staged_package_present(self.staging_root, str(digest)):
            raise Problem(
                409, "PackageNotStaged",
                f"package digest {digest!r} is not staged",
            )

    def _get_kind(self, plural: str) -> str:
        if plural not in RESOURCES:
            raise Problem(404, "NotFound", f"unknown resource {plural!r}")
        return RESOURCES[plural]

    def current_rev(self) -> int:
        """Current journal head revision (informational; no TTL cursor in v1)."""
        state = getattr(self.store, "_rev", 0)
        return int(state) if isinstance(state, int) else 0

    def _grants(self) -> list[dict[str, Any]]:
        try:
            return self.grants_provider()
        except (TypeError, KeyError):
            return []

    def _tools(self) -> dict[str, str] | None:
        """Каталог инструментов (name -> qatum) для admission навыков.

        Источник — манифесты Su в store: `spec.manifest.tools`.  Явный
        провайдер (например, runtime/установщик) имеет приоритет.  Любой
        битый реестр — None (fail-closed), а не «пустой инструмент».
        """
        if self.tools_provider is not None:
            try:
                return self.tools_provider()
            except (TypeError, KeyError):
                return None
        try:
            items, _ = self.store.list("sus/")
        except (AttributeError, TypeError, KeyError):
            return None
        catalog: dict[str, str] = {}
        for item in items:
            if not isinstance(item, dict):
                continue
            spec = item.get("spec")
            manifest = spec.get("manifest") if isinstance(spec, dict) else None
            if not isinstance(manifest, dict) or "tools" not in manifest:
                continue
            try:
                catalog.update(normalize_tool_catalog(manifest["tools"]))
            except SkillError:
                return None
        return catalog

    def read_model(self, actor: str = "") -> dict:
        """Admin-only read-model: apiserver quotas + Hisabu usage (read-only)."""
        actor = require_actor(actor)
        from .readmodel import build_admin_read_model, is_global_admin
        if not is_global_admin(self._grants(), actor):
            raise Problem(403, "Forbidden", "admin role required")
        items = self.store.list("quotas/")[0]
        return build_admin_read_model(
            items, hisabu_db=self.hisabu_db, now=float(self._clock()),
        )

    def get(self, plural: str, name: str, actor: str = "") -> dict:
        """Прочитать объект с проверкой scope."""
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        stored = self.store.get(key_for(plural, name))
        if stored is None:
            raise Problem(404, "NotFound", f"{kind}/{name} not found")
        grants = self._grants()
        if not visible(grants, "get", kind, name, stored.get("spec", {}), actor):
            target = audit_target(grants, kind, name, stored.get("spec") or {}, actor)
            self.audit_deny(plural, target, "get", actor, 403, "Forbidden",
                            "not visible", redacted=not target)
            raise Problem(403, "Forbidden", f"{kind}/{name} not visible")
        return to_envelope(kind, stored)

    def list(self, plural: str, limit: int | None = None,
             continue_token: str | None = None, actor: str = "") -> dict:
        """Список с verb-gate и scope-фильтрацией ДО пагинации."""
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        grants = self._grants()
        if not allows_collection(grants, "list", actor):
            self.audit_deny(plural, "", "list", actor, 403, "Forbidden",
                            "list not granted", redacted=True)
            raise Problem(403, "Forbidden", "list not granted")
        items, _ = self.store.list(f"{plural}/")
        page, next_token = page_list(grants, kind, items, actor, limit, continue_token)
        return to_list(kind, page, next_token=next_token)

    def create(self, plural: str, body: dict, actor: str = "",
               kalam: str = "") -> dict:
        """Создать объект через admission."""
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        validated = from_envelope(kind, body)
        name = validated["name"]
        decision = admit(kind, body, verb="create", grants=self._grants(),
                         quotas=[], actor=actor, tools=self._tools())
        if not decision.allowed:
            self.audit_deny(plural, name, "create", actor, decision.status,
                            decision.reason, decision.detail)
            raise Problem(decision.status, decision.reason, decision.detail)
        if kind == "Lease":
            required = ("actor", "subject_key", "epishu", "session_id", "epoch",
                        "runtime_generation", "package_revision")
            missing = [f for f in required if f not in decision.spec]
            if missing:
                raise Problem(400, "Invalid",
                              f"lease spec missing: {', '.join(missing)}")
            try:
                record = self._lease_controller().issue(name, decision.spec)
            except LeaseConfigError as exc:
                raise Problem(503, "LeaseUnavailable", str(exc)) from exc
            except (KeyError, TypeError, ValueError) as exc:
                raise Problem(400, "Invalid", f"invalid lease spec: {exc}") from exc
            stored = self.store.put(key_for(plural, name), record, expected_rev=0)
            self._store_audit_lifecycle(plural, name, "create", actor, decision.spec)
            return to_envelope(kind, stored)
        if kind == "Epishu":
            if decision.spec.get("packageRevision", 1) != 1:
                raise Problem(
                    422, "PackageRevisionMustStartAtOne",
                    "packageRevision must be 1 on create",
                )
            if validated.get("status"):
                raise Problem(
                    422, "ProtectedStatusField",
                    "Epishu status is controller-owned and cannot be set on create",
                )
        if kind == "Session":
            # W2-1: лимит пары (kalam, epishu) — отказ ДО записи (без частичного
            # эффекта); счётчики независимы на каждую пару.
            self._session_limit_acquire(kalam, decision.spec)
        guard = self._staging_guard() if kind == "Epishu" else nullcontext()
        with guard:
            if kind == "Epishu":
                self._require_staged(decision.spec)
            try:
                stored = self.store.put(key_for(plural, name),
                                        {"name": name, "spec": decision.spec,
                                         "status": {}},
                                        expected_rev=0)
            except Exception as exc:  # noqa: BLE001 - классифицируем ниже
                if kind == "Session":
                    self._session_limit_release(kalam, decision.spec)
                # T4.1: дубликат → 409 Conflict
                cls_name = type(exc).__name__
                if cls_name in ("ConflictError", "StoreBusy"):
                    raise Problem(409, "Conflict",
                                  f"{kind}/{name} already exists") from exc
                raise
        # T4.1: enriched lifecycle audit на успешный create
        self._store_audit_lifecycle(plural, name, "create", actor, decision.spec,
                                    stored.get("resourceVersion"))
        return to_envelope(kind, stored)

    def update(self, plural: str, name: str, body: dict, actor: str = "") -> dict:
        """Обновить spec объекта с CAS и RBAC."""
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        old = self.store.get(key_for(plural, name))
        if old is None:
            raise Problem(404, "NotFound", f"{kind}/{name} not found")
        if not visible(self._grants(), "update", kind, name, old.get("spec", {}), actor):
            self.audit_deny(plural, name, "update", actor, 403, "Forbidden",
                            "not visible", redacted=True)
            raise Problem(403, "Forbidden", f"{kind}/{name} not visible")
        decision = admit(kind, body, verb="update", grants=self._grants(),
                         quotas=[], actor=actor, prev=old, tools=self._tools())
        if not decision.allowed:
            self.audit_deny(plural, name, "update", actor, decision.status,
                            decision.reason, decision.detail)
            raise Problem(decision.status, decision.reason, decision.detail)
        rv = _resource_version(body)
        if kind == "Epishu" and not rv:
            raise Problem(
                422, "ResourceVersionRequired",
                "Epishu update requires metadata.resourceVersion (CAS)",
            )
        guard = self._staging_guard() if kind == "Epishu" else nullcontext()
        with guard:
            if kind == "Epishu":
                current = self.store.get(key_for(plural, name))
                if current is None:
                    raise Problem(404, "NotFound", f"{kind}/{name} not found")
                policy = self._check_reinstall(current, decision.spec)
                if policy is not None:
                    status, reason, detail = policy
                    raise Problem(status, reason, detail)
                self._require_staged(decision.spec)
                old_status = current.get("status") or {}
            else:
                old_status = old.get("status") or {}
            try:
                stored = self.store.put(key_for(plural, name),
                                        {"name": name, "spec": decision.spec,
                                         "status": old_status},
                                        expected_rev=rv)
            except Exception as exc:  # noqa: BLE001 - классифицируем ниже
                cls_name = type(exc).__name__
                if cls_name in ("ConflictError", "StoreBusy"):
                    raise Problem(409, "Conflict",
                                  f"{kind}/{name} concurrent update") from exc
                raise
        # T4.1: enriched lifecycle audit на успешный update
        self._store_audit_lifecycle(plural, name, "update", actor, decision.spec,
                                    stored.get("resourceVersion"))
        return to_envelope(kind, stored)

    def replace_status(self, plural: str, name: str, body: dict, actor: str = "") -> dict:
        """Обновить только status; требует отдельный verb status."""
        if plural not in STATUS_SUBRESOURCE:
            raise Problem(404, "NotFound", f"{plural} has no /status")
        actor = require_actor(actor)
        kind = RESOURCES[plural]
        key = key_for(plural, name)
        old = self.store.get(key)
        if old is None:
            raise Problem(404, "NotFound", f"{kind}/{name} not found")
        if not visible(self._grants(), STATUS_VERB, kind, name, old.get("spec", {}), actor):
            self.audit_deny(plural, name, STATUS_VERB, actor, 403, "Forbidden",
                            "not visible", redacted=True)
            raise Problem(403, "Forbidden", "status not visible")
        new_status = body.get("status", {})
        if not isinstance(new_status, dict):
            raise Problem(422, "Invalid", "status must be an object")
        if (kind == "Epishu" and ("packageDigest" in new_status or "phase" in new_status)
                and actor not in CONTROLLER_ACTORS):
            raise Problem(
                422, "ProtectedStatusField",
                "status.phase/packageDigest are controller-owned; "
                "phase changes must go through the controller, not status API",
            )
        guard = self._staging_guard() if kind == "Epishu" else nullcontext()
        with guard:
            stored = self.store.put(key, {"name": name, "spec": old.get("spec") or {},
                                           "status": new_status},
                                    expected_rev=_resource_version(body))
        return status_envelope(kind, stored)

    def delete(self, plural: str, name: str, expected_rv: str | None = None,
               actor: str = "", kalam: str = "") -> dict:
        """Удалить объект; идемпотентно, но только для видимого scope."""
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        old = self.store.get(key_for(plural, name))
        spec = old.get("spec", {}) if old else {}
        if not visible(self._grants(), "delete", kind, name, spec, actor):
            self.audit_deny(plural, name, "delete", actor, 403, "Forbidden",
                            "not visible", redacted=True)
            raise Problem(403, "Forbidden", f"{kind}/{name} not visible")
        if kind == "Lease":
            if old is None:
                raise Problem(404, "NotFound", f"{kind}/{name} not found")
            record = self._lease_controller().revoke(name, "sleep")
            record["status"]["resourceVersion"] = (old or {}).get("resourceVersion", "1")
            stored = self.store.put(key_for(plural, name), record,
                                    expected_rev=(old or {}).get("resourceVersion"))
            self._store_audit_lifecycle(plural, name, "delete", actor, spec)
            return to_envelope(kind, stored)
        guard = self._staging_guard() if kind == "Epishu" else nullcontext()
        with guard:
            self.store.delete(key_for(plural, name), expected_rev=expected_rv, actor=actor)
        if kind == "Session" and old is not None:
            # W2-1: удаление освобождает место в паре (kalam, epishu).
            self._session_limit_release(kalam, old.get("spec") or {})
        # T4.1: enriched lifecycle audit на успешный delete
        rv = old.get("resourceVersion") if old else None
        self._store_audit_lifecycle(plural, name, "delete", actor, spec, rv)
        return {"status": "deleted"}

    def watch(self, plural: str, from_rev: int, limit: int = 100,
              actor: str = "") -> list[dict]:
        return self.watch_page(plural, from_rev, limit, actor)["items"]

    def watch_page(self, plural: str, from_rev: int, limit: int = 100,
                   actor: str = "") -> dict:
        actor = require_actor(actor)
        kind = self._get_kind(plural)
        grants = self._grants()
        if not allows_collection(grants, "watch", actor):
            self.audit_deny(plural, "", "watch", actor, 403, "Forbidden", "watch not granted", redacted=True)
            raise Problem(403, "Forbidden", "watch not granted")
        # Full ordered stream: page_events filters plural/scope and moves nextRev
        # across every inspected event, including other resources.
        events = list(self.store.watch(from_rev, timeout=0.05))
        return page_events(
            kind, plural, events,
            from_rev=from_rev, limit=limit, grants=grants, actor=actor,
        )

    def _session_limit_acquire(self, kalam: str, spec: dict) -> None:
        """429 SessionLimit при превышении; без Side-эффектов при успехе."""
        if self.session_limits is None or not kalam:
            return
        epishu = str(spec.get("epishuRef") or "")
        try:
            self.session_limits.acquire(kalam, epishu)
        except SessionLimitError as exc:
            raise Problem(429, "SessionLimit", str(exc)) from exc

    def _session_limit_release(self, kalam: str, spec: dict) -> None:
        if self.session_limits is None or not kalam:
            return
        self.session_limits.release(kalam, str(spec.get("epishuRef") or ""))

    def audit_deny(self, plural: str, name: str, verb: str, actor: str,
                   status: int, reason: str, detail: str, redacted: bool = False) -> None:
        key = f"audits/deny-{self._deny_seq}"
        self._deny_seq += 1
        kind_name = "" if redacted else name
        payload = {"auditDeny": {"verb": verb, "kind": RESOURCES.get(plural, plural),
                                  "name": kind_name, "actor": actor,
                                  "status": status, "reason": reason, "detail": detail}}
        self.store.put(key, payload)

    # T4.1: enriched lifecycle audit (store helper)
    def _store_audit_lifecycle(self, plural: str, name: str, verb: str, actor: str,
                               spec: dict[str, Any],
                               resource_version: str | None = None) -> None:
        kind = RESOURCES.get(plural, plural)
        audit_entry = audit_lifecycle(kind, name, verb, actor, 200, "OK", "",
                                       spec, resource_version)
        key = f"audits/lc-{self._deny_seq}"
        self._deny_seq += 1
        self.store.put(key, {"lifecycle": audit_entry})
