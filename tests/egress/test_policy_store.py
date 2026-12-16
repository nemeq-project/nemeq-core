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
    with pytest.raises(PolicyError, match="bad hostname"):
        s.put_group("web", _group("https://*"), actor="admin")
    with pytest.raises(PolicyError, match="forbidden"):
        s.put_group("web", {"allow": [], "deny": ["*"]}, actor="admin")
    with pytest.raises(PolicyError, match="only GET/HEAD"):
        s.put_group("web", _group("https://example.com", methods=("POST",)), actor="admin")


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
