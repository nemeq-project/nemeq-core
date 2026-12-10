"""T4.1 admission/RBAC: enforcement через admit() и API-пути.

Гермес ревью: проверки были helpers, но НЕ вызывались в путях.
Теперь check_self_grant / is_model_kind / lifecycle audit вызваны внутри
admit() и handlers.create/update/delete.

Мутант «убрать вызов проверки» должен ломать тест.
"""

import pytest
from apiserver.admission import admit, deny_audit
from apiserver.rbac import check_self_grant, is_model_kind
from apiserver._testkit import API, ADMIN, call, server  # noqa: F401


# ── helpers ──────────────────────────────────────────────────────────────────

def make_grant(subject, role, scope, verbs=None):
    """Создать grant dict."""
    verbs = verbs or ["get", "list", "watch"]
    return {"name": "g", "spec": {"subject": subject, "role": role,
                                   "scope": scope, "verbs": verbs}}


# ── T4.1.1: self-grant enforced в admit() ───────────────────────────────────

class TestSelfGrantEnforced:
    """Self-grant ban: package не может grant'ить себя через admit().

    Мутант: если убрать вызов check_self_grant в admit(),
    то этот тест будет проходить (self-grant разрешён) → тест ломает мутант.
    """

    def test_admit_self_grant_returns_403(self):
        """admit(Grant, self-grant) → 403 Forbidden."""
        # Grant для zi1 → RBAC проходит, но self-grant цикл по grants блокирует
        g = make_grant("zi1", "admin", "cluster", verbs=["*"])
        body = {"name": "g1", "spec": {"subject": "zi1", "role": "admin",
                                        "scope": "cluster", "verbs": ["*"]}}
        d = admit("Grant", body, verb="create", grants=[g], quotas=[], actor="zi1")
        # Self-grant: zi1 уже имеет grant → не может grant'ить себя
        assert d.status == 403
        assert d.audit is not None
        assert d.audit["result"] == "deny"

    def test_admit_non_self_grant_allowed(self):
        """admit(Grant, different subject) → 200."""
        g = make_grant("root", "admin", "*", verbs=["*"])
        body = {"name": "g1", "spec": {"subject": "bob", "role": "ops",
                                        "scope": "cluster", "verbs": ["get"]}}
        d = admit("Grant", body, verb="create", grants=[g], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200

    def test_admit_self_grant_zi(self):
        """Zi с subject=zi1 не может grant'ить сам себя."""
        # Grant для zi1 → RBAC проходит (subject=zi1, actor=zi1)
        g = make_grant("zi1", "admin", "*", verbs=["*"])
        body = {"name": "zi1", "spec": {"image": "busybox", "digest": "abc", "subject": "zi1"}}
        d = admit("Zi", body, verb="create", grants=[g], quotas=[], actor="zi1")
        assert d.allowed is False
        assert d.status == 403
        assert "self-grant" in d.detail.lower()

    def test_admit_self_grant_epishu(self):
        """Epishu с subject=ep1 не может grant'ить сам себя."""
        g = make_grant("ep1", "admin", "epishu/ep1", verbs=["*"])
        body = {"name": "ep1", "spec": {"ziRef": "z", "suRef": "s", "subject": "ep1"}}
        d = admit("Epishu", body, verb="create", grants=[g], quotas=[], actor="ep1")
        assert d.allowed is False
        assert d.status == 403
        assert "self-grant" in d.detail.lower()

    def test_self_grant_multi_grant(self, server):
        """Self-grant при нескольких grants через API-путь.

        Server fixture: admin-grant (subject=root) уже есть.
        Создаём grant для alice -> store: [admin, alice].

        Сценарии:
        - alice создаёт Zi "alice" (self-grant: grant subject=alice == Zi name=alice) -> 403
        - root создаёт Zi "alice" (root != alice, чужой principal) -> 200
        - alice создаёт Zi "charlie" (alice != charlie, чужой principal) -> 200
        """
        s = server[0]
        # Создаём grant для alice
        call(s, "POST", f"{API}/grants",
             body={"name": "g-alice", "spec": {"subject": "alice", "role": "ops",
                                                "scope": "*", "verbs": ["create", "get", "list", "watch"]}},
             actor="root")
        # alice создаёт Zi "alice" (self-grant: grant subject=alice == Zi name=alice) -> 403
        status, body = call(s, "POST", f"{API}/zis",
                            body={"name": "alice", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64,
                                                            "subject": "alice"}},
                            actor="alice")
        assert status == 403
        assert body["reason"] == "Forbidden"
        # root создаёт Zi "alice" (root != alice, чужой principal) -> 200
        status, body = call(s, "POST", f"{API}/zis",
                            body={"name": "alice", "spec": {"image": "busybox", "digest": "sha256:" + "b"*64,
                                                            "subject": "alice"}},
                            actor="root")
        assert status in (200, 201)
        # alice создаёт Zi "charlie" (alice != charlie, чужой principal) -> 200
        status, body = call(s, "POST", f"{API}/zis",
                            body={"name": "charlie", "spec": {"image": "busybox", "digest": "sha256:" + "c"*64,
                                                              "subject": "charlie"}},
                            actor="alice")
        assert status in (200, 201)

    def test_admit_no_grants_no_self_grant(self):
        """Нет grants → RBAC deny (не self-grant)."""
        d = admit("Grant", {"name": "g1", "spec": {"subject": "a", "role": "ops",
                                                    "scope": "*", "verbs": ["*"]}},
                  verb="create", grants=[], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403


# ── T4.1.2: model grant enforced в admit() ──────────────────────────────────

class TestModelGrantEnforced:
    """Model kind: admit() запрещает создание Model.

    Мутант: если убрать is_model_kind() check из admit(),
    то создание Model будет проходить → тест ломает мутант.
    """

    def test_admit_model_returns_403(self):
        """admit(Model) → 403 Forbidden."""
        d = admit("Model", {"name": "m1", "spec": {"provider": "openai", "modelId": "gpt-4"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403
        assert "model" in d.detail.lower()
        assert d.audit is not None
        assert d.audit["result"] == "deny"

    def test_admit_non_model_allowed(self):
        """admit(Zi) → 200 (не model)."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "busybox", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200


# ── T4.1.3: enriched audit в admit() success ────────────────────────────────

class TestAuditEnrichedOnSuccess:
    """admit success возвращает enriched audit с полями.

    Мутант: если admit вернёт audit=None на успех,
    то эти тесты упадут → ломает мутант.
    """

    def test_admit_success_audit_has_action(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.audit is not None
        assert d.audit["action"] == "create"
        assert d.audit["result"] == "allow"

    def test_admit_success_audit_has_actor(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="versta")
        assert d.audit["actor"] == "versta"

    def test_admit_success_audit_has_epishu(self):
        d = admit("Epishu", {"name": "o1", "spec": {"ziRef": "z", "suRef": "s"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.audit["epishu"] == "o1"

    def test_admit_success_audit_has_digest(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "sha256:abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.audit["digest"] == "sha256:abc"


# ── T4.1.4: lifecycle audit через API-пути ──────────────────────────────────

class TestLifecycleAuditViaAPI:
    """create/update/delete через API пишут lifecycle-аудит.

    Мутант: если убрать _store_audit_lifecycle из create/update/delete,
    то в store не будет lifecycle-записей → тест ломает мутант.
    """

    def test_create_writes_lifecycle_audit(self, server):
        """POST creates a Zi and stores lifecycle audit."""
        s = server[0]
        status, _ = call(s, "POST", f"{API}/zis",
                         body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64}},
                         actor="root")
        assert status in (200, 201)
        audits, _ = server[1].list("audits/")
        lc_entries = [a for a in audits if "lifecycle" in a]
        assert len(lc_entries) >= 1
        lc = lc_entries[-1]["lifecycle"]
        assert lc["action"] == "create"
        assert lc["result"] == "allow"
        assert lc["actor"] == "root"
        assert lc["kind"] == "Zi"

    def test_delete_writes_lifecycle_audit(self, server):
        """DELETE writes lifecycle audit with action=delete, AFTER create."""
        s = server[0]
        call(s, "POST", f"{API}/zis",
             body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64}},
             actor="root")
        # Подсчёт lifecycle-записей ДО delete
        audits_pre, _ = server[1].list("audits/")
        lc_pre = [a for a in audits_pre if "lifecycle" in a]
        n_before = len(lc_pre)
        # Удаляем
        status, _ = call(s, "DELETE", f"{API}/zis/z1", actor="root")
        assert status == 200 or status == 404
        # Проверяем: появилась НОВАЯ запись с action=delete ПОСЛЕ всех предыдущих
        audits_post, _ = server[1].list("audits/")
        lc_post = [a for a in audits_post if "lifecycle" in a]
        assert len(lc_post) > n_before
        new_entry = lc_post[-1]["lifecycle"]
        assert new_entry["action"] == "delete"
        assert new_entry["result"] == "allow"
        assert new_entry["kind"] == "Zi"
        assert new_entry["name"] == "z1"
        # delete audit содержит непустой epoch (из resourceVersion old object)
        assert new_entry["epoch"] != "", "delete audit epoch не пустой"
        assert new_entry["epoch"].isdigit()
        # Предыдущая запись (create) — не должна измениться
        old_entry = lc_pre[-1]["lifecycle"]
        assert old_entry["action"] == "create"

    def test_update_writes_lifecycle_audit(self, server):
        """UPDATE writes lifecycle audit."""
        s = server[0]
        call(s, "POST", f"{API}/zis",
             body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64}},
             actor="root")
        # Обновляем через API (admin может всё)
        call(s, "PUT", f"{API}/zis/z1",
             body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "b"*64}},
             actor="root")
        audits, _ = server[1].list("audits/")
        lc_entries = [a for a in audits if "lifecycle" in a]
        assert len(lc_entries) >= 2  # create + update

    def test_lifecycle_audit_has_epoch(self, server):
        """UPDATE lifecycle audit содержит непустой epoch (из resourceVersion)."""
        s = server[0]
        call(s, "POST", f"{API}/zis",
             body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64}},
             actor="root")
        # Обновляем — создаётся вторая lifecycle-запись с epoch
        call(s, "PUT", f"{API}/zis/z1",
             body={"name": "z1", "spec": {"image": "busybox", "digest": "sha256:" + "b"*64}},
             actor="root")
        audits, _ = server[1].list("audits/")
        lc_entries = [a for a in audits if "lifecycle" in a]
        # Последняя запись — update, должна иметь непустой epoch
        update_lc = lc_entries[-1]["lifecycle"]
        assert update_lc["action"] == "update"
        assert update_lc["epoch"] != "", "epoch не пустой (resourceVersion → rev-uid)"
        assert update_lc["epoch"].isdigit()


# ── T4.1.5: self-grant enforced через API-пути ──────────────────────────────

class TestSelfGrantViaAPI:
    """Self-grant ban через POST /grants.

    Мутант: если убрать check_self_grant из admit(),
    то POST /grants с self-grant вернёт 200 → тест ломает.
    """

    def test_api_post_grant_self_grant_403(self, server):
        """POST /grants: self-grant → 403."""
        s = server[0]
        # Сначала создаём grant для zi1
        call(s, "POST", f"{API}/grants",
             body={"name": "g-zi1", "spec": {"subject": "zi1", "role": "admin",
                                               "scope": "cluster", "verbs": ["*"]}},
             actor="root")
        # Теперь zi1 уже имеет grant → self-grant → 403
        status, body = call(s, "POST", f"{API}/grants",
                            body={"name": "g-self", "spec": {"subject": "zi1", "role": "admin",
                                                              "scope": "cluster", "verbs": ["*"]}},
                            actor="root")
        assert status == 403
        assert body["reason"] == "Forbidden"

    def test_api_post_grant_different_subject_200(self, server):
        """POST /grants: different subject → 200."""
        s = server[0]
        status, body = call(s, "POST", f"{API}/grants",
                            body={"name": "g-bob", "spec": {"subject": "bob", "role": "viewer",
                                                             "scope": "cluster", "verbs": ["get"]}},
                            actor="root")
        assert status in (200, 201)


# ── T4.1.6: model ban enforced через API-пути ───────────────────────────────

class TestModelBanViaAPI:
    """Model kind ban через POST /models.

    Мутант: если убрать is_model_kind check из admit(),
    то POST /models вернёт 200 → тест ломает.
    """

    def test_api_post_model_403(self, server):
        """POST /models: Model kind → 403."""
        s = server[0]
        status, body = call(s, "POST", f"{API}/models",
                            body={"name": "m1", "spec": {"provider": "openai", "modelId": "gpt-4"}},
                            actor="root")
        assert status == 403
        assert body["reason"] == "Forbidden"


# ── T4.1.7: allow/deny таблица ──────────────────────────────────────────────

class TestAllowDenyTable:
    """Полная таблица allow/deny."""

    def test_admin_allow_zi(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is True
        assert d.status == 200

    def test_non_admin_403(self):
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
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
        d = admit("Su", {"name": "s1", "spec": {"image": "x", "digest": "abc",
                                                  "capabilities": ["exec"]}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403


# ── M mutants ────────────────────────────────────────────────────────────────

class TestMutants:
    """Мутанты: проверка, что убрать вызов → тест ломается."""

    def test_mutant_remove_self_grant_check(self):
        """Мутант: убрать check_self_grant из admit() → Zi self-grant pass.

        Grant subject="root", actor="root" → RBAC проходит.
        Zi name="root", subject="root" → check_self_grant(grants[0], "Zi", "root")
        → "self-grant denied: 'root' cannot grant 'Zi'".
        Снятие check_self_grant → admit разрешит (RBAC уже прошёл) → тест краснеет.
        """
        g = make_grant("root", "admin", "*", verbs=["*"])
        body = {"name": "root", "spec": {"image": "busybox", "digest": "sha256:" + "a"*64,
                                         "subject": "root"}}
        d = admit("Zi", body, verb="create", grants=[g], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403
        assert "self-grant" in d.detail.lower()  # Убедимся что самопредоставление

    def test_mutant_remove_model_check(self):
        """Мутант: убрать is_model_kind из admit() → Model pass."""
        d = admit("Model", {"name": "m1", "spec": {"provider": "x", "modelId": "y"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.allowed is False
        assert d.status == 403  # Если убрать check, будет True

    def test_mutant_no_audit_on_success(self):
        """Мутант: admit вернёт audit=None на успех."""
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="root")
        assert d.audit is not None  # Если audit=None, тест сломается
        assert d.audit["result"] == "allow"

    def test_mutant_no_grant_check(self):
        """Мутант: убрать authorize() из admit() → grantless actor pass.

        Actor без grants: RBAC обязан отказать. Снятие authorize → allow → тест краснеет.
        """
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[], quotas=[], actor="nobody")
        assert d.allowed is False
        assert d.status == 403

    def test_mutant_no_actor(self):
        """Мутант: actor не обязателен → admit пропустит без actor.

        Изоляция: даём ADMIN-грант (иначе отказ мог бы прийти из RBAC).
        Пустой actor с admin-грантом обязан быть 403; снятие проверки actor → 200.
        """
        d = admit("Zi", {"name": "z1", "spec": {"image": "x", "digest": "abc"}},
                  verb="create", grants=[ADMIN], quotas=[], actor="")
        assert d.allowed is False
        assert d.status == 403
        assert d.audit is not None and d.audit.get("result") == "deny"


# ── T4.1.8: duplicate create → 409 ───────────────────────────────────────────

class TestDuplicateConflict:
    """Дубль имени → 409 Conflict (store CAS expected_rev=0)."""

    def test_duplicate_create_409(self, server):
        s = server[0]
        status, _ = call(s, "POST", f"{API}/zis",
                         body={"name": "dup", "spec": {"image": "i", "digest": "d"}},
                         actor="root")
        assert status == 201
        status, body = call(s, "POST", f"{API}/zis",
                            body={"name": "dup", "spec": {"image": "i", "digest": "d"}},
                            actor="root")
        assert status == 409
        assert body["reason"] == "Conflict"
        assert "already exists" in body.get("detail", "")
