# ADR: классификация — skill / tool / Subur-сервис / Subur-воркер (субагент) / Awilu

**Дата:** 2026-12-17 · **Автор:** Верста · **Статус:** v1.0
**Основание:** поручение Повелителя 17.12 + валидация экспертов (Ада, Веда, Гермес) — `state/DECISION_SKILLS_SUBAGENTS_20261217.md`. Вопросы: что навык, что инструмент, что Subur-сервис/воркер, что субагент, «субагенты awilu — это Subur?». Связанные: `nemeq-runtime#388` (D1 — этот ADR), `#389` (R1 модель навыков), `#390` (R2 browser_fetch), `#391` (R3 Subur-воркер), `#392` (R4 рантайм-классификация), `#393` (V1 приёмка).

## 1. Пять классов и их границы

| Класс | Что это | Чего у него нет | Где живёт |
|---|---|---|---|
| **Awilu** | Личность: `zi` (anima, zikru-zi, style, goals) + `su` (body, zikru-su); инкарнация (Tush); память и ответственность (paqidu) | — | слой Awilu (SDD); 1 zi ↔ ≤1 активный epishu |
| **Skill** | Версионируемая **инструкция «как решать»**: компонует tools, задаёт правила/формат/онтологию | runtime, бюджет, права, скрытый цикл исполнения | `zi/skills/<name>/skill.toml` (name, version, digest, tools[], knowledge refs); реестр в манифесте Zi |
| **Tool** | Атомарный типизированный вызов: capability, args_schema, лимиты, результат, аудит; проверка qatum | собственного LLM-контекста и многошагового цикла | `su/tools/<tool>/manifest.toml` (capability, endpoint, args_schema, limits, egress, endpoint_class) |
| **Subur-сервис / воркер** | Владеет ресурсом/состоянием/очередью/внешним соединением/жизненным циклом (Firefox, whisper, секреты, шлюзы); service identity, минимальный qatum, свой UID/cgroup/netns | `zi`/`zikru-zi`/style/goals | `kind=subur` (сервис; воркер — подтип `worker`) |
| **Субагент** | **Контракт задачи**: делегирование многошаговой цели со своим LLM-контекстом и ограниченным снимком контекста; API `subagent` | — (не сущность онтологии) | **реализация — Subur-воркер** (Subur, подтип worker), не новый Awilu |

**Правила выбора:**
- нужна **инструкция** без исполнения → **skill**;
- нужен **атомарный вызов** с контрактом/qatum/аудитом → **tool**;
- нужен **общий ресурс/состояние/соединение/жизненный цикл** (пул браузеров, whisper, секреты, шлюз) → **Subur-сервис/воркер** (под фасадом tool, если вызывается агентом);
- нужно **делегировать многошаговую цель** с отдельным контекстом → **субагент** = контракт, реализуемый **Subur-воркером**;
- **Awilu** — только персональная личность (`zi`+`su`); воркер/субагент — **не** Awilu.

## 2. Таблица классификации функций

| Функция | Класс | Где / примечание |
|---|---|---|
| `browser_fetch` | **tool** (`su/tools/browser_fetch`) + **Subur browser worker** (browserd) + **skill** (в `zi/skills`) | capability `web.browser.fetch` (отдельная от `web_fetch`); воркер: UID/cgroup/netns, пул 1–2 Firefox, egress через прокси/Babu, SSRF/allowlist/size-cap, капча → `captcha_required`, v1 read-only; skill — когда `web_fetch`, когда `browser_fetch` (§3) |
| `web_fetch` (Babu) | **Subur-сервис/egress** + **tool** (уже так) | общий egress-журнал с `browser_fetch` |
| `recall`, `remember`, `claim_check` | **tools** над памятью | не субагенты; обязательные проверки — в runtime, не «по усмотрению skill» |
| `settle`, `qatum` | **примитивы runtime/guard** | не навыки и не tools-по-желанию; qatum проверяется Dispatch и на границах исполнения |
| STT | **Subur media-worker** (один whisper на всех) + **tool** | вычислительный исполнитель |
| `film→text` | **skill-пайплайн + tools** (ffmpeg, VLM через gateway, STT) | длительное — media-job worker; skill задаёт формат/онтологию (персонаж — из диалога/субтитров) |
| `facts/recent` | **tools** над памятью | `facts` каноничны, `recent` — TTL-контекст (G21); recent не подменяет факт |
| `spend/health/body_guard` | **телеметрия/enforcement Subur** (read-tools) | наблюдение/контроль, не субагенты |
| `handoff`/`now.md` | **протокол runtime** (paqidutu/massaru) | не инструмент |
| `rooms`/telegram | **Subur-шлюз/коннекторы + tools** | `send` — внешний эффект: v1 read-only → Effect v2/явное решение |
| `egress` | **Babu data-plane + guard** | — |
| `qatum` | **ядро Libbu** (admission/dispatch) | право, а не инструмент |
| **Hisabu** | **контроллер/сервис учёта и политики** (enforcement у владельцев data-plane) | G19; модуль в core |
| `evals`, `harness-bench` | **build-time инструментарий репозитория** | не рантайм |

## 3. browser_fetch (пилот G22-R2 `#390`)

- **Tool:** `su/tools/browser_fetch/manifest.toml` — `capability=web.browser.fetch` (отдельная от `web_fetch`), endpoint воркера, args_schema, limits; qatum проверяется и в tool, и в worker/egress.
- **Subur browser worker (browserd):** свой UID/cgroup/netns; пул Firefox 1–2 + idle reap; **egress только через прокси/Babu** (прямая сеть закрыта); SSRF/allowlist (каждый сетевой адрес, включая редиректы/подресурсы/WebSocket); size-cap; PDF/zip/tex — недоверенный ввод (лимиты распаковки, без исполнения); капча → `captcha_required` (граница, не обходим); v1 read-only (без форм/POST, без логинов).
- **Skill (в `zi/skills/`):** «Получение веб-источников» — когда `web_fetch` (статический HTML/GET), когда `browser_fetch` (JS-рендеринг), как возвращать источники, капча — граница.
- **Сетевой риск:** `web_fetch` exact-origin/GET не доказывает политику Firefox (редиректы, скрипты, CDN, WebSocket) → политика **каждого** сетевого назначения; единый egress-журнал с `web_fetch`; запрещённый origin блокируется и как редирект, и как подресурс.

## 4. Субагент = контракт, Subur-воркер = реализация

- **Не синонимы и не новый Awilu:** API — `subagent`; реализация — **Subur-воркер** (Subur, подтип `worker`; без `zi`/`zikru`/style/goals; service identity). Применение примитива **Spawn/reap**, не новая сущность онтологии.
- **Поля/контракт:** `worker_id`, `parent awilu_id/epishu_id`, задача, ограниченный снимок контекста + scratch, `qatum ⊆ qatum(родителя) ∩ allowlist задачи`, бюджет (резерв в Hisabu: parent/task), `cancel`, `result`; без делегирования, `mint`, `settle`/`confirm` и самостоятельных необратимых эффектов.
- **Память/ответственность:** память одна — родителя; результат воркера — **claim**, в zikru оседает только через `settle`/проверку родителя; ответственность — на родителе (paqidu).
- **Аудит и жизненный цикл:** spawn/cancel/result + traces; **orphan** — TTL + `reap`; лимит воркеров на родителя (≤4, настраиваемый).
- **SDD не ломается:** «1 zi ↔ ≤1 epishu» — про персону; воркер без `zi`; параллельные инкарнации для zi-epishu запрещены, zi-меньшие воркеры разрешены (лимит).

## 5. Безопасность и угрозы

| Угроза | Мера |
|---|---|
| Эскалация прав субагента | `qatum ⊆ родителя ∩ allowlist`; без `mint`/`settle`/необратимых эффектов; проверка admission/dispatch |
| Утечка контекста родителя | ограниченный снимок + scratch; без доступа к zikru/памяти родителя напрямую; результат — claim через родителя |
| Orphan-воркеры / утечка ресурсов | TTL + `reap`; лимит воркеров на родителя (≤4); учёт worker_id |
| Скрытый цикл из skill | skill — только инструкция; admission проверяет `tools[]`/qatum; skill не исполняется сам и не имеет бюджета/прав |
| Браузер: SSRF/egress/redirect/подресурсы | allowlist на каждое назначение; только прокси/Babu; SSRF-фильтр; единый egress-журнал |
| Недоверенные PDF/zip/tex | лимиты размера/распаковки; без исполнения; изоляция воркера (UID/cgroup/netns) |
| Капча/обход | `captcha_required` — граница; не обходим |
| Смешение ответственности | Awilu (zi) ≠ Subur-воркер; ответственность — родитель; SDD-инварианты сохранены |

## 6. Этапы G22 и DoD

| ID | Issue | Содержание | DoD (замер) |
|---|---|---|---|
| G22-D1 | `#388` | этот ADR + таблица классификации | документ, ревью Ады |
| G22-R1 | `#389` | модель навыков: `zi/skills/<name>/skill.toml`, реестр в манифесте Zi, admission (`tools[]`/qatum) | навык не запускает скрытый цикл; tools[] существуют; qatum совпадает |
| G22-R2 | `#390` | browser_fetch пилот: tool + Subur browser worker + skill | запрещённый origin/SSRF → deny; капча → `captcha_required`; один egress-журнал с web_fetch; v1 read-only |
| G22-R3 | `#391` | Subur-воркер (субагент): контракт поверх Spawn/reap | права ⊆ родителя; нет zi/zikru; бюджет/аудит; orphan reap; лимит ≤4 |
| G22-R4 | `#392` | рантайм-классификация: STT, film→text, facts/recent, spend/health/body_guard, rooms/telegram | каждая функция на своём месте; send — явное решение |
| G22-V1 | `#393` | приёмка | отчёт с числами (browser_fetch, Subur-воркер, skill-реестр) |

## 7. Затрагиваемые репозитории

- `nemeq-core`: SDD/манифест Zi (`zi/skills`), `su/tools` реестр, admission (`tools[]`/qatum), Spawn/reap (Subur-воркер), браузерный воркер/browserd (R2), `docs/architecture/CLASSIFICATION_ADR.md`.
- `nemeq-runtime`: рантайм-классификация (`#392`): STT/media-worker, facts/recent tools, spend/health, rooms/telegram send (Effect v2).
- `nemeq-harness`/`nemeq-ui`: вызовы tools/skills по классификации — по мере R4.
