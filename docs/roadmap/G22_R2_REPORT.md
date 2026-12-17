# G22-R2 (#390) — browser_fetch пилот

**Дата:** 2026-12-17
**Репозиторий:** nemeq-core, ветка `feat/g22-r2-browser-fetch` (PR #137); база — main `b4e7fdc` (уже с G22-R1/#389 и G22-R3/#391)
**Артефакт отчёта:** `docs/roadmap/G22_R2_REPORT.md` (этот файл); сырые логи —
`/home/daedalus/work/g22r2-artifacts/`.
**Основание:** `docs/architecture/CLASSIFICATION_ADR.md` v1.1 (§3, G22-R2),
поручение Повелителя 17.12.

## Что сделано

Пилот `browser_fetch` реализован в `nemeq-core`:

- **Tool-контракт:** `su/tools/browser_fetch/manifest.toml` —
  `capability = web.browser.fetch`, отдельный `qatum_scope`, endpoint
  воркера, `args_schema` (только `url`, https, без query/fragment),
  `limits`, `egress = proxy/babu/direct=false/journal=egress-ledger`.
  Загрузка/строгая валидация — `browserd/manifest.py`.
- **SSRF/allowlist guard:** `browserd/guard.py` — policy store web_fetch,
  резолв **всех** A/AAAA после DNS на каждое назначение, запрет
  loopback/private/link-local/metadata/reserved/`nemeq_infra`/IPv4-mapped,
  pinned IP, запись allow/deny в **тот же** `EgressLedger`, что и
  `web_fetch`. Повторный резолв на каждом соединении — защита от DNS
  rebinding; смена A/AAAA на закрытый адрес даёт deny до соединения.
- **CONNECT-прокси воркера:** `browserd/proxy.py` — браузер ходит только
  через локальный `CONNECT host:443`; прокси вызывает guard на каждый
  CONNECT, соединяется только с проверенным IP и туннелирует без
  расшифровки TLS. POST/иные методы на уровне соединения не проходят.
- **Пул и воркер:** `browserd/pool.py` (1–2 сессии, переиспользование,
  idle-reap) и `browserd/worker.py` (qatum-first → запросы страницы через
  `on_request` → content-политика → итог в egress-журнале).
- **Content-политика:** `browserd/content.py` — size-cap, детекция капчи
  (`captcha_required`), недоверенные PDF/zip с лимитами распаковки,
  без исполнения; TeX не запускается.
- **Реальный движок (опционально):** `browserd/playwright_engine.py` —
  Firefox/Chromium через Playwright с proxy-server и route-проверкой
  каждого запроса; playwright импортируется лениво. Проверен на
  fake-Playwright (без установленного браузера).
- **Qatum:** `web.browser.fetch` — отдельный scope в
  `egress/qatum.py`/`egress/issuer.py`; `web:fetch` по умолчанию сохранён.
- **Skill:** `zi/skills/web-sources/skill.toml` + `SKILL.md` (когда
  `web_fetch`, когда `browser_fetch`, как возвращать источники,
  капча/SSRF — граница). Формат соответствует G22-R1 (`instructions`,
  `tools[]{name,qatum}`, `knowledge[]`, digest по `SKILL.md`); навык
  проходит `apiserver.skills.validate_skill_registry` с каталогом
  `web_fetch→web:fetch`, `browser_fetch→web.browser.fetch`.

## DoD → замер

| Требование | Где проверено | Замер |
|---|---|---|
| Запрещённый origin/SSRF → deny | `tests/browserd/test_guard.py`, `test_proxy.py` | **28 + 10 тестов passed**; loopback/private/link-local/metadata/reserved/IPv4-mapped, `nemeq_infra`, политика, порт, схема |
| IP после DNS на каждом соединении; редиректы и подресурсы | `test_guard.py`, `test_proxy.py`, `test_worker.py`, `test_engine.py` | denial на main/redirect/subresource; CONNECT-прокси резолвит заново на каждое соединение |
| DNS rebinding A и AAAA → deny, запрос не уходит | `test_guard.py::test_dns_rebinding_*`, `test_proxy.py::test_dns_rebinding_*` | 4 теста passed; connector не вызывается после deny |
| Подключение только к проверенному IP (pinned) | `test_proxy.py::test_guard_receives_ip_not_hostname_from_connector` | connector получает `93.184.216.34`, не hostname |
| Капча → `captcha_required` | `test_content.py`, `test_worker.py::test_captcha_returns_captcha_required` | 12 + 15 тестов; виджеты/заголовок/429-граница |
| Один egress-журнал с `web_fetch` | `test_guard.py::test_single_egress_journal_with_web_fetch` | один `egress.jsonl`: `wf-1` (result:200) + `bf-1` (browser:request:admitted) |
| v1 read-only (без форм/POST) | `test_guard.py::test_read_only_*`, `test_worker.py::test_post_*`, `test_manifest.py` | main POST и POST-подресурс → `read_only`; manifest `read_only=true`, `methods=["GET"]` |
| Size-cap | `test_content.py`, `test_worker.py::test_size_cap_truncates_body` | тело > лимита обрезается, `truncated=true` |
| PDF/zip — недоверенный ввод | `test_content.py::test_untrusted_*`, `test_worker.py::test_zip_*` | лимиты членов/размера, path traversal/symlink → deny, без исполнения |
| Пул 1–2 + idle-reap | `test_pool.py` | **10 тестов passed**; size 1..2, timeout, reuse, TTL-reap, failed start |
| Manifest + capability + qatum scope | `test_manifest.py`, `test_qatum_scope.py` | **12 + 12 тестов passed**; web:fetch и web.browser.fetch взаимно не принимаются |
| Skill проходит R1-модель и admission tools/qatum | `test_manifest.py::test_skill_seed_matches_r1_model_and_tool_catalog` | `validate_skill_registry` принял навык; без `browser_fetch` в каталоге → отказ |

## Тесты и проверки

- `python3 -m pytest tests/browserd tests/egress` → **301 passed**, exit 0.
- `python3 -m pytest tests/browserd` → **93 passed**, exit 0.
- `python3 -m pytest` (полный прогон) → **2 failed, 1483 passed, 30 skipped, 2 deselected**, exit 1. Оба падения — `tests/v1/test_harness_bindings.py` (`multiprocessing` SemLock, `PermissionError`), воспроизводятся на `origin/main` `b4e7fdc`; PR их не вносит.
- `python3 tools/lint.py` → **276 files ok**, exit 0.
- `python3 tools/mutation_run_g22r2.py` → **killed 12/12, errors 0**, exit 0.
- Тесты мутантов: `tests/mutations/g22r2.json` (12 мутантов: policy deny,
  DNS-фильтр, SSRF-код, read-only, ledger fail-closed, капча, zip-лимит,
  size-cap, manifest, pinned IP, qatum, scope).

## Ограничения / что осталось

- **Реальный Firefox/Chromium e2e не запускался:** в контейнере
  `a-dsharn` нет Firefox/Chromium (Chromium Playwright не стартует:
  отсутствуют libatk и др.), нет root/user-namespaces
  (`unshare -Urn` → permission denied). `PlaywrightEngine` проверен на
  fake-Playwright; реальный браузер — зона V1-приёмки (#393).
- **UID/cgroup/netns-изоляция воркера** не разворачивалась (нужен
  root/systemd и отдельная сетевая топология с прокси/Babu); в пилоте
  проверена логика прокси/pinned IP. Это остаётся для установщика/приёмки.
- **R1 (#389) модель/реестр/admission** влиты параллельно
  (`nemeq-core#136`): seed-навык проходит `validate_skill_registry`.
  Заполнение `Su.spec.manifest.tools` в установщике/API (передать
  `browser_fetch→web.browser.fetch`) остаётся за инфраструктурой; в
  тесте каталог собран из `manifest.toml`.
- **R3 (#391)** контракт Subur-воркера влит параллельно
  (`nemeq-core#134`), но `browserd` ещё не подключён к `subur.worker`:
  `BrowserWorker` — библиотечный data-plane; UDS/сервисная обвязка и
  отдельные UID/cgroup/netns — следующий шаг/инфраструктура.
- WebSocket в v1 запрещён (deny) как отдельный класс назначений; в пилоте
  проверен отказ на `wss://`, разрешённый WebSocket-профиль не вводился
  (v1 read-only).

## Умману

Журнал `work/ummanu/correspondence/2026-12-17.jsonl`: вызовов по G22-R2
в этом цикле **нет** (0 записей). Причина: R1 и R3 влиты уже после
написания кода (main `b4e7fdc`), а задача шла под автоконтролем с
требованием быстрого отчёта; код и тесты пилота подготовлены Дедалом.

- `retained_ummanu_lines / total_added_lines = 0 / 3748 = 0%` (код+тесты: 3432 строки)
- **Дедал 100% / Умману 0%** — отклонение от порога ≥80% зафиксировано;
  следующий шаг (сервисная обвязка/реальный движок после стабилизации
  контракта R1/R3) передавать Умману.
