"""Durable-хранилище incarnation_epoch (SDD v0.4 §5, §7.2; G17-R5 / #348).

Единственный источник fencing-эпохи инкарнации. Файл
``<state-root>/state/installation/epochs/<epishu-id>.json``; запись —
CAS по ожидаемой эпохе, ``tmp + rename + fsync`` (SDD §7.2). Реестр
``harness_bindings`` эпоху **не** хранит: он лишь ссылается на неё.

Проверка идентичности — строго ``epoch == current`` **и** совпадение
``incarnation_id``: старый и «будущий» epoch отвергаются одинаково
(SDD §5.1, «epoch и identity»).
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .layout import safe_epishu_id

__all__ = [
    "DEFAULT_EPOCH",
    "EpochError",
    "EpochConflict",
    "EpochMismatch",
    "EpochCorrupt",
    "EpochRecord",
    "EpochStore",
    "epochs_dir",
    "epoch_file",
]

DEFAULT_EPOCH = 0


class EpochError(Exception):
    """Ошибка хранилища эпох. ``str(e)`` == detail или code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


class EpochConflict(EpochError):
    """CAS не сошёлся: ожидаемая эпоха не равна текущей."""


class EpochMismatch(EpochError):
    """epoch != current или чужой incarnation_id."""


class EpochCorrupt(EpochError):
    """Файл эпохи нечитаем/невалиден."""


@dataclass(frozen=True)
class EpochRecord:
    epishu_id: str
    epoch: int
    incarnation_id: str


def epochs_dir(state_root: Path) -> Path:
    return Path(state_root) / "state" / "installation" / "epochs"


def epoch_file(state_root: Path, epishu_id: str) -> Path:
    return epochs_dir(state_root) / f"{safe_epishu_id(epishu_id)}.json"


def _fsync_dir(path: Path) -> None:
    """fsync каталога: без него rename может пережить падение, а запись — нет."""
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _write_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".epochs-", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise
    _fsync_dir(path.parent)


class EpochStore:
    """CAS-хранилище эпох инкарнаций под одним state-root."""

    def __init__(self, state_root: Path) -> None:
        self.state_root = Path(state_root)
        self._thread_lock = threading.RLock()

    def _lock_path(self, epishu_id: str) -> Path:
        return epochs_dir(self.state_root) / f"{safe_epishu_id(epishu_id)}.lock"

    @contextmanager
    def _locked(self, epishu_id: str):
        """Сериализация read/CAS/write: RLock (потоки) + flock (процессы)."""
        safe_epishu_id(epishu_id)
        path = self._lock_path(epishu_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._thread_lock:
            fd = os.open(str(path), os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                yield
            finally:
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)

    def read(self, epishu_id: str) -> EpochRecord:
        """Текущая эпоха. Нет файла → эпоха 0 (инкарнаций ещё не было)."""
        safe_epishu_id(epishu_id)
        path = epoch_file(self.state_root, epishu_id)
        try:
            raw = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return EpochRecord(epishu_id, DEFAULT_EPOCH, "")
        except (OSError, UnicodeDecodeError) as exc:
            raise EpochCorrupt("corrupt", f"unreadable epoch file: {path}") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise EpochCorrupt("corrupt", f"bad epoch json: {path}") from exc
        if not isinstance(data, dict):
            raise EpochCorrupt("corrupt", f"epoch record is not an object: {path}")
        epoch = data.get("epoch")
        if isinstance(epoch, bool) or not isinstance(epoch, int) or epoch < 0:
            raise EpochCorrupt("corrupt", f"bad epoch value: {epoch!r}")
        incarnation_id = data.get("incarnation_id")
        if not isinstance(incarnation_id, str):
            raise EpochCorrupt("corrupt", f"bad incarnation_id: {incarnation_id!r}")
        return EpochRecord(epishu_id, epoch, incarnation_id)

    def current_epoch(self, epishu_id: str) -> int:
        return self.read(epishu_id).epoch

    def bump(
        self, epishu_id: str, *, expected: int, incarnation_id: str
    ) -> EpochRecord:
        """CAS: только если ``expected`` совпал с текущей эпохой. +1 при успехе."""
        safe_epishu_id(epishu_id)
        if isinstance(expected, bool) or not isinstance(expected, int):
            raise EpochConflict("cas_conflict", f"bad expected epoch: {expected!r}")
        if not isinstance(incarnation_id, str):
            raise EpochConflict(
                "cas_conflict", f"bad incarnation_id: {incarnation_id!r}"
            )
        with self._locked(epishu_id):
            current = self.read(epishu_id)
            if expected != current.epoch:
                raise EpochConflict(
                    "cas_conflict",
                    f"expected epoch {expected}, current {current.epoch}",
                )
            record = EpochRecord(epishu_id, current.epoch + 1, incarnation_id)
            payload = {
                "epishu_id": record.epishu_id,
                "epoch": record.epoch,
                "incarnation_id": record.incarnation_id,
            }
            text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
            _write_atomic(epoch_file(self.state_root, epishu_id), text)
            return record

    def check(self, epishu_id: str, *, epoch: int, incarnation_id: str) -> None:
        """Sink-проверка: ``epoch == current`` и тот же ``incarnation_id``."""
        safe_epishu_id(epishu_id)
        current = self.read(epishu_id)
        if epoch != current.epoch:
            raise EpochMismatch(
                "epoch_mismatch",
                f"epoch {epoch!r} != current {current.epoch}",
            )
        if incarnation_id != current.incarnation_id:
            raise EpochMismatch(
                "incarnation_mismatch",
                f"incarnation_id {incarnation_id!r} != {current.incarnation_id!r}",
            )
