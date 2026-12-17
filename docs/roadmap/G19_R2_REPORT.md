# G19-R2 (#370) — Idu → Hisabu: реальный reserve, 429, единый ledger

**Дата:** 2026-12-17 · **Автор:** Дедал · **Репозиторий:** `nemeq-core`
**Ветка:** `feat/g19-r2-idu-hisabu` · **PR:** #140 · **База:** `main` `7aa956c`
**Основание:** `docs/architecture/HISABU_ADR.md` v1.4 §3, §5, §7 (G19-R2);
issue `nemeq-runtime#370`; решение по квотам `state/DECISION_QUOTA_20261217.md`.
**Зависимость:** Hisabu G19-R1 (`PR #135`, merge `b4e7fdc`; блокеры Ады `PR #139`, merge `7aa956c`; issue #369 закрыт).

## 1. Итог

Собственный JSONL-ledger и in-memory `QuotaStore` Idu заменены адаптером к
Hisabu. Реальный резерв теперь создаётся в SQLite/WAL в одной транзакции
`BEGIN IMMEDIATE` (гонка check-then-act между процессами закрыта), а факт
расхода пишется в тот же ledger. Idu больше не ведёт второй ledger.

- `idu/quota.py` — адаптер: per-agent `Quota` → `Policies` Hisabu для
  `installation → subsystem(idu) → agent`; `reserve/mark_sent/commit/abort/
  sweep/reconcile`, маппинг `QuotaExceeded` → 429 и `QuotaStoreUnavailable`
  → 503; `call_id = request_id`, `attempt_id` — номер платной попытки.
- `idu/gateway.py` — `attempt_id` в `CallRequest`; `mark_sent` до вызова
  провайдера; таймаут оставляет резерв `sent/unknown` (ложный факт не
  пишется); успех/ошибка пишутся в единый ledger с `outcome` и
  `egress_call_id`; любой отказ reserve возвращается как `GatewayError`, а не
  исключение.
- `idu/server.py` — принимает `request_id`/`attempt_id`, маппит
  `QuotaStoreUnavailable` в 503, `ReservationConflict` — в 409.
- `idu/config.py`, `idu/__main__.py` — `hisabu_path`, `[gateway.quotas.*]`,
  `quota_default`; legacy `ledger_path` остаётся только источником импорта.
  При первом старте старый JSONL импортируется в Hisabu (идемпотентно), у
  Idu-строк приоритет при кросс-ledger дедупе.
- `hisabu/legacy.py` — импорт старого JSONL-ledger: `legacy_ref`,
  `attempt_id = line_no`, дедуп по `attempt_key`/`egress_call_id`,
  `overlaps_possible`, приоритет Idu (`prefer_new=True`).
- `hisabu/store.py` — аддитивно: `commit(..., outcome=, egress_call_id=)`
  (нужно Idu для `failed` и стабильного id выхода); R1-тесты при этом зелёные.

## 2. Замер

| Проверка | Команда | Результат |
|---|---|---|
| Целевой pytest (Idu + Hisabu) | `python3 -m pytest -o addopts="" -q tests/idu tests/hisabu` | **141 passed**, exit 0 |
| Только G19-R2 | `python3 -m pytest -o addopts="" -q tests/idu/test_g19_r2_idu_hisabu.py` | **11 passed**, exit 0 |
| Мутанты G19-R2 | `python3 tools/mutation_run_g19r2.py` | **killed 12/12, errors 0**, exit 0 |
| Lint | `python3 tools/lint.py` | **lint: 279 files ok**, exit 0 |
| Полный non-slow pytest | `python3 -m pytest -o addopts="" -q -m "not slow"` | **1497 passed, 2 failed, 30 skipped, 2 deselected**; 2 падения — baseline `SemLock PermissionError` в `tests/v1/test_harness_bindings.py` (на чистом `main` те же 2 failed, 40 passed) |
| p99 `reserve` (soak R1) | `python3 -m pytest -o addopts="" -q -s tests/hisabu/test_concurrency.py::test_p99_reserve_latency_on_busy_day` | **p99 1.19 мс**, p50 0.93 мс, p95 1.09 мс, max 2.58 мс (1000 фактов, 4 уровня scope), exit 0 |

### DoD #370

| Требование | Статус | Чем проверено |
|---|---|---|
| `reserve` реально резервирует, гонки check-then-act нет | сделано | `QuotaStore.reserve` делегирует в `Hisabu.reserve` (`BEGIN IMMEDIATE`); `test_two_stores_share_one_reservation_ledger`, `test_two_gateway_processes_share_reservation_and_limit`, `test_would_deny_sees_other_process_reservation`; мультипроцессная гонка 12 процессов — в R1 `tests/hisabu/test_concurrency.py` |
| `QuotaExceeded` → 429 + `Retry-After` | сделано | `test_http_429_with_retry_after`, `test_http_429_and_retry_after_on_hisabu_limit`, `test_quota_store_unavailable_is_fail_closed_and_http_503` |
| Ledger один | сделано | Idu не открывает JSONL на запись; `test_ok_call_writes_ledger`, `test_repeat_effect_not_duplicated`, `test_ledger_without_text_and_with_ids`; старый `ledger_path` только импортируется |
| Parity со старым ledger | сделано | `test_legacy_ledger_import_parity` (2 строки, 15 токенов, повторный импорт no-op), `test_legacy_import_priority_idu_over_harness` |
| Регрессия egress зелёная | сделано | `tests/idu/test_quota_e2e.py` входит в целевой прогон 139 passed |
| Таймаут не освобождает слот и не пишет ложный факт | сделано | `test_timeout_leaves_reservation_unknown` (`state=sent`, ledger пуст) |
| `request_id`/`attempt_id` доходят до ledger | сделано | `test_server_request_id_and_attempt_id_reach_hisabu` (`rid-1:2`) |
| `egress_call_id` и `outcome=failed` в ledger | сделано | `test_commit_records_outcome_and_egress_call_id` |

## 3. Умману и аудит

| Дата | № записи | Время (UTC) | Session | Статус | Строк |
|---|---:|---|---|---|---:|
| 2026-12-17 | 27 (`2026-12-17.jsonl`) | 14:36:58 | `ses_d7e7b7640ffekTLZr2rTSBHJ2x` | timeout, 120.5 с | 0 |
| 2026-12-17 | 28 (`2026-12-17.jsonl`) | 14:38:01 | `ses_d7b909eafffePWt10kK7s7OjI0` | timeout, 60.1 с | 0 |

Оба вызова — проверка доступности канала («ответь одним словом»), ответ пуст.
Параллельные вызовы Умману в том же журнале (G20/G22, 14:42–14:47) также
завершились timeout, то есть сервис был недоступен. Поэтому:

**retained_ummanu_lines / total_added_lines = 0 / 1820 (код, тесты, тулинг; отчёт не учитывается); Дедал 100% / Умману 0%.**

Правило ≥80% не выполнено по причине недоступности канала; код, тесты и
инструментарий написаны Дедалом. Аудит: `/home/daedalus/work/ummanu/
correspondence/2026-12-17.jsonl`, записи 27–28.

## 4. Ограничения и риски

1. **Полный pytest:** 2 падения `tests/v1/test_harness_bindings.py`
   (`multiprocessing.SemLock PermissionError`) — среда контейнера; на чистом
   `main` те же 2 падения. К R2 не относятся.
2. **Источник политик.** Снапшот квот сейчас строится из `idu.toml`
   (`[gateway.quotas.*]` / `quota_default`); HTTP-получение снапшота из
   apiserver — следующий шаг (не входило в DoD #370). Агент, не указанный в
   конфиге, получает явную политику без лимита (совместимость с прежним
   `QuotaStore`); отсутствие scope в снапшоте Hisabu по-прежнему fail-closed
   (`PolicyMissing`).
3. **Импорт legacy.** Выполняется при первом старте, если Hisabu-БД ещё нет;
   старый `ledger_path` не удаляется. Кросс-ledger дедуп — только по
   `attempt_key`/`egress_call_id`; строки без стабильного id импортируются обе
   (`overlaps_possible`).
4. **Таймаут.** Резерв остаётся `sent` и по TTL становится `unknown`; нужен
   `sweep`/`reconcile` (штатно вызывается при старте и в `reserve`). Это
   консервативно по ADR, но требует эксплуатационного внимания.
5. **R1-блокеры.** PR #139 (блокеры Ады) уже в `main` (`7aa956c`); ветка R2
   перебазирована поверх него, целевые тесты — 141 passed.

## 5. Воспроизводимость и артефакты

- В репозитории: `docs/roadmap/G19_R2_REPORT.md`, код `hisabu/legacy.py`,
  `idu/quota.py`, тесты `tests/idu/test_g19_r2_idu_hisabu.py`,
  `tests/hisabu/`, `tests/mutations/g19r2.json`, `tools/mutation_run_g19r2.py`.
- Локальные артефакты прогона: `/home/daedalus/work/g19r2-artifacts/` —
  `pytest_targeted.log`, `pytest_g19r2.log`, `pytest_full.log`,
  `pytest_p99.log`, `mutants_g19r2.log`, `lint.log`, `baseline_semlock.log`.

```bash
python3 -m pytest -o addopts="" -q tests/idu tests/hisabu
python3 -m pytest -o addopts="" -q tests/idu/test_g19_r2_idu_hisabu.py
python3 tools/mutation_run_g19r2.py
python3 tools/lint.py
python3 -m pytest -o addopts="" -q -m "not slow"
```
