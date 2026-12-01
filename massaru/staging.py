"""Content-addressed package staging and install policy (harness T2).

The harness separates three questions:

* **canon / digest** — T1 loader (``load_package`` and ``digest_fn``);
* **staging** — this module: an immutable copy of a verified package tree,
  addressed by its digest, never the source path;
* **install policy** — pure ``(epishu, digest)`` idempotency, reinstall
  rejection while the incarnation is active, and ``package_revision`` growth.

This module deliberately knows nothing about the apiserver store or systemd.
It returns decisions and performs filesystem effects only on an explicitly
passed staging root.  The caller (massaru reconcile / T2 executor) wires the
apiserver object and audit.

Layout (profile)::

    <staging_root>/
        packages/<digest-hex>/
            meta.json          # digest, created_at; no source path, no install revision
            package/           # read-only tree, dirs 0500, files 0400
        tmp/<uuid>/            # private staging before atomic rename

The package tree digest is supplied by T1 as ``digest_fn: Callable[[Path], str]``.
T2 verifies the *copy* after copying, not the source before copying: that is
the TOCTOU boundary from SDD 11.3.  A digest mismatch never publishes anything.
The 0500/0400 modes are a read-only convention, **not** a security boundary
against the same owner; the post-publish verification is what closes the
verify→use window.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import json
import os
import shutil
import stat
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Iterable, Iterator

DIGEST_PREFIX = "sha256:"
_HEX_LEN = 64
_PACKAGE_DIR = "package"
_META_FILE = "meta.json"
_PACKAGES_DIR = "packages"
_TMP_DIR = "tmp"

# SDD 11.2: these phases mean the old worker may still hold/write state.
ACTIVE_PHASES = frozenset({"Active", "Paused", "Fencing", "Unknown"})
# Phases in which a different digest may be installed (massaru is stopped).
STOPPED_PHASES = frozenset(
    {"Created", "Queued", "Done", "Failed", "Dead", "Corrupted"}
)


class StagingError(Exception):
    """Base staging failure with an HTTP-ish status and stable code."""

    code = "StagingFailed"
    status = 500

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class InvalidDigest(StagingError):
    code = "InvalidDigest"
    status = 422


class StagingRootMismatch(StagingError):
    """CLI and API resolved different staging roots; refuse to operate."""

    code = "StagingRootMismatch"
    status = 409


class AuditRequired(StagingError):
    """Forced removal requires a durable audit record."""

    code = "AuditRequired"
    status = 409


class PackageNotFound(StagingError):
    code = "PackageNotFound"
    status = 404


class PackageTampered(StagingError):
    code = "Tampered"
    status = 409


class UnsafePackage(StagingError):
    code = "BadPackage"
    status = 422


class PackageInUse(StagingError):
    code = "ReinstallRequiresStop"
    status = 409


class StateUnknown(StagingError):
    """Incarnation phase is not known; destructive remove is fail-closed."""

    code = "StateUnknown"
    status = 409


class GCRequiresKeep(StagingError):
    """GC without an explicit keep-set is fail-closed."""

    code = "GCRequiresKeep"
    status = 409


class GCKeepIncomplete(StagingError):
    """The keep-set does not cover every digest referenced by installs."""

    code = "GCKeepIncomplete"
    status = 409


@dataclass(frozen=True)
class StagedPackage:
    """A verified, immutable package copy."""

    digest: str
    root: Path
    meta_path: Path
    created_at: str = ""


@dataclass(frozen=True)
class ExistingInstall:
    """The install state as observed from the Epishu object."""

    epishu: str
    digest: str
    package_revision: int
    phase: str


@dataclass(frozen=True)
class InstallPlan:
    """Pure decision for an ``apply`` request.

    ``action`` is one of ``create``, ``noop``, ``reinstall``, ``reject``.
    ``status`` mirrors the HTTP status the controller should return.
    """

    action: str
    package_revision: int
    status: int = 200
    reason: str = ""

    @property
    def allowed(self) -> bool:
        return self.action != "reject"


@dataclass(frozen=True)
class InstallResult:
    package: StagedPackage
    plan: InstallPlan


def normalize_digest(value: str) -> str:
    """Return ``sha256:<64 lowercase hex>`` or raise ``InvalidDigest``.

    Accepts the canonical ``sha256:...`` form and a bare 64-hex string; the
    latter is normalized so CLI input from different tools cannot create two
    staging keys for the same content.
    """
    if not isinstance(value, str):
        raise InvalidDigest("digest must be a string")
    text = value.strip().lower()
    if text.startswith(DIGEST_PREFIX):
        text = text[len(DIGEST_PREFIX) :]
    if len(text) != _HEX_LEN or any(c not in "0123456789abcdef" for c in text):
        raise InvalidDigest("digest must be sha256:<64 hex>")
    return DIGEST_PREFIX + text


def resolve_staging_root(
    explicit: str | Path | None = None,
    *,
    env: dict[str, str] | None = None,
) -> Path:
    """Single source of truth for API and CLI.

    ``NEMEQ_STAGING_ROOT`` must be used by both processes.  An explicit
    ``--root`` is accepted only when it resolves to the same path; otherwise
    the CLI must not pretend that its flock protects the server's directory.
    """
    environ = os.environ if env is None else env
    raw = environ.get("NEMEQ_STAGING_ROOT")
    if not raw:
        raise StagingRootMismatch("NEMEQ_STAGING_ROOT is required")
    configured = Path(raw)
    if explicit is None:
        return configured
    candidate = Path(explicit)
    if candidate.resolve() != configured.resolve():
        raise StagingRootMismatch(
            f"--root {candidate} != NEMEQ_STAGING_ROOT {configured}"
        )
    return configured


def staged_package_present(staging_root: Path, digest: str) -> bool:
    """Presence check for the API critical section (no tree copy)."""
    expected = normalize_digest(digest)
    target = package_path(staging_root, expected)
    meta = target / _META_FILE
    tree = target / _PACKAGE_DIR
    try:
        payload = json.loads(meta.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return (
        target.is_dir()
        and tree.is_dir()
        and isinstance(payload, dict)
        and payload.get("digest") == expected
    )

def _digest_hex(digest: str) -> str:
    return normalize_digest(digest)[len(DIGEST_PREFIX) :]


def package_path(staging_root: Path, digest: str) -> Path:
    return Path(staging_root) / _PACKAGES_DIR / _digest_hex(digest)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


@contextmanager
def staging_lock(staging_root: Path) -> Iterator[None]:
    """Serialize staging mutation with install/GC/remove.

    apply/install must hold this lock across both the staging write **and**
    the Epishu state commit; remove/GC hold it across the API snapshot and the
    filesystem deletion.  Otherwise a new reference can appear between the
    snapshot check and ``_rmtree``.
    """
    root = Path(staging_root)
    root.mkdir(parents=True, exist_ok=True)
    lock_path = root / ".staging.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _audit_remove(
    staging_root: Path,
    *,
    actor: str,
    digest: str,
    reason: str,
) -> None:
    """Durable append-only audit before a forced/unsafe staging removal."""
    if not isinstance(actor, str) or not actor.strip():
        raise AuditRequired("forced remove requires a non-empty actor")
    if not isinstance(reason, str) or not reason.strip():
        raise AuditRequired("forced remove requires a non-empty reason")
    record = {
        "ts": _utc_now(),
        "action": "staging.remove",
        "actor": actor,
        "digest": normalize_digest(digest),
        "reason": reason,
        "forced": True,
    }
    root = Path(staging_root)
    root.mkdir(parents=True, exist_ok=True)
    path = root / "audit.jsonl"
    line = json.dumps(record, ensure_ascii=False, sort_keys=True).encode() + b"\n"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(line)
        handle.flush()
        os.fsync(handle.fileno())
    # The audit file itself is durable, but on first creation the *directory
    # entry* also needs fsync before the package is removed; otherwise a power
    # loss can lose the audit name while the removal is already visible.
    _fsync_dir(root)


def _safe_digest_call(digest_fn: Callable[[Path], str], root: Path) -> str:
    try:
        value = digest_fn(root)
    except OSError as exc:
        raise StagingError(f"digest computation failed: {exc}") from exc
    return normalize_digest(value)


def _copy_file(src: Path, dst: Path) -> None:
    """Copy one regular file without following symlinks; fsync the result."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd_in = os.open(src, flags)
    except OSError as exc:
        raise UnsafePackage(f"cannot open package file {src.name!r}: {exc}") from exc
    try:
        st = os.fstat(fd_in)
        if not stat.S_ISREG(st.st_mode):
            raise UnsafePackage(f"non-regular package entry: {src.name!r}")
        if st.st_nlink > 1:
            raise UnsafePackage(f"hard link in package: {src.name!r}")
        fd_out = os.open(
            dst,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o400,
        )
        try:
            with os.fdopen(fd_in, "rb", closefd=False) as fin, os.fdopen(
                fd_out, "wb", closefd=False
            ) as fout:
                shutil.copyfileobj(fin, fout, length=1024 * 1024)
                fout.flush()
                os.fsync(fout.fileno())
        finally:
            os.close(fd_in)
            os.close(fd_out)
            fd_in = -1
    finally:
        if fd_in >= 0:
            os.close(fd_in)
    os.chmod(dst, 0o400)


def _rmtree(path: Path) -> None:
    """Remove a staged tree whose directories are intentionally read-only."""
    path = Path(path)
    if not path.exists():
        return
    for root, dirs, _files in os.walk(path):
        for name in dirs:
            try:
                os.chmod(os.path.join(root, name), 0o700)
            except OSError:
                pass
    try:
        os.chmod(path, 0o700)
    except OSError:
        pass
    shutil.rmtree(path, ignore_errors=True)


def _revision(value: object, default: int = 1) -> int:
    try:
        result = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return result if result >= 1 else default


def _copy_tree(src: Path, dst: Path) -> None:
    """Recursively copy a package tree; reject symlinks/specials/hard links.

    Directories are created writable during the copy and narrowed to 0500 at
    the end.  Every file and every directory is fsynced before the caller's
    atomic rename, so a crash cannot publish a half-written package.
    """
    src = Path(src)
    if src.is_symlink():
        raise UnsafePackage("package root must not be a symlink")
    if not src.is_dir():
        raise UnsafePackage("package source is not a directory")
    dst.mkdir(mode=0o700)
    try:
        entries = sorted(os.scandir(src), key=lambda entry: entry.name)
    except OSError as exc:
        raise UnsafePackage(f"cannot read package source: {exc}") from exc

    try:
        for entry in entries:
            if entry.is_symlink():
                raise UnsafePackage(f"symlink in package: {entry.name!r}")
            source = Path(entry.path)
            target = dst / entry.name
            if entry.is_dir(follow_symlinks=False):
                _copy_tree(source, target)
            elif entry.is_file(follow_symlinks=False):
                _copy_file(source, target)
            else:
                raise UnsafePackage(f"unsupported package entry: {entry.name!r}")
        _fsync_dir(dst)
        os.chmod(dst, 0o500)
    except Exception:
        _rmtree(dst)
        raise


def _write_meta(path: Path, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        os.close(fd)
        raise


def _read_meta(path: Path) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise StagingError(f"invalid staging metadata: {exc}") from exc
    if not isinstance(data, dict):
        raise StagingError("invalid staging metadata: not an object")
    return data


def load_staged(
    staging_root: Path,
    digest: str,
    *,
    digest_fn: Callable[[Path], str],
) -> StagedPackage:
    """Load and verify an existing staged package.

    Verification is mandatory: a caller that trusts the directory name alone
    would accept a tampered worker copy.  Missing metadata/tree is a staging
    corruption, not a silent reinstall.
    """
    expected = normalize_digest(digest)
    target = package_path(staging_root, expected)
    tree = target / _PACKAGE_DIR
    meta_path = target / _META_FILE
    if not target.is_dir() or not tree.is_dir() or not meta_path.is_file():
        raise PackageNotFound(f"staged package not found: {expected}")
    meta = _read_meta(meta_path)
    if meta.get("digest") != expected:
        raise PackageTampered("staging metadata digest mismatch")
    actual = _safe_digest_call(digest_fn, tree)
    if not hmac.compare_digest(actual, expected):
        raise PackageTampered("staged package digest mismatch")
    return StagedPackage(
        digest=expected,
        root=tree,
        meta_path=meta_path,
        created_at=str(meta.get("created_at", "")),
    )


def stage_package(
    source: Path,
    staging_root: Path,
    *,
    digest: str,
    digest_fn: Callable[[Path], str],
    now: str | None = None,
    lock: bool = True,
) -> StagedPackage:
    """Copy ``source`` into content-addressed storage and verify the copy.

    The digest is verified after copying and before the atomic rename, then
    verified again on the published path.  A tamper in the verify→publish
    window removes the published tree and raises ``PackageTampered``.  If the
    destination already exists, it is verified and returned unchanged; staging
    is content-addressed and does **not** own ``package_revision`` (that is
    install state, see ``plan_install``).
    """
    if lock:
        with staging_lock(staging_root):
            return stage_package(
                source,
                staging_root,
                digest=digest,
                digest_fn=digest_fn,
                now=now,
                lock=False,
            )
    expected = normalize_digest(digest)
    staging_root = Path(staging_root)
    target = package_path(staging_root, expected)

    if target.exists():
        return load_staged(staging_root, expected, digest_fn=digest_fn)

    packages = staging_root / _PACKAGES_DIR
    tmp_root = staging_root / _TMP_DIR
    packages.mkdir(parents=True, exist_ok=True)
    tmp_root.mkdir(parents=True, exist_ok=True)
    tmp = tmp_root / uuid.uuid4().hex
    try:
        tmp.mkdir(mode=0o700)
        _copy_tree(Path(source), tmp / _PACKAGE_DIR)
        actual = _safe_digest_call(digest_fn, tmp / _PACKAGE_DIR)
        if not hmac.compare_digest(actual, expected):
            raise PackageTampered(
                f"package digest mismatch: expected {expected}, got {actual}"
            )
        _write_meta(
            tmp / _META_FILE,
            {
                "digest": expected,
                "created_at": now or _utc_now(),
            },
        )
        _fsync_dir(tmp)
        try:
            os.replace(tmp, target)
        except OSError:
            # Concurrent staging of the same digest won the rename.  Verify
            # that copy and return it; never leave the temp tree behind.
            if target.exists():
                _rmtree(tmp)
                return load_staged(staging_root, expected, digest_fn=digest_fn)
            raise
        _fsync_dir(packages)
        try:
            return load_staged(staging_root, expected, digest_fn=digest_fn)
        except PackageTampered:
            # The digest was valid before rename but the published tree does
            # not verify: do not leave a tampered object addressable.
            _rmtree(target)
            raise
    except Exception:
        _rmtree(tmp)
        raise


def list_staged(staging_root: Path) -> list[StagedPackage]:
    """Read-only inventory; metadata only, no tree verification."""
    packages = Path(staging_root) / _PACKAGES_DIR
    if not packages.is_dir():
        return []
    result: list[StagedPackage] = []
    for child in sorted(packages.iterdir(), key=lambda path: path.name):
        if not child.is_dir() or len(child.name) != _HEX_LEN:
            continue
        meta_path = child / _META_FILE
        try:
            meta = _read_meta(meta_path)
        except StagingError:
            continue
        digest = meta.get("digest")
        dir_digest = DIGEST_PREFIX + child.name
        if digest != dir_digest:
            # Metadata is not allowed to redirect GC to another directory.
            continue
        result.append(
            StagedPackage(
                digest=dir_digest,
                root=child / _PACKAGE_DIR,
                meta_path=meta_path,
                created_at=str(meta.get("created_at", "")),
            )
        )
    return result


def remove_staged(
    staging_root: Path,
    digest: str,
    *,
    references: Iterable[ExistingInstall] | None = None,
    references_complete: bool = False,
    force: bool = False,
    actor: str = "",
    reason: str = "",
    lock: bool = True,
) -> bool:
    """Remove a staged package only after checking *all* install references.

    ``references`` must be the complete install snapshot: every Epishu that
    could reference any digest, not just one target.  A single ``--epishu`` is
    not enough.  Unknown/incomplete references are fail-closed; ``force`` is
    the explicit operator override and must be audited.
    """
    if lock:
        with staging_lock(staging_root):
            return remove_staged(
                staging_root,
                digest,
                references=references,
                references_complete=references_complete,
                force=force,
                actor=actor,
                reason=reason,
                lock=False,
            )
    expected = normalize_digest(digest)
    if not force:
        if references is None or not references_complete:
            raise StateUnknown(
                "complete install reference set is required for remove"
            )
        for reference in references:
            try:
                ref_digest = normalize_digest(reference.digest)
            except InvalidDigest as exc:
                raise StateUnknown("invalid digest in install reference") from exc
            if ref_digest != expected:
                continue
            phase = reference.phase
            if not isinstance(phase, str):
                raise StateUnknown(
                    f"invalid phase for {reference.epishu!r}"
                )
            if phase in ACTIVE_PHASES:
                raise PackageInUse(
                    f"staging is referenced by active {reference.epishu!r}"
                )
            if phase not in STOPPED_PHASES:
                raise StateUnknown(
                    f"cannot safely remove staging referenced by "
                    f"{reference.epishu!r} in phase {phase!r}"
                )
    if force:
        _audit_remove(
            staging_root, actor=actor, digest=expected, reason=reason
        )
    target = package_path(staging_root, expected)
    if not target.exists():
        return False
    _rmtree(target)
    _fsync_dir(target.parent)
    return True


def plan_install(
    existing: ExistingInstall | None,
    *,
    digest: str,
) -> InstallPlan:
    """Pure install policy from SDD 11.11.

    * no Epishu -> create, ``package_revision=1``;
    * same digest -> no-op, revision unchanged;
    * different digest while Active/Paused/Fencing/Unknown -> reject 409
      ``ReinstallRequiresStop``;
    * different digest while stopped -> reinstall, revision + 1.
    """
    expected = normalize_digest(digest)
    if existing is None:
        return InstallPlan(action="create", package_revision=1, status=201)
    try:
        current = normalize_digest(existing.digest)
    except InvalidDigest:
        return InstallPlan(
            action="reject",
            package_revision=0,
            status=422,
            reason="InvalidDigest",
        )
    if current == expected:
        return InstallPlan(
            action="noop",
            package_revision=_revision(existing.package_revision),
            status=200,
        )
    if existing.phase in ACTIVE_PHASES:
        return InstallPlan(
            action="reject",
            package_revision=_revision(existing.package_revision),
            status=409,
            reason="ReinstallRequiresStop",
        )
    if existing.phase not in STOPPED_PHASES:
        return InstallPlan(
            action="reject",
            package_revision=_revision(existing.package_revision),
            status=422,
            reason="InvalidPhase",
        )
    return InstallPlan(
        action="reinstall",
        package_revision=_revision(existing.package_revision) + 1,
        status=200,
    )


def apply_install(
    source: Path,
    staging_root: Path,
    *,
    digest: str,
    digest_fn: Callable[[Path], str],
    existing: ExistingInstall | None = None,
    commit: Callable[[InstallResult], None] | None = None,
    lock: bool = True,
) -> InstallResult:
    """Stage (if needed) and return the install decision.

    A no-op whose staging copy is missing is re-staged from ``source``; this is
    recovery from a lost staging area, not a silent digest change.
    """
    if lock:
        with staging_lock(staging_root):
            return apply_install(
                source,
                staging_root,
                digest=digest,
                digest_fn=digest_fn,
                existing=existing,
                commit=commit,
                lock=False,
            )
    plan = plan_install(existing, digest=digest)
    if not plan.allowed:
        raise PackageInUse(plan.reason or "install rejected")
    if plan.action == "noop":
        try:
            package = load_staged(staging_root, digest, digest_fn=digest_fn)
        except PackageNotFound:
            package = stage_package(
                source,
                staging_root,
                digest=digest,
                digest_fn=digest_fn,
                lock=False,
            )
    else:
        package = stage_package(
            source,
            staging_root,
            digest=digest,
            digest_fn=digest_fn,
            lock=False,
        )
    result = InstallResult(package=package, plan=plan)
    if commit is not None:
        # Must be called while the staging lock is held: the state write is
        # what makes the new reference visible to remove/GC.
        commit(result)
    return result


def staging_stats(staging_root: Path) -> dict[str, int]:
    """Read-only size/count report for staging GC and operator inspection."""
    packages = Path(staging_root) / _PACKAGES_DIR
    count = 0
    total = 0
    if packages.is_dir():
        for child in packages.iterdir():
            if not child.is_dir() or len(child.name) != _HEX_LEN:
                continue
            count += 1
            for root, _dirs, files in os.walk(child):
                for name in files:
                    try:
                        total += os.lstat(Path(root) / name).st_size
                    except OSError:
                        pass
    return {"packages": count, "bytes": total}


def gc_staged(
    staging_root: Path,
    keep: Iterable[str],
    *,
    used: Iterable[str] | None = None,
    complete: bool = False,
    dry_run: bool = False,
    lock: bool = True,
) -> list[str]:
    """Remove staged packages whose digest is not in ``keep``.

    ``keep`` must contain every digest referenced by an installed or active
    Epishu.  ``used`` is the complete set obtained from the API; ``complete``
    asserts that it is complete.  GC is fail-closed: an empty keep-set, an
    incomplete keep-set, or a missing/partial used-set removes nothing.
    Invalid digests and staging records whose ``meta.json`` does not match the
    directory name are ignored/left untouched.
    """
    if lock:
        with staging_lock(staging_root):
            return gc_staged(
                staging_root,
                keep,
                used=used,
                complete=complete,
                dry_run=dry_run,
                lock=False,
            )
    protected: set[str] = set()
    for value in keep:
        try:
            protected.add(normalize_digest(value))
        except InvalidDigest:
            continue
    if not protected:
        raise GCRequiresKeep("gc requires at least one valid --keep digest")
    if not complete or used is None:
        raise GCRequiresKeep("gc requires the complete used-digest set from the API")
    used_set: set[str] = set()
    for value in used:
        try:
            used_set.add(normalize_digest(value))
        except InvalidDigest as exc:
            raise GCKeepIncomplete("invalid digest in used set") from exc
    if not used_set <= protected:
        missing = sorted(used_set - protected)
        raise GCKeepIncomplete(f"keep does not cover used digests: {missing}")
    removed: list[str] = []
    for package in list_staged(staging_root):
        if package.digest in protected:
            continue
        if not dry_run:
            _rmtree(package_path(staging_root, package.digest))
        removed.append(package.digest)
    if removed and not dry_run:
        _fsync_dir(Path(staging_root) / _PACKAGES_DIR)
    return removed


def run_cli_staging(
    action: str,
    root: str | Path,
    *,
    digest: str | None = None,
    keep: Iterable[str] = (),
    used: Iterable[str] | None = None,
    complete: bool = False,
    dry_run: bool = False,
    references: Iterable[ExistingInstall] | None = None,
    references_complete: bool = False,
    force: bool = False,
    actor: str = "",
    reason: str = "",
    lock: bool = True,
) -> tuple[int, dict]:
    """Small JSON-friendly adapter for ``nqctl staging``.

    Inventory and GC are metadata-only; they do not verify package trees
    (verification needs the T1 digest function and is done by the worker /
    ``load_staged`` before use).  GC without a non-empty ``keep`` is
    fail-closed.  ``remove`` requires the real Epishu phase; without it the
    operation is fail-closed.  ``force`` is an explicit, audit-worthy
    operator override and is never presented as a state check.  The caller
    that already holds ``staging_lock`` must pass ``lock=False``.
    """
    staging_root = Path(root)
    try:
        if action == "list":
            return 0, {
                "packages": [
                    {
                        "digest": package.digest,
                        "createdAt": package.created_at,
                        "path": str(package.root),
                    }
                    for package in list_staged(staging_root)
                ]
            }
        if action == "stats":
            return 0, staging_stats(staging_root)
        if action == "gc":
            removed = gc_staged(
                staging_root,
                keep,
                used=used,
                complete=complete,
                dry_run=dry_run,
                lock=lock,
            )
            return 0, {"removed": removed, "dryRun": bool(dry_run)}
        if action == "remove":
            if not digest:
                return 2, {"title": "Invalid", "detail": "--digest is required"}
            removed = remove_staged(
                staging_root,
                digest,
                references=references,
                references_complete=references_complete,
                force=force,
                actor=actor,
                reason=reason,
                lock=lock,
            )
            return 0, {
                "removed": removed,
                "digest": normalize_digest(digest),
                "forced": bool(force),
            }
        return 2, {"title": "Invalid", "detail": f"unknown action: {action!r}"}
    except StagingError as exc:
        return exc.status, {"title": exc.code, "detail": exc.message}


def install_references_from_epishus(
    items: Iterable[dict],
) -> tuple[ExistingInstall, ...]:
    """Build the complete install-reference snapshot from API objects.

    The API object must expose ``status.packageDigest`` (or
    ``spec.packageDigest``).  If any object lacks it, the snapshot is not
    complete and the caller must fail closed rather than guess.
    """
    refs: list[ExistingInstall] = []
    for item in items:
        if not isinstance(item, dict):
            raise StateUnknown("invalid Epishu object in reference snapshot")
        meta = item.get("metadata") or {}
        spec = item.get("spec") or {}
        status = item.get("status") or {}
        name = str(meta.get("name") or item.get("name") or "")
        spec_digest = spec.get("packageDigest")
        status_digest = status.get("packageDigest")
        if status_digest is not None and status_digest != spec_digest:
            raise StateUnknown(
                f"Epishu {name!r}: status.packageDigest != spec.packageDigest"
            )
        digest = spec_digest
        phase = status.get("phase")
        if not name or not isinstance(digest, str) or not isinstance(phase, str):
            raise StateUnknown(
                f"Epishu {name!r} has no spec.packageDigest/phase; refusal"
            )
        refs.append(
            ExistingInstall(
                epishu=name,
                digest=digest,
                package_revision=_revision(
                    status.get("packageRevision", spec.get("packageRevision"))
                ),
                phase=phase,
            )
        )
    return tuple(refs)


def used_digests(references: Iterable[ExistingInstall]) -> tuple[str, ...]:
    """Unique digests referenced by a complete install snapshot."""
    result: set[str] = set()
    for reference in references:
        result.add(normalize_digest(reference.digest))
    return tuple(sorted(result))


def materialization_payload(
    package: StagedPackage,
    *,
    epishu: str,
    package_revision: int,
) -> dict:
    """MCP ``package.materialize`` payload; no source path leaks."""
    if not isinstance(epishu, str) or not epishu:
        raise StagingError("epishu must be a non-empty string")
    if not isinstance(package_revision, int) or isinstance(package_revision, bool) or package_revision < 1:
        raise StagingError("package_revision must be a positive integer")
    return {
        "epishu": epishu,
        "digest": package.digest,
        "packageRevision": package_revision,
        "materialized": True,
    }


__all__ = [
    "ACTIVE_PHASES",
    "AuditRequired",
    "STOPPED_PHASES",
    "ExistingInstall",
    "InstallPlan",
    "InstallResult",
    "GCKeepIncomplete",
    "GCRequiresKeep",
    "InvalidDigest",
    "PackageInUse",
    "PackageNotFound",
    "PackageTampered",
    "StateUnknown",
    "StagedPackage",
    "StagingError",
    "StagingRootMismatch",
    "UnsafePackage",
    "apply_install",
    "install_references_from_epishus",
    "gc_staged",
    "list_staged",
    "load_staged",
    "materialization_payload",
    "normalize_digest",
    "resolve_staging_root",
    "package_path",
    "staged_package_present",
    "staging_stats",
    "used_digests",
    "plan_install",
    "remove_staged",
    "run_cli_staging",
    "stage_package",
]
