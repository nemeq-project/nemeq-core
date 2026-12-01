"""Minimal awilu package canon for the `nqctl apply --digest` transport.

This is the T2-side verifier used by the CLI before staging.  It implements
the SDD 11.3 digest: JCS(manifest + files[{path,sha256,size}]) with the
``nemeq-awilu-v1`` domain.  T1 remains the owner of the full loader; these
helpers are intentionally limited to what the transport needs.
"""

from __future__ import annotations

import errno
import hashlib
import hmac
import json
import math
import os
import shutil
import uuid
import re
import stat
import unicodedata
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Iterable

DIGEST_PREFIX = "sha256:"
MAX_FILE_BYTES = 4 * 1024 * 1024
MAX_PACKAGE_BYTES = 64 * 1024 * 1024
_HEX = re.compile(r"^[0-9a-f]{64}$")
_ID = re.compile(r"^[a-z0-9-]+$")


class PackageError(Exception):
    code = "InvalidPackage"
    status = 422


class BadPackage(PackageError):
    code = "BadPackage"


class Tampered(PackageError):
    code = "Tampered"
    status = 409


@dataclass(frozen=True)
class FileEntry:
    path: str
    sha256: str
    size: int


def _number(value: float) -> bytes:
    """RFC 8785 / ECMAScript Number::toString for a finite double."""
    if not math.isfinite(value):
        raise PackageError("NaN/Infinity not allowed")
    if value == 0:
        return b"0"  # also normalizes -0
    sign = "-" if value < 0 else ""
    text = repr(abs(value))
    dec = Decimal(text)
    digits = list(dec.as_tuple().digits)
    exp = dec.as_tuple().exponent
    while len(digits) > 1 and digits[-1] == 0:
        digits.pop()
        exp += 1
    k = len(digits)
    n = k + exp
    ds = "".join(str(d) for d in digits)
    if k <= n <= 21:
        out = ds + "0" * (n - k)
    elif 0 < n <= 21:
        out = ds[:n] + "." + ds[n:]
    elif -6 < n <= 0:
        out = "0." + "0" * (-n) + ds
    else:
        mantissa = ds[0] + ("." + ds[1:] if k > 1 else "")
        e = n - 1
        out = mantissa + "e" + ("+" if e >= 0 else "-") + str(abs(e))
    return (sign + out).encode("ascii")


def canonical_json(value: object) -> bytes:
    if value is None:
        return b"null"
    if isinstance(value, bool):
        return b"true" if value else b"false"
    if isinstance(value, int):
        # Explicit RFC 8785 limit for the transport canon: only safe
        # integers are accepted; arbitrary-precision ints are rejected.
        if abs(value) > 2**53 - 1:
            raise PackageError("integer outside IEEE-754 safe range")
        return str(value).encode("ascii")
    if isinstance(value, float):
        return _number(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if isinstance(value, list):
        return b"[" + b",".join(canonical_json(v) for v in value) + b"]"
    if isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise PackageError("object keys must be strings")
        pairs = (
            canonical_json(key) + b":" + canonical_json(value[key])
            for key in sorted(value, key=lambda k: k.encode("utf-16-be"))
        )
        return b"{" + b",".join(pairs) + b"}"
    raise PackageError(f"unsupported type: {type(value).__name__}")


def _check_path(path: str) -> str:
    if not path or "\x00" in path or path.startswith("/") or "\\" in path:
        raise BadPackage(f"unsafe path: {path!r}")
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise BadPackage(f"unsafe path: {path!r}")
    return unicodedata.normalize("NFC", path)


def package_digest(manifest: dict, files: Iterable[FileEntry]) -> str:
    if not isinstance(manifest, dict):
        raise PackageError("manifest must be an object")
    entries = []
    seen = set()
    for entry in files:
        if not isinstance(entry, FileEntry):
            raise BadPackage("files must be FileEntry")
        path = _check_path(entry.path)
        if not _HEX.match(entry.sha256):
            raise BadPackage(f"bad sha256: {entry.sha256!r}")
        if entry.size < 0:
            raise BadPackage("negative size")
        if path in seen:
            raise BadPackage(f"duplicate path: {path!r}")
        seen.add(path)
        entries.append(FileEntry(path, entry.sha256, entry.size))
    entries.sort(key=lambda e: e.path.encode("utf-8"))
    payload = {
        "manifest": manifest,
        "files": [
            {"path": e.path, "sha256": e.sha256, "size": e.size}
            for e in entries
        ],
    }
    body = b"nemeq-awilu-v1\x00" + canonical_json(payload)
    return DIGEST_PREFIX + hashlib.sha256(body).hexdigest()


def validate_manifest(manifest: object) -> dict:
    if not isinstance(manifest, dict):
        raise PackageError("manifest must be an object")
    known = {
        "schema_version", "id", "prompt", "tools", "limits",
        "body", "display_name", "resources", "memory",
    }
    for key in manifest:
        if key not in known and not key.startswith("x-"):
            raise PackageError(f"unknown field: {key!r}")
    for key in ("schema_version", "id", "prompt", "tools", "limits"):
        if key not in manifest:
            raise PackageError(f"missing field: {key!r}")
    if not isinstance(manifest["schema_version"], str) or manifest["schema_version"].split(".", 1)[0] != "1":
        raise PackageError("unsupported schema_version")
    if not isinstance(manifest["id"], str) or not _ID.match(manifest["id"]):
        raise PackageError("invalid id")
    prompt = manifest["prompt"]
    if not isinstance(prompt, str):
        raise PackageError("prompt must be str")
    _check_path(prompt)
    tools = manifest["tools"]
    if not isinstance(tools, list):
        raise PackageError("tools must be a list")
    for tool in tools:
        if not isinstance(tool, dict) or not tool.get("capability"):
            raise PackageError("tool requires capability")
        if not tool.get("name") or "args_schema" not in tool:
            raise PackageError("tool requires name/args_schema")
    limits = manifest["limits"]
    if not isinstance(limits, dict):
        raise PackageError("limits must be an object")
    for key in ("context", "output"):
        value = limits.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
            raise PackageError(f"limits.{key} must be int > 0")
    return json.loads(json.dumps(manifest, ensure_ascii=False))


def scan_package(
    source: Path,
    *,
    max_file_bytes: int = MAX_FILE_BYTES,
    max_package_bytes: int = MAX_PACKAGE_BYTES,
    exclude: frozenset[str] | set[str] = frozenset(),
) -> tuple[FileEntry, ...]:
    root = Path(source)
    if root.is_symlink() or not root.is_dir():
        raise BadPackage("source must be a real directory")
    entries: list[FileEntry] = []
    total = 0
    for directory, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(directory)
        for name in list(dirnames):
            if (base / name).is_symlink():
                raise BadPackage(f"symlink directory: {name}")
        for name in filenames:
            path = base / name
            if path.is_symlink():
                raise BadPackage(f"symlink file: {name}")
            st = os.lstat(path)
            if not stat.S_ISREG(st.st_mode):
                raise BadPackage(f"non-regular file: {name}")
            if st.st_nlink > 1:
                raise BadPackage(f"hardlink: {name}")
            if st.st_size > max_file_bytes:
                raise BadPackage(f"file too large: {name}")
            total += st.st_size
            if total > max_package_bytes:
                raise BadPackage("package too large")
            rel = unicodedata.normalize("NFC", path.relative_to(root).as_posix())
            _check_path(rel)
            if rel in _RESERVED_NAMES:
                raise BadPackage(f"reserved package name: {rel!r}")
            if rel in exclude:
                continue
            digest = hashlib.sha256()
            fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
            try:
                with os.fdopen(fd, "rb") as handle:
                    for chunk in iter(lambda: handle.read(1 << 20), b""):
                        digest.update(chunk)
            finally:
                pass
            entries.append(FileEntry(rel, digest.hexdigest(), st.st_size))
    entries.sort(key=lambda e: e.path.encode("utf-8"))
    return tuple(entries)


def load_package(
    manifest: dict,
    source: Path,
    *,
    expected_digest: str | None = None,
) -> tuple[str, dict]:
    validated = validate_manifest(manifest)
    files = scan_package(source)
    digest = package_digest(validated, files)
    if expected_digest is not None:
        expected = expected_digest.strip().lower()
        if not expected.startswith(DIGEST_PREFIX):
            expected = DIGEST_PREFIX + expected
        if not hmac.compare_digest(digest, expected):
            raise Tampered(f"digest mismatch: expected {expected}, got {digest}")
    return digest, validated


_DIGEST_FILE = ".package-digest"
_RESERVED_NAMES = frozenset({_DIGEST_FILE})


def _open_beneath(root: Path, rel: str) -> int:
    """Open a package file without following any path component symlink."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fds: list[int] = []
    try:
        root_fd = os.open(Path(root), flags | getattr(os, "O_DIRECTORY", 0))
        fds.append(root_fd)
        parts = rel.split("/")
        for part in parts[:-1]:
            fds.append(
                os.open(
                    part,
                    flags | getattr(os, "O_DIRECTORY", 0),
                    dir_fd=fds[-1],
                )
            )
        return os.open(parts[-1], flags, dir_fd=fds[-1])
    finally:
        for fd in reversed(fds):
            os.close(fd)


def _materialized_digest(root: Path, manifest: dict) -> str:
    return package_digest(manifest, scan_package(root))


def _make_writable(path: Path) -> None:
    """Make a tree entry writable without ever following a symlink.

    ``os.open(O_NOFOLLOW)`` pins the inode before ``fchmod``: a symlink
    substituted after lstat/open is either rejected (ELOOP) and unlinked, or
    the fchmod applies to the already-open inode, never to an external target.
    """
    path = Path(path)
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path, flags | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
        return
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            try:
                os.unlink(path)
            except OSError:
                pass
            return
    try:
        fd = os.open(path, flags)
        try:
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            try:
                os.unlink(path)
            except OSError:
                pass


def _remove_materialized(path: Path) -> None:
    """Best-effort removal of a materialized tree with read-only modes."""
    path = Path(path)
    if os.path.islink(path):
        try:
            os.unlink(path)
        except OSError:
            pass
        return
    if not os.path.exists(path):
        return
    for root, dirs, files in os.walk(path):
        for name in list(dirs):
            _make_writable(Path(root) / name)
        for name in files:
            _make_writable(Path(root) / name)
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
                     | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fchmod(fd, 0o700)
        finally:
            os.close(fd)
    except OSError:
        pass

    def _onexc(func, child, _exc):
        try:
            _make_writable(Path(child))
        except OSError:
            pass
        func(child)

    shutil.rmtree(path, onexc=_onexc)


def remove_materialized(path: Path) -> None:
    """Public wrapper for safe removal of a materialized tree."""
    _remove_materialized(Path(path))


def materialize_package(
    manifest: dict,
    source: Path,
    dest: Path,
    *,
    expected_digest: str | None = None,
) -> str:
    """Copy verified package files to ``dest`` atomically; return digest."""
    digest, validated = load_package(manifest, source, expected_digest=expected_digest)
    files = scan_package(source)
    dest = Path(dest)
    marker = dest.parent / f".{dest.name}.package-digest"
    if dest.exists():
        if not marker.is_file():
            # Crash between marker and directory rename, or an older layout:
            # rebuild instead of rejecting the unmarked directory.
            _remove_materialized(dest)
            if dest.exists():
                raise BadPackage(f"cannot rebuild unmarked destination: {dest}")
        else:
            try:
                recorded = marker.read_text(encoding="utf-8").strip()
            except OSError:
                recorded = ""
            if recorded == digest and _materialized_digest(dest, validated) == digest:
                return digest
            raise BadPackage(f"destination exists but does not verify: {dest}")
    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".{dest.name}.tmp-{uuid.uuid4().hex}"
    published = False
    marker_published = False
    try:
        tmp.mkdir(mode=0o700)
        for entry in files:
            target = tmp / entry.path
            target.parent.mkdir(parents=True, exist_ok=True)
            fd = _open_beneath(Path(source), entry.path)
            try:
                with os.fdopen(fd, "rb") as fin, open(target, "wb") as fout:
                    shutil.copyfileobj(fin, fout, length=1024 * 1024)
                    fout.flush()
                    os.fsync(fout.fileno())
            finally:
                pass
            os.chmod(target, 0o400)
        # Verify the *copy*, not only the source, before publishing it.
        if _materialized_digest(tmp, validated) != digest:
            raise Tampered("materialized copy digest mismatch")
        for root, dirs, _files in os.walk(tmp):
            for name in dirs:
                os.chmod(os.path.join(root, name), 0o500)
        os.chmod(tmp, 0o500)
        marker_tmp = dest.parent / f".{dest.name}.marker-{uuid.uuid4().hex}"
        marker_tmp.write_text(digest + "\n", encoding="utf-8")
        try:
            # Marker first: a crash before the directory rename leaves no
            # destination; a crash after it always sees the marker.
            os.replace(marker_tmp, marker)
            marker_published = True
        except Exception:
            marker_tmp.unlink(missing_ok=True)
            raise
        os.replace(tmp, dest)
        published = True
        if _materialized_digest(dest, validated) != digest:
            raise Tampered("published materialization digest mismatch")
        return digest
    except Exception:
        if published:
            # The rename already happened: never leave an unverified
            # publication for the next caller to trust.
            _remove_materialized(dest)
            try:
                marker.unlink()
            except OSError:
                pass
        elif marker_published:
            # Stale marker without a destination; the next call will rebuild.
            try:
                marker.unlink()
            except OSError:
                pass
        for root, dirs, _files in os.walk(tmp):
            for name in dirs:
                try:
                    os.chmod(os.path.join(root, name), 0o700)
                except OSError:
                    pass
        shutil.rmtree(tmp, ignore_errors=True)
        raise
