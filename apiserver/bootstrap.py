"""G20 #376: bootstrap RBAC grants for a fresh installation store."""
from __future__ import annotations

BOOTSTRAP_GRANTS = {
    "admin": {"subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]},
    "massaru": {"subject": "massaru", "role": "ops", "scope": "*",
                "verbs": ["get", "list", "watch", "create", "update", "delete"]},
    "ui-api": {"subject": "ui-api", "role": "ops", "scope": "*",
               "verbs": ["get", "list", "watch", "create", "update", "delete"]},
    "mudu": {"subject": "mudu", "role": "ops", "scope": "*",
             "verbs": ["get", "list", "watch"]},
    "idu": {"subject": "idu", "role": "ops", "scope": "*",
            "verbs": ["get", "list", "watch"]},
}


def ensure_bootstrap_grants(store) -> list[str]:
    """Create the initial grants only when the store has no grants at all."""
    existing = store.list("grants/")[0]
    if existing:
        return []
    created: list[str] = []
    for name, spec in BOOTSTRAP_GRANTS.items():
        store.put(f"grants/{name}", {"name": name, "spec": spec, "status": {}},
                  expected_rev=0)
        created.append(name)
    return created
