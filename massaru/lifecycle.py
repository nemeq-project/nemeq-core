"""Жизненный цикл epishu в CLI massaru (nemeq-core#105, #109).

Срез v0.4 (SDD_nemeq_v0.4 §6, §7.3, §12):

* ``install zi su`` — проверить digest-пины образов (``images.verify_image``),
  разложить 02b-раскладку ``<state-root>/epishu/<id>`` и записать
  ``instance.toml`` (state=dormant; v0.4-поля kind/incarnation_id/
  lease_ref). Дубликат → 409, digest mismatch → 422.
* ``run <id>`` — запустить воркера (``massaru.worker``), перевести его в
  выделенный cgroup v2, state=running + pid + generation+1.
* ``sleep <id>`` — commit-запись в WAL + SIGTERM + wait_down;
  state=sleeping, cgroup пуст (сон ≠ SIGSTOP).
* ``stop <id>`` — SIGTERM + wait_down (park, без commit): pid мёртв **И**
  cgroup.procs пуст **И** cgroup-каталог снят. Только тогда state=stopped.
* ``commit <id>`` — явная commit-запись WAL ({seq,ts,op:"commit"} + fsync).
* ``export <id>`` — tar.gz инстанса под <state-root>/exports/.

Идемпотентность (SDD §12): ``--request-id`` → TTL-store
``<state-root>/state/installation/dedupe.json``; повтор с тем же id
возвращает закешированный результат без побочных эффектов.

Формат артефакта Zi/Su (v1, ``massaru/images.py``): каталог с
``manifest.json`` = {kind, name, version, digest} + контент; digest
покрывает все регулярные файлы кроме manifest.json. Pin — ``manifest.digest``;
``verify_image`` сверяет вычисленный digest с пином (после подмены байта
расхождение обязательно).

Cgroup: корень = ``--cgroup-root`` > ``NEMEQ_CG_ROOT`` >
``/sys/fs/cgroup/nemeq-epishu``; каталог инстанса = ``<root>/nemeq-<id>``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tarfile
import time
import tomllib
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .api_types import EpishuSpec
from .images import ImageError, verify_image
from .layout import (
    STANDARD_DIRS,
    STANDARD_FILES,
    ensure_core3c_dirs,
    epishu_dir,
    instance_file,
    safe_epishu_id,
)
from .reconcile import ImageObservation, materialize_instance

# Коды состояний CLI (соглашение nqctl: статус = exit code).
EXIT_OK = 0
EXIT_NOT_INSTALLED = 1
EXIT_BAD_INVOCATION = 2
EXIT_CONFLICT = 409
EXIT_UNPROCESSABLE = 422

DEFAULT_CG_ROOT = "/sys/fs/cgroup/nemeq-epishu"
CG_ROOT_ENV = "NEMEQ_CG_ROOT"
DEFAULT_GRACE = 5.0
_POLL = 0.05

# Ключи instance.toml, которые пишет сам lifecycle (не materialization).
_STATE_KEY = "state"
_PID_KEY = "pid"
_GENERATION_KEY = "generation"

# Состояния v0.4 (SDD §6): dormant → starting → running → sleeping → dead,
# плюс failed, crashed; migrating — reserved. Этот срез покрывает переходы
# run (dormant|stopped → running), sleep (running → sleeping),
# stop (running → stopped; иначе not_running).
_RUNNABLE_STATES = ("dormant", "stopped", "dead", "failed", "crashed")

# Идемпотентность (SDD §12): request_id → TTL-store
# <state-root>/state/installation/dedupe.json.
_DEDUPE_TTL = 3600.0


def _dedupe_path(state_root: Path) -> Path:
    return state_root / "state" / "installation" / "dedupe.json"


def _dedupe_lookup(state_root: Path, request_id: str) -> dict[str, Any] | None:
    try:
        data = json.loads(_dedupe_path(state_root).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    entry = data.get(request_id)
    if not isinstance(entry, dict):
        return None
    ts = entry.get("ts")
    if not isinstance(ts, (int, float)) or time.time() - ts > _DEDUPE_TTL:
        return None
    result = entry.get("result")
    return result if isinstance(result, dict) else None


def _dedupe_store(state_root: Path, request_id: str, result: dict[str, Any]) -> None:
    path = _dedupe_path(state_root)
    path.parent.mkdir(parents=True, exist_ok=True)
    now = time.time()
    data: dict[str, Any] = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            data = {
                key: value
                for key, value in loaded.items()
                if isinstance(value, dict)
                and isinstance(value.get("ts"), (int, float))
                and now - value["ts"] <= _DEDUPE_TTL
            }
    except (OSError, json.JSONDecodeError):
        data = {}
    data[request_id] = {"ts": now, "result": result}
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(data, sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _require_instance(
    state_root: Path, epishu_id: str
) -> tuple[Path, dict[str, Any]]:
    path = instance_file(state_root, epishu_id)
    instance = _read_instance(path)
    if instance is None:
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"epishu {epishu_id!r} is not installed",
            code="NotInstalled",
        )
    return path, instance


# ---------------------------------------------------------------------------
# WAL commit-запись (SDD §7.3): {seq, ts, op:"commit", checksum, schema}
# ---------------------------------------------------------------------------

def _wal_commit(state_root: Path, epishu_id: str) -> int:
    """Дописать commit-запись в <instance>/wal/<YYYYMMDD>.jsonl + fsync.

    seq — счётчик строк в файле (последний seq + 1); возвращает seq.
    """
    wal_dir = epishu_dir(state_root, epishu_id) / "wal"
    wal_dir.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y%m%d")
    path = wal_dir / f"{day}.jsonl"
    seq = 1
    if path.is_file():
        lines = path.read_text(encoding="utf-8").splitlines()
        seq = len([line for line in lines if line.strip()]) + 1
    ts = datetime.now(timezone.utc).isoformat()
    body = json.dumps(
        {"seq": seq, "ts": ts, "op": "commit"},
        sort_keys=True, separators=(",", ":"),
    )
    checksum = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
    record = json.dumps(
        {"seq": seq, "ts": ts, "op": "commit", "checksum": checksum, "schema": 1},
        sort_keys=True, separators=(",", ":"),
    )
    with path.open("a", encoding="utf-8") as handle:
        handle.write(record + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return seq


class LifecycleError(Exception):
    """Отказ с HTTP-подобным статусом; CLI возвращает его как exit code."""

    def __init__(self, status: int, message: str, code: str = "LifecycleError") -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


# ---------------------------------------------------------------------------
# instance.toml: чтение и запись (плоский TOML)
# ---------------------------------------------------------------------------

def _read_instance(path: Path) -> dict[str, Any] | None:
    try:
        with path.open("rb") as handle:
            payload = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return payload if isinstance(payload, dict) else None


def _toml_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, float):
        return repr(value)
    raise LifecycleError(EXIT_BAD_INVOCATION, f"unsupported toml value: {value!r}")


def _write_instance(path: Path, payload: dict[str, Any]) -> None:
    lines = [f"{key} = {_toml_value(value)}" for key, value in payload.items()]
    body = ("\n".join(lines) + "\n").encode("utf-8")
    temp = path.with_name(f".{path.name}.tmp")
    temp.write_bytes(body)
    os.replace(temp, path)


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------

def _resolve_epishu_id(explicit: str | None, zi_manifest: dict[str, Any]) -> str:
    name = explicit if explicit is not None else str(zi_manifest.get("name", ""))
    if not name:
        raise LifecycleError(
            EXIT_BAD_INVOCATION,
            "epishu id required: pass --id or set manifest.name in the zi image",
            code="InvalidId",
        )
    try:
        return safe_epishu_id(name)
    except ValueError as exc:
        raise LifecycleError(
            EXIT_BAD_INVOCATION, str(exc), code="InvalidId"
        ) from exc


def install_epishu(
    state_root: Path,
    zi: Path,
    su: Path,
    *,
    epishu_id: str | None = None,
) -> dict[str, Any]:
    """Принять образы Zi/Su, проверить digest-пины, разложить 02b-layout.

    Дубликат (instance.toml уже есть) → 409. Любой отказ верификации
    образа (в т.ч. digest mismatch) → 422.
    """
    try:
        zi_manifest, zi_digest = verify_image(zi, "zi")
    except ImageError as exc:
        raise LifecycleError(EXIT_UNPROCESSABLE, str(exc), code="BadZiImage") from exc
    try:
        su_manifest, su_digest = verify_image(su, "su")
    except ImageError as exc:
        raise LifecycleError(EXIT_UNPROCESSABLE, str(exc), code="BadSuImage") from exc

    name = _resolve_epishu_id(epishu_id, zi_manifest)
    target = epishu_dir(state_root, name)
    if instance_file(state_root, name).is_file():
        raise LifecycleError(
            EXIT_CONFLICT,
            f"epishu {name!r} already installed at {target}",
            code="Duplicate",
        )

    for directory in STANDARD_DIRS:
        (target / directory).mkdir(parents=True, exist_ok=True)
    # core#3c (02b): atoms/index/wal/state/logs/exports — 0700.
    ensure_core3c_dirs(target)

    spec = EpishuSpec(zi_ref=str(zi), su_ref=str(su), model="")
    zi_obs = ImageObservation(
        kind="zi", ref=str(zi), expected_digest=zi_digest,
        actual_digest=zi_digest, manifest=zi_manifest,
    )
    su_obs = ImageObservation(
        kind="su", ref=str(su), expected_digest=su_digest,
        actual_digest=su_digest, manifest=su_manifest,
    )
    payload = materialize_instance(name, spec, zi_obs, su_obs)
    # v0.4-поля instance.toml (SDD §4): kind, incarnation_id (UUID пары),
    # lease_ref — заготовка под bind_model/assign_endpoint (следующий шаг).
    payload["kind"] = "epishu"
    payload["incarnation_id"] = str(uuid.uuid4())
    payload["lease_ref"] = ""

    _write_instance(instance_file(state_root, name), payload)
    # Остальные STANDARD_FILES: tush.toml — заготовка инкарнации;
    # claims/settlement — пустые журналы (создаются, не заполняются).
    tush = target / "tush.toml"
    if not tush.exists():
        tush.write_text("# incarnation placeholder (massaru install)\n", encoding="utf-8")
    for name_file in ("claims.jsonl", "settlement.jsonl"):
        path = target / name_file
        if not path.exists():
            path.write_text("", encoding="utf-8")

    return {
        "epishu_id": name,
        "path": str(target),
        "state": payload[_STATE_KEY],
        "zi_digest": zi_digest,
        "su_digest": su_digest,
    }


# ---------------------------------------------------------------------------
# run / stop / wait_down
# ---------------------------------------------------------------------------

def _cgroup_root(explicit: str | None) -> Path:
    if explicit:
        return Path(explicit)
    from_env = os.environ.get(CG_ROOT_ENV)
    if from_env:
        return Path(from_env)
    return Path(DEFAULT_CG_ROOT)


def _cgroup_dir(cg_root: Path, epishu_id: str) -> Path:
    return cg_root / f"nemeq-{epishu_id}"


def _cgroup_empty(cg: Path) -> bool:
    """cgroup.procs пуст или каталога уже нет."""
    if not cg.exists():
        return True
    procs_file = cg / "cgroup.procs"
    if not procs_file.is_file():
        return True
    try:
        return not procs_file.read_text().split()
    except OSError:
        return True


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    # Зомби: сигнал принимается, но процесс уже мёртв (ждёт reap).
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text()
        state = stat_text.rsplit(")", 1)[1].split()[0]
    except (OSError, IndexError):
        return True
    return state != "Z"


def _remove_cgroup(cg: Path) -> None:
    for _ in range(10):
        if not cg.exists():
            return
        try:
            os.rmdir(cg)
            return
        except OSError:
            time.sleep(_POLL)


def wait_down(pid: int, cg: Path, timeout: float = DEFAULT_GRACE) -> bool:
    """pid мёртв И cgroup.procs пуст И каталог снят — иначе False."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _cgroup_empty(cg) and not _pid_alive(pid):
            _remove_cgroup(cg)
            return True
        time.sleep(_POLL)
    return False


def _spawn_worker(epishu_id: str) -> subprocess.Popen[bytes]:
    repo_root = Path(__file__).resolve().parents[1]
    env = dict(os.environ)
    existing = env.get("PYTHONPATH")
    env["PYTHONPATH"] = (
        f"{repo_root}{os.pathsep}{existing}" if existing else str(repo_root)
    )
    return subprocess.Popen(
        [sys.executable, "-m", "massaru.worker", epishu_id],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
    )


def run_epishu(
    state_root: Path,
    epishu_id: str,
    *,
    cgroup_root: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Запустить воркера в выделенном cgroup; state=running + pid.

    Переход v0.4: dormant|stopped|dead|failed|crashed → running;
    generation (счётчик перезапусков, SDD §5) увеличивается на 1.
    """
    if request_id:
        cached = _dedupe_lookup(state_root, request_id)
        if cached is not None:
            return cached
    path, instance = _require_instance(state_root, epishu_id)
    if instance.get(_STATE_KEY) == "running":
        raise LifecycleError(
            EXIT_CONFLICT,
            f"epishu {epishu_id!r} is already running",
            code="AlreadyRunning",
        )
    if str(instance.get(_STATE_KEY, "")) not in _RUNNABLE_STATES:
        raise LifecycleError(
            EXIT_CONFLICT,
            f"cannot run epishu {epishu_id!r} from state {instance.get(_STATE_KEY)!r}",
            code="BadStateTransition",
        )

    process = _spawn_worker(epishu_id)
    pid = process.pid

    cg = _cgroup_dir(_cgroup_root(cgroup_root), epishu_id)
    try:
        cg.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        process.kill()
        process.wait()
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"cgroup unavailable: {exc}",
            code="CgroupUnavailable",
        ) from exc

    # Перевести в cgroup сразу; воркер жив долгим циклом, гонка
    # «умер до записи» маловероятна, но проверяется.
    for _ in range(20):
        try:
            (cg / "cgroup.procs").write_text(f"{pid}\n")
            break
        except OSError:
            if process.poll() is not None:
                _remove_cgroup(cg)
                raise LifecycleError(
                    EXIT_NOT_INSTALLED,
                    f"worker {pid} exited before cgroup attach",
                    code="WorkerExited",
                )
            time.sleep(_POLL)
    else:
        process.kill()
        process.wait()
        _remove_cgroup(cg)
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"cannot attach worker {pid} to {cg}",
            code="CgroupUnavailable",
        )

    generation = instance.get(_GENERATION_KEY)
    instance[_GENERATION_KEY] = (
        int(generation) + 1 if isinstance(generation, int) else 1
    )
    instance[_STATE_KEY] = "running"
    instance[_PID_KEY] = pid
    _write_instance(path, instance)
    result = {
        "epishu_id": epishu_id,
        "state": "running",
        "pid": pid,
        "generation": instance[_GENERATION_KEY],
    }
    if request_id:
        _dedupe_store(state_root, request_id, result)
    return result


def stop_epishu(
    state_root: Path,
    epishu_id: str,
    *,
    grace: float = DEFAULT_GRACE,
    cgroup_root: str | None = None,
) -> dict[str, Any]:
    """SIGTERM + wait_down (park, без commit). Идемпотентен:
    не running → not_running, exit 0."""
    path, instance = _require_instance(state_root, epishu_id)
    if instance.get(_STATE_KEY) != "running":
        return {"epishu_id": epishu_id, "status": "not_running"}

    pid = instance.get(_PID_KEY)
    cg = _cgroup_dir(_cgroup_root(cgroup_root), epishu_id)
    if isinstance(pid, int):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    if not isinstance(pid, int) or not wait_down(pid, cg, timeout=grace):
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"wait_down timed out for epishu {epishu_id!r}",
            code="WaitDownTimeout",
        )

    instance[_STATE_KEY] = "stopped"
    instance.pop(_PID_KEY, None)
    _write_instance(path, instance)
    return {"epishu_id": epishu_id, "status": "stopped"}


# ---------------------------------------------------------------------------
# sleep / commit / export (v0.4, SDD §6, §7.3, §12)
# ---------------------------------------------------------------------------

def sleep_epishu(
    state_root: Path,
    epishu_id: str,
    *,
    grace: float = DEFAULT_GRACE,
    cgroup_root: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Сон = commit + остановка (не SIGSTOP): state=sleeping, cgroup пуст.

    Требует state=running; иначе 409 BadStateTransition (wake — отдельный
    шаг, перепроверяет qatum/lease/revoked).
    """
    if request_id:
        cached = _dedupe_lookup(state_root, request_id)
        if cached is not None:
            return cached
    path, instance = _require_instance(state_root, epishu_id)
    if instance.get(_STATE_KEY) != "running":
        raise LifecycleError(
            EXIT_CONFLICT,
            f"epishu {epishu_id!r} is not running; sleep requires running",
            code="BadStateTransition",
        )

    seq = _wal_commit(state_root, epishu_id)

    pid = instance.get(_PID_KEY)
    cg = _cgroup_dir(_cgroup_root(cgroup_root), epishu_id)
    if isinstance(pid, int):
        try:
            os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass

    if not isinstance(pid, int) or not wait_down(pid, cg, timeout=grace):
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"wait_down timed out for epishu {epishu_id!r}",
            code="WaitDownTimeout",
        )

    instance[_STATE_KEY] = "sleeping"
    instance.pop(_PID_KEY, None)
    _write_instance(path, instance)
    result = {
        "epishu_id": epishu_id,
        "status": "sleeping",
        "state": "sleeping",
        "commit_seq": seq,
    }
    if request_id:
        _dedupe_store(state_root, request_id, result)
    return result


def commit_epishu(
    state_root: Path,
    epishu_id: str,
    *,
    request_id: str | None = None,
) -> dict[str, Any]:
    """Явная commit-запись в WAL ({seq, ts, op:"commit"} + fsync).

    Состояние не меняет; идемпотентна по request_id (TTL-store).
    """
    _require_instance(state_root, epishu_id)
    if request_id:
        cached = _dedupe_lookup(state_root, request_id)
        if cached is not None:
            return cached
    seq = _wal_commit(state_root, epishu_id)
    result = {"epishu_id": epishu_id, "status": "committed", "commit_seq": seq}
    if request_id:
        _dedupe_store(state_root, request_id, result)
    return result


def export_epishu(state_root: Path, epishu_id: str) -> dict[str, Any]:
    """Упаковать инстанс в tar.gz под <state-root>/exports/.

    Возвращает путь, размер и digest артефакта.
    """
    base = epishu_dir(state_root, epishu_id)
    if not instance_file(state_root, epishu_id).is_file():
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"epishu {epishu_id!r} is not installed",
            code="NotInstalled",
        )
    exports = state_root / "exports"
    exports.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    target = exports / f"{epishu_id}-{stamp}.tar.gz"
    with tarfile.open(target, "w:gz") as archive:
        archive.add(base, arcname=epishu_id)
    raw = target.read_bytes()
    digest = "sha256:" + hashlib.sha256(raw).hexdigest()
    return {
        "epishu_id": epishu_id,
        "status": "exported",
        "path": str(target),
        "bytes": len(raw),
        "digest": digest,
    }


# ---------------------------------------------------------------------------
# core#3c (02b): WAL replay, claims, settlement, traces
# ---------------------------------------------------------------------------

_WAL_SCHEMA = 1
_SECRET_KEY_RE = re.compile(
    r"(secret|token|password|passwd|credential|api_?key)", re.IGNORECASE
)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    """Прочитать jsonl-журнал; пустые строки и мусор пропускаются."""
    records: list[dict[str, Any]] = []
    if not path.is_file():
        return records
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(record, dict):
            records.append(record)
    return records


def _append_jsonl_fsync(path: Path, record: dict[str, Any]) -> None:
    """Append-only запись + fsync (персистентность до эффекта, SDD §7.3)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(record, sort_keys=True, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _redact(value: Any) -> Any:
    """Вырезать секреты: ключевые имена (token/secret/...) → [redacted]."""
    if isinstance(value, dict):
        return {
            key: "[redacted]" if _SECRET_KEY_RE.search(key) else _redact(item)
            for key, item in value.items()
        }
    if isinstance(value, list):
        return [_redact(item) for item in value]
    return value


def wal_replay(state_root: Path, epishu_id: str) -> list[dict[str, Any]]:
    """Восстановить журнал commit-записей после краха (kill -9): прочитать
    все WAL-файлы инстанса по порядку, сверить checksum и schema.

    fsync происходит до эффекта (commit_epishu → _wal_commit), поэтому
    всё заfsync-ившее переживает kill; replay возвращает ровно этот набор.
    Битая запись → 422 (WalCorrupt).
    """
    _require_instance(state_root, epishu_id)
    wal = epishu_dir(state_root, epishu_id) / "wal"
    records: list[dict[str, Any]] = []
    if not wal.is_dir():
        return records
    for path in sorted(wal.glob("*.jsonl")):
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), 1
        ):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError as exc:
                raise LifecycleError(
                    EXIT_UNPROCESSABLE,
                    f"{path.name}:{lineno}: bad json",
                    code="WalCorrupt",
                ) from exc
            if (
                not isinstance(record, dict)
                or record.get("schema") != _WAL_SCHEMA
                or record.get("op") != "commit"
            ):
                raise LifecycleError(
                    EXIT_UNPROCESSABLE,
                    f"{path.name}:{lineno}: schema mismatch",
                    code="WalCorrupt",
                )
            body = json.dumps(
                {"seq": record.get("seq"), "ts": record.get("ts"),
                 "op": record.get("op")},
                sort_keys=True, separators=(",", ":"),
            )
            checksum = "sha256:" + hashlib.sha256(body.encode("utf-8")).hexdigest()
            if checksum != record.get("checksum"):
                raise LifecycleError(
                    EXIT_UNPROCESSABLE,
                    f"{path.name}:{lineno}: checksum mismatch",
                    code="WalCorrupt",
                )
            records.append(record)
    return records


def claim(
    state_root: Path,
    epishu_id: str,
    key: str,
    owner: str,
    *,
    ttl: float = 3600.0,
) -> dict[str, Any]:
    """Занять claim в claims.jsonl: {key, owner, ts, ttl} + fsync.

    Активный дубль (тот же key в пределах ttl) → 409 ClaimConflict.
    Просроченный claim не блокирует.
    """
    _require_instance(state_root, epishu_id)
    path = epishu_dir(state_root, epishu_id) / "claims.jsonl"
    now = time.time()
    for record in _read_jsonl(path):
        if record.get("key") != key:
            continue
        try:
            held = now - float(record["ts"]) <= float(record["ttl"])
        except (KeyError, TypeError, ValueError):
            continue
        if held:
            raise LifecycleError(
                EXIT_CONFLICT,
                f"claim {key!r} held by {record.get('owner')!r}",
                code="ClaimConflict",
            )
    record = {"key": key, "owner": owner, "ts": now, "ttl": ttl}
    _append_jsonl_fsync(path, record)
    return record


def settle(
    state_root: Path,
    epishu_id: str,
    effect_id: str,
    *,
    status: str,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Запись расчёта по effect_id в settlement.jsonl + fsync.

    detail проходит через _redact — секреты в журнал не попадают.
    """
    _require_instance(state_root, epishu_id)
    record = {
        "effect_id": safe_epishu_id(effect_id),
        "ts": time.time(),
        "status": status,
        "detail": _redact(detail or {}),
    }
    _append_jsonl_fsync(
        epishu_dir(state_root, epishu_id) / "settlement.jsonl", record
    )
    return record


def trace(
    state_root: Path,
    epishu_id: str,
    effect_id: str,
    event: str,
    *,
    fields: dict[str, Any] | None = None,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    """Трасс effect_id: traces/<effect_id>.json + fsync.

    Секреты режутся дважды: по именам ключей (_redact) и явным списком
    значений (подстрока заменяется в строковых полях payload).
    """
    _require_instance(state_root, epishu_id)
    payload: dict[str, Any] = {
        "effect_id": safe_epishu_id(effect_id),
        "ts": time.time(),
        "event": event,
        "fields": _redact(fields or {}),
    }
    for secret in secrets or []:
        payload = json.loads(
            json.dumps(payload, sort_keys=True).replace(secret, "[redacted]")
        )
    path = (
        epishu_dir(state_root, epishu_id) / "traces"
        / f"{safe_epishu_id(effect_id)}.json"
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as handle:
        handle.write(json.dumps(payload, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())
    return payload


def upgrade_layout(state_root: Path, epishu_id: str) -> dict[str, Any]:
    """Upgrade старой установки под 02b/core3c: создать отсутствующие
    директории (0700), выровнять режимы,ensure claims/settlement-файлы.
    Идемпотентна: повторный прогон ничего не создаёт."""
    _require_instance(state_root, epishu_id)
    base = epishu_dir(state_root, epishu_id)
    created = ensure_core3c_dirs(base)
    files: list[str] = []
    for name in ("claims.jsonl", "settlement.jsonl"):
        path = base / name
        if not path.exists():
            path.write_text("", encoding="utf-8")
            files.append(name)
    return {
        "epishu_id": epishu_id,
        "status": "upgraded",
        "dirs_created": created,
        "files_created": files,
    }
