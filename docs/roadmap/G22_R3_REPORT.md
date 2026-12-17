# G22-R3 / #391 — Subur-воркер (субагент) поверх Spawn/reap

**Дата:** 2026-12-17 · **Автор:** Дедал · **Репозиторий:** `nemeq-core`
**Ветка:** `feat/g22-r3-subur-worker` · **PR:** #134 · **Коммит кода:** `d5e763b`
**Основание:** `docs/architecture/CLASSIFICATION_ADR.md` v1.1 §4–§6;
`nemeq-runtime#391` (G22-R3); приёмка `nemeq-runtime#393`;
`state/DECISION_SKILLS_SUBAGENTS_20261217.md` (через ADR).
**Локальные логи:** `/home/daedalus/work/g22r3-artifacts/`.

## 1. Что сделано

| Компонент | Файл | Строк |
|---|---|---:|
| Контракт воркера и менеджер жизненного цикла | `subur/worker.py` | 828 |
| Публичные экспорты | `subur/__init__.py` | 31 |
| Тесты (24) | `tests/test_g22_r3_worker.py` | 476 |
| Мутанты (13) | `tests/mutations/g22r3.json` | 93 |
| Раннер мутантов | `tools/mutation_run_g22r3.py` | 117 |
| Регистрация пакета | `pyproject.toml`, `tools/lint.py` | +2 |

Ключевые решения:

- **Субагент — контракт, не Awilu.** `SuburWorkerManager` создаёт сервисную
  запись воркера (`worker_id`, `parent_epishu`, `task`, `trace_id`); полей
  `zi`/`zikru`/`style`/`goals`/`anima`/`persona` в контракте нет, а контекстный
  снимок рекурсивно отвергает такие ключи (`ForbiddenWorkerField`).
- **Права только сужаются.** При `qatum=None` эффективные права =
  `(parent_qatum ∩ allowlist) − FORBIDDEN_CAPABILITIES`; при явном `qatum`
  проверяется `qatum ⊆ parent_qatum ∩ allowlist`, заодно запрещены
  `mint/settle/confirm/delegate/spawn/subagent/zikru/memory.write/effect.irreversible`.
- **Память у родителя.** Результат воркера — `claim` с `claim_committed=false`;
  менеджер не пишет в zikru и не принимает claim за факт. Принятие —
  ответственность родителя (`parent_epishu` фиксируется в записи и аудите).
- **Бюджет — резерв в Hisabu под parent/task.** `SuburWorkerManager` общается с
  G19-портом `HisabuPort(reserve/commit/abort)`, передавая `parent_epishu`,
  `task`, `worker_id`, TTL и нормализованный бюджет
  `{tokens, steps, seconds}`. Реализация Hisabu — R1 `#369`, в этом срезе порт
  проверен FakeHisabu (spawn-fail → abort, completed → commit, fail/cancel/
  orphan → abort).
- **Spawn/reap — примитив Libbu.** Воркер — реальный процесс через
  `Kernel.spawn`; нормальный путь — `Kernel.reap`; отмена — SIGTERM группе
  процесса; orphan — SIGTERM → reap → при `ReapTimeout` SIGKILL → reap.
- **Изоляция запуска.** Свой scratch `0700`, `context.json` `0600`, результат
  читается из scratch; дочернее окружение не наследует `os.environ` родителя —
  только `PATH`/`LANG`/`LC_ALL` (при наличии), явный `env` и `NEMEQ_WORKER_*`.
- **Лимит.** Активные (`running`/`cancelling`) воркеры считаются на
  `parent_epishu`; по умолчанию `max_workers_per_parent=4`, параметр
  настраиваемый; проверка до резерва бюджета.
- **Аудит.** События `spawn`, `cancel`, `result`, `orphan_reap` с `trace_id`
  (и `qatum`, `task_sha256`, `context_sha256`, `reservation_id`, `exit_code`,
  `claim_committed=false`); вызывается `audit_sink` и пишется `manager.audit`.
- **Путевая безопасность.** `worker_id`/`parent_epishu` — `^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`;
  `../` и прочие идентификаторы отвергаются до резерва/scratch.

## 2. DoD → замер

| Требование G22-R3 / V1 | Замер | Результат |
|---|---|---|
| Контракт поверх Spawn/reap | `SuburWorkerManager.spawn` вызывает `Kernel.spawn`, `reap` — `Kernel.reap`; тесты на реальном `Kernel` | да |
| Права ⊆ родителя | `test_qatum_is_parent_and_allowlist_intersection` (эскалация → `WorkerRightsError`, явный `settle` → `ForbiddenCapability`); M1/M2 | 24/24, 13/13 |
| Нет zi/zikru/style/goals | `test_context_persona_fields_are_rejected`; отсутствие этих переменных в child env; M3 | да |
| Нет делегирования/mint/settle/необратимых эффектов | `FORBIDDEN_CAPABILITIES` фильтрует/отклоняет; `manager.can(worker, "settle"/"mint"/"delegate") is False`; M2/M12 | да |
| Бюджет в Hisabu (parent/task) | `test_budget_reserve_commit_and_abort` (+usage commit, failed → abort); `test_spawn_failure_aborts_budget_and_cleans_scratch`; M10 | да (через `HisabuPort`, R1 #369 ещё не влит) |
| Аудит spawn/cancel/result + traces | `test_spawn_context_env_scratch_and_claim` (spawn/result + trace), `test_cancel_is_idempotent_and_blocks_completion`, `test_sweep_ttl_orphans_worker` (orphan) | да |
| Orphan TTL/reap | `test_sweep_ttl_orphans_worker` (1009 → нет, 1011 → orphaned), `test_parent_lost_orphans_and_blocks_new_spawn`; M6/M7 | да |
| Лимит ≤4 | `test_worker_limit_four_and_release_after_reap` (4 + 5-й отказ, освобождение после reap); M4/M5 | да |
| Cancel; `completed` недостижим после cancel | `test_cancel_is_idempotent_and_blocks_completion` (late claim игнорируется); M8 | да |
| Результат — claim → в zikru только через settle/проверку родителя | `claim_committed=false`, нет записи в память; `test_spawn_...` и `test_failed_claim_with_usage_commits_used_budget` | да |
| Ответственность на родителе | `parent_epishu` в записи, аудите и env; `can()` только по qatum воркера | да |
| Изоляция контекста/scratch | `test_spawn_context_env_scratch_and_claim` (родительский секрет не попал ребёнку, снимок не мутируется, scratch 0700, context 0600); M9 | да |
| Дубль `worker_id` и небезопасные id | `test_duplicate_worker_id_is_rejected`, `test_unsafe_identifiers_are_rejected`; M13 | да |
| Измеримый отчёт | этот файл + комментарий в `nemeq-runtime#391` | да |

## 3. Проверки

| Проверка | Команда | Результат |
|---|---|---|
| Целевые тесты | `python3 -m pytest -o addopts="" -q tests/test_g22_r3_worker.py` | **24 passed**, exit 0 |
| Мутанты | `python3 tools/mutation_run_g22r3.py` | **killed 13/13, errors 0**, exit 0 |
| Lint | `python3 tools/lint.py` | `lint: 243 files ok`, exit 0 |
| Полный non-slow прогон | `python3 -m pytest -o addopts="" -q -m "not slow"` | **1260 passed, 2 failed, 30 skipped, 1 deselected** (113.93 s) |
| Baseline до изменений | контрольный прогон `tests/v1/test_harness_bindings.py` на базе `bb8caeb` | те же 2 failed |
| Покрытие модуля (доп.) | `python3 -m pytest ... tests/test_g22_r3_worker.py --cov=subur.worker` | **84%** (398 stmts, 65 miss) |

Два baseline-падения — окружающая среда контейнера, не G22-R3:
`tests/v1/test_harness_bindings.py::test_epoch_bump_is_serialized_across_processes`
и `::test_epoch_lock_blocks_second_process` (создание `multiprocessing.SemLock` →
`PermissionError`). Логи: `pytest_full_count.log`, `baseline_failures.log`.

## 4. Умману (правило ≥80%)

| Дата | № | Время UTC | Session | Статус | Строк |
|---|---:|---:|---|---|---:|
| 2026-12-17 | 31 (`2026-12-17.jsonl`) | 14:37–14:42, 300.9 с | `ses_d7e7b7640ffekTLZr2rTSBHJ2x` | timeout (NO_ANSWER) | 0 |

ТЗ: `/home/daedalus/work/ummanu/task_20261217_g22r3_worker.md`. Вызов
`ummanu-dev --timeout 300` не получил ответа: канал Умману в этот интервал
обрабатывал параллельные ТЗ других задач (G19/G20/G22), несколько вызовов
завершились `timeout` подряд. Ответа нет, код и тесты написаны Дедалом.

**Дедал 100% / Умману 0%**; `retained_ummanu_lines / total_added_lines = 0 / 1547` (код, тесты, мутанты и раннер; без docs-отчёта).
Правило ≥80% нарушено; причина — недоступность канала, а не отказ от делегирования.

## 5. Ограничения и риски

1. **Hisabu R1 (#369) ещё не влит.** Контракт использует узкий `HisabuPort`;
   живой адаптер `reserve/commit/abort` подключит R1/G19. Сейчас проверено на
   FakeHisabu; в `reserve` уже передаются parent/task identity и весь бюджет.
2. **Реестр воркеров в памяти менеджера.** TTL/reap и лимит работают в рамках
   процесса владельца; после `kill -9` менеджера реестр теряется. Durable-реестр
   и cross-process reap не входили в DoD R3 (это отдельная задача, если нужна).
3. **Изоляция ОС.** Модуль даёт контракт и scratch-изоляцию, но не создаёт
   отдельные UID/cgroup/netns — это зона Subur-воркера/инфраструктуры (R2/ADR §5).
4. **Внешнее принятие результата.** `claim` не становится фактом в zikru в этом
   модуле: нет zikru-записи и нет `settle`; это обязанность родителя по ADR.
5. **Отмена кооперативна на уровне процесса.** `cancel` шлёт SIGTERM; если
   воркер игнорирует сигнал, освобождение делает `sweep` (SIGTERM → SIGKILL),
   либо родитель вызывает `reap` с таймаутом.
