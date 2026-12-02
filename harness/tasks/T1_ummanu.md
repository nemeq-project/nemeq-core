# T1 — канон пакета awilu + loader/digest (Умману)

Источник: `sdd_harness_core_0.4.md` §11.3, §11.12; `sdd_harness_application_mvp_0.2.md` §2.
Модуль: `nemeq_harness/packaging.py`. Python 3.12, только stdlib. Ответ — только Python-код в markdown-блоках.

## Публичный API (имена и сигнатуры не менять)

```python
DIGEST_PREFIX = "sha256:"
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 * 1024

class PackageError(Exception):
    code: str
    status: int

class InvalidPackage(PackageError): ...
class BadPackage(PackageError): ...
class Tampered(PackageError): ...

@dataclass(frozen=True)
class FileEntry:
    path: str          # NFC, относительный, разделитель '/', без '..'
    sha256: str        # 64 lowercase hex
    size: int

@dataclass(frozen=True)
class LoadedPackage:
    digest: str
    manifest: dict
    root: Path
    files: tuple[FileEntry, ...]
    schema_version: str

def canonical_json(value: object) -> bytes
def package_digest(manifest: dict, files: Iterable[FileEntry]) -> str
def validate_manifest(manifest: object) -> dict
def scan_package(source: Path, *, max_file_bytes: int = MAX_FILE_BYTES,
                 max_package_bytes: int = MAX_PACKAGE_BYTES
                 ) -> tuple[dict, tuple[FileEntry, ...], str]
def load_package(manifest: dict, source: Path, *,
                 expected_digest: str | None = None) -> LoadedPackage
def materialize_package(package: LoadedPackage, dest: Path) -> Path
```

## Инварианты

1. `canonical_json` — RFC 8785 (JCS) для типов манифеста: null/bool/int/str/list/dict; ключи сортируются по UTF-8, без пробелов, `ensure_ascii=False`, NaN/Infinity и float запрещены (`InvalidPackage`).
2. `digest = "sha256:" + sha256(b"nemeq-awilu-v1" + b"\x00" + canonical_json({"manifest": manifest, "files": [{"path","sha256","size"}, ...]}))`.
3. `files` сортируются по `path.encode("utf-8")`; дубли путей — `BadPackage`.
4. `validate_manifest`: required `schema_version` (str), `id` (`[a-z0-9-]+`), `prompt` (относительный путь), `tools` (list of `{name, capability, args_schema}`), `limits` (context/output int > 0). Optional `body`, `display_name`, `resources`, `memory`. Неизвестное поле без `x-` — `InvalidPackage`; `provider`/`model` — `InvalidPackage`; tool без capability — `InvalidPackage`; неизвестная мажорная `schema_version` — `InvalidPackage`.
5. `scan_package`: обход только regular files/dirs; symlink/hardlink/fifo/socket/device — `BadPackage`; `..`, абсолютный путь, `\`, пустой сегмент — `BadPackage`; file > max_file_bytes или total > max_package_bytes — `BadPackage`; пути NFC.
6. `load_package`: scan → validate → digest; если `expected_digest` задан и не совпал — `Tampered`; возвращает `LoadedPackage`.
7. `materialize_package`: копия только по `files`, без исходного пути; `..`/symlink исключены; файлы 0400, каталоги 0500; атомарно в `dest` (tmp+rename); при ошибке не оставляет полукопию.
8. Никаких сетевых вызовов, subprocess, shell=True.

## Тесты (вернуть вместе с кодом, pytest, tmp_path)

- JCS: порядок ключей, unicode NFC, вложенность; float/NaN → InvalidPackage.
- digest стабилен при перестановке ключей и меняется при подмене файла/поля манифеста.
- неизвестное поле, provider, tool без capability, плохой id/schema_version.
- `..`, абсолютный путь, symlink, hardlink, oversize file, oversize package, duplicate path.
- expected_digest mismatch → Tampered.
- materialize: содержимое, права, нет symlink, нет частичной копии при ошибке.

## Мутанты (тесты должны падать)

M1 убрать `files` из digest; M2 убрать `manifest` из digest; M3 не сортировать files; M4 пропустить path-check; M5 пропустить size-check; M6 разрешить unknown-поле; M7 разрешить provider; M8 не проверять expected_digest; M9 materialize копирует symlink; M10 JCS с пробелами/без сортировки.

Ответ: два markdown-блока — `packaging.py` и `test_packaging.py`. Без пояснений.
