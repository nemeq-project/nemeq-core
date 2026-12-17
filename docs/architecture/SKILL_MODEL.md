# Модель навыков (G22-R1 / #389)

**Дата:** 2026-12-17 · **Основание:** `docs/architecture/CLASSIFICATION_ADR.md` v1.1,
DoD G22-R1 (`#389`). **Статус:** контракт v1.

Навык — версионируемая **инструкция «как решать»**. У него нет runtime, бюджета,
прав и собственного цикла исполнения: он не запускает модели и не вызывает
инструменты сам. Навык лишь называет инструменты, которые ему нужны, и
указывает знания. Admission проверяет ссылки, а исполнение по-прежнему идёт
через обычный dispatch/guard с qatum.

## 1. Файл `zi/skills/<name>/skill.toml`

```toml
name = "web-sources"
version = "1.0.0"
digest = "sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
instructions = """
Как получать веб-источники: web_fetch — статический HTML/GET,
browser_fetch — только если нужен JS-рендеринг.
"""
knowledge = ["knowledge/web-sources.md"]

[[tools]]
name = "web_fetch"
qatum = "web:fetch"

[[tools]]
name = "browser_fetch"
qatum = "web.browser.fetch"
```

Поля (все обязательны):

| Поле | Правило |
|---|---|
| `name` | `^[a-z0-9][a-z0-9-]{0,62}$`; совпадает с именем каталога |
| `version` | `^\d+\.\d+\.\d+(?:[-+][0-9A-Za-z.-]+)?$` |
| `digest` | `^sha256:[0-9a-f]{64}$`; digest содержимого навыка от сборщика Zi |
| `instructions` | непустой текст после `strip()`, ≤ 65536 символов |
| `tools` | список `{name, qatum}`; `name` — `^[a-z0-9][a-z0-9._-]{0,127}$`, `qatum` — `^[A-Za-z0-9][A-Za-z0-9:._/-]{0,127}$`; дубликаты запрещены |
| `knowledge` | список безопасных относительных путей (без `/` в начале, `\`, пустых сегментов, `.`/`..`, NUL/управляющих) |

Неизвестные поля запрещены. Поля исполнения и прав (`runtime`, `budget`,
`permissions`, `capabilities`, `grants`, `qatum` на верхнем уровне, `loop`,
`exec`, `command`, `entrypoint`, `spawn`, `schedule`) отклоняются с текстом
`skill is instruction-only: field '<key>' is not allowed`.

## 2. Реестр в манифесте Zi

Реестр повторяет те же записи (одна запись = содержимое `skill.toml`) в
`Zi.spec.manifest.skills`:

```json
{
  "skills": [
    {
      "name": "web-sources",
      "version": "1.0.0",
      "digest": "sha256:…",
      "instructions": "…",
      "tools": [{"name": "web_fetch", "qatum": "web:fetch"}],
      "knowledge": ["knowledge/web-sources.md"]
    }
  ]
}
```

Имена навыков в реестре уникальны. `spec.manifest` для `Zi`/`Su` обязан быть
объектом (иначе `422 Invalid`).

## 3. Инструменты и qatum

Каталог инструментов — отображение `name → qatum`. Его источник:

* в API — `spec.manifest.tools` объектов `Su` (список/словарь; формы
  `{name: qatum}`, `{name: {"qatum": …}}`, `[{name, qatum}]` и алиас
  `capability` вместо `qatum`); обработчик собирает каталог из хранилища;
* в пакете Zi (`massaru.awilu_package`) — список `tools` этого же манифеста,
  где `capability` — qatum инструмента.

Admission `Zi` проверяет по каждому skill:

1. каждый `tools[].name` есть в каталоге;
2. `tools[].qatum` совпадает с qatum из каталога.

Нет каталога инструментов — отказ (`422`), даже если инструменты не названы:
ссылки навыка нельзя удостоверять самодекларацией. Отказ в admission
возвращает `Decision(allowed=False, status=422, reason="Invalid")` и
`audit.result="deny"` с detail.

## 4. Код

| Модуль | Роль |
|---|---|
| `apiserver/skills.py` | разбор/валидация `skill.toml`, реестра и каталога инструментов |
| `apiserver/admission.py` | `check_zi_skills`, `check_tool_registry`, интеграция в `admit(..., tools=…)` |
| `apiserver/handlers.py` | `Api._tools()`: каталог из `Su.spec.manifest.tools` (или `tools_provider`) |
| `massaru/awilu_package.py` | реестр `skills` в манифесте Zi-пакета против `tools[].capability` |

Навык не исполняется ни одним из этих модулей: нет `eval`/`exec`/subprocess,
модель — только данные и проверки.
