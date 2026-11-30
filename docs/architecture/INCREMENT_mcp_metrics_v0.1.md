# Инкремент: MCP-управление внешними агентами + NQ-CORE-METRICS v0.4

**Статус:** проект v0.4 — принят к исполнению (ревью Гермеса, CI зелёный) · **Дата:** 2026-11-30 · **Автор:** Верста
**Основание:** решение владельца 2026-11-30 — MCP нужен в `nemeq-core` рядом с `apiserver`, не в `kernel`; REST сохраняется. Метрики: вариант А (`nq-core-metrics`, префикс `nq_core_`), состав уточняется.
**Слой:** ядро (управление, без семантики агентов)
**Относится к:** `README.md` (шесть примитивов, детерминизм); AAL — `spec/00-glossary.md` (зеркало GitHub, определение границы Nemeq ↔ платформа); `docs/architecture/ARCH_SERVICES_v0.1.md:13` (exporter `:9101`); `agents/capd.py` (реестр qatum); `nemeq-harness` (llm-gateway, контракт `/v1/call`).

**Изменения v0.3 → v0.4:** `http` только для loopback (`local=true`), `local` добавлен в схему `agent_register`, соединение по проверенному IP (anti-rebinding), экспортер читает loopback `http://127.0.0.1:8448/metrics` (mTLS — на nginx, apiserver не меняется). **Изменения v0.2 → v0.3:** добавлены MCP-09 (аутентификация, секреты, endpoint-политика), интерфейс экспортера (scrape apiserver `/metrics`, mapping `nq_api_* → nq_core_*`), MCP-I02 помечен skip без `DSH_ENDPOINT`, тесты MCP-T09/T10, MET-T05, мутант M-4. **Изменения v0.1 → v0.2:** закрыты 12 блокеров ревью 30.11 — убраны несуществующие ссылки (AAL, `spec/00-glossary.md`), исправлена ложная ссылка на P-01, права переведены на `capd`, учтён существующий `Metrics` в apiserver, транспорты подтверждены замером, тесты разделены на unit/integration, метрики получили типы, `register` больше не принимает capabilities, `spawn` не возвращает pid, добавлены инварианты и решения по §7.

---

## 1. Назначение

**1.1. Что не закрыто**

| Пробел | Следствие |
|---|---|
| Нет MCP | каждый внешний агент (OpenCode, DSH, Hermes) управляется своим протоколом; единого интерфейса нет |
| Метрики неполны | exporter `:9101` заявлен в `ARCH_SERVICES_v0.1.md:13` и `SDD_nemeq_v0.5.md:52`, но отдельного экспортера нет; в `apiserver/server.py:25-40` есть только встроенный `Metrics` с двумя счётчиками |
| Нет спецификации метрик | имена и лейблы не зафиксированы, кардинальность не ограничена |

**Точность формулировки:** не «0 файлов с metric» — в `apiserver/server.py` уже есть `class Metrics`, endpoint `/metrics` (формат `text/plain; version=0.0.4`) и счётчики `nq_api_requests_total`, `nq_api_errors_total`. Нет **отдельного экспортера** и **спецификации имён**. Демо-заглушка на `192.168.96.30:9101` отдаёт префикс `nemeq_` и режим `mode="demo"`.

**1.2. Границы: REST и MCP сосуществуют**

| Плоскость | Протокол | Потребитель | Что управляет |
|---|---|---|---|
| **Ядро Nemeq** | REST `apiserver` | `nqctl`, ocmanager UI | `epishus`, `sessions`, `grants`, `quotas`, `models` |
| **Внешние агенты** | **MCP** | оркестратор, Повелитель | запуск, задача, состояние, остановка агента |

**Правило:** REST не управляет внешними агентами, MCP не управляет объектами ядра. Оба слоя читают один store, но пишут в разные домены.

**1.3. Где живёт**

Новый пакет **`mcp/`** рядом с `apiserver/`, **не в `kernel/`**.

```
nemeq-core/
├── kernel/       # шесть примитивов (не трогаем)
├── apiserver/    # REST control-plane ядра, встроенный Metrics
├── mcp/          # НОВОЕ: MCP-управление внешними агентами
├── agents/       # epishu, capd (реестр прав) — переименование отдельно
├── massaru/      # пакеты и инстансы
└── nqctl/        # CLI
```

**Обоснование:** `README.md:11` — «Six primitives. Nothing else in the kernel». MCP — уровень управления, а не примитив.

---

## 2. Часть A: MCP-управление внешними агентами

### MCP-01. Роли

| Сторона | Роль |
|---|---|
| **Nemeq** | MCP-хост: подключается к агентам, вызывает их |
| **Внешний агент** | управляемый: OpenCode, DSH, Hermes, будущие |

**Проверка:** `agent_list` возвращает зарегистрированных агентов с типом и состоянием.

**Мутант:** убрать регистрацию агента из реестра → `agent_list` не возвращает его.

### MCP-02. Два пути подключения

| Случай | Механизм |
|---|---|
| Агент выставляет MCP-сервер | прямое подключение как MCP-клиент |
| Агент MCP не умеет | **адаптер** внутри `mcp/`, переводящий MCP-вызов в родной протокол |

**Транспорты — замер 2026-11-30 (команда: `curl -sk -m 4 -o /dev/null -w '%{http_code}'`):**

| Агент | Родной протокол | Endpoint | Код | Примечание |
|---|---|---|---|---|
| OpenCode | HTTP REST `/api/session/*` | `10.64.104.85:4096` | 200 | подтверждён |
| DSH (Луч/Дедал) | HTTP API | `10.64.104.132:3080` / `:3081` | 000 с `a-ocode`; 302 через nginx `:8081` | прямой доступ из чужой зоны закрыт |
| DSH relay | TLS-плагин web-профиля | `:443` (домен), не `:3443` | — | `:3443` не отвечает; relay ≠ DSH API |
| Hermes | HTTP API | `192.168.96.17:8443` | 400 на GET | API: ждёт POST на конкретный путь, 400 — норма |

**Требование:** таблица транспортов в коде — данные, а не догадка. Каждая строка обязана иметь `probe` (команда) и `checked_at`. `local=true` обязателен для loopback-endpoint'ов и допустим только с `127.0.0.1`/`::1`.

**Проверка:** `agent_prompt` через адаптер OpenCode даёт ответ; через адаптер DSH — ответ DSH.

**Мутант:** подменить endpoint адаптера OpenCode на несуществующий → `agent_prompt` падает.

### MCP-03. Инструменты (tools)

Имена — **snake_case**: `[a-z][a-z0-9_]{0,63}`. Точка (`agent.list`) не используется: часть клиентов (OpenAI function calling) допускает только `[a-zA-Z0-9_-]`.

| Tool | Вход | Выход |
|---|---|---|
| `agent_list` | — | `[{id, type, transport, state}]` |
| `agent_register` | `{id, type, transport, endpoint, local?}` | `{id}` |
| `agent_spawn` | `{id, incarnation?}` | `{incarnation, generation, state}` |
| `agent_prompt` | `{id, text, timeout_s?}` | `{text, tokens, duration_ms}` |
| `agent_prompt_async` | `{id, text}` | `{job_id}` |
| `agent_status` | `{id}` | `{state, model, tokens, uptime_s}` |
| `agent_stop` | `{id}` | `{state}` |
| `agent_logs` | `{id, lines}` | `{lines[]}` (≤500 строк, фильтр zikru-su) |
| `agent_metrics` | `{id}` | `{counters, gauges}` без ПД и промптов |

**Принципы:**
- `agent_register` **не принимает** `capabilities`: права назначает только admin через `capd`. Иначе агент выдаёт их себе сам.
- `agent_spawn` возвращает не `pid` (у контейнерных и удалённых агентов его нет), а `(incarnation, generation, state)` — идентичность по инварианту 2 процессной модели.
- `agent_spawn` работает только для зарегистрированного epishu с манифестом; произвольный `id` → `AgentUnknown`.
- Каждый tool возвращает результат или типизированную ошибку; наружу исключение не выходит.

**Проверка:** `agent_spawn` неизвестного id → `AgentUnknown`, процесс не создан; `agent_register` с полем `capabilities` → `400 InvalidArgument`.

**Мутант:** добавить `capabilities` в `agent_register` → тест 400 падает.

### MCP-04. Ресурсы (resources)

| URI | Содержимое |
|---|---|
| `agent://<id>/state` | состояние |
| `agent://<id>/transcript` | переписка (только чтение) |
| `agent://<id>/qatum` | права агента (из `capd`) |

**Ограничение:** `transcript` не содержит ПД вне зоны агента; фильтрация — по правилам `zikru-su`. `agent_logs` подчиняется тем же правилам и ограничен 500 строками за вызов.

**Мутант:** отключить фильтр `zikru-su` в `transcript` → тест ПД падает.

### MCP-05. Права

**Норма:** каждый вызов MCP-инструмента проверяет capability в реестре **`capd`** (`agents/capd.py`, файл `run/capd_state.json`, операции `grant/revoke/check`).

| Capability | Что разрешает |
|---|---|
| `agent.list` | читать список агентов |
| `agent.prompt` | отправлять задачу агенту |
| `agent.spawn` | запускать инкарнацию |
| `agent.stop` | останавливать |
| `llm.call` | обращаться к модели (через `llm-gateway`) |

**Почему не `Kernel.qatum_check`:** он проверяет in-memory `_grants` и вызывается из `dispatch`, которому нужен `session_id`. У внешних агентов kernel-сессии нет. `Kernel.qatum_check` остаётся для инструментов внутри kernel-сессии; внешние агенты — через `capd`. Источник истины один: `capd`.

**Проверка:** агент без grant в `capd_state.json` → `QatumDenied`; в `mcp/` нет собственного реестра прав.

**Мутант:** подменить `capd` на allow-all → MCP-T05 падает.

### MCP-06. Nemeq как MCP-сервер

**Решение (30.11):** нужен, минимальный. Первый шаг — `nemeq_report`: агент сообщает о завершении задачи; событие пишется в audit apiserver (не в `tuppu` — event log ещё не реализован). `nemeq_memory_get` и `nemeq_effect_request` — следующим шагом, после появления event log.

**Проверка:** агент вызывает `nemeq_report` → запись в audit; при отсутствии event log проверка не ссылается на `tuppu`.

**Мутант:** отключить запись audit в `nemeq_report` → тест события падает.

### MCP-07. Совместимость версий

**Норма:** зависимость `mcp>=2.3` в `pyproject.toml`; версия протокола фиксируется строкой `PROTOCOL_VERSION = "2025-06-18"`; тест `test_mcp_version` проверяет, что установленная библиотека поддерживает заявленную версию.

**Проверка:** несовпадение версии → тест падает, а не тихий отказ.

**Мутант:** понизить `PROTOCOL_VERSION` до неподдерживаемой → `test_mcp_version` падает.

### MCP-08. Вызов LLM — только через capd → llm-gateway

**Норма:** любой инструмент, приводящий к обращению к модели (`agent_prompt`, `agent_spawn` с моделью), идёт цепочкой:

```
MCP tool → capd (право llm.call) → llm-gateway → провайдер
```

**Запрещено:** MCP-слой или адаптер вызывает LLM напрямую, держит ключи провайдера, знает адреса моделей.

**Граница с harness:** `llm-gateway` живёт в `nemeq-harness` и слушает loopback `127.0.0.1:8711` (`POST /v1/call`). MCP вызывает его по этому контракту; ключи провайдеров остаются в процессе gateway.

**Обоснование:** инвариант процессной модели (PR #1): «Агент не вызывает модель напрямую… Ключи и адреса моделей не попадают в процесс Awilu».

**Проверка:** в коде `mcp/` нет ключей провайдеров; `agent_prompt` без права `llm.call` → `QatumDenied`; в логах видна цепочка `capd → llm-gateway`.

**Мутант:** вписать вызов провайдера напрямую в `mcp/` → MCP-T08 падает.

### MCP-09. Аутентификация, секреты и политика endpoint

**Норма:** подключение MCP-хоста к агенту — только по TLS (или loopback) с токеном агента.

| Что | Правило |
|---|---|
| Секрет агента | `/etc/nemeq/secrets/agents/<id>.token`, права `0600`, владелец `nemeq`; в конфиг и БД не попадает |
| Передача | `Authorization: Bearer <token>`; вне loopback — только `https`, TLS проверяется по CA (`verify=on`), отключение проверки запрещено; `http` разрешён исключительно для `127.0.0.1`/`::1` при `local=true` |
| `agent_register.endpoint` | только `https` (или `http` для loopback при `local=true`); хост резолвится один раз, IP сверяется с allowlist CIDR; редиректы запрещены; соединение выполняется **на проверенный IP** (connect по IP, `Host`/SNI — имя), повторный резолв при соединении запрещён (anti-rebinding) |
| Запрещённые адреса | `169.254.169.254`, link-local, multicast; loopback — только при явном флаге `local=true` |
| Утечки | токен не пишется в audit, `agent_logs`, `agent_metrics`; при выдаче логов — маскирование `Bearer …` и `token=…` |

**Проверка:** `agent_register` с `file://`, `http` вне loopback или адресом вне allowlist → `400 EndpointRejected`; `local=true` с не-loopback → `400`; токен не встречается в audit и `/metrics`; TLS с неверным CA → отказ подключения.

**Мутант:** убрать allowlist endpoint в `agent_register` → MCP-T09 падает.

---


## 3. Часть B: NQ-CORE-METRICS

### MET-01. Имя и префикс

| Что | Значение |
|---|---|
| Экспортер | **`nq-core-metrics`** |
| Префикс метрик | **`nq_core_`** |
| Порт | `9101` |

**Источник истины — один:** встроенный `Metrics` в `apiserver` (`apiserver/server.py:25`). Экспортер читает те же счётчики и отдаёт их на `:9101`; второго реестра нет.

**Интерфейс чтения:** экспортер — отдельный процесс, который scrape'ит `http://127.0.0.1:8448/metrics` (loopback; apiserver — plain HTTP на `127.0.0.1`, mTLS обеспечивает nginx-фронт по `ARCH_SERVICES_v0.1.md:10`), парсит Prometheus-текст и переименовывает по таблице `nq_api_* → nq_core_*`. Изменений в apiserver не требуется. Собственных счётчиков он не заводит; `agent_*` из MCP добавляются в тот же `Metrics` через API, а не в экспортере.

**Миграция имён:** `nq_api_requests_total` и `nq_api_errors_total` не удаляются. На переходный период они отдаются рядом с `nq_core_*`; удаление — отдельным решением после подключения live. Демо на `192.168.96.30:9101` (`NEMEQ_MODE=demo`, префикс `nemeq_`) выключается в тот же момент.

**Мутант:** заменить префикс `nq_core_` на `nemeq_` → тест имени падает.

### MET-02. Правила

| № | Правило |
|---|---|
| 1 | Без промптов и ПД — `SDD_nemeq_v0.5.md:121` |
| 2 | Без `session_id` и `request_id` в лейблах — только `provider`, `model`, `kind`, `status`, `reason`, `agent`, `capability` |
| 3 | Единица в имени: `_seconds`, `_bytes`; `_total` только для счётчиков |
| 4 | Лейбл `agent` — идентификатор агента, не пользователь |
| 5 | Гистограмма — только через `_bucket/_sum/_count`; тип объявлен в `# TYPE` |

**Проверка:** тест-парсер читает `/metrics` и падает на запрещённом лейбле. `crit_lint` для этого не используется — он проверяет критерии приёмки документов.

**Мутант:** добавить `session_id` в лейбл → MET-T02 падает.

### MET-03. Состав (задел; типы обязательны)

| Метрика | Тип | Лейблы | Единица |
|---|---|---|---|
| `nq_core_kernel_session_turns_total` | counter | `status` | — |
| `nq_core_kernel_max_turns_exceeded_total` | counter | — | — |
| `nq_core_context_tokens_used` | gauge | `session_class` | tokens |
| `nq_core_context_tokens_budget` | gauge | `session_class` | tokens |
| `nq_core_context_entries` | gauge | `session_class` | — |
| `nq_core_context_overflow_total` | counter | `reason` | — |
| `nq_core_dispatch_calls_total` | counter | `tool`, `status` | — |
| `nq_core_qatum_denied_total` | counter | `agent`, `capability` | — |
| `nq_core_spawn_total` | counter | `status` | — |
| `nq_core_reap_total` | counter | `exit_code` | — |
| `nq_core_supervise_restarts_total` | counter | — | — |
| `nq_core_store_rev` | gauge | — | revision |
| `nq_core_store_bytes` | gauge | `segment` | bytes |
| `nq_core_store_fsync_seconds` | histogram | — | seconds |
| `nq_core_sessions_active` | gauge | `state` | — |
| `nq_core_session_duration_seconds` | histogram | `state` | seconds |
| `nq_core_agent_up` | gauge | `agent`, `transport` | — |
| `nq_core_agent_prompts_total` | counter | `agent`, `status` | — |
| `nq_core_agent_duration_seconds` | histogram | `agent` | seconds |
| `nq_core_agent_errors_total` | counter | `agent`, `reason` | — |

**Проверка:** каждое имя имеет тип; `_total` только у counter; `/metrics` проходит парсер Prometheus-формата.

**Мутант:** заменить тип counter на gauge без `_total` → MET-T04 падает.

### MET-04. Где живёт код

**Норма:** экспортер — часть `nemeq-core` (`metrics/`, отдельно от `mcp/`), читает `Metrics` apiserver; не внешний скрипт.

**Проверка:** entrypoint `python -m nemeq_core.metrics --scrape-url http://127.0.0.1:8448/metrics --listen :9101`; тест поднимает фейковый apiserver с `nq_api_requests_total` и проверяет, что экспортер отдаёт `nq_core_*` с тем же значением; проверка по имени файла (`ls-files metrics`) недостаточна и не используется.

**Мутант:** удалить entrypoint экспортера → тест запуска падает.

---

## 4. Тесты

**Unit (CI, без сети):**

| ID | Тест | Критерий |
|---|---|---|
| MCP-T01 | `agent_list` | возвращает зарегистрированных |
| MCP-T02 | `agent_register` | агент появляется в списке; поле `capabilities` → 400 |
| MCP-T03 | `agent_prompt` через fake-адаптер | ответ получен, формат контракта |
| MCP-T04 | `agent_spawn` | неизвестный id → `AgentUnknown`, процесс не создан |
| MCP-T05 | Права | без grant в `capd` → `QatumDenied` |
| MCP-T06 | Неизвестный агент | `AgentUnknown`, не исключение |
| MCP-T07 | Версия MCP | несовпадение → падение теста |
| MCP-T08 | LLM через gateway | без `llm.call` → `QatumDenied`; в `mcp/` нет ключей |
| MCP-T09 | Endpoint-политика | `file://`, адрес вне allowlist, metadata-IP → `400 EndpointRejected` |
| MCP-T10 | Утечка секрета | токен агента отсутствует в audit, логах и `/metrics` |
| MET-T01 | `/metrics` | валидный формат, парсер проходит (без `promtool`) |
| MET-T02 | Запрещённые лейблы | парсер находит `session_id`/`request_id` → падение |
| MET-T03 | ПД в метриках | нет имён/путей пользователя |
| MET-T04 | Типы | `_total` только у counter; histogram имеет `_bucket/_sum/_count` |
| MET-T05 | Интерфейс экспортера | scrape apiserver `/metrics`, `nq_api_*` → `nq_core_*` с тем же значением |

**Integration (`@pytest.mark.integration`, не в CI):**

| ID | Тест | Критерий |
|---|---|---|
| MCP-I01 | `agent_prompt` через OpenCode `:4096` | ответ получен |
| MCP-I02 | `agent_prompt` через DSH | только при заданном `DSH_ENDPOINT`; иначе `skip` (endpoint из `a-ocode` не подтверждён: 3080/3081 — 000, nginx 8081 — 302) |

**Мутанты (обязательны):**

| Мутант | Что ломаем | Ожидание |
|---|---|---|
| M-1 | убрать проверку capability в MCP | **MCP-T05 падает** |
| M-2 | добавить `session_id` в лейбл | **MET-T02 падает** |
| M-3 | вызвать LLM напрямую из адаптера | **MCP-T08 падает** |
| M-4 | убрать allowlist endpoint в `agent_register` | **MCP-T09 падает** |

---

## 5. Влияние на реализацию

| Компонент | Что добавить |
|---|---|
| **`mcp/`** (новый) | MCP-хост, адаптеры OpenCode/DSH/Hermes, tools, resources, circuit breaker |
| `apiserver` | без изменений; REST остаётся; `Metrics` — источник истины |
| `kernel` | **без изменений** — шесть примитивов |
| `metrics/` (новый) | экспортер `nq-core-metrics`, читает `Metrics`, порт `:9101` |
| `pyproject.toml` | пакет `mcp`, зависимость `mcp>=2.3`, `PROTOCOL_VERSION` |
| `nqctl` | `nqctl agent list|prompt|status` — отдельный MCP-транспорт, не REST |

---

## 6. Инварианты

| # | Инвариант | Как соблюдается |
|---|---|---|
| И-1 | Ядро детерминировано, без семантики | MCP и метрики — вне `kernel/`; MCP не оценивает качество ответов |
| И-2 | Ядро отвечает из своего реестра | права — `capd`, а не данные вызывающего |
| И-3 | Ключи и адреса моделей не попадают в процесс Awilu | MCP не держит ключи; вызов только через `llm-gateway` |
| И-4 | Таймаут LLM = unknown | `agent_prompt` при таймауте возвращает `TimeoutUnknown`, не повторяет |
| И-5 | Идемпотентность | `agent_spawn` идемпотентен по `(id, generation)`; повтор не создаёт вторую инкарнацию |
| И-7 | Epoch bump до kill | `agent_stop` выполняет bump до остановки (через massaru) |

---

## 7. Владельцы и оценка

| Пункт | Владелец | Оценка, строк |
|---|---|---|
| `mcp/` хост, tools, ресурсы | Libbu | 400 |
| Адаптеры OpenCode/DSH/Hermes | Libbu | 250 |
| Circuit breaker, async jobs | Libbu | 120 |
| `metrics/` экспортер | Libbu | 150 |
| Тесты unit + мутанты | Libbu | 200 |
| Ревью контракта | Верста | — |

---

## 8. Что НЕ входит

| Не входит | Почему |
|---|---|
| Переименование `agents/` → `epishu/` | отдельный инкремент |
| Термин `Ugula` для `supervise` | ждёт подтверждения владельца |
| Финальный состав метрик | «обсудим позже» — решение владельца |
| MCP-сервер со стороны агентов | адаптер закрывает; сервер Nemeq — MCP-06 |
| Event log (`tuppu`) | отдельный инкремент; до него — audit apiserver |

---

## 9. Решения (бывшие открытые вопросы §7 v0.1)

Приняты Верстой 2026-11-30; возражение владельца отменяет.

1. **MCP-сервер Nemeq — нужен, минимальный.** Первый шаг — `nemeq_report` → audit apiserver. `memory_get` и `effect_request` — после event log. Без report оркестратор вынужден опрашивать всех.
2. **Таймаут `agent_prompt` — 300 с** (ориентир DSH `max_turn_seconds=300`), параметр явный. Дольше — `agent_prompt_async` + `agent_status`.
3. **Circuit breaker — обязателен.** Один конкурентный prompt на агента; открытие после 3 таймаутов/ошибок подряд; half-open через 60 с; зависший агент убивается по таймауту. Урок Дедала 30.11 (49 вызовов `find /`, load 52).

---

## 10. Открытые зависимости (вне PR)

1. `agents/` → `epishu/` — отдельный инкремент.
2. Event log (`tuppu`) — до него `nemeq_report` пишет в audit.
3. Удаление `nq_api_*` — после live-экспортера, отдельным решением.
4. Термин `Ugula` — ждёт владельца.

---

**Конец инкремента. Требования MCP-01…MCP-09, MET-01…MET-04. Unit-тесты 15, integration 2 (MCP-I02 — skip без endpoint), мутанты 4.**
