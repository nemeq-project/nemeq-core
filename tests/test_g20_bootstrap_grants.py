from massaru.store import Store
from apiserver.bootstrap import ensure_bootstrap_grants


def test_bootstrap_grants_only_when_empty(tmp_path):
    store = Store(tmp_path / "store")
    try:
        created = ensure_bootstrap_grants(store)
        assert set(created) >= {"admin", "massaru", "ui-api"}
        grants = {g["name"]: g["spec"] for g in store.list("grants/")[0]}
        assert grants["admin"]["subject"] == "root"
        assert grants["admin"]["role"] == "admin"
        assert grants["massaru"]["role"] == "ops"
        assert ensure_bootstrap_grants(store) == []
    finally:
        store.close()
