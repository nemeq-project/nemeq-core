# E-15 · Память и сон авилу (T-179 / R-15, N-25)

**Статус:** документ + предрегистрация · **Дата замера:** 2026-12-30 · **Стенд:** `c-awilu-home`
(5 существ: sever, lira, alba, leo, argus) · **Код:** `nemeq-harness` `origin/main` `1660304`
(`awilu_cli.py`, `tools/memory.py`, `session/*`) · **Связь:** R-18 «Такты авилу» (свой журнал тактов),
R-10/N-20 (стенд).

Документ фиксирует **как устроена память и сон авилу сегодня** (по замеру, не по замыслу),
сверяет её с zikru nemeq-runtime и **предрегистрирует** проверку разрывов. «Ноу-хау» —
не публиковать наружу без решения владельца.

## 1. Резюме

| Слой | Что есть у авилу (30.12) | Итог |
|---|---|---|
| `zikru-zi` (память личности) | `materialized/zi/zikru-zi/baseline.md`, статичный, `-r--------` | **только чтение пакета**; личность не пишет, recall из него не идёт |
| `zikru-su` (память тела) | `materialized/zikru-su/POLICY.md` (463 Б), статичный | только политика; личных данных нет |
| `memory` tool | `MemoryStore` — **in-memory на один turn** (пересоздаётся в `_make_toolset` каждый вызов) | между уроками **не персистируется** |
| `recall`-гейт | capability `memory` в allowlist `NEMEQ_AWILU_TOOLS` | гейт «инструмент разрешён/нет»; фильтра по классу/корню нет |
| Сон | `awilu lesson` = wake → turn → sleep (drain + checkpoint + revoke lease) | технический сон; **консолидации нет** |
| Дневной буфер (`now`) | отсутствует | **нет** |
| Персистентное | checkpoint сессии (`checkpoints/<name>.json`), `workspace/notes.md`, spill | транскрипт и заметки, не структурированная память |

Вывод: у авилу сейчас нет zikru-памяти в смысле nemeq-runtime (запись → провенанс → recall-гейт →
сон-консолидация). Есть статичная `baseline.md` (зи) + политика (су) и эфемерный `memory`-инструмент
в пределах одного turn. R-18 «такты» без персистентной памяти опираются только на `notes.md`
и checkpoint.

## 2. Замер 30.12.2026 09:10 UTC (c-awilu-home)

### 2.1. zikru-zi — `baseline.md` (права `-r--------`, nemeq-run:nemeq)

| существо | размер, Б | дата |
|---|---:|---|
| sever | 2131 | 24.12 12:52 |
| lira | 1237 | 24.12 12:52 |
| alba | 1241 | 24.12 12:52 |
| leo | 1327 | 24.12 12:52 |
| argus | 1510 | 24.12 14:37 |

Содержание — статическая карточка личности: имя, корень, принципы, границы, «моя память — моя»
(пример: Лира Нот — Ада Лавлейс, принципы строгости/этики, границы; у Севера — Ломоносов, метод).
Записей от уроков/тактов в `baseline.md` нет (mtime 24.12, размер не менялся).

### 2.2. zikru-su — `POLICY.md`

463 Б у всех 5 существ, `-r--------`, mtime 24.12: «на старте zikru-su пуст: ПД, IP, личные данные —
только в su; в zi — авторские факты; заполняет сама личность; учитель не пишет su». Никаких записей
личности в su нет.

### 2.3. Инструмент `memory` (`nemeq_harness/tools/memory.py`)

- `MemoryStore` — in-memory словарь `(session_id, key) → MemoryEntry(key, value, session_id, created_at, version)`.
- `_make_toolset(session)` создаёт **новый** `MemoryTool(MemoryStore(), capability_check=lambda side, cap: cap in allowed)`
  на каждый turn (`awilu_cli._run_turn_with_tools`); хранилище живёт **один turn** (пересоздаётся каждый вызов). Значит `remember` из урока N не виден в уроке N+1.
- ABI: `memory(action: recall|remember, key?, value?)`; описание — «Session memory: recall or remember entries».
  Провенанса (`source`), классификации (`personal/sealed`), `verified_at` в схеме **нет**.
- Живое подтверждение (29–30.12): в уроке 7 Север сделал `remember("проверка-памяти", …)` и сразу
  `recall` — запись вернулась (тот же процесс). В уроке 6 до записи три `recall` вернули `[]`.
  Проверки «урок N → урок N+1» не было (ожидание по коду: `[]`).

### 2.4. Сон и персистентность

- `awilu lesson`: `cmd_lesson` = wake → `_run_turn_with_tools` → sleep; sleep — `host.drain()`,
  checkpoint (CAS), `revoke_lease`; состояние `Sleeping`.
- Checkpoint: `/var/lib/nemeq/epishu/<name>/checkpoints/<name>.json` (пример sever: 166 851 Б,
  `commit_seq 9`, `messages` 98 670 Б, `token_count 0`), `CheckpointStore` с checksum.
- `workspace/notes.md` (пример: sever 16 731 Б, lira 17 548 Б, alba 12 619 Б, leo 1 618 Б,
  argus 12 172 Б) — растёт от уроков (Север дописал урок 7 в `notes.md`, 14 477 → 16 731 Б).
- Spill: `spill/` для `read_spill` (граница `NEMEQ_SPILL_DIR`).
- Дневной буфер `now` (аналог `state/now.md` у Версты/Немека) — **не существует**.
- Сон-консолидации (пересборка записей в карточки/инсайты, как N-06 у runtime) — **нет**.

### 2.5. Прочее хранилище на CT (не память авилу)

- `/var/lib/nemeq/state/fastmem/` — 9 фактов `file.write` от `bff` (23.12), UI/BFF;
- `/var/lib/nemeq/store/` — журнал состояния ядра (epishus, grants, kalams, audits; rev 134178);
- `/var/lib/nemeq/hisabu.sqlite`, `leases.jsonl`, `idempotency/` — служебное.

## 3. Сверка с zikru (nemeq-runtime, `docs/MEMORY_MODEL_ZIKRU.md`, v2)

| Механизм runtime | Как в runtime | Как у авилу (30.12) | Разрыв |
|---|---|---|---|
| Два корня `zikru-zi` / `zikru-su` | каталоги/индексы, запись с `--root`; personal/sealed → su | два каталога только в `materialized/` (статические md) | нет записи; нет маршрутизации |
| Единица памяти | атом (key/value/kind/source/verified_at/version) | `MemoryEntry` без source/kind/verified_at, in-memory | нет провенанса и классификации |
| Провенанс | `--source` обязателен; `source-class`; `verified-at` | нет | recall не отличает факт от догадки |
| Recall-гейт | фильтры `--kind`, `--include-personal`, `--include-sealed`, `--min-version`; personal/sealed по умолчанию скрыты | только allowlist capability `memory` | нет гейта по классу/корню |
| Сон-консолидация | N-06: `consolidation.py` — now.md → карточки с anchor/lapse/дедупликацией | drain + checkpoint | нет консолидации и слоя `now` |
| Дневной буфер `now` | `state/now.md` (текучка, откуда идёт консолидация) | нет | нет буфера |

Итог сверки: **имя `zikru` у авилу есть, механизма zikru — нет**. Статичная `baseline.md` —
это «корень/паспорт», а не память опыта; `POLICY.md` — политика su, не содержимое.

## 4. Предрегистрация проверки E-15

> **Пометка (ревью 30.12, не-блокер З1):** H1–H4 — это **gap-confirmation checks** (что разрыв есть; H1 предопределён кодом: `MemoryStore` пересоздаётся в `_make_toolset` каждый turn). Настоящая предрегистрация — ниже, блок «Предрегистрация фикса (§6)»: те же 4 метрики на ожидаемых post-fix значениях.

Цель — подтвердить (не доказать) разрывы в памяти/сне и зафиксировать критерии для следующего шага.

- **H1 (персистентность memory).** Запись `memory remember(key,value)` в уроке/turn N **не** будет
  найдена `memory recall(key)` в turn N+1 (новый процесс). *Проверка:* в двух последовательных
  вызовах `awilu lesson --session sever` записать ключ в первом и запросить во втором.
  *Критерий:* H1 подтверждается, если во втором recall `entries=[]` (ожидается по коду).
  *Метрика:* `recall_hit_between_turns` (0/1).
- **H2 (провенанс).** Сейчас факт из memory нельзя отличить от догадки (нет `source`).
  *Метрика:* `facts_with_source_pct` (текущее значение 0 %).
- **H3 (сон).** После `sleep` в checkpoint остаётся транскрипт, но консолидации в zikru нет:
  число файлов в `zikru-zi`/`zikru-su` до и после урока/такта не меняется.
  *Метрика:* `zikru_files_delta_after_sleep` (ожидается 0).
- **H4 (буфер now).** Дневного буфера нет: между уроками и тактами нет места, куда пишутся
  текущие заметки, кроме `workspace/notes.md`. *Метрика:* наличие `now.md`/аналога (0/1).
- **Канонический путь zikru авилу (З4):** до фикса — статические `materialized/zi/zikru-zi/baseline.md` и `materialized/zikru-su/POLICY.md`; для фикса (§6) канонические записываемые корни авилу — `/var/lib/nemeq/epishu/<name>/zikru-zi/` и `/var/lib/nemeq/epishu/<name>/zikru-su/` (метрика H3 post-fix считается по ним; `/root/zikru/zikru-zi|su` — эталон runtime, не путь авилу).

### 4а. Предрегистрация фикса (§6) — post-fix значения

| Метрика | Сейчас (gap-check) | Ожидание после фикса | Критерий |
|---|---:|---:|---|
| `recall_hit_between_turns` | 0 | **1** | `remember` в turn N найден `recall` в turn N+1 |
| `facts_with_source_pct` | 0 % | **100 %** | каждый факт в zikru-zi имеет `source` (урок/такт/файл) |
| `zikru_files_delta_after_sleep` | 0 | **> 0** | после `sleep` консолидация добавила/обновила запись в `/var/lib/nemeq/epishu/<name>/zikru-zi/` |
| `now.md exists` | 0/1 = 0 | **1** | дневной буфер `/var/lib/nemeq/epishu/<name>/now.md` существует и пополняется тактами/уроками |

**Критерии успеха документа E-15:** (1) замер повторяем командами §5; (2) сверка с zikru — таблица §3
без неподтверждённых утверждений; (3) предрегистрация H1–H4 — с критериями и метриками;
(4) 1 ответ — отзыв эксперта/приёмки (Веда) на документ.

## 5. Команды замера (повторяемо)

```bash
# zi/su/notes размеры (в c-awilu-home)
for s in sever lira alba leo argus; do
  stat -c "%n %s %U:%G %a %y" /var/lib/nemeq/epishu/$s/materialized/zi/zikru-zi/baseline.md \
    /var/lib/nemeq/epishu/$s/materialized/zikru-su/POLICY.md /var/lib/nemeq/epishu/$s/workspace/notes.md
done
# checkpoint
python3 -c 'import json;d=json.load(open("/var/lib/nemeq/epishu/sever/checkpoints/sever.json"));print(d["commit_seq"],len(str(d["messages"])),len(str(d)),d["token_count"],len(str(d)))'
# код memory tool: in-memory на turn
grep -n "MemoryStore()" /opt/nemeq-p0/src/nemeq_harness/awilu_cli.py
```

## 6. Разрывы (что не делается в R-15, кандидаты в задачи)

1. **Персистентная zikru для авилу:** хранилище фактов с `source`/`verified_at`/`kind`, запись по
   маршруту zi/su, чтение при `wake`/начале turn с recall-гейтом (класс/корень).
2. **Сон-консолидация:** после turn/дня — свёртка в карточки/инсайты с anchor/дедупликацией
   (перенос N-06 на авилу), плюс дневной буфер `now` (куда пишутся такты R-18 и откуда идёт сон).
3. **Инструмент `memory`:** добавить `source` в ABI `remember` и фильтры `recall` (kind/scope);
   связать с zikru-zi/su (in-memory store живёт один turn — персистентность нужна на уровне zikru-воротов, не store).

R-18 (такты) даёт журнал «своих пульсов» (`ts, kind, note`) — естественный вход для дневного буфера
и сна; до п.1–2 записи тактов и памяти не переживают turn (кроме `notes.md` и журнала тактов).

## 7. Ответ / предрегистрация

- **Автор документа:** Верста (куратор R-15), 30.12.2026.
- **Запрос 1 ответа:** Веда — ревью документа и предрегистрации (приёмочный ответ).
- **Ответ (30.12, Веда):** **ACCEPT, 0 блокеров**; 3 не-блокера (З1–З3) и рекомендация (З4) — внесены в этот же документ (метки gap-check + предрегистрация фикса §4а, `token_count` в §5, формулировка «in-memory на один turn», канонический путь zikru авилу).
