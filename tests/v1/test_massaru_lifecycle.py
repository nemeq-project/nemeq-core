"""Тесты жизненного цикла massaru install/run/stop (nemeq-core#105).

Контракт: install→list→run→stop; kill -9→wait_down; 409 duplicate;
422 digest mismatch; wait_down требует «pid мёртв И cgroup пуст».

run/stop идут через CLI-подпроцесс (как на стенде) и через реальную
иерархию cgroup v2 (выделенный корень на тест); при отсутствии доступа
к /sys/fs/cgroup — skip, не тихий pass.
"""

from __future__ import annotations

import glob
import json
import os
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from massaru.cli import main as massaru_main
from massaru.images import image_digest
from massaru.lifecycle import wait_down

PYTHON = sys.executable
REPO = Path(__file__).resolve().parents[2]
CG_FSA = Path("/sys/fs/cgroup")


# ---------------------------------------------------------------------------
# Утилиты
# ---------------------------------------------------------------------------


def make_image(root: Path, name: str, kind: str, *, tamper: bool = False) -> Path:
    """Собрать образ Zi/Su (manifest.json + контент). tamper=True —
    подменить байт после подсчёта digest (расхождение с пином)."""
    image = root / name
    image.mkdir(parents=True)
    (image / "data.txt").write_text("payload\n", encoding="utf-8")
    digest = image_digest(image)
    manifest = {"kind": kind, "name": name, "version": "1.0", "digest": digest}
    (image / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    if tamper:
        (image / "data.txt").write_text("TAMPERED\n", encoding="utf-8")
    return image


def run_massaru(
    *args: str, state_root: Path
) -> subprocess.CompletedProcess[str]:
    cmd = [PYTHON, "-m", "massaru", "--state-root", str(state_root), *args]
    return subprocess.run(
        cmd, capture_output=True, text=True, cwd=REPO, timeout=60,
    )


def call_main(*args: str, state_root: Path) -> int:
    """In-process вызов CLI; возвращает статус (соглашение репо:
    тесты утверждают code == 409/422, а не exit-код процесса)."""
    return massaru_main(["--state-root", str(state_root), *args])


@pytest.fixture
def cg_root():
    """Выделенный корень внутри реальной иерархии cgroup v2."""
    root = CG_FSA / ("nemeq-test-" + uuid.uuid4().hex[:8])
    try:
        root.mkdir()
    except OSError as exc:
        pytest.skip(f"cgroup fs unavailable: {exc}")
    yield root
    for child in root.iterdir():
        try:
            child.rmdir()
        except OSError:
            pass
    try:
        root.rmdir()
    except OSError:
        pass


def install(state_root: Path, zi: Path, su: Path, *, epishu_id: str = "alpha"):
    return run_massaru(
        "install", "--id", epishu_id, str(zi), str(su), state_root=state_root
    )


def listed(state_root: Path) -> list[dict]:
    result = run_massaru("list", state_root=state_root)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["epishu"]


# ---------------------------------------------------------------------------
# install
# ---------------------------------------------------------------------------


def test_install_lays_out_and_lists(tmp_path):
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"

    result = install(state, zi, su)
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout)
    assert payload["epishu_id"] == "alpha"
    assert payload["state"] == "dormant"
    assert payload["zi_digest"].startswith("sha256:")

    entries = listed(state)
    assert [item["epishu_id"] for item in entries] == ["alpha"]
    assert entries[0]["state"] == "dormant"

    inspected = run_massaru("inspect", "alpha", state_root=state)
    assert inspected.returncode == 0, inspected.stderr
    instance = json.loads(inspected.stdout)["instance"]
    assert instance["zi_digest"] == payload["zi_digest"]
    assert instance["su_digest"] == payload["su_digest"]

    # 02b-раскладка: каталоги инстанса созданы
    epishu = state / "epishu" / "alpha"
    assert (epishu / "instance.toml").is_file()
    assert (epishu / "tush.toml").is_file()
    assert (epishu / "claims.jsonl").is_file()
    assert (epishu / "settlement.jsonl").is_file()
    for directory in ("zikru-zi", "zikru-su", "wal", "atoms"):
        assert (epishu / directory).is_dir(), directory


def test_install_duplicate_conflict(tmp_path):
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"

    assert install(state, zi, su).returncode == 0
    # статус 409 — возвращаемое значение main() (exit-код процесса
    # усечён по mod 256; соглашение репо — утверждать статус)
    assert (
        call_main("install", "--id", "alpha", str(zi), str(su), state_root=state)
        == 409
    )
    assert [item["epishu_id"] for item in listed(state)] == ["alpha"]


def test_install_digest_mismatch_unprocessable(tmp_path):
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi", tamper=True)
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"

    result = call_main(
        "install", "--id", "alpha", str(zi), str(su), state_root=state
    )
    assert result == 422
    # отказ — без записи в list
    assert listed(state) == []


# ---------------------------------------------------------------------------
# run / stop / wait_down (реальная cgroup v2)
# ---------------------------------------------------------------------------


def test_run_requires_install(tmp_path, cg_root):
    state = tmp_path / "state"
    result = run_massaru(
        "run", "ghost", "--cgroup-root", str(cg_root), state_root=state
    )
    assert result.returncode == 1, result.stdout + result.stderr
    assert json.loads(result.stdout)["code"] == "NotInstalled"


def test_run_stop_lifecycle(tmp_path, cg_root):
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    started = run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert started.returncode == 0, started.stdout + started.stderr
    running = json.loads(started.stdout)
    assert running["state"] == "running"
    pid = running["pid"]
    assert (cg_root / f"nemeq-alpha").is_dir()
    assert str(pid) in (cg_root / "nemeq-alpha" / "cgroup.procs").read_text()

    entries = listed(state)
    assert entries[0]["state"] == "running"

    stopped = run_massaru(
        "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert json.loads(stopped.stdout)["status"] == "stopped"
    assert listed(state)[0]["state"] == "stopped"

    # идемпотентность: повторный stop — not_running, exit 0
    again = run_massaru(
        "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["status"] == "not_running"


def test_run_twice_conflict(tmp_path, cg_root):
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    assert run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
    ).returncode == 0
    assert (
        call_main(
            "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
        )
        == 409
    )

    stop = run_massaru(
        "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert stop.returncode == 0


def test_kill9_wait_down(tmp_path, cg_root):
    """kill -9 воркера → wait_down: pid мёртв, cgroup пуст → stopped."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    started = run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert started.returncode == 0, started.stdout + started.stderr
    pid = json.loads(started.stdout)["pid"]

    os.kill(pid, signal.SIGKILL)
    # воркер — дитина CLI-процесса; после его выхода сирота репапится к init
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)

    stopped = run_massaru(
        "stop", "alpha", "--grace", "5",
        "--cgroup-root", str(cg_root), state_root=state,
    )
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert json.loads(stopped.stdout)["status"] == "stopped"
    assert listed(state)[0]["state"] == "stopped"


def test_wait_down_guard_pid_dead_but_cgroup_not_empty(tmp_path):
    """Мутант-ловушка: pid мёртв, но cgroup.procs не пуст → не wait_down.

    Псевдо-cgroup (обычный каталог) с записанным pid мёртвого процесса:
    guard «pid мёртв И cgroup пуст» обязан вернуть False.
    """
    victim = subprocess.Popen(["true"])
    victim.wait()  # мёртв и репнут
    cg = tmp_path / "cg"
    cg.mkdir()
    (cg / "cgroup.procs").write_text(f"{victim.pid}\n", encoding="utf-8")

    assert wait_down(victim.pid, cg, timeout=0.3) is False


# ---------------------------------------------------------------------------
# sleep / commit / export (v0.4, #109)
# ---------------------------------------------------------------------------


def wal_lines(state_root: Path, epishu_id: str) -> list[dict]:
    pattern = str(state_root / "epishu" / epishu_id / "wal" / "*.jsonl")
    lines: list[dict] = []
    for path in sorted(glob.glob(pattern)):
        for line in Path(path).read_text(encoding="utf-8").splitlines():
            if line.strip():
                lines.append(json.loads(line))
    return lines


def test_sleep_commit_stop_chain(tmp_path, cg_root):
    """Критерий #109: run→sleep→stop→commit→export.

    sleep = commit + остановка: state=sleeping, cgroup пуст, WAL-запись
    есть. stop после sleep — идемпотентный not_running. commit добавляет
    ещё одну запись. export пакует инстанс.
    """
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    started = run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert started.returncode == 0, started.stdout + started.stderr

    slept = run_massaru(
        "sleep", "alpha", "--cgroup-root", str(cg_root),
        "--request-id", "sleep-1", state_root=state,
    )
    assert slept.returncode == 0, slept.stdout + slept.stderr
    slept_payload = json.loads(slept.stdout)
    assert slept_payload["status"] == "sleeping"
    assert slept_payload["commit_seq"] == 1

    # сон = остановка: cgroup-каталог снят (cgroup.procs пуст)
    assert not (cg_root / "nemeq-alpha").exists()
    assert listed(state)[0]["state"] == "sleeping"
    records = wal_lines(state, "alpha")
    assert len(records) == 1
    assert records[0]["op"] == "commit"
    assert records[0]["checksum"].startswith("sha256:")

    # stop после sleep — идемпотентный not_running
    stopped = run_massaru(
        "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr
    assert json.loads(stopped.stdout)["status"] == "not_running"

    # явный commit — вторая запись, seq=2
    committed = run_massaru(
        "commit", "alpha", "--request-id", "commit-1", state_root=state
    )
    assert committed.returncode == 0, committed.stdout + committed.stderr
    assert json.loads(committed.stdout)["commit_seq"] == 2
    records = wal_lines(state, "alpha")
    assert [record["seq"] for record in records] == [1, 2]

    # export: артефакт под <state-root>/exports/
    exported = run_massaru("export", "alpha", state_root=state)
    assert exported.returncode == 0, exported.stdout + exported.stderr
    payload = json.loads(exported.stdout)
    assert payload["status"] == "exported"
    artifact = Path(payload["path"])
    assert artifact.is_file() and artifact.stat().st_size > 0
    assert payload["digest"].startswith("sha256:")


def test_sleep_requires_running(tmp_path):
    """sleep из dormant → 409 BadStateTransition (wake — отдельный шаг)."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    assert call_main("sleep", "alpha", state_root=state) == 409
    assert listed(state)[0]["state"] == "dormant"


def test_commit_idempotent_request_id(tmp_path):
    """Повторный commit с тем же request-id — без новой WAL-записи."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    first = run_massaru(
        "commit", "alpha", "--request-id", "c-1", state_root=state
    )
    assert first.returncode == 0, first.stdout + first.stderr
    assert json.loads(first.stdout)["commit_seq"] == 1

    again = run_massaru(
        "commit", "alpha", "--request-id", "c-1", state_root=state
    )
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["commit_seq"] == 1  # кеш, не seq=2
    assert len(wal_lines(state, "alpha")) == 1

    other = run_massaru(
        "commit", "alpha", "--request-id", "c-2", state_root=state
    )
    assert other.returncode == 0, other.stdout + other.stderr
    assert json.loads(other.stdout)["commit_seq"] == 2
    assert len(wal_lines(state, "alpha")) == 2


def test_run_idempotent_request_id(tmp_path, cg_root):
    """Повторный run с тем же request-id — кеш, второй воркер не стартует."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    first = run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root),
        "--request-id", "r-1", state_root=state,
    )
    assert first.returncode == 0, first.stdout + first.stderr
    pid = json.loads(first.stdout)["pid"]

    again = run_massaru(
        "run", "alpha", "--cgroup-root", str(cg_root),
        "--request-id", "r-1", state_root=state,
    )
    assert again.returncode == 0, again.stdout + again.stderr
    assert json.loads(again.stdout)["pid"] == pid

    stopped = run_massaru(
        "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
    )
    assert stopped.returncode == 0, stopped.stdout + stopped.stderr


def test_generation_increments_on_run(tmp_path, cg_root):
    """generation (счётчик перезапусков, SDD §5): run → +1 каждый раз."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    def generation() -> int:
        inspected = run_massaru("inspect", "alpha", state_root=state)
        assert inspected.returncode == 0
        return json.loads(inspected.stdout)["instance"]["generation"]

    assert generation() == 0
    for expected in (1, 2):
        started = run_massaru(
            "run", "alpha", "--cgroup-root", str(cg_root), state_root=state
        )
        assert started.returncode == 0, started.stdout + started.stderr
        assert json.loads(started.stdout)["generation"] == expected
        assert generation() == expected
        stopped = run_massaru(
            "stop", "alpha", "--cgroup-root", str(cg_root), state_root=state
        )
        assert stopped.returncode == 0, stopped.stdout + stopped.stderr


def test_install_writes_v04_fields(tmp_path):
    """instance.toml содержит kind/incarnation_id (SDD §4)."""
    images = tmp_path / "images"
    zi = make_image(images, "alpha-zi", "zi")
    su = make_image(images, "alpha-su", "su")
    state = tmp_path / "state"
    assert install(state, zi, su).returncode == 0

    inspected = run_massaru("inspect", "alpha", state_root=state)
    instance = json.loads(inspected.stdout)["instance"]
    assert instance["kind"] == "epishu"
    assert len(instance["incarnation_id"]) == 36  # UUID

    entries = listed(state)
    assert entries[0]["kind"] == "epishu"
    assert entries[0]["incarnation_id"] == instance["incarnation_id"]
