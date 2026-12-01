# Vault crypto profile — Rust-compatible (v0.1)

**Статус:** draft · **Связь:** `VAULT_v0.1.md` (PR #31 merged) · **Цель:** формат, который переживёт переход Python → Rust.

## 1. Принцип

Крипто-формат — **языко-независимый**. Python v1 и Rust v2 читают/пишут один и тот же wire format. Никаких Python-only сериализаций (pickle, cryptopy), никаких «внутренних» форматов.

## 2. Wire format

- **Blob:** `age` v1 format (X25519 + HKDF-SHA256 + ChaCha20-Poly1305).
  - Python v1: `age` CLI.
  - Rust v2: `rage` crate (или `age` crate), те же идентичности и файлы.
- **Envelope:** DEK (32 random bytes) на epishu; DEK wrap’ится age-получателем (KEK). Blob шифруется DEK; при ротации KEK blob’ы не переписываются.
- **Manifest:** JSON, canonical JSON (RFC 8785 JCS) для хешей/подписи.
  - Python: `jcs`/`canonicaljson`.
  - Rust: `serde_jcs`/`serde_json`.
- **Keys:** age identity format (текст) или raw 32-byte X25519; в Rust — `x25519-dalek`; в Python — age CLI/`pyrage`.

## 3. Алгоритмы и ID

| Назначение | Alg ID | Primitive |
|---|---|---|
| blob | `age-v1` | X25519 + HKDF-SHA256 + ChaCha20-Poly1305 |
| envelope | `x25519-hkdf-sha256-chacha20poly1305` | X25519, HKDF-SHA256, ChaCha20-Poly1305 |
| manifest hash | `jcs-sha256` | RFC 8785 + SHA-256 |
| signature | `minisign-ed25519` | Ed25519 |

`manifest.json` хранит `format_version`, `alg`, `key_id`; неизвестный `alg` — отказ (fail-closed).

## 4. Rust-переход

- Rust читает те же `blobs/*.age`; `rage` совместим с age v1.
- Rust-реализация не зависит от Python-пакетов; использует `rage`, `x25519-dalek`, `chacha20poly1305`, `hkdf`, `sha2`, `serde_jcs`.
- Python v1 не пишет ничего, что Rust не сможет прочитать; тест-векторы — общие.
- API/CLI (`nemeq kisib ...`) сохраняется; меняется только реализация.

## 5. Тест-векторы

- Один DEK, один blob, один manifest — фиксированные байты; Python и Rust дают одинаковый `sha256`.
- Кросс-чтение: Python пишет → Rust читает; Rust пишет → Python читает.
- Wrong key/tamper/rotate — одинаковые ошибки/коды.

## 6. Открытые вопросы

- `age` CLI vs `pyrage` в Python v1 (внешний бинарь vs пакет).
- JCS-библиотека: `jcs` vs `canonicaljson`.
- Подпись manifest: minisign поверх JCS-байтов; ключи — отдельно.
- KMS/HSM: интерфейс `KeyProvider` (file/OS keyring/HSM) с Rust-совместимым trait.
