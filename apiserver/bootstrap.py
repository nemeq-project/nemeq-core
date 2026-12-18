"""G20 #376: bootstrap RBAC grants for a fresh installation store."""
from __future__ import annotations

BOOTSTRAP_GRANTS = {
    "admin": {"subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]},
    "massaru": {"subject": "massaru", "role": "ops", "scope": "*",
                "verbs": ["get", "list", "watch", "create", "update", "delete", "status"]},
    "ui-api": {"subject": "ui-api", "role": "ops", "scope": "*",
               "verbs": ["get", "list", "watch", "create", "update", "delete", "status"]},
    "mudu": {"subject": "mudu", "role": "ops", "scope": "*",
             "verbs": ["get", "list", "watch"]},
    "idu": {"subject": "idu", "role": "ops", "scope": "*",
            "verbs": ["get", "list", "watch"]},
}


def ensure_bootstrap_grants(store) -> list[str]:
    """Create/repair the initial grants for a fresh installation.

    Полная идемпотентность: если в store уже есть посторонние гранты
    (не из BOOTSTRAP_GRANTS), установка настроена вручную — не трогаем.
    Если грантов нет или есть только часть bootstrap-набора (сбой посреди
    записи), досоздаём недостающие: повторный запуск завершает bootstrap.
    """
    existing = store.list("grants/")[0]
    names = {g.get("name") for g in existing}
    if names - set(BOOTSTRAP_GRANTS):
        return []
    created: list[str] = []
    for name, spec in BOOTSTRAP_GRANTS.items():
        if name in names:
            continue
        store.put(f"grants/{name}", {"name": name, "spec": spec, "status": {}},
                  expected_rev=0)
        created.append(name)
    return created
