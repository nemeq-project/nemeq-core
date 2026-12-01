# T4.1 — Гоблин

Файлы: `nemeq-core/apiserver/admission.py`, `rbac.py`, `authz.py`, `handlers.py`, tests.
Контракт: §11.14, §11.1; APP §4.
- admission package/legacy spec; digest pin; actor обязателен; quota pass-through; 403/409/422.
- RBAC roles admin/admin_epishu/ops; seed admin/actor versta; grant на tools выдаёт controller (не admission); запрет self-grant/model.
- audit lifecycle/403/409: actor, epishu, digest, epoch, action, result.
Критерии: allow/deny table; non-admin 403; package cannot self-grant; audit fields; duplicate 409; mutants (no actor, no grant check, package model, no audit).
PR: `feat/t4.1-admission-rbac`, base main.
