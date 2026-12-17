# G19-R4 / #372 — доказательства и логи

**Дата:** 2026-12-17 · **Репозиторий:** `nemeq-core` · **PR:** #138 (замеры на head `352b135`)
**Ветка:** `feat/g19-r4-admin-readmodel` · **Код-коммиты:** `e7a8fdd`, `fb48664`, `352b135`

| Файл | Что внутри |
|---|---|
| `pytest_targeted.txt` | R4 + OpenAPI + HTTP + arch_paths: **42 passed**, exit 0 |
| `pytest_r4.txt` | R4 с реальным `hisabu` (G19-R1 в main, merge `b4e7fdc` + fix #139 `7aa956c`): **11 passed**, exit 0 |
| `pytest_full_nonslow.txt` | Полный non-slow прогон: **1496 passed, 2 failed, 30 skipped, 2 deselected** (123.09 s); оба падения — baseline `test_harness_bindings` (PermissionError multiprocessing) |
| `pytest_failures_clean_main.txt` | Те же 2 падения воспроизводятся на чистом `main` (`nc-g22r3-core`, `bb8caeb`) |
| `mutants.txt` | G19-R4 мутанты (13, включая allowlist Quota, mixed-currency cost и точный ключ tokens): **13/13 killed, errors 0**, exit 0 |
| `lint.txt` | `python3 tools/lint.py`: **279 files ok**, exit 0 |
| `sample_response.json` | Пример ответа read-model (фикстура, `now=2026-12-17T12:00:00Z`): 2 квоты, 3 запроса, 220 токенов, 90 токенов в активных резервах, `cost_by_currency` |

Логи лежат в репозитории с расширением `.txt` (в `.gitignore` — `*.log`).

Команды:

```bash
python3 -m pytest -o addopts="" -q \
  tests/v1/test_g19_r4_admin_readmodel.py \
  tests/p0/test_openapi.py tests/p0/test_api_http.py tests/p0/test_arch_paths.py

python3 -m pytest -o addopts="" -q tests/v1/test_g19_r4_admin_readmodel.py
python3 -m pytest -o addopts="" -q -m "not slow"
python3 tools/mutation_run_g19r4.py
python3 tools/lint.py
```

Сквозная проверка с Hisabu: `Hisabu.usage()` на том же `hisabu.sqlite` вернул
`requests=1, total_tokens=55, cost=0.5, reserved_requests=1, reserved_tokens=25`;
read-model на той же БД — те же числа (`test_read_model_matches_real_hisabu`).
