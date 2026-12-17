# ADR: Hisabu — единый учёт и резерв LLM-квот (модуль nemeq-core)

**Дата:** 2026-12-17 · **Автор:** Верста · **Статус:** v1.4 (правки по ревью Ады: attempt_key/egress_call_id как стабильный id попытки; кросс-ledger дедуп только по нему)
**Основание:** поручение Повелителя 17.12 (квоты LLM) и решение `state/DECISION_QUOTA_20261217.md` (валидация Ады, Веды, Гермеса): **не** «все квоты в новый Subur в runtime»; узкий вариант — политики в `apiserver`, единый учёт/резерв LLM-квот — **модуль Hisabu** в `nemeq-core`, не сетевой сервис и не HTTP-хоп.
**Имя:** рабочее **Hisabu** (`hisabu`; аккад. «счёт, расчёт», для ledger/расчёта; 2 из 3 экспертов). Запасные: `Šīmtu`/`simtu` (предел/норма), `Zīztu`/`ziztu` (доля). Словарную форму и значение до ратификации сверить по словарю; «квота» как перевод не заявлять.
**Задачи:** `nemeq-runtime#368` (D1, этот ADR), `#369` (R1 модуль), `#370` (R2 Idu → Hisabu), `#371` (R3 llm-gateway → Hisabu), `#372` (R4 admin read-model), `#373` (V1 приёмка).

## 1. Что уже есть (факты)

- **`nemeq-core/idu/quota.py` — `QuotaStore`:** ledger append-only JSONL (fsync, 0600), `Quota(max_tokens_per_day, max_requests_per_day, max_tokens_per_call)`, `Reservation` (in-memory `_reservations`, `reservation_id`, `expires_at`), `reserve()` — **проверка + запись резерва в памяти процесса** под `threading.Lock`; `commit_reservation()`/`rollback()`; `commit(record)` — факт в ledger; `would_deny()`. Сутки — UTC-полночь. Резервы — **только в памяти одного процесса** → между процессами (Idu + gateway + рестарты) резервы не видны; `reserve` = check-then-act без межпроцессной атомарности.
- **`nemeq-harness/src/nemeq_harness/llm/quota.py` — дубль `QuotaStore`:** `reserve()` только проверяет (без резерва), `commit(record)` в ledger; отдельный ledger и счётчики — двойной учёт одних и тех же вызовов.
- **`apiserver`:** ресурс `quotas` (`resources.py`, `/apis/.../quotas`, admission 429) — политики/квоты admission (Epishu и т.п.); остаются владельцем своих квот.
- **Mudu budget (₽, max_tokens, seconds)** — другой домен (деньги); остаётся у Mudu, в MVP не переносится (интерфейс ledger расширяемый — тип счётчика).
- **`kalam-llm`** (SDD v0.4): логический LLM-endpoint с иерархией `installation → subsystem → agent → incarnation`; в MVP иерархия берётся как основа схемы scope; для каждого scope — один активный владелец (enforcement).
- **rooms/SLO, контекст** — свои лимиты у своих владельцев; не переносятся.

## 2. Решение

- **Hisabu — модуль в `nemeq-core`** (`hisabu/`), импортируемый в процесс владельца (Idu / llm-gateway), **без отдельного сервиса, HTTP и UDS-хопа** на горячем пути. Один **writer + ledger** на installation/Kalam (single-writer).
- **Политики** — источник истины `apiserver` (`quotas` + профиль LLM-лимитов); Hisabu получает снапшот политик с `policy_version` и при `reserve` проверяет **всю цепочку scope** атомарно: `used + reserved + estimate ≤ limit` на каждом уровне; лимит дочернего не отменяет родительский.
- **Хранилище:** SQLite **WAL** (единственный файл БД `hisabu.sqlite` на installation; `synchronous=FULL`), файл `0600`, каталог `0700`. Запись — короткие транзакции `BEGIN IMMEDIATE` (писатель на момент транзакции один; между процессами сериализует сам SQLite, `busy_timeout` 5 с → при таймауте `DbBusy`). `flock` на горячем пути не используется и второй процесс **не** запрещается: Idu и llm-gateway — обычные клиентские процессы, пишущие в общий ledger (каждый — свой scope; installation-уровень общий, транзакции сериализуются SQLite). «Один writer» в решении = **один ledger/владелец данных на installation**, а не один процесс; `flock` допустим только на миграции/импорте. Ledger — append-only таблица `ledger`; резервы — таблица `reservations`. Обоснование SQLite/WAL: атомарность check+reserve в одной транзакции между процессами, durable после `kill -9`, меньше кода, чем свой WAL-журнал; JSONL-формат ledger для чтения/экспорта — проекция.
- **Клиенты MVP:** Idu (свой `QuotaStore` → Hisabu) и llm-gateway/harness (дубль `QuotaStore` удалить); apiserver отдаёт 429 при reserve-fail (LLM-вызов); `kalam-llm` — потребитель политик; после миграции scope — клиент Hisabu, один активный владелец на scope. Два авторитетных ledger одновременно не допускаются.
- **Не входит:** admission-квоты, Mudu budget, rooms/SLO, лимиты контекста; ₽ как лимит, RPM, concurrency, автономные offline-leases, HA, сложные overrides, новый UI; admin read-model — R4 (`#372`).

## 3. Контракт Hisabu

### 3.1 API (Python, модуль)

```python
class Hisabu:
    def __init__(self, path, *, policies=None, policy_version="", clock=time.time,
                 default_ttl_s: float = 300.0, max_call_timeout_s: float = 120.0) -> None
    def reserve(self, *, call_id: str, attempt_id: int = 0, scope_chain: tuple[Scope, ...],
                estimated_tokens: int, ttl_s: float | None = None) -> Reservation
    def mark_sent(self, reservation_id: str) -> None      # ПЕРЕД отправкой провайдеру (begin_intent)
    def commit(self, reservation_id: str, *, usage: Usage, pricing_version: str = "") -> None
    def abort(self, reservation_id: str, reason: str = "") -> None
    def sweep(self, now: float | None = None) -> list[Reservation]      # TTL → expired|unknown
    def reconcile(self, reservation_id: str, *, outcome: str, usage: Usage | None = None) -> None
    def usage(self, scope: Scope, *, since: float | None = None) -> UsageSummary
    def set_policies(self, policies: Policies, *, version: str) -> None  # снапшот apiserver
```

- **Идемпотентность и стабильный id попытки:** ключ резерва — **`(call_id, attempt_id)`** (`call_id` = `request_id` клиента; `attempt_id` — номер платной попытки: 0 — первая; клиент задаёт; ретрай того же HTTP-запроса обязан передать тот же `attempt_id`, новая платная попытка — `attempt_id+1`). **`attempt_key = f"{call_id}:{attempt_id}"`** — стабильный идентификатор конкретной платной попытки; он же пишется в `ledger.attempt_key`. Idu дополнительно сохраняет в ledger **`egress_call_id`** (id egress-lease/reservation конкретного выхода к провайдеру) и передаёт его в harness-ответе/заголовке; harness пишет `egress_call_id` в свой ledger. Повторный `reserve` с той же парой возвращает существующий `reservation_id` (без второго списания/резерва); новая пара — новый резерв. `commit`/`abort` идемпотентны по `reservation_id`: повтор с тем же результатом — no-op; с другим — `ReservationConflict` (сохраняется первый).
- **Момент отправки:** `mark_sent(reservation_id)` вызывается клиентом **до** отправки запроса провайдеру (аналог `begin_intent` до действия: `reserve → mark_sent → провайдер → commit`; `abort` — только до `mark_sent`). Сбой после `mark_sent` и до фактической отправки трактуется консервативно (`unknown` → `reconcile`), чтобы не освободить возможный расход. Если `mark_sent` не вызван — считается, что отправки не было.
- **Ошибки:** `QuotaExceeded(scope, metric, used, requested, retry_after)` (retry_after — секунды до UTC-полуночи для суточных), `ReservationExpired`, `ReservationUnknown`, `PolicyMissing` (fail-closed: без политик/лимитов платный вызов запрещён), `DbBusy` (таймаут `busy_timeout`), `ReservationConflict`.
- **Метрики MVP:** `tokens_per_day` (prompt+completion+reasoning; cached — отдельным полем, в total не входит, если так считает провайдер), `requests_per_day`, `max_tokens_per_call`; `null ≠ 0` (нет лимита ≠ лимит 0); отрицательные/NaN — отказ `InvalidUsage`.
- **Usage:** `prompt_tokens, completion_tokens, reasoning_tokens, cached_tokens, total_tokens`; cost + `pricing_version` в ledger (для отчётов, не лимит); `policy_version` и `pricing_version` — в каждой записи ledger/reservation.

### 3.2 Схема SQLite (WAL)

```sql
reservations(reservation_id TEXT PK, call_id TEXT, attempt_id INTEGER,
             UNIQUE(call_id, attempt_id),
             scope_chain TEXT, agent TEXT, incarnation TEXT, estimated_tokens INTEGER,
             state TEXT,  -- reserved|sent|committed|aborted|expired|unknown
             created_at REAL, sent_at REAL, expires_at REAL, policy_version TEXT)
ledger(seq INTEGER PK AUTOINCREMENT, ts REAL, reservation_id TEXT, call_id TEXT, attempt_key TEXT,
       egress_call_id TEXT, legacy_ref TEXT,
       scope_chain TEXT, tokens_prompt INTEGER, tokens_completion INTEGER,
       tokens_reasoning INTEGER, tokens_cached INTEGER, total_tokens INTEGER,
       requests INTEGER, cost REAL, currency TEXT, pricing_version TEXT,
       policy_version TEXT, outcome TEXT)  -- ok|failed|cached|reconciled
```
Транзакция `reserve`: `BEGIN IMMEDIATE` → чтение `ledger`+`reservations` (за сутки UTC по каждому scope цепочки) → проверка всех уровней → `INSERT reservations (state=reserved)` → `COMMIT` (fsync). `mark_sent`: `BEGIN IMMEDIATE` → `state=reserved→sent, sent_at=now` → `COMMIT`. Вызов провайдера — **вне транзакции**; блокировка БД на время вызова не держится. `commit`: `BEGIN IMMEDIATE` → допустим только из `state in (reserved, sent, unknown)`; из `expired` → `ReservationExpired` (отправки не было, факт не пишется); `committed` — идемпотентно (тот же результат — no-op, другой — `ReservationConflict`); `aborted` → `ReservationConflict` → `UPDATE state=committed` + `INSERT ledger` → `COMMIT`. `abort`: `BEGIN IMMEDIATE` → только из `state=reserved` (отправка точно не начата); из `sent`/`unknown` → `ReservationConflict` (после `mark_sent` отправка возможна — закрывать только `commit` или `reconcile`); `UPDATE state=aborted` (в ledger не пишется).

## 4. Жизненный цикл резерва, TTL, отказ, reconcile

```
reserve ──▶ reserved ──mark_sent──▶ sent ──commit──▶ committed  (+ ledger, факт расхода)
                │                     └─ TTL истёк ──▶ unknown ──reconcile──▶ committed|expired
                │                                       (отправка возможна/была; слот НЕ освобождён)
                ├─ abort (только reserved) ──▶ aborted (отправки не было, ledger нет)
                └─ TTL истёк (mark_sent НЕ вызывался) ──▶ expired (слот освобождён; commit запрещён)
```

- **Правило TTL/`sweep`:** `sweep()` выбирает резервы с `expires_at ≤ now`: `state=reserved` (и `sent_at IS NULL`) → **`expired`** (слот освобождён; `commit`/`abort` для `expired` запрещены: `ReservationExpired`); `state=sent` (или `sent_at IS NOT NULL`) → **`unknown`** (лимит не освобождается до `reconcile`; `abort` запрещён — только `commit` с фактом или `reconcile(not_consumed)`). Момент отправки фиксирует `mark_sent` ДО вызова провайдера; без `mark_sent` отправки не было. `ttl_s ≥ max_call_timeout_s`; `ttl_s < max_call_timeout_s` → `InvalidConfig`.
- **Поздний commit:** после TTL/`unknown` `commit` всё равно записывает фактический расход (ledger, `outcome=reconciled`/`late`), резерв закрывается; двойного списания нет (идемпотентность `reservation_id`). Для `expired` (mark_sent не вызывался) `commit` отклоняется (`ReservationExpired`); для `sent`/`unknown` `abort` отклоняется (`ReservationConflict`).
- **reconcile:** `reconcile(reservation_id, outcome=consumed|not_consumed, usage)` — ручная/провайдерская сверка `unknown`; `not_consumed` освобождает, `consumed` — пишет факт; `unknown` без решения остаётся учтённым (консервативно).
- **Отказ/деградация:** при недоступности/ошибке Hisabu новые платные вызовы **запрещены** (fail-closed: `QuotaStoreUnavailable` → 503/429 по контракту gateway); уже отправленные вызовы доходят до `commit`/`reconcile`. `sweep()` — при старте и периодически.
- **Revoke/смена политики:** `set_policies` с новой `policy_version` блокирует новые `reserve`, если лимит стал 0/меньше; действующие резервы живут до TTL (не отменяются); уменьшение лимита ниже `used` → новые вызовы deny, пока окно не сбросится.
- **Полночь UTC:** граница окна — UTC-полночь; `retry_after` в `QuotaExceeded`; резервы и ledger привязаны к `ts` (UTC), не к локальному времени.

## 5. Миграция и переключение (single-writer)

1. **Тень:** Hisabu включён в режиме shadow-compare (без enforcement): считает те же вызовы; сравнение старых итогов (Idu/harness ledger) и Hisabu по scope/суткам; расхождения — в отчёт. Старые ledger не меняются.
2. **Import (кросс-ledger и внутри ledger):**
   - **Внутри одного ledger:** миграционный ключ — `legacy_ref = "<ledger>:<line_no>"` (номер строки исходного JSONL; поле `legacy_ref` в ledger/reservations), `call_id = request_id` (или `legacy:<line_no>`), `attempt_id = line_no` (не 0): разные платные попытки с одним `request_id` (ретраи) **не сливаются**.
   - **Между ledger (копия хопа vs отдельная попытка):** сопоставление **только по стабильному id конкретной попытки** — `attempt_key` (`call_id:attempt_id`) или `egress_call_id` (id egress-lease/reservation, который Idu пишет в ledger и передаёт в harness). Если у строки harness и строки Idu совпадает `egress_call_id` (или `attempt_key`) — это **копия одного вызова** (harness → Idu): harness-строка не импортируется (`audit: import_duplicate_skipped`, причина `hop_copy`), приоритет — Idu. **Если стабильного id нет или он различается — обе строки импортируются** (даже при общих `request_id` и `agent`): отбрасывание по `(request_id, agent)` запрещено; пересечение помечается в отчёте `legacy_overlap_possible` для ручной сверки, но не отбрасывается. Отдельная платная попытка с тем же `request_id` (другой `attempt_id`/`attempt_key` или другой `egress_call_id`) импортируется целиком.
   - Dedupe импорта/отката — по `(legacy_ref)` + UNIQUE `(call_id, attempt_id)`; повторный импорт той же строки — no-op; расхождение суммы при откате — в аудит. После импорта счётчики совпадают (parity-отчёт: Idu-ledger + harness-only строки).
   - Тесты импорта (R2/R3): (1) одинаковый `egress_call_id`/`attempt_key` в Idu и harness → одна запись (`hop_copy`, audit); (2) разные попытки с общими `(request_id, agent)`, но разными `attempt_key`/`egress_call_id` (в т.ч. Idu-попытка и harness-попытка) → **обе** записи; (3) строки без стабильного id → обе импортируются, `legacy_overlap_possible` в отчёте; (4) два attempt в одном ledger с одним `request_id` → обе записи; (5) harness-only `request_id` → импортируется; (6) повторный импорт — no-op.
3. **Cutover по одному scope:** сперва Idu (остановить новые вызовы на scope → дождаться/закрыть резервы → переключить writer → включить enforcement), затем llm-gateway (дубль `QuotaStore` удалить). Один активный владелец на scope.
4. **Откат:** выключить Hisabu-писателя → слить накопленный расход обратно в старый ledger (с dedupe) → переключить writer; данные не теряются и не удваиваются.

## 6. Угрозы и меры

| Угроза | Мера |
|---|---|
| Гонка check-then-act (два вызова на один остаток) | `BEGIN IMMEDIATE` (сериализация SQLite) + резерв в той же транзакции; один ledger; тест «параллельные не превышают» (в т.ч. два процесса) |
| Двойной учёт ретраев | ключ `(call_id, attempt_id)` (UNIQUE): ретрай того же запроса → тот же резерв; новая платная попытка — `attempt_id+1`; идемпотентные `reserve/commit/abort` |
| Неясно, была ли отправка при TTL | `mark_sent` до отправки: TTL по `reserved` → `expired`, по `sent`/`sent_at` → `unknown` (не освобождается) |
| `kill -9` / рестарт | SQLite WAL + `synchronous=FULL`; резервы durable; `sweep` после рестарта; тест kill -9 + replay |
| `reserve` → отправка → таймаут | TTL переводит в `unknown`, не освобождает; `reconcile`; поздний `commit` пишет факт один раз |
| `max_tokens/call` обход через оценку | `estimated_tokens ≤ max_tokens_per_call`; жёсткий потолок у провайдера (max_tokens в запросе); оценка — мягкий лимит |
| Невалидные числа | отрицательные/NaN/Inf/не-int → `InvalidUsage`/`InvalidConfig`; `null ≠ 0`; переполнение — SQLite INTEGER (64-bit) + проверка диапазона |
| Доступ к данным | файл `0600`, каталог `0700`, сервисный UID; один writer; секреты не хранятся |
| Устаревшие политики | `policy_version` в записях; расхождение снапшота → отказ `PolicyStale` (новые reserve deny до обновления) |
| Несколько процессов пишут в ledger | один файл SQLite WAL; `BEGIN IMMEDIATE` + `busy_timeout` сериализует писателей между процессами (при таймауте `DbBusy`); второй enforcement-владелец на scope запрещён политикой/конфигом cutover; parity-тест после переключения |

## 7. Этапы G19 и DoD

| ID | Issue | Содержание | DoD (замер) |
|---|---|---|---|
| G19-D1 | `#368` | этот ADR | документ, ревью Ады |
| G19-R1 | `#369` | модуль `nemeq-core/hisabu/`: SQLite WAL, `reserve/commit/abort/sweep/reconcile`, иерархия scope, lease/TTL, `policy_version`/`pricing_version`, идемпотентность | тесты: параллельные не превышают; ретраи не удваивают; kill -9 + replay; expiry+late commit; revoke; p99 добавленной задержки ≤10 мс (soak) |
| G19-R2 | `#370` | Idu → Hisabu: убрать свой `QuotaStore` (или перевести в адаптер), реальный `reserve` (закрыть гонку check-then-act), shadow-compare, cutover | тесты Idu на Hisabu; parity со старым ledger; 429/QuotaExceeded; регрессия egress зелёная |
| G19-R3 | `#371` | llm-gateway/harness → Hisabu: удалить дубль `QuotaStore`, `reserve`/`commit` через Hisabu, shadow-compare, cutover | тесты harness; дубль удалён (grep 0); один writer на scope |
| G19-R4 | `#372` | admin read-model: сводка квот/расхода (apiserver quotas + Hisabu usage), read-only | API/отчёт с числами; admin-only; тест 403 для не-админа |
| G19-V1 | `#373` | приёмка: параллельные/ретраи/kill -9/expiry/revoke/p99 ≤10 мс | отчёт с числами, тесты и мутанты |

## 8. Затрагиваемые репозитории

- `nemeq-core`: `hisabu/` (новый модуль), `idu/quota.py` (R2), `apiserver` (политики/429 — R2/R4), `docs/architecture/HISABU_ADR.md`.
- `nemeq-harness`: `src/nemeq_harness/llm/quota.py`/`gateway.py` (R3).
- `nemeq-runtime`: изменений нет (квоты LLM — не домен runtime).
