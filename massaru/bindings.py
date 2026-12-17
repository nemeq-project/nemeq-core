"""Реестр внешних инкарнаций (``harness_bindings``) — SDD v0.4 §5.1, G17-R5 / #348.

Инкарнация = binding ``(awilu, harness, host)``; инвариант
``1 zi ↔ 1 активный epishu ↔ 1 активная инкарнация``. Реестр **не** является
вторым источником epoch: эпоха живёт только в :mod:`massaru.epochs`.

- ``attach`` — новая инкарнация (``generation+1``) или идемпотентный reconnect
  того же binding (generation **не** меняется);
- второй attach другого host/zi → ``SecondAttach``;
- ``heartbeat`` — проверка epoch/incarnation_id и продление lease;
- ``detach``/``revoke`` завершают binding; ``revoke`` поднимает эпоху;
- ``expire`` — auto-sleep, если heartbeat пропал ``TTL × N``.

Все мутации реестра сериализованы ``flock``: Massaru сериализует ``run`` и
``attach`` (SDD §5.1).
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

from .epochs import EpochStore
from .layout import safe_epishu_id

__all__ = [
    "STATUSES",
    "DEFAULT_LEASE_TTL_S",
    "DEFAULT_LEASE_MISSES",
    "BindError",
    "SecondAttach",
    "BindingRevoked",
    "BindingNotFound",
    "HarnessBinding",
    "BindingRegistry",
]

STATUSES = ("active", "sleep", "dead", "revoked")
DEFAULT_LEASE_TTL_S = 90.0
DEFAULT_LEASE_MISSES = 3

_REGISTRY_NAME = "harness-bindings.json"
_LOCK_NAME = "harness-bindings.lock"
_FORMAT = 1


class BindError(Exception):
    """Ошибка реестра bindings. ``str(e)`` == detail или code."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


class SecondAttach(BindError):
    """Второй attach при уже активном binding (или смена host на ходу)."""


class BindingRevoked(BindError):
    """Binding отозван: attach запрещён."""


class BindingNotFound(BindError):
    """Binding отсутствует."""


@dataclass(frozen=True)
class HarnessBinding:
    epishu_id: str
    awilu_slug: str
    harness: str
    host: str
    workspace: str
    session_id: str
    incarnation_id: str
    generation: int
    status: str
    created_at: float
    last_seen: float
    lease_ttl_s: float
    epoch: int = 0


def _require_text(value: object, what: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise BindError("invalid_input", f"{what} must be a non-empty string")
    return value


def _binding_from_dict(raw: object) -> HarnessBinding:
    if not isinstance(raw, dict):
        raise BindError("corrupt", "binding record is not an object")
    try:
        binding = HarnessBinding(
            epishu_id=_require_text(raw["epishu_id"], "epishu_id"),
            awilu_slug=_require_text(raw["awilu_slug"], "awilu_slug"),
            harness=_require_text(raw["harness"], "harness"),
            host=_require_text(raw["host"], "host"),
            workspace=str(raw.get("workspace") or ""),
            session_id=str(raw.get("session_id") or ""),
            incarnation_id=_require_text(raw["incarnation_id"], "incarnation_id"),
            generation=int(raw["generation"]),
            status=_require_text(raw["status"], "status"),
            created_at=float(raw["created_at"]),
            last_seen=float(raw["last_seen"]),
            lease_ttl_s=float(raw["lease_ttl_s"]),
            epoch=int(raw.get("epoch") or 0),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise BindError("corrupt", f"bad binding record: {exc}") from exc
    if binding.status not in STATUSES:
        raise BindError("corrupt", f"unknown binding status: {binding.status}")
    return binding


@dataclass
class BindingRegistry:
    """Persist-реестр bindings под одним state-root."""

    state_root: Path
    epoch_store: EpochStore | None = None
    clock: Callable[[], float] = time.time
    lease_ttl_s: float = DEFAULT_LEASE_TTL_S
    lease_misses: int = DEFAULT_LEASE_MISSES

    def __post_init__(self) -> None:
        self.state_root = Path(self.state_root)
        if self.epoch_store is None:
            self.epoch_store = EpochStore(self.state_root)
        if self.lease_misses < 1:
            raise BindError("invalid_input", "lease_misses must be >= 1")

    # -- пути и хранилище -------------------------------------------------

    @property
    def _base_dir(self) -> Path:
        return self.state_root / "state" / "installation"

    @property
    def _registry_path(self) -> Path:
        return self._base_dir / _REGISTRY_NAME

    @property
    def _lock_path(self) -> Path:
        return self._base_dir / _LOCK_NAME

    @contextmanager
    def _locked(self) -> Iterator[None]:
        self._base_dir.mkdir(parents=True, exist_ok=True)
        with open(self._lock_path, "a+", encoding="utf-8") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _load(self) -> dict[str, HarnessBinding]:
        try:
            raw = self._registry_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, UnicodeDecodeError) as exc:
            raise BindError("corrupt", "unreadable harness-bindings file") from exc
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise BindError("corrupt", "bad harness-bindings json") from exc
        if not isinstance(data, dict):
            raise BindError("corrupt", "harness-bindings is not an object")
        records = data.get("bindings")
        if not isinstance(records, dict):
            raise BindError("corrupt", "harness-bindings has no bindings map")
        return {key: _binding_from_dict(value) for key, value in records.items()}

    def _save(self, bindings: dict[str, HarnessBinding]) -> None:
        payload = {
            "fmt": _FORMAT,
            "bindings": {
                key: {**asdict(binding), "epoch": self.epoch_store.current_epoch(key)}
                for key, binding in sorted(bindings.items())
            },
        }
        text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        self._base_dir.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".bindings-", dir=str(self._base_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self._registry_path)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise
        try:
            dir_fd = os.open(
                self._base_dir, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
            )
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        except OSError:
            pass

    @property
    def _journal_path(self) -> Path:
        return self._base_dir / "harness-bindings.journal.json"

    @staticmethod
    def _fsync_dir(path: Path, *, strict: bool = False) -> None:
        """fsync каталога. strict=True (journal): ошибка прерывает операцию."""
        try:
            fd = os.open(str(path), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        except OSError as exc:
            if strict:
                raise BindError("journal_unavailable",
                                f"cannot open dir for fsync: {path}") from exc
            return
        try:
            os.fsync(fd)
        except OSError as exc:
            if strict:
                raise BindError("journal_unavailable",
                                f"cannot fsync dir: {path}") from exc
        finally:
            os.close(fd)

    def _write_journal(self, payload: dict) -> None:
        text = json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n"
        self._base_dir.mkdir(parents=True, exist_ok=True)
        fd, temp = tempfile.mkstemp(prefix=".journal-", dir=str(self._base_dir))
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp, self._journal_path)
            self._fsync_dir(self._base_dir, strict=True)
        except BaseException:
            try:
                os.unlink(temp)
            except OSError:
                pass
            raise

    def _clear_journal(self) -> None:
        try:
            self._journal_path.unlink()
        except FileNotFoundError:
            pass
        except OSError as exc:
            raise BindError("corrupt", "cannot remove bindings journal") from exc
        else:
            self._fsync_dir(self._base_dir, strict=True)

    def _recover(self, bindings: dict[str, HarnessBinding]) -> None:
        """Завершить прерванную операцию (attach/revoke) по journal (crash-recovery).

        Вызывается только под flock. Journal пишется ДО bump эпохи; если эпоха
        уже поднята до journal.epoch — операция завершается (attach: записать
        binding; revoke: выставить revoked), иначе journal просто удаляется.
        """
        try:
            raw = self._journal_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return
        except (OSError, UnicodeDecodeError) as exc:
            raise BindError("corrupt", "unreadable bindings journal") from exc
        try:
            journal = json.loads(raw)
        except ValueError as exc:
            raise BindError("corrupt", "bad bindings journal json") from exc
        if not isinstance(journal, dict):
            raise BindError("corrupt", "bindings journal is not an object")
        action = journal.get("action")
        epishu_id = journal.get("epishu_id")
        target_epoch = journal.get("epoch")
        if action not in ("attach", "revoke") or not isinstance(epishu_id, str):
            raise BindError("corrupt", "bad bindings journal payload")
        if isinstance(target_epoch, bool) or not isinstance(target_epoch, int):
            raise BindError("corrupt", "bad journal epoch")
        current = self.epoch_store.current_epoch(epishu_id)
        if current < target_epoch:
            # bump не прошёл — операция не применялась
            self._clear_journal()
            return
        if current > target_epoch:
            raise BindError("corrupt", "journal epoch is behind current epoch")
        if action == "revoke":
            binding = bindings.get(epishu_id)
            if binding is None:
                self._clear_journal()
                return
            bindings[epishu_id] = replace(
                binding, status="revoked", last_seen=self.clock(), epoch=current
            )
            self._save(bindings)
            self._clear_journal()
            return
        raw_binding = journal.get("binding")
        try:
            binding = _binding_from_dict(raw_binding)
        except BindError:
            raise
        binding = replace(binding, epoch=current)
        bindings[binding.epishu_id] = binding
        self._save(bindings)
        self._clear_journal()

    # -- внутренние переходы ---------------------------------------------

    def _touch(
        self, bindings: dict[str, HarnessBinding], binding: HarnessBinding,
        session_id: str,
    ) -> HarnessBinding:
        """Reconnect/heartbeat: обновить last_seen, не трогая generation/epoch."""
        updated = replace(
            binding,
            last_seen=self.clock(),
            session_id=session_id or binding.session_id,
            epoch=self.epoch_store.current_epoch(binding.epishu_id),
        )
        bindings[updated.epishu_id] = updated
        self._save(bindings)
        return updated

    # -- публичный интерфейс ---------------------------------------------

    def attach(
        self,
        *,
        epishu_id: str,
        awilu_slug: str,
        harness: str,
        host: str,
        workspace: str = "",
        session_id: str = "",
    ) -> HarnessBinding:
        safe_epishu_id(epishu_id)
        _require_text(awilu_slug, "awilu_slug")
        _require_text(harness, "harness")
        _require_text(host, "host")
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            prev = bindings.get(epishu_id)
            active_for_zi = [
                item
                for item in bindings.values()
                if item.awilu_slug == awilu_slug and item.status == "active"
            ]
            if any(item.epishu_id != epishu_id for item in active_for_zi):
                raise SecondAttach(
                    "second_attach",
                    f"awilu {awilu_slug!r} already has an active binding",
                )
            if prev is not None and prev.status == "revoked":
                raise BindingRevoked(
                    "revoked", f"binding for {epishu_id!r} is revoked"
                )
            if prev is not None and prev.status == "active":
                current_epoch = self.epoch_store.current_epoch(epishu_id)
                if prev.epoch != current_epoch:
                    # Crash-recovery: эпоха поднята, но binding не сохранён
                    # (или revoke оборвался после bump) — прежняя инкарнация
                    # недействительна; оформляем новую инкарнацию.
                    pass
                elif prev.harness == harness and prev.host == host:
                    return self._touch(bindings, prev, session_id)
                else:
                    raise SecondAttach(
                        "second_attach",
                        f"binding for {epishu_id!r} is active on "
                        f"{prev.harness}/{prev.host}",
                    )
            now = self.clock()
            incarnation_id = uuid.uuid4().hex
            expected_epoch = self.epoch_store.current_epoch(epishu_id)
            binding = HarnessBinding(
                epishu_id=epishu_id,
                awilu_slug=awilu_slug,
                harness=harness,
                host=host,
                workspace=workspace,
                session_id=session_id,
                incarnation_id=incarnation_id,
                generation=(prev.generation + 1) if prev is not None else 1,
                status="active",
                created_at=now,
                last_seen=now,
                lease_ttl_s=float(self.lease_ttl_s),
                epoch=expected_epoch + 1,
            )
            # intent журнала — ДО bump: сбой между bump и save восстановим,
            # а сбой до bump журнал просто снимется (операция не применялась)
            self._write_journal({
                "action": "attach", "epishu_id": epishu_id,
                "epoch": binding.epoch, "binding": asdict(binding),
            })
            epoch = self.epoch_store.bump(
                epishu_id,
                expected=expected_epoch,
                incarnation_id=incarnation_id,
            ).epoch
            if int(epoch) != binding.epoch:
                self._clear_journal()
                raise BindError("cas_conflict", "epoch advanced during attach")
            bindings[epishu_id] = binding
            self._save(bindings)
            self._clear_journal()
            return binding

    def reconnect(
        self,
        *,
        epishu_id: str,
        harness: str,
        host: str,
        session_id: str = "",
    ) -> HarnessBinding:
        safe_epishu_id(epishu_id)
        _require_text(harness, "harness")
        _require_text(host, "host")
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            binding = bindings.get(epishu_id)
            if binding is None:
                raise BindingNotFound("not_found", f"no binding for {epishu_id!r}")
            if binding.status != "active":
                raise SecondAttach(
                    "second_attach", f"binding for {epishu_id!r} is {binding.status}"
                )
            if binding.harness != harness or binding.host != host:
                raise SecondAttach(
                    "second_attach",
                    f"binding for {epishu_id!r} is on {binding.harness}/{binding.host}",
                )
            return self._touch(bindings, binding, session_id)

    def heartbeat(
        self,
        *,
        epishu_id: str,
        incarnation_id: str,
        epoch: int,
        session_id: str = "",
    ) -> HarnessBinding:
        safe_epishu_id(epishu_id)
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            binding = bindings.get(epishu_id)
            if binding is None:
                raise BindingNotFound("not_found", f"no binding for {epishu_id!r}")
            if binding.status != "active":
                raise BindError(
                    "not_active", f"binding for {epishu_id!r} is {binding.status}"
                )
            if binding.incarnation_id != incarnation_id:
                raise BindError(
                    "incarnation_mismatch",
                    f"incarnation_id {incarnation_id!r} is not the bound one",
                )
            self.epoch_store.check(
                epishu_id, epoch=epoch, incarnation_id=incarnation_id
            )
            return self._touch(bindings, binding, session_id)

    def detach(self, *, epishu_id: str, incarnation_id: str) -> HarnessBinding:
        safe_epishu_id(epishu_id)
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            binding = bindings.get(epishu_id)
            if binding is None:
                raise BindingNotFound("not_found", f"no binding for {epishu_id!r}")
            if binding.incarnation_id != incarnation_id:
                raise BindError(
                    "incarnation_mismatch",
                    f"incarnation_id {incarnation_id!r} is not the bound one",
                )
            updated = replace(binding, status="sleep", last_seen=self.clock())
            bindings[epishu_id] = updated
            self._save(bindings)
            return updated

    def revoke(self, *, epishu_id: str) -> HarnessBinding:
        safe_epishu_id(epishu_id)
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            binding = bindings.get(epishu_id)
            if binding is None:
                raise BindingNotFound("not_found", f"no binding for {epishu_id!r}")
            expected_epoch = self.epoch_store.current_epoch(epishu_id)
            updated = replace(binding, status="revoked", last_seen=self.clock(),
                              epoch=expected_epoch + 1)
            # intent журнала — ДО bump: сбой после bump до save восстановит revoke
            self._write_journal({"action": "revoke", "epishu_id": epishu_id,
                                 "epoch": updated.epoch})
            epoch = self.epoch_store.bump(
                epishu_id,
                expected=expected_epoch,
                incarnation_id=binding.incarnation_id,
            ).epoch
            if int(epoch) != updated.epoch:
                self._clear_journal()
                raise BindError("cas_conflict", "epoch advanced during revoke")
            bindings[epishu_id] = updated
            self._save(bindings)
            self._clear_journal()
            return updated

    def expire(self) -> list[HarnessBinding]:
        now = self.clock()
        ttl = float(self.lease_ttl_s) * int(self.lease_misses)
        with self._locked():
            bindings = self._load()
            self._recover(bindings)
            expired: list[HarnessBinding] = []
            for key, binding in sorted(bindings.items()):
                if binding.status != "active":
                    continue
                if now - binding.last_seen <= ttl:
                    continue
                updated = replace(binding, status="sleep", last_seen=binding.last_seen)
                bindings[key] = updated
                expired.append(updated)
            if expired:
                self._save(bindings)
            return expired

    def get(self, epishu_id: str) -> HarnessBinding | None:
        safe_epishu_id(epishu_id)
        return self._load().get(epishu_id)

    def bindings(
        self, *, awilu_slug: str | None = None, status: str | None = None
    ) -> list[HarnessBinding]:
        if status is not None and status not in STATUSES:
            raise BindError("invalid_input", f"unknown status: {status!r}")
        result = []
        for _, binding in sorted(self._load().items()):
            if awilu_slug is not None and binding.awilu_slug != awilu_slug:
                continue
            if status is not None and binding.status != status:
                continue
            result.append(binding)
        return result
