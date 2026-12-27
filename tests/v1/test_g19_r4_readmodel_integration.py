"""G19-R4 (#372) интеграция: read-доступ apiserver к живой WAL-БД Hisabu + BFF-токен CLI.

Рефлексия 27.12 (oktavia): блокеры — NEMEQ_HISABU_DB не задан; apiserver (nemeq-run)
не читает hisabu.sqlite (0600 nemeq-idu); NEMEQ_BFF_TOKENS не задан в установке.
Здесь проверяется механизм: групповой режим файла/сайдкаров Hisabu (0640 + группа),
read-only чтение WAL без изменения файлов; nqctl шлёт Bearer при NEMEQ_BFF_TOKEN.
"""
from __future__ import annotations

import grp
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path

import pytest

from apiserver.readmodel import read_hisabu_usage
from nqctl import client as nqctl_client


def _sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_hisabu_file_mode_and_group_env(tmp_path, monkeypatch):
    from hisabu.store import Hisabu

    gname = grp.getgrgid(os.getgid()).gr_name
    monkeypatch.setenv("NEMEQ_HISABU_DB_MODE", "0640")
    monkeypatch.setenv("NEMEQ_HISABU_DB_GROUP", gname)
    db = tmp_path / "hisabu.sqlite"
    h = Hisabu(db)
    try:
        st = db.stat()
        assert (st.st_mode & 0o777) == 0o640
        assert st.st_gid == os.getgid()
        for suffix in ("-wal", "-shm"):
            side = tmp_path / ("hisabu.sqlite" + suffix)
            if side.exists():
                assert (side.stat().st_mode & 0o777) == 0o640
                assert side.stat().st_gid == os.getgid()
    finally:
        h.close()


def test_hisabu_default_remains_0600(tmp_path, monkeypatch):
    from hisabu.store import Hisabu

    monkeypatch.delenv("NEMEQ_HISABU_DB_MODE", raising=False)
    monkeypatch.delenv("NEMEQ_HISABU_DB_GROUP", raising=False)
    db = tmp_path / "hisabu.sqlite"
    h = Hisabu(db)
    try:
        assert (db.stat().st_mode & 0o777) == 0o600
    finally:
        h.close()


def _make_wal_db(path):
    """WAL-БД Hisabu-схемы; НЕ закрываем соединение — -wal/-shm живые."""
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE ledger(
        ts REAL, scope_chain TEXT, tokens_prompt INTEGER, tokens_completion INTEGER,
        tokens_reasoning INTEGER, tokens_cached INTEGER, total_tokens INTEGER,
        requests INTEGER, cost REAL, currency TEXT)""")
    conn.execute("""CREATE TABLE reservations(
        scope_chain TEXT, state TEXT, estimated_tokens INTEGER, expires_at REAL)""")
    conn.execute("""INSERT INTO ledger VALUES(1000.0, 'installation/nemeq/subsystem/idu', 20, 22, 0, 0, 42, 1, 0.5, 'RUB')""")
    conn.commit()
    conn.execute("""INSERT INTO ledger VALUES(1001.0, 'installation/nemeq/subsystem/idu', 50, 50, 0, 0, 100, 1, 0.5, 'RUB')""")
    conn.commit()
    return conn


def test_readmodel_reads_live_wal_without_changes(tmp_path):
    db = tmp_path / "hisabu.sqlite"
    conn = _make_wal_db(db)
    try:
        wal = tmp_path / "hisabu.sqlite-wal"
        before = (db, _sha(db), _sha(wal))
        res = read_hisabu_usage(db, since=0.0, until=10_000.0)
        assert res["available"] is True and res["source"] == "hisabu"
        assert res["totals"]["total_tokens"] == 142
        assert res["totals"]["requests"] == 2
        # данные БД и WAL read-only чтением не меняются (shm — эфемерный индекс;
        # при отсутствии права записи у читателя не меняется и он — тест ниже)
        assert _sha(db) == before[1] and _sha(wal) == before[2]
    finally:
        conn.close()


@pytest.mark.skipif(os.geteuid() != 0, reason="нужен root для смены uid читателя")
def test_readmodel_group_read_only_from_other_uid(tmp_path):
    """Читатель другого uid с правом только на чтение (0640, группа) читает
    живую WAL-БД через mode=ro, включая свежие строки WAL, и ничего не меняет."""
    import shutil
    import subprocess
    import tempfile
    db_dir = Path(tempfile.mkdtemp(prefix="g19r4_db_", dir="/tmp"))
    db = db_dir / "hisabu.sqlite"
    conn = _make_wal_db(db)
    try:
        os.chmod(db_dir, 0o755)
        # /root и tmp_path pytest (0700) недоступны непривилегированному uid:
        # копируем apiserver (readmodel + rbac) в world-readable /tmp и даём в sys.path.
        pkg_root = Path(tempfile.mkdtemp(prefix="g19r4_pkg_", dir="/tmp"))
        os.chmod(pkg_root, 0o755)
        pkg = pkg_root / "apiserver"
        pkg.mkdir()
        repo = Path(__file__).resolve().parents[2]
        for name in ("__init__.py", "readmodel.py", "rbac.py"):
            shutil.copy2(repo / "apiserver" / name, pkg / name)
        os.chmod(pkg, 0o755)
        for f in pkg.iterdir():
            os.chmod(f, 0o644)
        for f in (db, db_dir / "hisabu.sqlite-wal", db_dir / "hisabu.sqlite-shm"):
            # владелец root, группа читателя 65534, режим 0640 → читатель только r--
            os.chown(f, 0, 65534)
            os.chmod(f, 0o640)
        before = {f.name: (_sha(f), f.stat().st_size, f.stat().st_mtime_ns)
                  for f in (db, db_dir / "hisabu.sqlite-wal", db_dir / "hisabu.sqlite-shm")}
        code = (
            "import json, sys; sys.path.insert(0, %r); "
            "from apiserver.readmodel import read_hisabu_usage; "
            "r = read_hisabu_usage(%r, since=0.0, until=10000.0); "
            "print(json.dumps({'available': r['available'], 'total': r['totals']['total_tokens']}))"
        ) % (str(pkg_root), str(db))
        r = subprocess.run(["setpriv", "--reuid=65534", "--regid=65534", "--clear-groups",
                            sys.executable, "-c", code], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-300:]
        out = json.loads(r.stdout.strip().splitlines()[-1])
        assert out == {"available": True, "total": 142}
        after = {f.name: (_sha(f), f.stat().st_size, f.stat().st_mtime_ns)
                 for f in (db, db_dir / "hisabu.sqlite-wal", db_dir / "hisabu.sqlite-shm")}
        assert before == after  # читатель без права записи: ни один файл не изменён
    finally:
        conn.close()
        shutil.rmtree(pkg_root, ignore_errors=True)
        shutil.rmtree(db_dir, ignore_errors=True)


def test_nqctl_client_sends_bearer_from_env_and_file(tmp_path, monkeypatch):
    seen = []

    class _Resp:
        def __init__(self, body):
            self._body = body

        def read(self):
            return self._body

    def fake_urlopen(req, timeout=0):
        seen.append({k.lower(): v for k, v in req.header_items()})
        return _Resp(b'{"ok": true}')

    monkeypatch.setattr(nqctl_client.urllib.request, "urlopen", fake_urlopen)
    monkeypatch.delenv("NEMEQ_BFF_TOKEN", raising=False)
    monkeypatch.delenv("NEMEQ_BFF_TOKEN_FILE", raising=False)
    nqctl_client._do_request("http://127.0.0.1:4096/x", "GET", None, "root", 5.0)
    assert "authorization" not in seen[-1]

    monkeypatch.setenv("NEMEQ_BFF_TOKEN", "tok-env")
    nqctl_client._do_request("http://127.0.0.1:4096/x", "GET", None, "root", 5.0)
    assert seen[-1]["authorization"] == "Bearer tok-env"

    monkeypatch.delenv("NEMEQ_BFF_TOKEN", raising=False)
    f = tmp_path / "bff.env"
    f.write_text("NEMEQ_BFF_TOKEN_ADMIN=tok-file\nNEMEQ_BFF_TOKEN_USER=u\n", encoding="utf-8")
    monkeypatch.setenv("NEMEQ_BFF_TOKEN_FILE", str(f))
    nqctl_client._do_request("http://127.0.0.1:4096/x", "GET", None, "root", 5.0)
    assert seen[-1]["authorization"] == "Bearer tok-file"
    monkeypatch.setenv("NEMEQ_BFF_TOKEN_KEY", "NEMEQ_BFF_TOKEN_USER")
    nqctl_client._do_request("http://127.0.0.1:4096/x", "GET", None, "user", 5.0)
    assert seen[-1]["authorization"] == "Bearer u"


@pytest.mark.skipif(os.geteuid() != 0, reason="нужен root для смены uid писателя/читателя")
def test_real_sidecar_creation_gets_target_group(tmp_path):
    """Б1 приёмки (Веда): SQLite создаёт -wal/-shm лениво с primary gid писателя.

    Писатель (uid 65534, primary gid 65534, supplementary группа target=root gid 0)
    создаёт Hisabu-БД с file_mode=0640, file_group=root. После _init_schema
    sidecars должны получить группу root (gid 0) и режим 0640, а читатель с
    uid 65533/gid 65533 + supplementary root открывает живую WAL-БД mode=ro.
    """
    import shutil
    import subprocess
    import tempfile
    root_dir = Path(tempfile.mkdtemp(prefix="g19r4_side_", dir="/tmp"))
    os.chown(root_dir, 0, 0)
    os.chmod(root_dir, 0o775)  # writer (supplementary root gid 0) создаёт файл с gid=65534
    pkg_root = Path(tempfile.mkdtemp(prefix="g19r4_pkg2_", dir="/tmp"))
    os.chmod(pkg_root, 0o755)
    repo = Path(__file__).resolve().parents[2]
    shutil.copytree(repo / "hisabu", pkg_root / "hisabu",
                    ignore=shutil.ignore_patterns("__pycache__"))
    apkg = pkg_root / "apiserver"
    apkg.mkdir()
    for name in ("__init__.py", "readmodel.py", "rbac.py"):
        shutil.copy2(repo / "apiserver" / name, apkg / name)
    for p in pkg_root.rglob("*"):
        os.chmod(p, 0o755 if p.is_dir() else 0o644)
    db = root_dir / "hisabu.sqlite"
    writer_code = (
        "import sys; sys.path.insert(0, %r); "
        "from hisabu.store import Hisabu; "
        "h = Hisabu(%r, file_mode=0o640, file_group='root'); "
        "print('ready', flush=True); sys.stdin.readline(); h.close()"
    ) % (str(pkg_root), str(db))
    w = subprocess.Popen(["setpriv", "--reuid=65534", "--regid=65534", "--groups=0",
                          sys.executable, "-c", writer_code], stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        ready = w.stdout.readline().strip() if w.stdout else ""
        assert ready == "ready", (ready, w.stderr.read()[-500:] if w.stderr else "")
        wal = root_dir / "hisabu.sqlite-wal"
        shm = root_dir / "hisabu.sqlite-shm"
        assert wal.exists() and shm.exists(), "sidecars не созданы (WAL)"
        for f in (db, wal, shm):
            st = f.stat()
            assert st.st_gid == 0, f"{f.name}: gid {st.st_gid} != 0 (target root)"
            assert (st.st_mode & 0o777) == 0o640, f"{f.name}: mode {oct(st.st_mode & 0o777)}"
        before = {f.name: (_sha(f), f.stat().st_size) for f in (db, wal, shm)}
        reader_code = (
            "import json, sys; sys.path.insert(0, %r); "
            "from apiserver.readmodel import read_hisabu_usage; "
            "r = read_hisabu_usage(%r, since=0.0, until=10**9); "
            "print(json.dumps({'available': r['available']}))"
        ) % (str(pkg_root), str(db))
        r = subprocess.run(["setpriv", "--reuid=65533", "--regid=65533", "--groups=0",
                            sys.executable, "-c", reader_code], capture_output=True, text=True)
        assert r.returncode == 0, r.stderr[-500:]
        assert json.loads(r.stdout.strip().splitlines()[-1]) == {"available": True}
        after = {f.name: (_sha(f), f.stat().st_size) for f in (db, wal, shm)}
        assert before == after
    finally:
        try:
            if w.stdin:
                w.stdin.write("\n"); w.stdin.flush()
            w.wait(timeout=10)
        except Exception:
            w.kill()
        shutil.rmtree(pkg_root, ignore_errors=True)
        shutil.rmtree(root_dir, ignore_errors=True)
