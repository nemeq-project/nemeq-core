from massaru.store import Store
from apiserver.bootstrap import BOOTSTRAP_GRANTS, ensure_bootstrap_grants


def test_bootstrap_grants_only_when_empty(tmp_path):
    store = Store(tmp_path / "store")
    try:
        created = ensure_bootstrap_grants(store)
        assert set(created) >= {"admin", "massaru", "ui-api"}
        grants = {g["name"]: g["spec"] for g in store.list("grants/")[0]}
        assert grants["admin"]["subject"] == "root"
        assert grants["admin"]["role"] == "admin"
        assert grants["massaru"]["role"] == "ops"
        from apiserver.rbac import grant_verb_allows
        assert grant_verb_allows({"spec": grants["massaru"]}, "status") is True
        assert grant_verb_allows({"spec": grants["ui-api"]}, "status") is True
        assert ensure_bootstrap_grants(store) == []
    finally:
        store.close()


def test_bootstrap_grants_resumes_partial_seed(tmp_path):
    """Сбой посреди записи: следующие запуски досоздают недостающие grant-ы."""
    store = Store(tmp_path / "store")
    try:
        store.put("grants/admin", {"name": "admin", "spec": BOOTSTRAP_GRANTS["admin"], "status": {}},
                  expected_rev=0)
        created = ensure_bootstrap_grants(store)
        assert "massaru" in created and "admin" not in created
        names = {g["name"] for g in store.list("grants/")[0]}
        assert names == set(BOOTSTRAP_GRANTS)
        assert ensure_bootstrap_grants(store) == []
    finally:
        store.close()


def test_bootstrap_grants_does_not_touch_custom_grants(tmp_path):
    """Если есть посторонний grant (ручная настройка) — bootstrap не вмешивается."""
    store = Store(tmp_path / "store")
    try:
        store.put("grants/custom", {"name": "custom", "spec": {
            "subject": "x", "role": "ops", "scope": "*", "verbs": ["get"]}, "status": {}},
            expected_rev=0)
        assert ensure_bootstrap_grants(store) == []
        assert {g["name"] for g in store.list("grants/")[0]} == {"custom"}
    finally:
        store.close()


def test_bootstrap_failure_aborts_api_startup(tmp_path, monkeypatch):
    """Ошибка bootstrap grants → ненулевой код выхода, API не стартует."""
    import apiserver.__main__ as m
    import apiserver.bootstrap as b

    def boom(store):
        raise RuntimeError("disk full")

    monkeypatch.setattr(b, "ensure_bootstrap_grants", boom)
    called = []
    monkeypatch.setattr(m, "serve", lambda *a, **k: called.append(True))
    rc = m.main([str(tmp_path / "store")])
    assert rc == 1
    assert called == []
