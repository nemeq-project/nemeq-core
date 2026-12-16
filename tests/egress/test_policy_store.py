"""G16-R1: flat-group egress policy store."""

from __future__ import annotations

import json

import pytest

from egress.policy import Decision, PolicyError, PolicyStore


def _store(tmp_path):
    return PolicyStore(tmp_path / "policy.json", clock=lambda: 100.0)


def _group(*origins, methods=("GET",), deny=()):
    return {"allow": [{"origin": o, "methods": list(methods)} for o in origins],
            "deny": list(deny)}


def test_default_deny_without_assignment(tmp_path):
    s = _store(tmp_path)
    s.put_group("web", _group("https://example.com"), actor="admin")
    d = s.authorize("awilu-1", "https://example.com", "GET")
    assert d == Decision(False, "default_deny", version=1)


def test_allow_assigned_exact_origin_and_method(tmp_path):
    s = _store(tmp_path)
    s.put_group("web", _group("https://example.com", methods=("GET", "HEAD")), actor="admin")
    s.assign("awilu-1", "web", actor="admin")
    assert s.authorize("awilu-1", "https://example.com", "GET").allowed
    assert s.authorize("awilu-1", "https://example.com", "HEAD").allowed
    assert not s.authorize("awilu-1", "https://example.com.evil", "GET").allowed
    assert not s.authorize("awilu-1", "https://example.com", "POST").allowed


def test_explicit_deny_wins_over_allow(tmp_path):
    s = _store(tmp_path)
    s.put_group("web", _group("https://example.com", deny=("https://blocked.example",)), actor="admin")
    s.assign("awilu-1", "web", actor="admin")
    d = s.authorize("awilu-1", "https://blocked.example", "GET")
    assert d.allowed is False and d.reason == "explicit_deny"


def test_group_rejects_wildcard_and_deny_all(tmp_path):
    s = _store(tmp_path)
    with pytest.raises(PolicyError) as ei:
        s.put_group("web", _group("https://*"), actor="admin")
    assert ei.value.code == "wildcard_origin"
    with pytest.raises(PolicyError) as ei:
        s.put_group("web", {"allow": [], "deny": ["*"]}, actor="admin")
    assert ei.value.code == "deny_wildcard_forbidden"
    with pytest.raises(PolicyError) as ei:
        s.put_group("web", _group("https://example.com", methods=("POST",)), actor="admin")
    assert ei.value.code == "invalid_method"


def test_versions_audit_and_rollback(tmp_path):
    s = _store(tmp_path)
    v1 = s.put_group("web", _group("https://example.com"), actor="admin")
    v2 = s.assign("awilu-1", "web", actor="admin")
    assert (v1, v2) == (1, 2)
    assert s.export_view()["version"] == 2
    v3 = s.rollback(0, actor="admin")
    assert v3 == 3
    assert s.assigned_group("awilu-1") is None
    rows = s.audit()
    assert [r["action"] for r in rows] == ["group.put", "assign", "rollback"]


def test_egress_json_sync_is_derived_and_readonly_view(tmp_path):
    s = _store(tmp_path)
    s.put_group("web", _group("https://example.com", "https://docs.python.org"), actor="admin")
    egress = json.loads((tmp_path / "egress.json").read_text())
    assert egress["allow"] == ["docs.python.org:443/tcp", "example.com:443/tcp"]
    view = s.export_view()
    assert "put_group" not in view and "assign" not in view
    assert view["version"] == 1


def test_single_group_per_awilu_reassignment_keeps_one(tmp_path):
    s = _store(tmp_path)
    s.put_group("a", _group("https://a.example"), actor="admin")
    s.put_group("b", _group("https://b.example"), actor="admin")
    s.assign("awilu-1", "a", actor="admin")
    s.assign("awilu-1", "b", actor="admin")
    assert s.assigned_group("awilu-1") == "b"
    assert not s.authorize("awilu-1", "https://a.example", "GET").allowed


def test_policy_unavailable_denies(tmp_path):
    s = _store(tmp_path)
    s.path.write_text("{bad", encoding="utf-8")
    assert s.authorize("awilu-1", "https://example.com", "GET").allowed is False


def test_cache_sees_external_change_and_group_returns_copy(tmp_path):
    s1 = _store(tmp_path)
    s1.put_group("web", _group("https://example.com"), actor="admin")
    s1.assign("awilu-1", "web", actor="admin")
    assert s1.authorize("awilu-1", "https://example.com", "GET").allowed
    # второй экземпляр меняет политику на диске
    s2 = PolicyStore(tmp_path / "policy.json", clock=lambda: 200.0)
    s2.put_group("web", _group("https://docs.python.org"), actor="admin")
    s2.assign("awilu-1", "web", actor="admin")
    assert s1.authorize("awilu-1", "https://docs.python.org", "GET").allowed
    assert not s1.authorize("awilu-1", "https://example.com", "GET").allowed
    # group() отдаёт копию — мутация результата не меняет store
    g = s1.group("web")
    g["allow"].clear()
    assert s1.group("web")["allow"]


def test_invalid_rate_rejected_without_mutation(tmp_path):
    s = _store(tmp_path)
    v1 = s.put_group("web", _group("https://example.com"), actor="admin")
    with pytest.raises(PolicyError) as ei:
        s.put_group("bad", {"allow": [], "rate": {"rpm": 0}}, actor="admin")
    assert ei.value.code == "invalid_rate"
    assert s.export_view()["version"] == v1
    assert s.group("bad") is None
    assert [r["action"] for r in s.audit()] == ["group.put"]


def test_audit_failure_does_not_leave_policy_without_audit(tmp_path):
    s = _store(tmp_path)
    v1 = s.put_group("web", _group("https://example.com"), actor="admin")
    # ломаем аудит: на месте файла аудита — каталог
    s.audit_path.unlink()
    s.audit_path.mkdir()
    with pytest.raises(PolicyError) as ei:
        s.put_group("web", _group("https://docs.python.org"), actor="admin")
    assert ei.value.code == "audit_failed"
    # политика на диске не изменилась (версия та же), состояние перечитано
    assert PolicyStore(tmp_path / "policy.json").export_view()["version"] == v1
    assert s.export_view()["groups"]["web"]["allow"][0]["host"] == "example.com"



def test_egress_sync_failure_restores_policy_and_egress(tmp_path, monkeypatch):
    """Fault injection: сбой синхронизации egress.json после замены policy.json."""
    s = _store(tmp_path)
    v1 = s.put_group("web", _group("https://example.com"), actor="admin")
    old_policy = (tmp_path / "policy.json").read_bytes()
    old_egress = (tmp_path / "egress.json").read_bytes()
    old_audit = (tmp_path / "policy-audit.jsonl").read_bytes()

    def boom(state):
        raise OSError("egress sync failed")

    monkeypatch.setattr(s, "_sync_egress", boom)
    with pytest.raises(OSError):
        s.put_group("web", _group("https://docs.python.org"), actor="admin")
    # policy.json и egress.json восстановлены, аудит откатан
    assert (tmp_path / "policy.json").read_bytes() == old_policy
    assert (tmp_path / "egress.json").read_bytes() == old_egress
    assert (tmp_path / "policy-audit.jsonl").read_bytes() == old_audit
    fresh = PolicyStore(tmp_path / "policy.json")
    assert fresh.export_view()["version"] == v1
    assert fresh.export_view()["groups"]["web"]["allow"][0]["host"] == "example.com"


def test_policy_replace_post_failure_restores_policy_and_audit(tmp_path, monkeypatch):
    """Fault injection: сбой после os.replace policy.json (fsync каталога) — политика откатывается."""
    import os as _os

    s = _store(tmp_path)
    v1 = s.put_group("web", _group("https://example.com"), actor="admin")
    old_policy = (tmp_path / "policy.json").read_bytes()
    old_egress = (tmp_path / "egress.json").read_bytes()
    old_audit = (tmp_path / "policy-audit.jsonl").read_bytes()

    real_fsync = _os.fsync

    def flaky_fsync(fd):
        # сбой только на fsync каталога (шаг после os.replace в _atomic_write)
        st = _os.fstat(fd)
        import stat as _stat
        if _stat.S_ISDIR(st.st_mode):
            raise OSError("simulated post-replace fsync failure")
        return real_fsync(fd)

    monkeypatch.setattr("egress.policy.os.fsync", flaky_fsync)
    with pytest.raises(OSError):
        s.put_group("web", _group("https://docs.python.org"), actor="admin")
    monkeypatch.undo()
    # политика, egress и аудит — в прежнем состоянии; новая политика не сохранена
    assert (tmp_path / "policy.json").read_bytes() == old_policy
    assert (tmp_path / "egress.json").read_bytes() == old_egress
    assert (tmp_path / "policy-audit.jsonl").read_bytes() == old_audit
    fresh = PolicyStore(tmp_path / "policy.json")
    assert fresh.export_view()["version"] == v1
    assert fresh.export_view()["groups"]["web"]["allow"][0]["host"] == "example.com"
    # store продолжает работать после снятия сбоя
    s.put_group("web", _group("https://docs.python.org"), actor="admin")
    assert s.export_view()["groups"]["web"]["allow"][0]["host"] == "docs.python.org"
