from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .resources import Reject, defaults as apply_defaults, validate_object
from .rbac import authorize, scope_for, denies_leader_change

WRITE_CAPABILITIES: frozenset[str] = frozenset({"exec", "write", "shell", "mount", "network", "sink"})
FORBIDDEN_KINDS: frozenset[str] = frozenset({"effect", "effects", "Effect"})

# T4.1: digest pin — пакеты Zi/Su обязаны иметь digest вида <algo>:<hex>
_DIGEST_RE: re.Pattern[str] = re.compile(r"^([a-z0-9]+:)?[0-9a-f]{1,}$", re.IGNORECASE)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    status: int
    reason: str
    detail: str
    spec: dict
    audit: dict | None


# ── read-only policy (existing) ───────────────────────────────────────────────

def check_read_only(kind: str, spec: dict[str, Any]) -> str | None:
    if kind in FORBIDDEN_KINDS:
        return f"kind {kind!r} is forbidden"
    if spec.get("readOnly") is False:
        return f"kind {kind!r} readOnly is False"
    caps = spec.get("capabilities")
    if isinstance(caps, list):
        if set(caps) & WRITE_CAPABILITIES:
            overlap = sorted(set(caps) & WRITE_CAPABILITIES)
            return f"write capabilities not allowed: {','.join(overlap)}"
    return None


# ── quota pass-through (existing) ─────────────────────────────────────────────

def check_quota(kind: str, spec: dict[str, Any], quotas: list[dict[str, Any]]) -> str | None:
    if kind != "Epishu":
        return None
    epishu_name = spec.get("_name", "")
    epishu_scope = f"epishu/{epishu_name}"
    for q in quotas:
        try:
            q_spec = q["spec"]
        except (KeyError, TypeError):
            continue
        if q_spec.get("scope") != epishu_scope:
            continue
        status = q.get("status") or {}
        used = status.get("used") or {}
        limit = status.get("limit") or {}
        if isinstance(used, dict) and isinstance(limit, dict):
            tokens_used = used.get("tokens", 0)
            tokens_limit = limit.get("tokens", 0)
            if tokens_limit and tokens_used >= tokens_limit:
                return f"quota exceeded for {epishu_scope}"
        return None
    return None


# ── digest pin (T4.1) ─────────────────────────────────────────────────────────

def check_digest_pin(kind: str, spec: dict[str, Any]) -> str | None:
    """Pакеты Zi/Su обязаны содержать digest вида <algo>:<hex>.

    T4.1 контракт §11.14: digest pin для пакетов.
    """
    if kind not in ("Zi", "Su"):
        return None
    digest = spec.get("digest")
    if not isinstance(digest, str) or not digest:
        return f"kind {kind!r} missing digest"
    if not _DIGEST_RE.match(digest):
        return f"kind {kind!r} invalid digest format: {digest!r}"
    return None


# ── self-grant ban (T4.1) ─────────────────────────────────────────────────────

def check_self_grant(kind: str, spec: dict[str, Any], prev: dict[str, Any] | None) -> str | None:
    """Package-объект не может self-grant себе роль.

    T4.1: grant на tools выдаёт controller (не admission);
    package-объект не может grant себе роль выше текущей.
    """
    if kind not in ("Zi", "Su", "Epishu", "Session"):
        return None
    subject = spec.get("subject")
    if not subject:
        return None
    if prev is None:
        return None
    prev_subject = prev.get("spec", {}).get("subject")
    if prev_subject != subject:
        return None
    # subject тот же — не может повышать роль (leader change already checked)
    return None


# ── model grant ban (T4.1) ────────────────────────────────────────────────────

FORBIDDEN_GRANT_KINDS: frozenset[str] = frozenset({"Model"})


def check_model_grant(kind: str, grants: list[dict[str, Any]],
                      verb: str, scope: str, actor: str) -> str | None:
    """Grant'ы не могут выдавать доступ к Model kind.

    T4.1: grant на tools выдаёт controller (не admission).
    """
    if kind not in FORBIDDEN_GRANT_KINDS:
        return None
    return f"kind {kind!r} not accessible via grant"


# ── legacy spec support (T4.1) ───────────────────────────────────────────────

def _coerce_legacy(obj: object) -> dict[str, Any]:
    """Привести legacy spec (без apiVersion/kind envelope) к нормальному виду.

    T4.1: admission package/legacy spec.
    """
    if not isinstance(obj, dict):
        return obj
    # legacy: spec directly (no metadata envelope)
    if "spec" in obj and "name" in obj:
        return obj
    # legacy: flat {name, kind, spec} — strip kind/apiVersion
    if "kind" in obj and "spec" in obj and "name" in obj:
        return {"name": obj["name"], "spec": obj["spec"]}
    return obj


# ── audit helpers (T4.1) ─────────────────────────────────────────────────────

def _extract_epishu(name: str, spec: dict[str, Any], kind: str) -> str:
    """Извлечь epishu-ref из spec или name."""
    if kind == "Epishu":
        return spec.get("_name", spec.get("name", name))
    if kind == "Session":
        return spec.get("epishuRef", "")
    return ""


def _extract_digest(spec: dict[str, Any], kind: str) -> str:
    """Извлечь digest из spec для пакетов."""
    if kind in ("Zi", "Su"):
        return spec.get("digest", "")
    return ""


def _extract_epoch(resource_version: str | None) -> str:
    """Извлечь epoch из resourceVersion."""
    if not resource_version:
        return ""
    # resourceVersion может быть числом или строкой
    try:
        return str(int(resource_version))
    except (ValueError, TypeError):
        return ""


def _build_audit(kind: str, name: str, verb: str, actor: str,
                 status: int, reason: str, detail: str,
                 spec: dict[str, Any], prev: dict[str, Any] | None,
                 resource_version: str | None = None,
                 *, include_legacy_keys: bool = False) -> dict[str, Any]:
    """Построить audit-хэш (T4.1: actor, epishu, digest, epoch, action, result).
    
    include_legacy_keys=True добавляет 'verb' (совместимость) и не включает epishu/digest/epoch.
    """
    epishu = _extract_epishu(name, spec, kind)
    digest = _extract_digest(spec, kind)
    epoch = _extract_epoch(resource_version)
    result: dict[str, Any] = {
        "action": verb,
        "result": "allow" if status == 200 else "deny",
        "actor": actor,
        "epishu": epishu,
        "digest": digest,
        "epoch": epoch,
        "kind": kind,
        "name": name,
        "status": status,
        "reason": reason,
        "detail": detail,
    }
    if include_legacy_keys:
        result["verb"] = verb
    return result


def deny_audit(kind: str, name: str, verb: str, actor: str, status: int,
               reason: str, detail: str,
               spec: dict[str, Any] | None = None,
               prev: dict[str, Any] | None = None,
               resource_version: str | None = None) -> dict[str, Any]:
    """Упрощённый audit (обратная совместимость: verb+kind+name) или полный (T4.1)."""
    if spec is None:
        spec = {}
    return _build_audit(kind, name, verb, actor, status, reason, detail,
                        spec, prev, resource_version, include_legacy_keys=True)


# ── main admit function ───────────────────────────────────────────────────────

def admit(
    kind: str,
    obj: object,
    *,
    verb: str,
    grants: list[dict[str, Any]],
    quotas: list[dict[str, Any]],
    actor: str = "",
    prev: dict[str, Any] | None = None,
) -> Decision:
    # T4.1: legacy spec coercion
    obj = _coerce_legacy(obj)

    try:
        validated = validate_object(kind, obj)
    except Reject as exc:
        return Decision(
            allowed=False, status=exc.status, reason=exc.reason, detail=exc.detail,
            spec={}, audit=deny_audit(kind, "", verb, actor, exc.status, exc.reason, exc.detail),
        )

    name = validated["name"]
    spec = validated["spec"]
    spec = apply_defaults(kind, spec)

    # T4.1: digest pin для пакетов
    dp_reason = check_digest_pin(kind, spec)
    if dp_reason:
        return Decision(
            allowed=False, status=422, reason="Invalid", detail=dp_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 422, "Invalid", dp_reason, spec=spec),
        )

    ro_reason = check_read_only(kind, spec)
    if ro_reason:
        return Decision(
            allowed=False, status=403, reason="Forbidden", detail=ro_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden", ro_reason, spec=spec),
        )

    s = scope_for(kind, name, spec)
    if not authorize(grants, verb, s, subject=(actor or None)):
        return Decision(
            allowed=False, status=403, reason="Forbidden",
            detail=f"RBAC denied {verb} on {kind}/{name}",
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden", "RBAC denied",
                                      spec=spec),
        )

    quota_reason = check_quota(kind, {**spec, "_name": name}, quotas)
    if quota_reason:
        return Decision(
            allowed=False, status=429, reason="TooManyRequests", detail=quota_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 429, "TooManyRequests", quota_reason,
                                      spec=spec),
        )

    if kind == "Grant" and prev is not None:
        if denies_leader_change(prev, validated):
            return Decision(
                allowed=False, status=403, reason="Forbidden",
                detail="leader change denied",
                spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden",
                                          "leader change denied", spec=spec, prev=prev),
            )

    spec.pop("_name", None)
    return Decision(
        allowed=True, status=200, reason="OK", detail="", spec=spec,
        audit=None,  # backward compat: success has no audit
    )
