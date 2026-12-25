# G16-R6 / #322 — админ-поверхность MVP: CLI/API + kill switch (Subur Babu)

**Дата:** 2026-12-25 · **Исполнитель:** Nemeq-Concept (автотик; куратор — Верста) · **Репозиторий:** `nemeq-core`
**Задача:** `nemeq-runtime#322` (G16-R6, P1)
**Основание:** `docs/design/AWILU_EGRESS_ADR.md` (v1.4, PR `nemeq-runtime#314`) §3–4
**Код:** ветка `feat/g16-r6-admin`, PR в `nemeq-core` (ссылка в комментарии к `nemeq-runtime#322`)

## 1. Итог

Добавлена админ-поверхность MVP (без UI): JSON API `AdminAPI.call(actor, action, **params)`
и CLI `python3 -m egress.admin` над `PolicyStore` (G16-R1) и durable `KillSwitch`.

- **Операции:** `group.put` (allowlist группы), `assign` / `unassign` (awilu → группа),
  `policy.show` (версия, группы, назначения), `status`, `audit.list`, `kill_switch.on` / `kill_switch.off`.
- **Роль:** только `owner`/`admin`; роли — из JSON-файла (`{"roles": {...}, "admins": [...]}`),
  личность не хардкодится; не-админ получает `403 forbidden`, политика не меняется.
- **Аудит:** каждое действие (и отказ) — строка в `admin-audit.jsonl`; мутации политики
  пишут `policy-audit.jsonl`, переключения kill switch — `killswitch-audit.jsonl`;
  `audit.list` отдаёт объединённый журнал по `ts`.
- **Kill switch:** состояние — `kill_switch.json` рядом с политикой (атомарная запись, fsync);
  `is_enabled()` **fail-closed**: нет файла → `off`; нечитаемый/битый файл → `on`.
  Включение сразу блокирует новые запросы (`BabuService` → deny-строка `kill_switch` + 503,
  qatum/fetch не вызываются — обхода qatum нет) и **отменяет активные**: `EgressFetcher.cancel_active()`
  выставляет cancel-события и закрывает соединения in-flight; fetch завершается `FetchError("kill_switch", 503)`.

## 2. Код

| Файл | Содержание |
|---|---|
| `egress/killswitch.py` | `KillSwitch`: durable state, fail-closed чтение, аудит, слушатели |
| `egress/admin.py` | `RoleRegistry`, `AdminService`, `AdminAPI`, CLI `python3 -m egress.admin` |
| `egress/fetcher.py` | `kill_switch` в `EgressFetcher`; проверка до сети и в exchange; реестр активных; `cancel_active()` |
| `tests/egress/test_admin.py` | 8 тестов: роли 403/200, аудит, kill switch (новые + активные), restart, fail-closed, CLI |
| `tests/mutations/g16r6.json`, `tools/mutation_run_g16r6.py` | 4 мутанта |

## 3. Замер

- `python3 -m pytest -q -o addopts="" tests/egress` → **216 passed** (включая `test_admin.py` — 8 passed).
- `python3 tools/mutation_run_g16r6.py` → **killed 4/4, errors 0**:
  - `G16R6-M1_kill_switch_always_off` → KILLED (`test_kill_switch_blocks_new_requests_without_qatum_bypass`);
  - `G16R6-M2_non_admin_allowed` → KILLED (`test_non_admin_denied_403_and_policy_untouched`);
  - `G16R6-M3_active_not_cancelled` → KILLED (`test_kill_switch_on_cancels_active_fetch`);
  - `G16R6-M4_unreadable_state_switches_off` → KILLED (`test_kill_switch_unreadable_state_fail_closed`).
- CLI (subprocess): `group put` → `assign` → `status` (version 2) → `kill-switch on` (файл `enabled=true`) →
  `kill-switch off` → `audit list` (есть `kill_switch.on`) → не-админ `status` → rc=1, `403`.

## 4. DoD → факт

| Критерий | Факт |
|---|---|
| assign/unassign awilu→group | `AdminAPI.assign/unassign` → `PolicyStore.assign/unassign`; тесты 200/403, версия растёт |
| put group allowlist | `group.put` (валидация `PolicyStore._validate_group`); wildcard/`deny:['*']` отклоняются |
| show policy version | `policy.show` / `status` → `version` |
| list audit | `audit.list` → объединённый журнал policy/killswitch/admin |
| kill switch on/off; роль owner/admin | `kill_switch.on/off` 200 для owner/admin, 403 для member; состояние durable |
| kill switch: новые deny | `BabuService.handle` → `BabuError(kill_switch, 503)` + deny-строка, `fetch_gated` не вызван |
| kill switch: активные отменены | `test_kill_switch_on_cancels_active_fetch`: поток в сети → `kill_switch.on` → `cancelled=1`, `FetchError(kill_switch, 503)` |
| fail-closed при нечитаемом состоянии | битый `kill_switch.json` → `is_enabled() == True`; битый roles → 403 |
| без обхода qatum | kill switch проверяется до `fetch_gated`; qatum-путь не изменён (216 egress-тестов зелёные) |
| тесты/мутанты | 8 тестов + 4/4 мутанта killed |

## 5. Ограничения

- HTTP-over-UDS обёртка для админ-API не добавлялась: API — in-process `AdminAPI.call`, CLI — отдельный процесс
  поверх тех же файлов состояния; TTL-разрешения (kill switch отменяет и их) — в следующем срезе, когда появятся TTL-разрешения.
- Роли задаются файлом; при отсутствии/нечитаемости файла ролей админов нет (fail-closed), выход — починка файла админом хоста.
