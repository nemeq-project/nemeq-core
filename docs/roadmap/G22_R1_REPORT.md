# G22-R1 / #389 — модель навыков: skill.toml, реестр в манифесте Zi, admission

**Дата:** 2026-12-17 · **Автор:** Дедал · **Репозиторий:** `nemeq-core`
**Ветка:** `feat/g22-r1-skills` · **PR:** nemeq-core#136 (реализация `7c76ae4`)
**Основание:** `docs/architecture/CLASSIFICATION_ADR.md` v1.1 (§6, G22-R1);
issue `nemeq-runtime#389`; чек-лист `docs/acceptance/V1_CHECKLISTS.md` §5
(`nemeq-runtime#393`).
**Контракт:** `docs/architecture/SKILL_MODEL.md`.
**Артефакты замеров:** `/home/daedalus/work/g22r1-artifacts/`.

## Что сделано

| Компонент | Файл | Строк |
|---|---|---:|
| Модель навыка: разбор `skill.toml`, `validate_skill_entry`, реестр, каталог tools/qatum | `apiserver/skills.py` | 201 |
| Admission: `check_zi_skills`, `check_tool_registry`, `admit(..., tools=)` | `apiserver/admission.py` | +68 |
| Каталог инструментов из `Su.spec.manifest.tools` (или `tools_provider`) | `apiserver/handlers.py` | +35/-2 |
| `spec.manifest` Zi/Su обязан быть объектом | `apiserver/resources.py` | +4 |
| Реестр `skills` в манифесте Zi-пакета сверяется с `tools[].capability` | `massaru/awilu_package.py` | +15/-1 |
| Контракт поля/правила | `docs/architecture/SKILL_MODEL.md` | 102 |
| Тесты модели и admission | `tests/p0/test_skills.py` | 260 |
| Тесты admission/API | `tests/p0/test_skills_admission.py` | 180 |
| Тесты манифеста пакета | `tests/v1/test_awilu_package.py` | +40 |
| Спека мутантов | `tests/mutations/g22r1.json` | 58 |

Навык — только инструкция: `name`, `version`, `digest`, `instructions`,
`tools[]{name,qatum}`, `knowledge[]`. Поля исполнения и прав (`runtime`, `budget`,
`permissions`, `qatum` на верхнем уровне, `loop`, `exec`, `command`, `entrypoint`,
`spawn`, `schedule`, `capabilities`, `grants`) отвергаются как
`skill is instruction-only`. Записи реестра в `Zi.spec.manifest.skills` совпадают
по форме с `skill.toml`; `tools[]` сверяются с каталогом, `qatum` — на равенство.
Без каталога инструментов admission навыков отказывает (fail-closed), а не
принимает самодекларацию. Навык нигде не исполняется: в новых модулях нет
`eval`/`exec`/subprocess/сети.

## DoD → замер

| Критерий G22-R1 | Реализация | Проверка |
|---|---|---|
| `zi/skills/<name>/skill.toml` (name, version, digest, tools[], knowledge refs) | `parse_skill_toml`, `load_skill` | `test_parse_skill_toml_accepts_the_model`, `test_load_skill_reads_zi_layout` |
| Реестр в манифесте Zi | `Zi.spec.manifest.skills` | `test_admit_zi_skill_with_existing_tool_allows` |
| Навык не запускает скрытый цикл | запрет runtime/budget/rights, нет исполнения | `test_skill_cannot_declare_runtime_budget_or_rights`, `test_admit_zi_skill_runtime_denies` |
| `tools[]` существуют | `validate_skill_registry` + `admit(..., tools=)` | `test_registry_denies_missing_tool`, `test_admit_zi_missing_tool_denies`, `test_api_zi_skill_without_su_tool_is_denied` |
| `qatum` совпадает | равенство qatum каталога и навыка | `test_registry_denies_qatum_mismatch`, `test_admit_zi_qatum_mismatch_denies`, `test_api_zi_skill_qatum_mismatch_is_denied` |
| Реестр пакета | `awilu_package.validate_manifest` | `test_manifest_skill_registry_is_checked_against_tools` |

## Замер

```text
$ cd /home/daedalus/work/nc-g22r1-core
$ python3 -m pytest tests/p0/test_skills.py \
    tests/p0/test_skills_admission.py tests/v1/test_awilu_package.py \
    -q -o addopts=''
103 passed in 2.46s
EXIT 0

$ python3 tools/lint.py
lint: 242 files ok
EXIT 0

$ python3 -m pytest -q -o addopts='-m "not slow"'
2 failed, 1323 passed, 30 skipped, 1 deselected in 119.67s
EXIT 1
```

Два падения полного набора — `tests/v1/test_harness_bindings.py::
test_epoch_bump_is_serialized_across_processes` и
`test_epoch_lock_blocks_second_process`: `PermissionError` при создании
multiprocessing semaphore (`/dev/shm` в этой среде). Оба теста не связаны с
G22-R1 и воспроизведены на нетронутом `origin/main`
(`/home/daedalus/work/g22r1-artifacts/baseline-main-harness.log`).

### Мутанты

Метамутант `--spec` локально отказал: его baseline запускает весь набор и
упирается в те же два чужих env-теста (`/dev/shm`). Мутанты прогнаны точечно
через тот же `tools.metamutant.kill_mutant` по целевым тестам:

| ID | Мутант | Целевой тест | Вердикт |
|---|---|---|---|
| G22R1-M1 | admission не проверяет реестр навыков | `test_admit_zi_missing_tool_denies` | KILLED |
| G22R1-M2 | сравнение qatum отключено | `test_registry_denies_qatum_mismatch` | KILLED |
| G22R1-M3 | проверка существования tool отключена | `test_registry_denies_missing_tool` | KILLED |
| G22R1-M4 | `admit(Su)` не проверяет `manifest.tools` | `test_api_su_malformed_tool_registry_is_denied` | KILLED |
| G22R1-M5 | запрет runtime/прав отключён | `test_skill_cannot_declare_runtime_budget_or_rights` | KILLED |
| G22R1-M6 | пакет не сверяет `skills` с `tools/qatum` | `test_manifest_skill_registry_is_checked_against_tools` | KILLED |
| G22R1-M7 | API-handler не передаёт каталог Su | `test_api_zi_skills_use_su_tool_registry` | KILLED |

Итог: **7/7 killed** (`/home/daedalus/work/g22r1-artifacts/mutants-targeted.log`).

## Доля Умману (правило ≥80%)

| Дата | № | Время | Session | Ответ |
|---|---|---|---|---|
| 2026-12-17 | 1 | 14:43:05 UTC, 300.7 с, `timeout` | `ses_d7b8fa6c7ffeS8B688KZRJv5jm` | пуст |

`retained_ummanu_lines / total_added_lines = 0 / 963 = 0%`;
**Дедал 100% / Умману 0%**. Правило ≥80% нарушено: канал недоступен — в
13:13–14:43 17.12 все вызовы Умману завершались `timeout` без ответа (журнал
`/home/daedalus/work/ummanu/correspondence/2026-12-17.jsonl`). Задача сделана
Дедалом, чтобы не блокировать P0.

## Риски / долги

- Каталог инструментов в API берётся из `Su.spec.manifest.tools`; R2
  (`#390`) должен заполнить его для `browser_fetch` или подключить
  `tools_provider`. Без этого навык, ссылающийся на новый tool, будет отклонён
  (это ожидаемое fail-closed поведение).
- R1 — модель и admission; загрузка навыка в prompt/runtime и его исполнение
  этим PR не добавляются (у навыка нет runtime/цикла).
- CI на head стоит в очереди (`Waiting to run`); локальные прогоны выше.
