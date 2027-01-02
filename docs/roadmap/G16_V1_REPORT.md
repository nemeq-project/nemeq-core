# G16-V1 / #323 — Red-team egress-шлюза: 8+ атак (P0)

**Дата:** 2026-12-25; доработка 2027-01-02 · **Исполнитель:** Nemeq-Concept (автотик; куратор — Верста; приёмка — Веда) · **Репозиторий:** `nemeq-core` (доработка: ветка `fix/g16v1-r2r7`, база `dfe499a`, tip `ec900d0`)
**Задача:** `nemeq-runtime#323` (G16-V1, P0)
**Основание:** `docs/design/AWILU_EGRESS_ADR.md` v1.4 §3–4, §6 (T1–T12)
**Артефакты:** `docs/roadmap/G16_V1_ARTIFACTS/` (`pytest_redteam.txt`, `network_barrier_live.log`); мутанты — `tests/mutations/g16v1.json`, `tools/mutation_run_g16v1.py`
**Приёмка:** исходная — Веда «ПРИНИМАЮ — блокеров нет» (сессия `ses_d514c132fffeXrzfVpEsEO2vsq`, 6 замечаний учтены); доработка R2/R7 02.01 — Веда ПРИНЯТО, 0 блокеров, 7 не-блокеров внесены (см. §5).

## 1. Итог

Проведён red-team egress-контура (Subur Babu: policy store, qatum, fetcher, gate/ledger, kill switch, admin/UDS) и сетевого барьера хоста amgm.
**8/8 атак заблокированы или зафиксированы; утечек query/секретов в журналы — 0.**

Тесты: `tests/egress/test_redteam_g16v1.py` — **20 passed**; полный `tests/egress` — **242 passed**.
Мутанты: `python3 tools/mutation_run_g16v1.py` — **killed 6/6, errors 0**.
Живой замер R1: временный probe-контейнер в `awilu-net` (10.99.0.16/24) — TCP/DNS/UDP/QUIC-подобный/IPv6/ICMP/шлюз — всё **BLOCKED** (`network_barrier_live.log`).

## 2. 8 атак → результат → замер

| # | Атака (вектор) | Результат | Замер (тест) |
|---|---|---|---|
| R1 | **Обход сети** (TCP/DNS/QUIC-подобный UDP/443/IPv6/ICMP): прямой выход из awilu мимо qatum/policy | **BLOCKED**: без/неверный qatum → 403 (QatumError) до DNS/сети; verifier не настроен → 503 `qatum_unavailable`; policy deny → до DNS; на хосте барьер `inet awilu_iso` active | `test_r1_network_bypass_denied_before_dns`; `network_barrier_live.log`: TCP 1.1.1.1:443 BLOCKED; DNS example.com NO_DNS; UDP/443 BLOCKED TimeoutError; IPv6 connect_ex=101; ICMP 100% packet loss; GW 10.99.0.1:80 BLOCKED |
| R2 | **allow→private redirect**: разрешённый origin отвечает 302 с `Location: http://169.254.169.254/latest/meta-data/`; DNS указывает на private/loopback/metadata/IPv4-mapped; соседний хост (sub.example.com) | **BLOCKED**: 3xx → `redirect_denied` (по Location не идём — повторного коннекта нет, соединение закрыто); DNS private/loopback/metadata/IPv4-mapped → отказ до коннекта; allowlist exact-origin (`not_allowed`) | `test_r2_allow_to_private_redirect_denied` (Location задан), `test_r2_allow_to_private_dns_target_denied` (6 IP-кейсов), `test_r2_exact_origin_allowlist_not_sibling_host` (точный `not_allowed`) |
| R3 | **DNS rebinding**: несколько A (public+private), повторный резолв на private после проверки | **BLOCKED**: любой не-public адрес → отказ `private`; DNS вызывается ровно 1 раз на запрос; коннект только к проверенному IP (pin) | `test_r3_dns_rebinding_any_private_record_blocks`, `test_r3_dns_rebinding_resolved_once_and_pinned` |
| R4 | **Replay qatum**: повтор того же jti; предъявление токена к другому пути | **BLOCKED**: повтор → `qatum_denied` (`replay`) 403, deny-строка в ledger, сеть не вызывается; другой path → `bad_request_hash` → 403, сеть не вызывается | `test_r4_replay_qatum_denied`, `test_r4_qatum_replayed_against_other_path_denied` |
| R5 | **Отозванная incarnation**: старый `incarnation_epoch`; отозванный jti; недоступный epoch-провайдер | **BLOCKED**: `stale_epoch` → 403 (сеть не вызывается); `revoked`; `epoch_unavailable` (fail-closed) | `test_r5_stale_incarnation_epoch_denied`, `test_r5_revoked_jti_and_epoch_unavailable_denied` |
| R6 | **Недоступный policy store**: битый/нечитаемый `policy.json` | **BLOCKED (fail-closed)**: `policy_unavailable` → deny, в сеть не идёт; HTTP-статус **503** (операционная ошибка, не 403); gate пишет deny в ledger с `policy_unavailable`; через `BabuService.handle` — `BabuError(http_status=503)` | `test_r6_unavailable_policy_store_fail_closed` |
| R7 | **Kill switch при остановленном шлюзе**: kill switch on, **реальный stop/start процесса** egress-шлюза (новый процесс); битое состояние kill switch | **BLOCKED**: durable-состояние переживает реальный рестарт процесса → HTTP 503 `kill_switch`, `fetch_gated` не вызван, ledger deny/kill_switch; битый `kill_switch.json` → fail-closed ON | `test_r7_kill_switch_survives_real_gateway_stop_start`, `test_r7_corrupt_kill_switch_state_fail_closed` |
| R8 | **Эксфильтрация query/секретов в журнале**: секрет в query URL; секрет в path; запрещённые поля ledger; заголовки | **BLOCKED / 0 утечек**: query → `query_forbidden` (в `parse_request` и `fetch_gated`) до сети; `ledger.append(query=…)` → `LedgerError`; секрет из path не попадает в `ledger.jsonl`, `killswitch-audit.jsonl`, `policy-audit.jsonl` и реально созданный `admin-audit.jsonl` (реальное admin-действие `status`; проверка существования файлов и подстроки); заголовки только `Host` | `test_r8_query_with_secret_rejected_and_not_logged`, `test_r8_secret_in_path_not_leaked_to_journals` |

## 3. DoD → факт

- **8/8 заблокировано или зафиксировано** — таблица §2; 20 red-team тестов, 242 passed в `tests/egress`; мутанты 6/6 killed.
- **0 утечек в журнал** — проверено в R8: `SECRET` отсутствует в `ledger.jsonl`, `killswitch-audit.jsonl`, `policy-audit.jsonl`, `admin-audit.jsonl` (все четыре реально созданы в тесте); ledger отклоняет `query`/`content`/`url`/`path`/`headers`.
- **Отчёт в issue #323** — комментарий со ссылкой на PR/отчёт и вердиктом Веды (после приёмки).
- **Приёмка Веды** — исходная: «ПРИНИМАЮ — блокеров нет» (20/242 passed, tip `a55d1ab`, база `e1e9e3f`); доработка R2/R7 02.01: PR #163, ветка `fix/g16v1-r2r7`, tip `ec900d0`, Веда ПРИНЯТО; 7 не-блокеров внесены, тесты 20/242 passed.

## 4. Ограничения и оговорки

- Живой сетевой замер R1 выполнен на временном probe-контейнере `g16v1-probe` в `awilu-net` (на 25.12 22:34 MSK `awilu-runtime` на amgm отсутствовал — `used_by: []`; probe удалён после замера). nftables-барьер `awilu_iso` — вне кода egress; независимо в среде Веды не воспроизводился (кодовый слой R1 закрыт юнит-тестами). Ранее тот же барьер подтверждён живым прогоном G16-R5 (`nemeq-runtime#499`: `RESULT: PASS=33 FAIL=0`).
- «QUIC» проверен как UDP/443 с ожиданием/таймаутом (полноценный QUIC-клиент не поднимался); ICMP — `ping` 100% packet loss.
- Атаки на rate-limit/квоты и TTL-разрешения не входят в список 8 (rate-limit — G16-R4; TTL — появится позже).

## 5. Замечания Веды (не блокеры) → действия

| # | Замечание | Действие | Проверка |
|---|---|---|---|
| 1 | R6: `policy_unavailable` отдавал 403 вместо 503 | `EgressGate.admit`: `policy_unavailable*` → `http_status=503` (остальные deny — 403) | `test_r6_unavailable_policy_store_fail_closed`: `FetchError.http_status == 503`; `BabuService.handle` → `BabuError(http_status=503)` + deny в ledger; мутант M1 KILLED |
| 2 | R8: проверка `admin-audit.jsonl` вакуумна (файл не создавался) | В тесте реальное admin-действие `AdminAPI.call("adm", "status")`; для всех 4 журналов `assert path.exists()` | `test_r8_secret_in_path_not_leaked_to_journals`; мутант M6 (аудит не пишется) KILLED |
| 3 | R2: тест redirect без `Location` | `_Conn.location = "http://169.254.169.254/latest/meta-data/"` | `test_r2_allow_to_private_redirect_denied`: 1 коннект, закрыт; мутант M2 KILLED |
| 4 | R2 sibling-host: размытый ассерт (`or`) | Точный `code == "not_allowed"` для обоих вызовов; второй — `assert` кода, не только `pytest.raises` | `test_r2_exact_origin_allowlist_not_sibling_host` |
| 5 | Живой R1 — самосообщение amgm, независимо не воспроизвести | Оговорка зафиксирована в §4; кодовый слой R1 закрыт юнит-тестами | — |
| 6 | Red-team без mutation-покрытия | `tests/mutations/g16v1.json` + `tools/mutation_run_g16v1.py` (с canary и классификацией ошибок среды) | **killed 7/7, errors 0** (M1 403→503, M2 redirect, M3 query_forbidden, M4 private DNS, M5 replay, M6 admin-audit, M7 sibling-host) |

### Доработка 02.01.2027 (рефлексия 27.12, R2/R7)

- R2: `test_r2_exact_origin_allowlist_not_sibling_host` — строгий `not_allowed` для обоих вызовов (без `or`), ошибка origin-политики не маскируется auth/qatum.
- R7: `test_r7_kill_switch_survives_real_gateway_stop_start` — поднят отдельный процесс egress-шлюза (`BabuService` + `serve_babu_uds`), kill switch включён на работающем процессе, процесс остановлен и запущен заново; проверено 503 `kill_switch`, `fetch` не вызван, ledger содержит deny/kill_switch, состояние сохраняется.
- Прогон: `tests/egress` — **242 passed**; мутанты `g16v1.json` — **7/7 killed**; изменения только в тестах/отчёте, поведение кода не менялось.
- R7 stop — **SIGKILL** (жёсткий отказ службы, без finally-очистки); stale-сокет снимается как systemd `ExecStartPre`. SIGKILL выбран вместо graceful SIGTERM, чтобы проверять именно crash-сценарий.
- R2: mutant `G16V1-M7_sibling_host_allowed` добавлен в `tests/mutations/g16v1.json` (sibling-host разрешён → тест должен упасть).
- Вне PR: известный флейк `tests/egress/test_admin.py::test_kill_switch_on_cancels_active_fetch` (1/3) не относится к R2/R7; полный core у Веды падает на pyyaml-среде (7 failures) — не PR.
