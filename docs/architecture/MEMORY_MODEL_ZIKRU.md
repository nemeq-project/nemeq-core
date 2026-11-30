# Общая модель памяти: Nemeq runtime ↔ Nemeq Core (v2)

**Статус:** предложение к SDD Nemeq §8; реализация — **Nemeq runtime 2.0.12 / spec 3.8.0**.
**Дата:** 2026-11-30 · **Стороны:** Nemeq runtime (память агента) · Nemeq Core (harness/control plane).

**Цель:** одни и те же поля и правила доступа в двух контурах. Core добавляет
права/tenancy, runtime — провенанс, audit и два корня памяти.

> Заменяет `MEMORY_MODEL_ANIMA_NEMEQ.md` (v1, Anima 0.5 / spec 3.2.0).
> Переименование runtime: `anima_runtime` → `nemeq_runtime`, «зона» → `zikru`.

## 1. Единица памяти

**Атом** — факт/урок с провенансом. Формат общий:

| Поле | Значения | Смысл |
|---|---|---|
| `page_id` | `<zikru>:atom:<YYYY-MM>:<stem>@<crc32>:<seq>` | адрес атома |
| `entity` | строка | адресуемый ключ |
| `value` | JSON/строка, **≤200 символов** | содержимое |
| `source` | `файл:строка` / URL / команда | откуда факт |
| `source_class` | `primary/secondary/computed` | доверие к источнику |
| `verified_at` | ISO | когда проверено |
| `as_of` | ISO (дата) | к какому моменту факт |
| `status` | `fact/hypothesis/stale/archived` | зрелость |
| `ttl` | дни/ISO | срок жизни |
| `confidence` | 0..1 | уверенность |
| `supersedes` | `page_id` | предыдущая версия факта |
| **`memory_kind`** | `self` / `user` / `fact` | слой памяти |
| **`classification`** | `public` / `internal` / `personal` / `sealed` | класс доступа |
| **`zikru`** | `zikru-zi` / `zikru-su` | корень-источник (историческое поле) |

## 1a. Второй уровень: страница

Атом — проверяемый факт (≤200 символов). **Страница** — документный контекст:

| Свойство | Правило |
|---|---|
| `page_id` страницы | стабильный, не меняется при перемещении/переименовании файла |
| `path#anchor` | разрешаемый locator (может меняться) |
| текст | **не дублируется**: хранится ссылка, якорь, версия/хэш, классификация |
| классификация | наследуется на summary/chunks/embeddings |
| связь | атом ссылается на страницу; связанные атомы — общий `source` и порядок |

Сложный факт >200 символов делится на атомы **только если части семантически
самостоятельны**; исходная ссылка сохраняется, текст не обрезается.

## 2. Два корня памяти

`zikru` — память. Корни по модели Zi/Su:

| Корень | Что | ПД | Аналог в Core |
|---|---|---|---|
| `zikru-zi` | самознание, уроки, нейтральные факты | **нет** | `zikru-zi/*` |
| `zikru-su` | память о пользователе, ПД | **да** | `zikru-su/*` |

**Запись требует явного `--root`.** Без корня — код 1, данные не создаются.
Чтение без корня — union обоих корней (личное дополнительно требует
`--include-personal`/`--include-sealed`).

## 3. Маршрутизация: что в zi, что в su

| Условие | Корень | Результат при нарушении |
|---|---|---|
| `classification` = `personal`/`sealed` | `zikru-su` | в zi — **код 1** |
| `memory_kind=user` | `zikru-su` | в zi — **код 1** |
| Детектор ПД нашёл признаки (ФИО, email, телефон, адрес, паспорт, атрибуты) | `zikru-su` | в zi — **код 1** |
| `memory_kind=self` + `personal/sealed` | — | **код 1** (self не бывает ПД) |
| `fact`/`self` + `public/internal` | `zikru-zi` | разрешено |

**Правило сомнения:** не уверен — `zikru-su`. Сломанный детектор — fail-closed (код 1).

**Граница:** детектор эвристический (§2.13): однословные имена и нестандартные
транслитерации не ловятся. `zikru-zi` — без ПД **по политике**, не по гарантии.

## 4. Наблюдаемость и провенанс

- `claim_check` — проверяемые утверждения с `source`; `missing` → «вывод на допущении» (код 6).
- `settle` — идемпотентность внешних эффектов: `effect_id` + fingerprint, `begin/confirm`, повтор → `replayed`.
- `UL/OB` — журнал действий и наблюдаемости; **не атомы**, в `recall` не попадают.
- `version`/`changes --since` — read-after-sync; `recall --min-version` — барьер.

## 5. Удаление и сроки

**По классу данных:**

- `personal` / `sealed` — удаляемы (`forget --hard`) с очисткой управляемых копий;
- `internal` / `public` — **ADD-only**: архив/`evict`; hard-delete только по указанию владельца;
- **исключение (правило Гермеса):** найденные ПД в `internal`/`public` удаляются
  **по факту обнаружения** — метка не защищает; нужен периодический детектор по корням.

| Операция | Что делает | Обратимость |
|---|---|---|
| `sweep` | `stale` по TTL | обратимо |
| `evict` | архив (`archived`), скрыт из recall | обратимо |
| `forget --hard` | удаление атома + индекса + дневника; в WAL остаётся tombstone `purged` без содержимого | **необратимо** |
| `erase_canary` | прибор: где остался маркер после hard-delete | диагностика |

**Синхронизация удалений:** `export-changes` включает `forget`/`purged`
(без value, только `page_id`); `import-changes --apply-deletes` — по умолчанию
**выключен** (безопасно, считается `skipped_deletes`). Применённое удаление
пишется tombstone'ом в WAL приёмника → передаётся дальше (A→B→C).

**Граница:** `forget --hard` очищает слои **одного корня**. Legacy-каталог,
второй корень, снимки и экспорты — отдельные шаги, фиксируются прибором.

Сроки хранения — политика зоны (`docs/RETENTION_POLICY.md`), не ядра.

## 6. Маппинг каталогов Core ↔ runtime

| Core (SDD §8) | Runtime 2.0 | Правило |
|---|---|---|
| `zikru-zi/*` | `memory_kind=self`/`fact`, `classification=internal` | `personal/sealed` в zi → код 1 |
| `zikru-su/*` | `memory_kind=user`, `classification=personal` | скрыто без `--include-personal` |
| `data/epishu/<id>/atoms` | `memory_kind=fact`, `classification=internal` | обычные факты |
| `claims`, `settlement`, `traces` | `claim_check`, `settle`, UL/OB | не атомы |
| `classification` (SDD §8) | `public/internal/personal/sealed` | наследуется на summary/chunks |
| `read-after-sync` | `version` + `changes --since` | `recall --min-version` |

При импорте атома каталог-источник задаёт `memory_kind`; обратно —
`self→zikru-zi`, `user→zikru-su`, `fact→zikru-zi`.

## 7. Совместимость

- **1.x → 2.0:** данные мигрируются `tools/migrate_v2.py` (каталог, поле `zikru`,
  `page_id`, meta.csv, WAL с пересчётом checksum, заголовки, daily).
  После миграции — `reindex` по корням.
- Старые page_id формата `YYYY/MM/<slug>-<seq>` остаются валидными.
- Legacy-слой `memory/atoms` читается через union; после переноса в корни
  убирается (в `.bak`, не удаляется).

## 8. Что где реализуется

| Возможность | Runtime 2.0 | Core |
|---|---|---|
| атом + провенанс | да | да |
| `memory_kind` / `classification` | да | да (SDD §8) |
| два корня `zikru-zi`/`zikru-su` | да | да |
| RBAC / tenancy / sealed-роли | нет (политика зоны) | да |
| hard-delete + tombstone | да | да |
| sync удалений (`--apply-deletes`) | да | планируется |
| audit A-02/A-06/A-19/A-22 | да | берёт из runtime |
| бюджет токенов (P/R/WS/T) | да (`nemeq budget`, PR #50) | — |

См. «Предложение 1–3» §3: лимиты 16/14/30/54k, WARN 90 %, FAIL при попытке
добавить сверх T; повторное чтение не увеличивает WS.
