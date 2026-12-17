# G17-R5 / #348 — реестр внешних инкарнаций Kalam (harness_bindings)

**Дата:** 2026-12-17 · **Автор:** Дедал · **Репозиторий:** `nemeq-core`
**Ветка:** `feat/g17-r5-harness-bindings` · **PR:** #129 · **Коммит:** `59b0a09`
**База:** stacked на `feat/g17-d1b-sdd-harness` (PR #128, G17-D1b/#352) — мержить после него
**Нормативное основание:** SDD v0.4 §5 (идентичность), §7 (failure & security), §5.1
(внешний harness как Tush); ADR `docs/design/HARNESS_KALAM_ADR.md` v1.1 §8.1;
`docs/design/G17_D2_THREAT_MODEL_AND_RIGHTS.md` (T1, T2, T3, T10).

## Что сделано

| Компонент | Файл | Строк |
|---|---|---|
| Durable-эпоха инкарнации (CAS + `tmp/rename/fsync`) | `massaru/epochs.py` | 179 |
| Реестр `harness_bindings` (attach/heartbeat/detach/revoke/expire, lease TTL, сериализация) | `massaru/bindings.py` | 422 |
| CLI `nqctl awilu attach/reconnect/heartbeat/detach/revoke/expire/list/incarnations` | `nqctl/awilu.py` | 153 |
| Проводка CLI | `nqctl/cli.py` | +25 |
| Тесты реестра и эпохи | `tests/v1/test_harness_bindings.py` | 383 |
| Тесты CLI | `tests/v1/test_awilu_cli.py` | 97 |
| Манифест мутантов | `tests/mutations/g17r5.json` | 58 |
| Раннер мутантов | `tools/mutation_run_g17r5.py` | 117 |

Ключевые решения, привязанные к SDD:

- **Эпоха не дублируется в binding.** `harness_bindings` ссылается на эпоху, но не
  хранит авторитетную копию (§5.1: «не второй источник epoch»). Поле `epoch` в файле
  реестра — только для отладки; проверки идут через `EpochStore`.
- **`epoch == current`, не `<`.** Старый и «будущий» epoch отвергаются одинаково
  (`EpochMismatch` с кодом `epoch_mismatch`); чужой `incarnation_id` —
  `incarnation_mismatch`.
- **Инкарнация = binding `(awilu, harness, host)`.** Один активный binding на zi;
  heartbeat/reconnect **не** меняют `generation`; `generation+1` — только после
  завершения предыдущего binding (`detach`/`revoke`/`expire`).
- **`tush_session` не bump-ит.** Передача новой `session_id` при reconnect — это
  подтранзакция: `generation` и epoch остаются прежними.
- **lease/TTL.** `expire()` переводит в `sleep` при отсутствии heartbeat дольше
  `lease_ttl_s × lease_misses` (по умолчанию 90 с × 3).
- **Сериализация.** Все мутации реестра под `flock(LOCK_EX)`; `attach` сериализован
  по реестру, что даёт инвариант «1 zi ↔ 1 активная инкарнация» и на гонках.
- **`revoke` поднимает эпоху** → все ранее выданные qatum становятся недействительны.

## Замер (DoD)

| Проверка | Команда | Результат |
|---|---|---|
| Тесты R5 | `python3 -m pytest tests/v1/test_harness_bindings.py tests/v1/test_awilu_cli.py -q` | **39 passed** |
| Мутанты | `python3 tools/mutation_run_g17r5.py` | **killed 8/8, errors 0** |
| Регрессия | `python3 -m pytest` | **1173 passed, 30 skipped** (база 1134 + 39 новых) |
| Lint | `python3 tools/lint.py` | `lint: 237 files ok`, exit 0 |

Мутанты (каждый ловится назначенным тестом):

| ID | Мутант | Пойман тестом |
|---|---|---|
| M1 | fence по `<` вместо `!=` (будущий epoch проходит) | `test_check_rejects_future_epoch` |
| M2 | `bump` без CAS | `test_bump_cas_conflict_leaves_file` |
| M3 | второй attach на активный binding разрешён | `test_second_attach_other_host_rejected` |
| M4 | reconnect поднимает `generation` | `test_second_attach_same_host_is_reconnect` |
| M5 | heartbeat без проверки epoch | `test_heartbeat_rejects_future_epoch` |
| M6 | `expire` никогда не спит | `test_expire_auto_sleeps_on_missing_heartbeat` |
| M7 | `revoke` без bump эпохи | `test_revoke_blocks_attach_and_bumps_epoch` |
| M8 | проверка уникальности по zi отключена | `test_second_attach_other_epishu_same_zi_rejected` |

### DoD по пунктам

1. **Второй attach отклонён** — `test_second_attach_other_host_rejected`,
   `test_second_attach_other_epishu_same_zi_rejected`, `test_cli_second_attach_is_conflict`.
2. **Старый/будущий epoch отклонены** — `test_check_rejects_old_epoch`,
   `test_check_rejects_future_epoch`, `test_heartbeat_rejects_old_epoch`,
   `test_heartbeat_rejects_future_epoch`.
3. **Reconnect не меняет generation** — `test_second_attach_same_host_is_reconnect`,
   `test_reconnect_method_keeps_generation`, `test_heartbeat_keeps_generation`.

## Доля Умману (правило ≥80%)

**Дедал 100% / Умману 0%** от `retained_ummanu_lines / total_added_lines = 0 / 1526`.
Правило ≥80% нарушено; причина — канал недоступен: за сессию проходили таймауты с пустым
ответом (журнал `ummanu/correspondence/2026-12-17.jsonl`: 300.8 с, 120.4 с, 120.4 с,
180.5 с, 180.5 с — все `timeout`, `answer` пуст). Единственный ответ `ok` (94.3 с, 872
байта) относился к предыдущему ТЗ (HostKit version-sort), а не к R5. Параллельно тред дня
занимала другая сессия (G17-R6/#349): `POST /api/session/.../message` не обслуживался.
ТЗ написаны полностью и лежат вне репозитория (`/home/daedalus/work/nc-g17r5-tz/`:
`TZ_G17R5_epochs.md`, `TZ_G17R5_bindings.md`, `TZ_G17R5_tests.md`), но код и тесты
пришлось писать самому. Доля подлежит переигровке при следующем изменении этих файлов.

Разбивка добавленных строк: код 779, тесты 480, мутанты+раннер 175, отчёт 92.

## Ограничения / что не входит

- **API-слой apiserver не подключён.** Реестр доступен через CLI и Python; REST-ресурс
  `harnessbindings` в `apiserver` не добавлялся — аддитивная работа, не блокирует DoD.
- **`run`-сериализация по zi** реализована как общий `flock` реестра (сильнее
  требуемой гранулярности), отдельного zi-лока нет.
- **Reconciliation эффектов `unknown`** (после auto-sleep) — вне среза: это G17-R6/#349.
- Эпоха хранится в `<state-root>/state/installation/epochs/<epishu-id>.json`; интеграция
  с `idu/epoch.py` (in-memory гейт llm-gateway) — отдельная задача R6.
