# kisib — encrypted vault for `zikru-su` (v0.1)

**Статус:** draft for review · **Линия:** v2 (crypto at rest, F-01) · **Дата:** 2026-12-01
**Термин:** `kisib` (шум. «печать», cylinder seal / sealed document) — сервис запечатанного хранения. Английское имя — vault.

## 1. Где это живёт

`kisib` — **не седьмой примитив Libbu**. Ядро остаётся шестью примитивами.

- `kisib` — **Subur-сервис** (как `himem`/`tabled`/`nd`), супервизится `init`, вызывается через capability broker.
- Может быть и библиотекой для `himem`, но внешний контракт — сервис.
- В v1 не включается: v1 sealed = ACL/FS, crypto at rest — F-01/F-02 в v2. Этот документ — спецификация v2-линии.

## 2. Задача

Зашифровать `zikru-su` (PII пользователя) at rest так, чтобы:

- на диске, в бэкапах и снапшотах не было открытого текста;
- ключи не попадали в git, логи, трассировки, контекст LLM;
- доступ к расшифровке был только по `qatum` и с аудитом;
- удаление было **crypto-shred**: уничтожение ключа делает данные нечитаемыми;
- ротация ключей не требовала переписывать всю историю.

## 3. Не входит

- поиск по зашифрованному (searchable encryption) — later;
- HSM/remote KMS — later (интерфейс предусмотреть);
- multi-tenant KMS;
- классификация PII (это `classification`, отдельно);
- защита от root/компрометации ядра: root trusted — принятая граница (как в v1).

## 4. Модель угроз

| Угроза | Закрываем |
|---|---|
| Кража диска/бэкапа | шифрование at rest |
| Случайный коммит/архив | ключи вне git; blob’ы только шифротекст |
| Утечка в лог/трассу | нет plaintext в логах; редакция |
| Подмена blob | AEAD + manifest hash |
| Отзыв доступа | удаление ключа (crypto-shred) + tombstone |
| Ротация | новая версия ключа, старые blob’ы переwrap |

## 5. Формат хранения

```
~/.nemeq/epishu/<id>/zikru-su.vault/
├── manifest.json          # schema, key_id, alg, entries[{id, sha256, size, aad}]
├── blobs/
│   └── <sha256>.age       # шифротекст (age)
└── keys/
    └── <key_id>.pub       # публичная часть; приватная — вне каталога
```

Приватный ключ: `~/.nemeq/keys/kisib/<id>.key` (0600), либо OS keyring; **не в git, не в бэкапе открытым**.

`manifest.json` аутентифицирован: хеш каждого blob и `key_id`; при расхождении — отказ.

## 6. Крипто

- **v1-реализация:** `age` (X25519 + ChaCha20-Poly1305), один identity на epishu.
- **Envelope (рекомендуется):** случайный DEK на epishu; blob шифруется DEK; DEK wrap’ится KEK (age identity инсталляции). Ротация KEK не переписывает blob’ы.
- Зависимость: внешний бинарь `age` (не Python-пакет), fail-closed если недоступен. Альтернатива для review: Python `cryptography` (XChaCha20-Poly1305), если разрешат зависимость.
- KDF/парольная фраза не используется в проде; ключи — файлы/OS keyring.

## 7. API (черновик)

| Метод | Что |
|---|---|
| `init(epishu_id)` | создать vault, ключ, manifest |
| `put(epishu_id, key, plaintext, aad)` | зашифровать, вернуть `blob_id` |
| `get(epishu_id, blob_id)` | расшифровать (только при qatum) |
| `list(epishu_id)` | метаданные без plaintext |
| `delete(epishu_id, blob_id)` | удалить blob + tombstone |
| `rotate(epishu_id)` | новый ключ, переwrap DEK |
| `export(epishu_id)` | зашифрованный архив для бэкапа |
| `verify(epishu_id)` | manifest + AEAD + keys |

CLI: `nemeq kisib <cmd>`. Exit codes: 40–49 (не пересекаются с kernel 0–19; диапазон закрепить в SDD).

## 8. Доступ и аудит

- `qatum`: `vault.read`, `vault.write`, `vault.rotate`, `vault.export`.
- `admin_epishu` — только метаданные; `root` — break-glass с аудитом.
- Каждый доступ — запись в `tuppu`; без plaintext и без ключей.
- Fail-closed: если vault недоступен, чтение `zikru-su` запрещено (не «читать как раньше»).

## 9. Инварианты

1. На диске нет plaintext `zikru-su` (кроме явного export с согласием).
2. Ключи не в git, не в логах, не в контексте LLM.
3. Любой blob — AEAD; подмена ломает проверку.
4. `delete` = crypto-shred + tombstone; старые копии нечитаемы после уничтожения ключа.
5. Ротация не теряет данные и не требует простоя epishu.
6. `manifest` аутентифицирован; расхождение — отказ.
7. Нет PII в логах/трассах/метриках.

## 10. Миграция

1. `kisib init` для epishu.
2. Импорт существующего `zikru-su`: encrypt → manifest → проверка `get`.
3. Dual-read окно (plaintext + vault) с флагом; затем удаление plaintext.
4. Rollback: сохранить зашифрованный export; ключ — в сейфе.

## 11. Тесты (проект)

- T-KISHIB-01: put/get round-trip.
- 02: wrong key → отказ.
- 03: tamper blob → отказ.
- 04: rotate → старые/новые читаются.
- 05: delete → crypto-shred, get → отказ.
- 06: crash между записью blob и manifest → нет «полузаписи».
- 07: PII canary не в логах/манифесте.
- 08: concurrency put/get.
- 09: export/restore.
- Мутанты: отключённый AEAD, plaintext-фолбэк, ключ в manifest, пропуск аудита — должны ловиться.

## 12. Открытые вопросы

- `age` CLI vs Python `cryptography` (зависимость vs stdlib-правило).
- Per-entry blob vs один файл на сегмент.
- KMS/HSM интерфейс (сейчас — файл/OS keyring).
- Формат `tombstone` и срок хранения.
- Как считать «удалено», если есть зашифрованные бэкапы: уничтожение ключа + инвентарь.
