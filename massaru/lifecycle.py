"""Жизненный цикл epishu в CLI massaru (nemeq-core#105).

Три команды, три эффекта:

* ``install zi su`` — проверить digest-пины образов (``images.verify_image``),
  разложить 02b-раскладку ``<state-root>/epishu/<id>`` и записать
  ``instance.toml`` (state=dormant). Дубликат → 409, digest mismatch → 422.
* ``run <id>`` — запустить воркера (``massaru.worker``), перевести его в
  выделенный cgroup v2, state=running + pid.
* ``stop <id>`` — SIGTERM, затем ``wait_down``: pid мёртв **И** cgroup.procs
  пуст **И** cgroup-каталог снят. Только тогда state=stopped.

Формат артефакта Zi/Su (v1, ``massaru/images.py``): каталог с
``manifest.json`` = {kind, name, version, digest} + контент; digest
покрывает все регулярные файлы кроме manifest.json. Pin — ``manifest.digest``;
``verify_image`` сверяет вычисленный digest с пином (после подмены байта
расхождение обязательно).

Cgroup: корень = ``--cgroup-root`` > ``NEMEQ_CG_ROOT`` >
``/sys/fs/cgroup/nemeq-epishu``; каталог инстанса = ``<root>/nemeq-<id>``.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path
from typing import Any

from .api_types import EpishuSpec
from .images import ImageError, verify_image
from .layout import (
    STANDARD_DIRS,
    STANDARD_FILES,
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
) -> dict[str, Any]:
    """Запустить воркера в выделенном cgroup; state=running + pid."""
    path = instance_file(state_root, epishu_id)
    instance = _read_instance(path)
    if instance is None:
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"epishu {epishu_id!r} is not installed",
            code="NotInstalled",
        )
    if instance.get(_STATE_KEY) == "running":
        raise LifecycleError(
            EXIT_CONFLICT,
            f"epishu {epishu_id!r} is already running",
            code="AlreadyRunning",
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

    instance[_STATE_KEY] = "running"
    instance[_PID_KEY] = pid
    _write_instance(path, instance)
    return {"epishu_id": epishu_id, "state": "running", "pid": pid}


def stop_epishu(
    state_root: Path,
    epishu_id: str,
    *,
    grace: float = DEFAULT_GRACE,
    cgroup_root: str | None = None,
) -> dict[str, Any]:
    """SIGTERM + wait_down. Идемпотентен: не запущен → not_running, exit 0."""
    path = instance_file(state_root, epishu_id)
    instance = _read_instance(path)
    if instance is None:
        raise LifecycleError(
            EXIT_NOT_INSTALLED,
            f"epishu {epishu_id!r} is not installed",
            code="NotInstalled",
        )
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
