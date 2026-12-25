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
| `egress/admin.py` | `RoleRegistry`, `AdminService`, `AdminAPI`, CLI `python3 -m egress.admin` (`--sock` для UDS-режима) |
| `egress/admin_uds.py` | UDS HTTP-адаптер `/v1/admin/call`: principal из `SO_PEERCRED` (uid→passwd), поле `actor` запрещено (400 + аудит отказа), клиент `uds_call`, entry point `python3 -m egress.admin_uds` |
| `egress/fetcher.py` | `kill_switch` в `EgressFetcher`; проверка до сети и в exchange; watcher durable-флага; реестр активных; `cancel_active()` (shutdown+close) |
| `tests/egress/test_admin.py` | 14 тестов: роли 403/200, аудит (включая чтения/ошибки/отказ UDS), kill switch (новые + активные + отдельный процесс CLI), UDS peercred, реальный сокет, entry point, restart, fail-closed, CLI |
| `tests/mutations/g16r6.json`, `tools/mutation_run_g16r6.py` | 9 мутантов |

## 3. Замер

- `python3 -m pytest -q -o addopts="" tests/egress` → **222 passed** (включая `test_admin.py` — 14 passed).
- `python3 tools/mutation_run_g16r6.py` → **killed 9/9, errors 0**:
  - `G16R6-M1_kill_switch_always_off` → KILLED (`test_kill_switch_blocks_new_requests_without_qatum_bypass`);
  - `G16R6-M2_non_admin_allowed` → KILLED (`test_non_admin_denied_403_and_policy_untouched`);
  - `G16R6-M3_active_not_cancelled` → KILLED (`test_kill_switch_on_cancels_active_fetch`);
  - `G16R6-M4_unreadable_state_switches_off` → KILLED (`test_kill_switch_unreadable_state_fail_closed`);
  - `G16R6-M5_watcher_does_not_cancel` → KILLED (`test_cli_kill_switch_cancels_inflight_in_gateway_process`);
  - `G16R6-M6_read_calls_not_audited` → KILLED (`test_read_calls_and_errors_are_audited`);
  - `G16R6-M7_uds_accepts_actor_field` → KILLED (`test_admin_uds_peercred_actor_not_spoofable`);
  - `G16R6-M8_uds_spoof_deny_not_audited` → KILLED (`test_admin_uds_peercred_actor_not_spoofable`);
  - `G16R6-M9_uds_socket_dir_not_prepared` → KILLED (`test_admin_uds_entrypoint_serves_and_cli_uses_socket`).
- CLI (subprocess): `group put` → `assign` → `status` (version 2) → `kill-switch on` (файл `enabled=true`) →
  `kill-switch off` → `audit list` (есть `kill_switch.on`); `--actor` отвергается argparse (rc=2),
  OS-пользователь без роли → rc=1/403; CLI `kill-switch on` во время in-flight в другом процессе →
  watcher gateway отменяет запрос (<3 с, `FetchError kill_switch/503`).

## 3.1. Ревью Ады (25.12): блокеры и исправления

| Блокер | Исправление | Замер |
|---|---|---|
| CLI принимал `--actor`/`NEMEQ_ADMIN_ACTOR` (подделка чужой роли) | Идентичность CLI — только из ОС: `pwd.getpwuid(os.getuid()).pw_name` (`os_actor()`); флаг `--actor`/env удалены; роль — по OS-пользователю в roles.json | `test_cli_rejects_actor_spoofing_and_non_admin_os_user`: `--actor usr_owner` → rc=2; OS-пользователь с ролью `member` → 403, состояние не меняется |
| CLI не отменял in-flight запросы в другом процессе (нет fetcher/watcher) | `EgressFetcher` при заданном `kill_switch` запускает поток-наблюдатель (`kill_switch_poll=0.05` с) → `cancel_active()`; `close()` останавливает watcher | `test_cli_kill_switch_cancels_inflight_in_gateway_process`: CLI subprocess `kill-switch on` во время in-flight → отмена <3 с, соединение закрыто, `FetchError kill_switch/503`; новый запрос — deny до qatum (существующий тест) |
| Успешные read-действия не писались в аудит | `_record(..., "ok")` в `status`, `policy.show`, `group.show`, `audit.list`; ошибки (PolicyError/KillSwitchError/TypeError) → `error`; отказы → `deny` | `test_read_calls_and_errors_are_audited`: после каждого вызова есть запись `(action, result, actor)`, включая `group.put error` и `status deny` |

### Раунд 2 (25.12)

| Блокер | Исправление | Замер |
|---|---|---|
| `AdminAPI.call(actor, ...)` доверял строке actor (нет аутентифицированного principal) | Добавлен UDS-адаптер `egress/admin_uds.py`: principal — из `SO_PEERCRED` (uid клиента → passwd), роль из roles.json; поле `actor` в теле запрещено (`400 actor_not_accepted`). In-process `AdminAPI.call` — только для доверенного кода процесса (зафиксировано в docstring); CLI умеет `--sock` (actor не передаёт) | `test_admin_uds_peercred_actor_not_spoofable`: peer с ролью member → 403; `{"actor":"usr_owner"}` → 400, состояние не меняется; CLI `--sock` → 403; после смены роли OS-пользователя на owner: 200, `actor` = OS-пользователь, аудит с ним |
| Отмена активного запроса подтверждена только заглушкой; нужен реальный сокет и shutdown | `cancel_active()` делает `sock.shutdown(SHUT_RDWR)` + `conn.close()`; интеграционный тест с реальным TCP-сокетом | `test_cli_kill_switch_cancels_inflight_on_real_socket`: реальный TCP-сервер молчит; CLI subprocess `kill-switch on` во время in-flight → блокирующий `recv` прерван, `done` <3 с, `FetchError kill_switch/503` |

### Раунд 3 (25.12)

| Блокер | Исправление | Замер |
|---|---|---|
| Не показано, кто запускает UDS-сервер | Entry point `python3 -m egress.admin_uds --policy ... --roles ... [--kill-switch ...] [--sock ...]` (создаёт PolicyStore/KillSwitch/RoleRegistry/AdminService + `serve_admin_uds`) | `test_admin_uds_entrypoint_serves_and_cli_uses_socket`: subprocess `egress.admin_uds` поднимает сокет; CLI `--sock kill-switch on` без ручного старта сервера → 200/on, файл `enabled=true`, `status` → actor = OS-пользователь |
| Отказ `actor_not_accepted` на UDS не попадал в аудит | `AdminHTTPHandler.do_POST` при поле `actor` пишет `_record(actor, action, "deny", "actor_not_accepted")` (actor из peercred, action из запроса; сбой аудита → 503 fail-closed) | `test_admin_uds_peercred_actor_not_spoofable`: после spoof-запроса в `admin_audit` есть запись `actor=OS-пользователь, action=kill_switch.on, result=deny, detail=actor_not_accepted` |

### Раунд 4 (25.12)

| Блокер | Исправление | Замер |
|---|---|---|
| `serve_admin_uds()` открывал lock-файл до `prepare_uds()`: каталог сокета (например `/run/babu`) должен существовать заранее | В `serve_admin_uds()` каталог сокета создаётся (`os.makedirs(parent, exist_ok=True)`) до открытия lock-файла | `test_admin_uds_entrypoint_serves_and_cli_uses_socket`: сокет в `tmp/run/babu/admin.sock` (каталог заранее отсутствует) — штатный `python3 -m egress.admin_uds` создаёт каталог/сокет, CLI `--sock` работает; мутант M9 (без mkdir) KILLED |

## Запуск

```bash
# UDS-сервер админ-API (principal из SO_PEERCRED, роль — по OS-пользователю в roles.json):
python3 -m egress.admin_uds --policy /var/lib/nemeq/egress/policy.json \
    --roles /etc/nemeq/egress/roles.json --kill-switch /var/lib/nemeq/egress/kill_switch.json \
    --sock /run/babu/admin.sock
# CLI поверх сокета (actor не передаётся):
python3 -m egress.admin --sock /run/babu/admin.sock status
# Локальный CLI по файлам (actor = OS-пользователь):
python3 -m egress.admin --policy ... --roles ... kill-switch on --reason "..."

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

- UDS HTTP-адаптер (`serve_admin_uds`) добавляет доверенный principal через `SO_PEERCRED`; in-process `AdminAPI.call(actor, ...)`
  рассчитан только на доверенный код процесса (не является внешней границей). HTTP-over-TCP/UI не добавлялись.
- TTL-разрешения (kill switch отменяет и их) — в следующем срезе, когда появятся TTL-разрешения.
- Роли задаются файлом; при отсутствии/нечитаемости файла ролей админов нет (fail-closed), выход — починка файла админом хоста.
