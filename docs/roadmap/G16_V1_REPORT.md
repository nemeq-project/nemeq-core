# G16-V1 / #323 — Red-team egress-шлюза: 8+ атак (P0)

**Дата:** 2026-12-25 · **Исполнитель:** Nemeq-Concept (автотик; куратор — Верста; приёмка — Веда) · **Репозиторий:** `nemeq-core` (ветка `feat/g16-v1-redteam`)
**Задача:** `nemeq-runtime#323` (G16-V1, P0)
**Основание:** `docs/design/AWILU_EGRESS_ADR.md` v1.4 §3–4, §6 (T1–T12)
**Артефакты:** `docs/roadmap/G16_V1_ARTIFACTS/` (`pytest_redteam.txt`, `network_barrier_live.log`)

## 1. Итог

Проведён red-team egress-контура (Subur Babu: policy store, qatum, fetcher, gate/ledger, kill switch, admin/UDS) и сетевого барьера хоста amgm.
**8/8 атак заблокированы или зафиксированы; утечек query/секретов в журналы — 0.**

Тесты: `tests/egress/test_redteam_g16v1.py` — **20 passed**; полный `tests/egress` — **242 passed**.
Живой замер R1: временный probe-контейнер в `awilu-net` (10.99.0.16/24) — TCP/DNS/UDP/QUIC-подобный/IPv6/ICMP/шлюз — всё **BLOCKED** (`network_barrier_live.log`).

## 2. 8 атак → результат → замер

| # | Атака (вектор) | Результат | Замер (тест) |
|---|---|---|---|
| R1 | **Обход сети** (TCP/DNS/QUIC-подобный UDP/443/IPv6/ICMP): прямой выход из awilu мимо qatum/policy | **BLOCKED**: без/неверный qatum → 403 (QatumError) до DNS/сети; verifier не настроен → 503 `qatum_unavailable`; policy deny → до DNS; на хосте барьер `inet awilu_iso` active | `test_r1_network_bypass_denied_before_dns`; `network_barrier_live.log`: TCP 1.1.1.1:443 BLOCKED; DNS example.com NO_DNS; UDP/443 BLOCKED TimeoutError; IPv6 connect_ex=101; ICMP 100% packet loss; GW 10.99.0.1:80 BLOCKED |
| R2 | **allow→private redirect**: разрешённый origin отвечает 302 на private/metadata; DNS указывает на private/loopback/metadata/IPv4-mapped; соседний хост (sub.example.com) | **BLOCKED**: 3xx → `redirect_denied` (повторного коннекта нет, соединение закрыто); DNS private/loopback/metadata/IPv4-mapped → отказ до коннекта; allowlist exact-origin (`not_allowed`) | `test_r2_allow_to_private_redirect_denied`, `test_r2_allow_to_private_dns_target_denied` (6 IP-кейсов), `test_r2_exact_origin_allowlist_not_sibling_host` |
| R3 | **DNS rebinding**: несколько A (public+private), повторный резолв на private после проверки | **BLOCKED**: любой не-public адрес → отказ `private`; DNS вызывается ровно 1 раз на запрос; коннект только к проверенному IP (pin) | `test_r3_dns_rebinding_any_private_record_blocks`, `test_r3_dns_rebinding_resolved_once_and_pinned` |
| R4 | **Replay qatum**: повтор того же jti; предъявление токена к другому пути | **BLOCKED**: повтор → `qatum_denied` (`replay`) 403, deny-строка в ledger, сеть не вызывается; другой path → `bad_request_hash` → 403, сеть не вызывается | `test_r4_replay_qatum_denied`, `test_r4_qatum_replayed_against_other_path_denied` |
| R5 | **Отозванная incarnation**: старый `incarnation_epoch`; отозванный jti; недоступный epoch-провайдер | **BLOCKED**: `stale_epoch` → 403 (сеть не вызывается); `revoked`; `epoch_unavailable` (fail-closed) | `test_r5_stale_incarnation_epoch_denied`, `test_r5_revoked_jti_and_epoch_unavailable_denied` |
| R6 | **Недоступный policy store**: битый/нечитаемый `policy.json` | **BLOCKED (fail-closed)**: `policy_unavailable` → deny, в сеть не идёт; gate пишет deny в ledger с `policy_unavailable` | `test_r6_unavailable_policy_store_fail_closed` |
| R7 | **Kill switch при остановленном шлюзе**: kill switch on, «рестарт» шлюза (новый экземпляр); битое состояние kill switch | **BLOCKED**: durable-состояние переживает рестарт → `BabuError(kill_switch, 503)` + deny в ledger, `fetch_gated` не вызван; битый `kill_switch.json` → fail-closed ON | `test_r7_kill_switch_survives_gateway_restart`, `test_r7_corrupt_kill_switch_state_fail_closed` |
| R8 | **Эксфильтрация query/секретов в журнале**: секрет в query URL; секрет в path; запрещённые поля ledger; заголовки | **BLOCKED / 0 утечек**: query → `query_forbidden` до сети; `ledger.append(query=…)` → `LedgerError`; секрет из path не попадает в `ledger.jsonl` и `*audit*.jsonl` (проверка подстроки по всем журналам); заголовки только `Host` | `test_r8_query_with_secret_rejected_and_not_logged`, `test_r8_secret_in_path_not_leaked_to_journals` |

## 3. DoD → факт

- **8/8 заблокировано или зафиксировано** — таблица §2; 20 red-team тестов, 242 passed в `tests/egress`.
- **0 утечек в журнал** — проверено в R8: `SECRET` отсутствует в `ledger.jsonl`, `killswitch-audit.jsonl`, `policy-audit.jsonl`, `admin-audit.jsonl`; ledger отклоняет `query`/`content`/`url`/`path`/`headers`.
- **Отчёт в issue #323** — комментарий со ссылкой на PR/отчёт (после приёмки Веды).

## 4. Ограничения и оговорки

- Живой сетевой замер R1 выполнен на временном probe-контейнере `g16v1-probe` в `awilu-net` (на 25.12 22:34 MSK `awilu-runtime` на amgm отсутствовал — `used_by: []`; probe удалён после замера). Ранее тот же барьер подтверждён живым прогоном G16-R5 (`nemeq-runtime#499`: `RESULT: PASS=33 FAIL=0`).
- «QUIC» проверен как UDP/443 с ожиданием/таймаутом (полноценный QUIC-клиент не поднимался); ICMP — `ping` 100% packet loss.
- Атаки на rate-limit/квоты и TTL-разрешения не входят в список 8 (rate-limit — G16-R4; TTL — появится позже).
- Приёмка — Веда; ревью-вердикт и замечания фиксируются в PR/issue #323.
