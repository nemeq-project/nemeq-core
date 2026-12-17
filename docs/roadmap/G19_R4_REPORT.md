# G19-R4 / #372 — admin read-model квот/расхода

**Дата:** 2026-12-17, 14:30–15:15 UTC · **Автор:** Дедал · **Репозиторий:** `nemeq-core`
**Задача:** `nemeq-runtime#372` (G19-R4, P1)
**Основание:** `docs/architecture/HISABU_ADR.md` v1.4 §2, §3.2, §7;
`docs/acceptance/V1_CHECKLISTS.md` §2 п.10
**Код:** PR `nemeq-core#138` (ветка `feat/g19-r4-admin-readmodel`, код-коммиты `e7a8fdd`, `fb48664`, `352b135`)
**Артефакт:** `docs/roadmap/G19_R4_REPORT.md`; доказательства —
`docs/roadmap/G19_R4_ARTIFACTS/README.md`

## 1. Итог

Добавлен admin-only read-only endpoint:

```
GET /apis/nemeq.io/v1alpha1/admin/read-model
```

Одним ответом он отдаёт:

- **apiserver quotas** — публичная проекция `Quota` (allowlist `spec`/`status`, сортировка по имени);
- **Hisabu usage** — расход из `hisabu.sqlite` (схема `HISABU_ADR.md` §3.2) за текущие
  UTC-сутки и активные резервы;
- **totals** — количество квот, запросы, токены, стоимость, зарезервированные
  запросы/токены.

Доступ — только глобальный `role=admin` (scope `*`). Не-админ получает `403`;
запрос без BFF-сессии — `401`. GET ничего не пишет: store (`rev` и файлы) и
`hisabu.sqlite` не меняются. БД открывается только `mode=ro`. При отсутствии/ошибке
Hisabu-БД endpoint остаётся доступным и отдаёт квоты с `usage.available=false`
(причина в `usage.reason`), а не 500.

По ревью Ады: `Quota.spec`/`status` проходят allowlist с рекурсивным фильтром
секретных ключей (точный `tokens` разрешён; `access_tokens`/`refresh_tokens`
отсекаются); при смешанных валютах `usage.totals.cost = null`, разбивка —
`cost_by_currency`.

## 2. Код

| Файл | Строк | Содержание |
|---|---:|---|
| `apiserver/readmodel.py` | 408 | SQLite-reader Hisabu (`mode=ro`), валидация схемы/scope-chain, агрегация ledger/reservations, allowlist `Quota`, `cost_by_currency`, `is_global_admin`, сборка ответа |
| `apiserver/handlers.py` | +17 | `Api.read_model`; опции `hisabu_db`, `clock` |
| `apiserver/routes.py` | +8 | псевдо-ресурс `/admin/read-model`, `GET`-only |
| `apiserver/server.py` | +2 | диспетчеризация `read_model` |
| `apiserver/__main__.py` | +1 | проводка `NEMEQ_HISABU_DB` |
| `apiserver/openapi.py` | +12 | путь и операция `getAdminReadModel` |
| `API_SCHEMA.md` | +3 | контракт endpoint |
| `tests/v1/test_g19_r4_admin_readmodel.py` | 424 | 11 тестов: числа, RBAC/401, read-only, отсутствие/битая БД, границы окна, invalid scope, allowlist секретов, смешанные валюты, интеграция с реальным Hisabu |
| `tests/mutations/g19r4.json` | 93 | 13 мутантов |
| `tools/mutation_run_g19r4.py` | 116 | раннер мутантов G19-R4 |
| `tests/p0/test_openapi.py`, `test_api_http.py` | +2/−1 | счётчик путей 17→18 и проверка нового пути |

Код+тесты+мутанты/раннер (без `docs/roadmap` и `API_SCHEMA.md`): **+1085 / −2**,
из них 11 новых тестов и 13 мутантов.

## 3. Соответствие DoD #372 и приёмке V1 §2 п.10

| Требование | Реализация | Замер |
|---|---|---|
| `GET` read-model с числами (apiserver quotas + Hisabu usage) | `Api.read_model` + `build_admin_read_model` | `sample_response.json`: 2 квоты, 3 запроса, 220 токенов, 1.75 RUB, 3 активных резерва на 90 токенов |
| только admin | `is_global_admin`: `role=admin`, `scope=*`, verb `get` | `test_read_model_rbac_admin_only`: `root-get` → 200; `vera` (`ops`), `opsadmin` (`admin_epishu`), `scoped` (admin на `epishu/aura`), unknown → 403 |
| без сессии 401 | общий BFF-auth до обработчика | `test_read_model_requires_bff_session`: без `Authorization` → 401; admin-токен → 200; user-токен → 403 |
| read-only, мутаций нет | `mode=ro`; в `Api.read_model` нет `store.put`; резервы только читаются | `test_read_model_is_read_only`: `rev`, sha256 всех файлов store и sha256 `hisabu.sqlite` до/после совпадают |
| Hisabu usage | читает `ledger`/`reservations` по ADR-схеме; UTC-полночь; активные резервы как в Hisabu | `test_admin_read_model_returns_quota_and_hisabu_numbers`; интеграция с реальным `hisabu` — 11 passed |
| read-only семантика HTTP | `POST /admin/read-model` → 405 | `test_read_model_rbac_admin_only` |
| пустая/битая БД не роняет экран | `available=false` + `reason`/`detail`, `200` | `test_read_model_without_hisabu_db_still_lists_quotas`, `test_usage_schema_mismatch_is_reported` |
| ревью Ады: секреты/неизвестные поля `Quota` не выводятся | allowlist `spec`/`status` + `_safe_value` (глубина ≤4, ключи secret/token/password/api_key/qatum) | `test_readmodel_quota_allowlist_no_secrets`: ровно allowlist-поля, `secret`/`token`/`api_key`/`extra_field` отсутствуют |
| ревью Ады: смешанные валюты не суммируются | `cost=null` при >1 валюте, `cost_by_currency` по валютам | `test_readmodel_cost_by_currency_no_cross_currency_sum`: RUB+USD → `cost: null`, `{"RUB": 1.75, "USD": 2.0}` |
| ревью Ады (раунд 2): вложенные `access_tokens`/`refresh_tokens` отсекаются | точный ключ `tokens` разрешён; остальные ключи с подстрокой `token` фильтруются | `test_readmodel_quota_allowlist_no_secrets`: `AT-SECRET`/`RT-SECRET` отсутствуют, `used` = `{"tokens": 1}` |

## 4. Замеры

Замеры — на head PR #138 (`352b135`), после merge G19-R1; последующие
merge в main (G19-R2) код R4 не меняли.

| Проверка | Команда | Результат |
|---|---|---|
| Целевые (R4 + OpenAPI + HTTP + arch_paths) | `python3 -m pytest -o addopts="" -q tests/v1/test_g19_r4_admin_readmodel.py tests/p0/test_openapi.py tests/p0/test_api_http.py tests/p0/test_arch_paths.py` | **42 passed**, exit 0 |
| R4 с реальным Hisabu (G19-R1 уже в main) | `python3 -m pytest -o addopts="" -q tests/v1/test_g19_r4_admin_readmodel.py` | **11 passed**, exit 0 |
| Полный non-slow | `python3 -m pytest -o addopts="" -q -m "not slow"` | **1496 passed, 2 failed, 30 skipped, 2 deselected** (123.09 s) |
| Baseline-падения | те же 2 теста на чистом `main` (`nc-g22r3-core`, `bb8caeb`) | **2 failed**; `PermissionError` в `multiprocessing.synchronize` (`test_harness_bindings`) |
| Мутанты G19-R4 | `python3 tools/mutation_run_g19r4.py` | **13/13 killed, errors 0**, exit 0 |
| Lint | `python3 tools/lint.py` | **279 files ok**, exit 0 |

Оба падения полного прогона — среда (семафоры `multiprocessing` недоступны),
файлы R4 не импортируют. Подробности — в `G19_R4_ARTIFACTS/`.

## 5. Контракт endpoint

Ответ (пример — `G19_R4_ARTIFACTS/sample_response.json`):

```json
{
  "apiVersion": "nemeq.io/v1alpha1",
  "kind": "AdminReadModel",
  "readOnly": true,
  "generatedAt": "2026-12-17T12:00:00Z",
  "window": {"since": 1797465600.0, "until": 1797508800.0,
             "sinceUTC": "2026-12-17T00:00:00Z", "untilUTC": "2026-12-17T12:00:00Z"},
  "quotas": {"source": "apiserver", "total": 2, "items": []},
  "usage": {
    "source": "hisabu", "available": true, "reason": null, "detail": null,
    "totals": {"requests": 3, "prompt_tokens": 160, "completion_tokens": 50,
               "reasoning_tokens": 10, "cached_tokens": 5, "total_tokens": 220,
               "cost": 1.75, "cost_by_currency": {"RUB": 1.75},
               "currencies": ["RUB"], "invalid_scope_rows": 0},
    "items": [],
    "reservations": {"active": {"requests": 3, "tokens": 90},
                     "by_state": {}, "stale_reserved": {"requests": 1, "tokens": 60},
                     "items": []}
  },
  "totals": {"quotas": 2, "requests": 3, "total_tokens": 220, "cost": 1.75,
             "reserved_requests": 3, "reserved_tokens": 90}
}
```

- Окно — `[UTC-полночь, now]`; строки ledger вне окна не учитываются.
- `requests` — сумма колонки `requests` (NULL трактуется как 1).
- `scope_chain` — JSON-цепочка `[[kind,id],...]`; невалидная цепочка не теряется:
  строка учитывается, `scope_valid=false`, `invalid_scope_rows++`.
- Резервы: `active` = `sent`/`unknown` плюс `reserved` с `expires_at > now`;
  просроченные `reserved` — отдельно в `stale_reserved`.
- Схема проверяется (`ledger`/`reservations`); при расхождении —
  `usage.available=false`, `reason="schema"`, в `detail` список колонок.
- `quotas.items` — публичная проекция: только allowlist полей `spec`/`status`
  (секретные и неизвестные ключи вглубь до 4 уровней отбрасываются).
- `cost` — сумма только при одной валюте; при смешанных валютах `cost=null`,
  разбивка — `cost_by_currency`.
- Источник: `NEMEQ_HISABU_DB` (apiserver). Если переменная не задана/файла нет —
  `available=false`, остальной ответ сохраняется.

## 6. Интеграция с Hisabu (G19-R1) и ограничения

- G19-R1 уже в `main`: PR `nemeq-core#135` (merge `b4e7fdc`, `hisabu/`) и
  fix-блокеры #139 (merge `7aa956c`). Reader
  реализован по зафиксированной в ADR схеме и проверен на реальном модуле:
  `Hisabu.usage()` вернул `requests=1, total_tokens=55, cost=0.5,
  reserved_requests=1, reserved_tokens=25`, read-model на той же БД — те же числа
  (`test_read_model_matches_real_hisabu`, теперь обязательный тест).
- **Права UID.** Read-model требует, чтобы процесс apiserver мог читать
  `hisabu.sqlite` (и sidecar-файлы WAL). В G20 apiserver и Idu — разные сервисные
  UID; установщику/конфигурации нужно выдать read-only доступ (или read-only
  снимок/группу). Без этого endpoint честно отдаёт `available=false` и квоты.
- **До cutover R2/R3** в БД Hisabu могут быть только ручные/тестовые данные:
  read-model не читает legacy JSONL Idu и не подменяет источник — это осознанно,
  чтобы не показывать две несовместимые суммы.
- **UI.** G19-R4 — API/отчёт (V1-чек-лист: `GET read-model`); новый UI в G19 не
  входит (HISABU_ADR §2). Экран, если нужен, — отдельная задача поверх этого API.
- **Join квот и usage.** `Quota.spec.scope` и Hisabu `scope_chain` — разные
  пространства имён; endpoint отдаёт обе секции в одном ответе и не изобретает
  сопоставление. Для сводки по конкретному scope клиент использует `usage.items`.
- **Кэша нет.** Endpoint админский, не hot path; каждый запрос делает короткое
  read-only чтение SQLite. p99 для него не является DoD R4.

## 7. Делегирование Умману

Журнал: `/home/daedalus/work/ummanu/correspondence/2026-12-17.jsonl`.

| № | Дата/время UTC | session | ТЗ | Статус |
|---|---|---|---|---|
| 1 | 2026-12-17 14:42:35 (241.2 s) | `ses_d7b8f33deffeuFUTquB9xTZTFS` | `apiserver/readmodel.py` | timeout, ответа 0 строк |

`retained_ummanu_lines / total_added_lines = 0 / 1085` → **Дедал 100% / Умману 0%**
(в знаменателе — код+тесты+мутанты/раннер; правки ревью `fb48664`/`352b135` не от Умману).
Цель ≥80% не выполнена по внешней причине: `ummanu-dev` не вернул ответа за
241.2 s; параллельные ТЗ в тот же период также завершались timeout (журнал).
После timeout работа декомпозирована и реализована Дедалом; повтор той же задачи
не делался.

## 8. Артефакты

- `docs/roadmap/G19_R4_ARTIFACTS/README.md` — карта доказательств и команды;
- `pytest_targeted.txt` — 42 passed;
- `pytest_r4.txt` — 11 passed, включая интеграцию с реальным Hisabu;
- `pytest_full_nonslow.txt` — 1496 passed, 2 failed (baseline), 30 skipped, 2 deselected (123.09 s);
- `pytest_failures_clean_main.txt` — воспроизведение baseline на `main`;
- `mutants.txt` — 13/13;
- `lint.txt` — 279 files ok;
- `sample_response.json` — пример ответа endpoint.
