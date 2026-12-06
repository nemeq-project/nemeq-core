# Границы MVP (release) и post-MVP — Nemeq UI

**Статус:** v0.1 · 2026-12-06 · закрывает `nemeq-core#71` (P0).
**Приёмка:** два списка ниже + решения по порту, health и lease; ни один post-MVP-пункт не входит в MVP-критерии.

## 1. В релизе (MVP UI)

| Что | Где | Замер/ссылка |
|---|---|---|
| Один вертикальный путь чата: UI → BFF → Golem → Mudu → Idu → provider | `nemeq-ui` + `nemeq-harness` + `nemeq-core` | e2e 9/9 (стенд `c-nemeq-ui`), живой `deepseek` через Mudu |
| Kalam registry в BFF (файл 0600, токены не покидают BFF) | `nemeq-ui/vendor/opencode-manager/backend/src/nemeq/registry.ts` | тесты BFF 19/19 |
| Epishu list/select, sessions create/switch/delete | `ui_api_daemon.py` (`/v1/epishus`, `/v1/sessions`, `DELETE /v1/sessions/{id}`) | 38 тестов ui-api; live 200/404 |
| Очередь FIFO (10/600) и один pending-turn на сессию | `ui_api_daemon.py` (`SessionGate`) | тесты A4 в `tests/test_ui_api_daemon.py` |
| D3: токен только в BFF, 401/403, TLS-verify в BFF-клиенте | BFF `kalam-client.ts`; e2e «нет токена в браузере» | e2e 9/9 |
| HTTP API только loopback/LAN allowlist | ui-api `:8455` (LAN `10.238.183.32`), BFF `:18500`; nft `nemeq_guard` | `ss -ltn`, e2e через BFF |

## 2. Post-MVP / НЕ заявлено

- massaru `claim→apply` как продукт и durable lease в data-gateway;
- apiserver как продуктовый control-plane (в MVP — только прототипный data-plane на стенде);
- A3 (два Kalam одновременно), внешний TLS-фронт, Mudu workflow/профили, `kisib`;
- полный health/metrics-контур (Grafana, exporters);
- сохранение in-memory состояния при рестарте (см. §4).

## 3. Обязательные решения

1. **Канонический порт apiserver — `8448`.**
   - код: `massaru/runtime_state.py:31` (`DEFAULT_PORT = 8448`), `massaru/instance.py:252`;
   - док: `API_SCHEMA.md:133` («port default 8448»).
   - `8099` на стенде — **прототипный data-plane store** (`c-nemeq:/var/lib/nemeq-proto/store`), не продуктовый apiserver; в документации он не должен называться «apiserver».
2. **Health — единый путь `/healthz`.** Замер 2026-12-06 на `c-nemeq` (LAN, `curl -o /dev/null -w %{http_code}`):

   | Сервис | Порт | `/healthz` |
   |---|---|---|
   | apiserver (alpha) | 8448 | 200 |
   | proto data-plane | 8099 | 200 |
   | Idu (llm-gateway) | 8711 | 200 |
   | Mudu | 8713 | 200 |
   | ui-api (LAN) | 8455 | 200 |

   Прочие пути (`/health`, `/v1/health`) — 404; мониторить только `/healthz`.
3. **Lease — durable; сессии ui-api — in-memory.**
   - data-gateway: lease **durable** — `LeaseService(key, path)` пишет JSONL-журнал
     `issue`/`revoke` (append + fsync) и восстанавливает его на старте
     (`nemeq-harness` PR #76; live: рестарт сохраняет `created_at`/идемпотентность,
     revoke переживает рестарт); путь — `NEMEQ_LEASE_PATH`, дефолт рядом с `awilus_root`;
   - massaru: `LeaseStore` (append-only `leases.jsonl`) — durable, как и раньше;
   - ui-api: сессии/очереди в памяти (`_hosts`, `_pair_count`), на диске — только
     checkpoints; после рестарта список сессий пуст (ограничение сохраняется).

## 4. Ограничения, которые принимаем в MVP

- рестарт `ui-api` сбрасывает активные сессии (checkpoints сохраняются; лимит пары
  освобождается `DELETE /v1/sessions/{id}`); lease в data-gateway рестарт переживает;
- лимит 100 сессий на пару `(kalam, epishu)` — при превышении 429 `SessionLimit`; освобождается удалением;
- внешний доступ к UI — только через TLS-фронт (вне MVP-стенда).

## 5. Что НЕ входит в критерии приёмки MVP

Любой пункт §2 не может быть основанием для «не принято» по MVP; и наоборот — пункт §2 не заявляется как готовый.
