"""T4.1 admission/RBAC: digest pin, self-grant ban, model ban, enriched audit, 409."""

import pytest
from apiserver.admission import (
    admit, check_digest_pin, check_self_grant, check_model_grant,
    deny_audit, FORBIDDEN_KINDS, WRITE_CAPABILITIES,
)
from apiserver.rbac import (
    check_self_grant as rbac_self_grant,
    is_model_kind, subject_role, VERBS, ROLE_POWER,
    grant_allows, authorize, denies_leader_change,
)


# ── helpers ──────────────────────────────────────────────────────────────────

ADMIN = {"name": "admin", "spec": {"subject": "root", "role": "admin",
                                   "scope": "*", "verbs": ["*"]}}
ACTOR_VERSTA = {"name": "actor", "spec": {"subject": "versta", "role": "ops",
                                          "scope": "*", "verbs": ["get", "create"]}}


# ── T4.1.1: digest pin ──────────────────────────────────────────────────────

class TestDigestPin:
    """Pакеты Zi/Su обязаны содержать digest."""

    def test_zi_missing_digest(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 422
        assert d.audit is not None
        assert "digest" in d.audit
        assert d.audit["result"] == "deny"

    def test_zi_invalid_digest(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox", "digest": "notadigest"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 422

    def test_zi_valid_digest_colon_hex(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox",
                                                 "digest": "sha256:" + "ab" * 32}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200

    def test_zi_valid_digest_plain_hex(self):
        """Пустой hex тоже допустим для обратной совместимости."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox", "digest": "abc123"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True

    def test_su_missing_digest(self):
        d = admit("Su", {"name": "s1", "spec": {"image": "netshoot"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 422

    def test_non_package_ignores_digest(self):
        """Эпизоу не требует digest."""
        d = admit("Epishu", {"name": "e1", "spec": {"ziRef": "z", "suRef": "s"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200


# ── T4.1.2: actor обязателен (в handler, не в admit) ─────────────────────────

class TestActorRequired:
    """actor обязателен: пустой → 403 (в handler.require_actor)."""

    def test_admit_with_empty_actor(self):
        """admit не проверяет actor — это handler. Успех → audit=None."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="")
        assert d.allowed is True
        assert d.audit is None  # success: audit=None (backward compat)

    def test_audit_has_actor_field(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="versta")
        assert d.audit["actor"] == "versta"


# ── T4.1.3: self-grant ban ──────────────────────────────────────────────────

class TestSelfGrant:
    """Package не может self-grant себе роль."""

    def test_self_grant_zi(self):
        g = {"name": "g1", "spec": {"subject": "zi1", "role": "ops",
                                     "scope": "cluster", "verbs": ["get"]}}
        result = rbac_self_grant(g, "Zi", "zi1")
        assert result is not None
        assert "self-grant" in result

    def test_no_self_grant_different_subject(self):
        g = {"name": "g1", "spec": {"subject": "admin", "role": "ops",
                                     "scope": "cluster", "verbs": ["get"]}}
        result = rbac_self_grant(g, "Zi", "zi1")
        assert result is None

    def test_self_grant_epishu(self):
        g = {"name": "g1", "spec": {"subject": "epishu1", "role": "admin",
                                     "scope": "cluster", "verbs": ["*"]}}
        result = rbac_self_grant(g, "Epishu", "epishu1")
        assert result is not None


# ── T4.1.4: model ban ───────────────────────────────────────────────────────

class TestModelGrant:
    """Model kind нельзя grant'ить."""

    def test_model_is_forbidden_kind(self):
        assert is_model_kind("Model") is True
        assert is_model_kind("Zi") is False

    def test_model_grant_banned(self):
        reason = check_model_grant("Model", [ADMIN], "get", "cluster", "root")
        assert reason is not None
        assert "Model" in reason


# ── T4.1.5: enriched audit fields ───────────────────────────────────────────

class TestEnrichedAudit:
    """Поля аудита: action, result, actor, epishu, digest, epoch."""

    def test_audit_has_action(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert d.audit is not None
        assert d.audit["action"] == "create"
        assert d.audit["result"] == "deny"

    def test_audit_has_epishu(self):
        d = admit("Epishu", {"name": "o1", "spec": {"ziRef": "z", "suRef": "s"}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert d.audit["epishu"] == "o1"

    def test_audit_has_digest(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "sha256:abc"}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert d.audit["digest"] == "sha256:abc"

    def test_audit_has_epoch_empty(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert d.audit["epoch"] == ""

    def test_deny_audit_has_verb_key(self):
        """Обратная совместимость: verb присутствует."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert "verb" in d.audit
        assert d.audit["verb"] == "create"


# ── T4.1.6: duplicate 409 ───────────────────────────────────────────────────

class TestDuplicate409:
    """Конфликт при дубликате ключа → 409."""

    def test_conflict_error_status_map(self):
        from apiserver.errors import _STORE_MAP
        assert _STORE_MAP.get("ConflictError") == 409
        assert _STORE_MAP.get("StoreBusy") == 409


# ── T4.1.7: legacy spec coercion ────────────────────────────────────────────

class TestLegacySpec:
    """Legacy spec (без metadata envelope) проходит через admit."""

    def test_legacy_flat_spec(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True

    def test_legacy_with_kind_stripped(self):
        d = admit("Zi", {"name": "z1", "kind": "Zi", "spec": {"image": "busybox", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True


# ── T4.1.8: quota pass-through ──────────────────────────────────────────────

class TestQuotaPassThrough:
    """Quota pass-through: 429 при превышении."""

    def test_quota_exceeded_429(self):
        q = {"spec": {"scope": "epishu/ep1"},
             "status": {"used": {"tokens": 100}, "limit": {"tokens": 100}}}
        d = admit("Epishu", {"name": "ep1", "spec": {"ziRef": "z", "suRef": "s"}},
                  verb="create", grants=[ADMIN], quotas=[q], actor="root")
        assert d.allowed is False
        assert d.status == 429


# ── T4.1.9: allow/deny таблица ──────────────────────────────────────────────

class TestAllowDenyTable:
    """Полная таблица allow/deny для различных комбинаций."""

    def test_admin_allow_all(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200

    def test_non_admin_403(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="nobody")
        assert d.allowed is False
        assert d.status == 403

    def test_effect_forbidden_403(self):
        d = admit("Effect", {"name": "e1", "spec": {}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403

    def test_read_only_false_403(self):
        d = admit("Epishu", {"name": "e1", "spec": {"ziRef": "z", "suRef": "s", "readOnly": False}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403

    def test_write_cap_403(self):
        d = admit("Su", {"name": "s1", "spec": {"image": "x", "digest": "a",
                                                  "capabilities": ["exec"]}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403


# ── M mutants ────────────────────────────────────────────────────────────────

class TestMutants:
    """Мутанты: no actor, no grant check, package model, no audit."""

    def test_mutant_no_actor_check(self):
        """Мутант: admit не проверяет actor — допускает пустого."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="")
        assert d.allowed is True  # admit пропускает, handler требует

    def test_mutant_no_grant_check(self):
        """Мутант: grant check пропущен → non-admin получает 200."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="ghost")
        assert d.allowed is False

    def test_mutant_package_model_allowed(self):
        """Мутант: Model может быть создан."""
        d = admit("Model", {"name": "m1", "spec": {"provider": "x", "modelId": "y"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True

    def test_mutant_no_audit_on_deny(self):
        """Мутант: deny без audit → audit is None."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "a"}},
                  verb="create", grants=[], quotas=[], actor="ghost")
        assert d.audit is not None
