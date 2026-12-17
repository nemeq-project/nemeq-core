from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from .resources import Reject, defaults as apply_defaults, validate_object
from .rbac import authorize, scope_for, denies_leader_change, check_self_grant, is_model_kind, check_self_grant_all
from .skills import SkillError, normalize_tool_catalog, validate_skill_registry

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


# ── digest pin (T4.1: enforced in admit) ─────────────────────────────────────

def check_digest_pin(kind: str, spec: dict[str, Any]) -> str | None:
    """Пакеты Zi/Su обязаны содержать digest вида <algo>:<hex>.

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


# ── skills model (G22-R1 #389) ────────────────────────────────────────────────

def check_zi_skills(kind: str, spec: dict[str, Any], tools: object | None) -> str | None:
    """Реестр навыков в манифесте Zi: tools[] существуют, qatum совпадает.

    Навык — только инструкция. Если реестр ссылается на инструменты, а
    каталога инструментов (из Su) нет, admission отвечает отказом: проверку
    нельзя свести к самодекларации.
    """
    if kind != "Zi":
        return None
    manifest = spec.get("manifest")
    if manifest is None:
        return None
    if not isinstance(manifest, dict):
        return "spec.manifest must be an object"
    if "skills" not in manifest:
        return None
    registry = manifest["skills"]
    if not isinstance(registry, list):
        return "skills registry must be a list"
    if not registry:
        return None
    if tools is None:
        return "Zi manifest skills require a tool registry"
    try:
        validate_skill_registry(registry, tools)
    except SkillError as exc:
        return exc.detail
    return None


def check_tool_registry(kind: str, spec: dict[str, Any]) -> str | None:
    """Реестр инструментов Su (name -> qatum) должен быть корректным."""
    if kind != "Su":
        return None
    manifest = spec.get("manifest")
    if manifest is None:
        return None
    if not isinstance(manifest, dict):
        return "spec.manifest must be an object"
    if "tools" not in manifest:
        return None
    try:
        normalize_tool_catalog(manifest["tools"])
    except SkillError as exc:
        return exc.detail
    return None


# ── legacy spec support (T4.1) ───────────────────────────────────────────────

def _coerce_legacy(obj: object) -> dict[str, Any]:
    """Привести тело к виду {name, spec}: legacy и k8s-envelope (metadata.name)."""
    if not isinstance(obj, dict):
        return obj
    if "spec" in obj and "name" in obj:
        return obj
    meta = obj.get("metadata")
    if "spec" in obj and isinstance(meta, dict) and meta.get("name"):
        # nqctl apply --digest отправляет k8s-конверт; без этого admission
        # отвечал 422 «object must have name and spec» и установка пакетов
        # через CLI была невозможна (core#94).
        return {"name": meta["name"], "spec": obj["spec"]}
    if "kind" in obj and "spec" in obj and "name" in obj:
        return {"name": obj["name"], "spec": obj["spec"]}
    return obj


# ── audit helpers (T4.1) ─────────────────────────────────────────────────────

def _extract_epishu(name: str, spec: dict[str, Any], kind: str) -> str:
    if kind == "Epishu":
        return spec.get("_name", spec.get("name", name))
    if kind == "Session":
        return spec.get("epishuRef", "")
    return ""


def _extract_digest(spec: dict[str, Any], kind: str) -> str:
    if kind in ("Zi", "Su"):
        return spec.get("digest", "")
    return ""


def _extract_epoch(resource_version: str | None) -> str:
    """Извлечь epoch из resourceVersion формата 'rev-uid'."""
    if not resource_version:
        return ""
    # resourceVersion имеет вид "5-f53ba485" → epoch = "5"
    if "-" in resource_version:
        resource_version = resource_version.split("-")[0]
    try:
        return str(int(resource_version))
    except (ValueError, TypeError):
        return ""


def _build_audit(kind: str, name: str, verb: str, actor: str,
                 status: int, reason: str, detail: str,
                 spec: dict[str, Any], prev: dict[str, Any] | None,
                 resource_version: str | None = None,
                 *, include_legacy_keys: bool = False) -> dict[str, Any]:
    """Построить audit-хэш (T4.1: actor, epishu, digest, epoch, action, result)."""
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
    if spec is None:
        spec = {}
    return _build_audit(kind, name, verb, actor, status, reason, detail,
                        spec, prev, resource_version, include_legacy_keys=True)


# ── main admit function (T4.1: checks enforced here) ─────────────────────────

def admit(
    kind: str,
    obj: object,
    *,
    verb: str,
    grants: list[dict[str, Any]],
    quotas: list[dict[str, Any]],
    actor: str = "",
    prev: dict[str, Any] | None = None,
    tools: object | None = None,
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

    skill_reason = check_zi_skills(kind, spec, tools)
    if skill_reason:
        return Decision(
            allowed=False, status=422, reason="Invalid", detail=skill_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 422, "Invalid", skill_reason,
                                      spec=spec),
        )

    tool_reason = check_tool_registry(kind, spec)
    if tool_reason:
        return Decision(
            allowed=False, status=422, reason="Invalid", detail=tool_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 422, "Invalid", tool_reason,
                                      spec=spec),
        )

    ro_reason = check_read_only(kind, spec)
    if ro_reason:
        return Decision(
            allowed=False, status=403, reason="Forbidden", detail=ro_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden", ro_reason, spec=spec),
        )

    s = scope_for(kind, name, spec)
    # T4.1: actor обязателен (контракт §11.14).
    if not actor:
        return Decision(
            allowed=False, status=403, reason="Forbidden",
            detail="actor required",
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden", "actor required",
                                      spec=spec),
        )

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

    # T4.1: self-grant ban — package не может grant'ить себя
    # Для пакетов (Zi/Su/Epishu/Session): проверяем grants текущего actor'а
    sg_reason = None
    if kind in ("Zi", "Su", "Epishu", "Session"):
        sg_reason = check_self_grant_all(grants, kind, name, actor)
    # Для Grant kind: проверяем, что subject нового grant не совпадает с subject любого существующего grant
    if kind == "Grant" and not sg_reason:
        new_subject = spec.get("subject")
        if new_subject:
            for g in grants:
                try:
                    if g["spec"].get("subject") == new_subject:
                        sg_reason = f"self-grant denied: {new_subject!r} cannot grant {kind!r}"
                        break
                except (KeyError, TypeError):
                    pass
    if sg_reason:
        return Decision(
            allowed=False, status=403, reason="Forbidden", detail=sg_reason,
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden", sg_reason,
                                      spec=spec),
        )

    # T4.1: model grant ban — Model kind нельзя grant'ить
    if is_model_kind(kind):
        return Decision(
            allowed=False, status=403, reason="Forbidden",
            detail=f"kind {kind!r} not accessible via grant",
            spec={}, audit=deny_audit(kind, name, verb, actor, 403, "Forbidden",
                                      f"model kind denied", spec=spec),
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
        audit=_build_audit(kind, name, verb, actor, 200, "OK", "", spec, prev),
    )
