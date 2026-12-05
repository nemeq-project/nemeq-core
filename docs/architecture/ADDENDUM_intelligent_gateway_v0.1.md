# ADDENDUM: интеллектуальный шлюз моделей (Subur) v0.1 — ЧЕРНОВИК

**Статус:** draft, ждёт вердикта Ады/Гермеса и ответов владельца.
**Дата:** 2026-12-05. **Автор:** Верста.

## 1. Проблема

Сейчас awilu (Golem) вызывает LLM напрямую через Idu (`POST /v1/call`) с моделью,
которую передал вызывающий, либо через дублирующий `nemeq_harness.llm`. Никто не решает
«какая модель нужна под этот запрос» и «нужен ли workflow из нескольких моделей».
Idu — привратник (ключи, grant, квоты, аудит), но не мозг выбора.

## 2. Целевая схема

```
awilu (Golem)
   │  запрос + политика (бюджет, цензура, лор, ограничения)
   ▼
Intelligent Gateway (Subur, имя TBD)
   • каталог моделей от Idu (/v1/catalog)
   • выбор модели под запрос
   • workflow: generate → verify(цензура/лор) → repair/fallback
   • decision trace (что выбрано и почему)
   │  calls[] (provider, model, messages, idempotency_key)
   ▼
Idu (llm-gateway)
   • ключи и endpoint'ы (единственное место)
   • доступ llm.call (capd/grant)
   • токены/квоты по моделям, ₽
   • health провайдеров, circuit breaker
   │
   ▼
провайдеры/агрегаторы (DeepSeek, RouterAI, Polza, локальный роутер :8787 …)
```

## 3. Границы (жёстко)

| Слой | Решает | Не решает |
|---|---|---|
| Intelligent Gateway | какую модель, какой workflow, какие проверки | не держит ключи, не считает деньги, не хранит контекст сессии |
| Idu | доступ, ключи, квоты, учёт, health | не выбирает модель, не строит workflow |

## 4. Контракты

### 4.1 awilu → gateway

`POST /v1/turn` (HTTP loopback или UDS):
```json
{
  "messages": [{"role": "user", "content": "…"}],
  "policy": {
    "budget_rub": 0.5,
    "max_tokens": 2000,
    "censor": true,
    "lore_ids": ["awilu:lomonosov"],
    "allow_models": ["deepseek-*", "gpt-6-*"],
    "min_context": 32000
  },
  "idempotency_key": "…",
  "trace": true
}
```
Ответ:
```json
{
  "text": "…",
  "decision": {
    "steps": [
      {"kind": "generate", "provider": "xray", "model": "deepseek-flash", "reason": "price", "tokens": 1234},
      {"kind": "verify",   "provider": "xray", "model": "deepseek-v4-pro", "reason": "censor", "verdict": "pass"}
    ],
    "total_tokens": 2345,
    "cost_rub": 0.03
  }
}
```

### 4.2 Idu: расширения

- `GET /v1/catalog` — модели: `{provider, model, context_window, price_in, price_out, health, tags}`.
- `POST /v1/call` — без изменений (provider, model, messages) + `idempotency_key`.
- `POST /v1/calls` — пакет/цепочка: `calls[]` с зависимостями (для workflow, чтобы один grant/аудит на весь workflow).
- Новые поля конфига: `audit_path`, `ledger_path` (сейчас не заданы — аудита нет).

### 4.3 Health

Idu владеет: периодические пробы `/models` + circuit breaker; отдаёт `health` в каталоге.
Gateway только читает и деградирует (не дублирует пробы).

## 5. Workflow-политики

Декларативный TOML рядом с awilu-манифестом (`policies/*.toml`):
```toml
[[step]]
kind = "generate"
select = { tags = ["fast", "cheap"], min_context = 32000 }

[[step]]
kind = "verify"
select = { tags = ["strong", "censor"] }
on_fail = "repair"   # repair | reject | escalate
```
Владелец политик: инстанс (установка) + переопределение awilu. Идемпотентность — по `idempotency_key`
на весь workflow; таймаут-unknown наследуется от Idu (безусловного повтора нет).

## 6. Каталог моделей

Источник истины — Idu (конфиг провайдеров + health). Цена/контекст — из конфига (синк с роутером :8787
как внешним источником цен, если включён). Gateway кеширует каталог с TTL и hot-reload по ETag/версии.

## 7. Безопасность

- Gateway не видит ключи: только Idu.
- Service identity gateway + grant `llm.call` (Ed25519, как у awilu); Idu проверяет grant на каждый вызов.
- Аудит Idu: `agent`, `provider`, `model`, `status`, `tokens` — без содержимого промпта.
- Decision trace хранится у gateway (локально, с TTL), не в Idu.

## 8. Наблюдаемость

Обязательные метрики:
- `nemeq_gw_decision_total{model,reason}`;
- `nemeq_gw_tokens_total{provider,model}`;
- `nemeq_gw_workflow_step_seconds{kind}`;
- `nemeq_gw_fallback_total{from,to}`;
- `nemeq_idu_catalog_health{provider}`.

## 9. MVP-срез (первый PR)

1. Idu: `audit_path`/`ledger_path` в конфиге; `GET /v1/catalog`; второй провайдер в `idu.toml`.
2. Новый пакет `nemeq-core/<gw>/`: `/v1/turn` с политикой `select` (по тегам/цене/контексту) и одним
   шагом `generate`; decision trace.
3. Стыковой тест: awilu send → gateway → Idu (fake provider) → ответ + trace; мутант «модель не из allowlist».
Критерий приёмки: тест зелёный, мутант красный, аудит Idu содержит decision-поля, ключи не в gateway.

## 10. Открытые вопросы

1. Имя компонента (Subur-терминология).
2. Ключи к каким агрегаторам даём Nemeq (RouterAI / Polza / DeepSeek / иные) и куда кладём.
3. Нужны ли реальные политики цензуры/лора в MVP или каркас с тестовой политикой.
4. Место запуска: `c-nemeq` (стенд) или отдельный контейнер.
