"""Тесты core#3c (02b): layout 0700, WAL replay после kill -9, claims
(owner/ts/ttl, дубль → 409), settlement/traces по effect_id без секретов,
upgrade старых установок.

Мутанты (mutation_run.py M25-M28): no fsync в jsonl-append, no claim
check, no trace write, replay без сверки checksum — каждый должен падать
на конкретном тесте ниже.
"""

from __future__ import annotations

import os
import stat
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

from massaru.lifecycle import (
    LifecycleError,
    claim,
    commit_epishu,
    install_epishu,
    settle,
    trace,
    upgrade_layout,
    wal_replay,
)
from massaru.layout import CORE3C_DIRS

REPO = Path(__file__).resolve().parents[2]
PYTHON = sys.executable


def make_image(root: Path, name: str, kind: str) -> Path:
    import json

    from massaru.images import image_digest

    image = root / name
    image.mkdir(parents=True)
    (image / "data.txt").write_text("payload\n", encoding="utf-8")
    digest = image_digest(image)
    manifest = {"kind": kind, "name": name, "version": "1.0", "digest": digest}
    (image / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return image


@pytest.fixture
def installed(tmp_path):
    state_root = tmp_path / "var"
    zi = make_image(tmp_path / "zi-img", "zi", "zi")
    su = make_image(tmp_path / "su-img", "su", "su")
    result = install_epishu(state_root, zi, su, epishu_id="alpha")
    assert result["state"] == "dormant"
    return state_root, "alpha"


# ---------------------------------------------------------------------------
# 02b layout при install: atoms/index/wal/state/logs/exports — 0700
# ---------------------------------------------------------------------------


def test_install_lays_out_core3c_0700(installed):
    state_root, epishu_id = installed
    base = state_root / "epishu" / epishu_id
    for name in CORE3C_DIRS:
        directory = base / name
        assert directory.is_dir(), name
        mode = stat.S_IMODE(directory.stat().st_mode)
        assert mode == 0o700, f"{name}: {oct(mode)}"


# ---------------------------------------------------------------------------
# WAL: append-only, fsync до эффекта, replay после kill -9
# ---------------------------------------------------------------------------


def test_wal_replay_restores_commits(installed):
    state_root, epishu_id = installed
    assert wal_replay(state_root, epishu_id) == []
    commit_epishu(state_root, epishu_id)
    commit_epishu(state_root, epishu_id)
    records = wal_replay(state_root, epishu_id)
    assert [rec["seq"] for rec in records] == [1, 2]
    assert all(rec["op"] == "commit" for rec in records)


def test_wal_replay_survives_kill9(installed):
    """Дочерний процесс делает commit (fsync) и убивается os._exit(9) до
    эффекта. Родитель читает WAL заново: запись должна выжить."""
    state_root, epishu_id = installed
    script = textwrap.dedent(
        f"""
        import os, sys
        sys.path.insert(0, {str(REPO)!r})
        from pathlib import Path
        from massaru.lifecycle import commit_epishu
        commit_epishu(Path({str(state_root)!r}), {epishu_id!r})
        os._exit(9)
        """
    )
    proc = subprocess.run(
        [PYTHON, "-c", script], capture_output=True, text=True,
        cwd=REPO, timeout=60,
    )
    assert proc.returncode == 9, proc.stderr
    records = wal_replay(state_root, epishu_id)
    assert len(records) == 1
    assert records[0]["op"] == "commit"


def test_wal_replay_corrupt_record_rejected(installed):
    state_root, epishu_id = installed
    commit_epishu(state_root, epishu_id)
    wal = state_root / "epishu" / epishu_id / "wal"
    path = next(wal.glob("*.jsonl"))
    lines = path.read_text(encoding="utf-8").splitlines()
    record = __import__("json").loads(lines[0])
    record["ts"] = "2020-01-01T00:00:00+00:00"  # checksum уже не сходится
    lines[0] = __import__("json").dumps(record, sort_keys=True)
    lines.insert(0, "")  # пустая строка — пропускается, не ломает replay
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    with pytest.raises(LifecycleError) as excinfo:
        wal_replay(state_root, epishu_id)
    assert excinfo.value.status == 422
    assert excinfo.value.code == "WalCorrupt"


def test_wal_replay_missing_dir_is_empty(installed):
    import shutil

    state_root, epishu_id = installed
    shutil.rmtree(state_root / "epishu" / epishu_id / "wal")
    assert wal_replay(state_root, epishu_id) == []


def test_wal_replay_rejects_bad_json_and_schema(installed):
    import json as _json

    state_root, epishu_id = installed
    wal = state_root / "epishu" / epishu_id / "wal"
    path = wal / "20260101.jsonl"
    path.write_text("{bad\n", encoding="utf-8")
    with pytest.raises(LifecycleError) as excinfo:
        wal_replay(state_root, epishu_id)
    assert excinfo.value.code == "WalCorrupt"
    path.write_text(
        _json.dumps(
            {"seq": 1, "ts": "t", "op": "other", "schema": 1,
             "checksum": "sha256:deadbeef"}
        ) + "\n",
        encoding="utf-8",
    )
    with pytest.raises(LifecycleError) as excinfo:
        wal_replay(state_root, epishu_id)
    assert excinfo.value.code == "WalCorrupt"


# ---------------------------------------------------------------------------
# claims.jsonl: owner/ts/ttl, дубль → 409
# ---------------------------------------------------------------------------


def test_claim_duplicate_conflict(installed):
    state_root, epishu_id = installed
    claim(state_root, epishu_id, "lock-a", "owner-a")
    claim(state_root, epishu_id, "lock-b", "owner-b")  # другой ключ — ок
    with pytest.raises(LifecycleError) as excinfo:
        claim(state_root, epishu_id, "lock-a", "owner-b")
    assert excinfo.value.status == 409


def test_claim_ttl_expires(installed):
    state_root, epishu_id = installed
    claim(state_root, epishu_id, "lock-a", "owner-a", ttl=0.05)
    time.sleep(0.12)
    record = claim(state_root, epishu_id, "lock-a", "owner-b")
    assert record["owner"] == "owner-b"


def test_claim_tolerates_garbage_lines(installed):
    state_root, epishu_id = installed
    path = state_root / "epishu" / epishu_id / "claims.jsonl"
    path.write_text(
        "\n"
        "not-json\n"
        '[1,2]\n'
        '{"key": "k", "ts": "bad", "ttl": 10}\n',
        encoding="utf-8",
    )
    record = claim(state_root, epishu_id, "k", "owner")
    assert record["key"] == "k"


def test_claim_creates_missing_journal(installed):
    state_root, epishu_id = installed
    (state_root / "epishu" / epishu_id / "claims.jsonl").unlink()
    record = claim(state_root, epishu_id, "k", "owner")
    assert record["owner"] == "owner"
    assert (state_root / "epishu" / epishu_id / "claims.jsonl").is_file()


def test_claim_fsync_before_ack(installed, monkeypatch):
    state_root, epishu_id = installed
    calls: list[int] = []
    monkeypatch.setattr(os, "fsync", lambda fd: calls.append(fd))
    claim(state_root, epishu_id, "lock-a", "owner-a")
    assert calls, "claim обязан fsync-ить до ack"


# ---------------------------------------------------------------------------
# settlement + traces по effect_id, без секретов
# ---------------------------------------------------------------------------


def test_settle_records_effect_without_secrets(installed):
    state_root, epishu_id = installed
    settle(
        state_root, epishu_id, "eff-1",
        status="done",
        detail={"note": "ok", "token": "s3cret-value",
                "tags": ["public", {"secret": "nested-value"}]},
    )
    path = state_root / "epishu" / epishu_id / "settlement.jsonl"
    text = path.read_text(encoding="utf-8")
    assert "eff-1" in text
    assert "s3cret-value" not in text
    assert "nested-value" not in text
    assert "[redacted]" in text
    assert "public" in text


def test_trace_written_without_secrets(installed):
    state_root, epishu_id = installed
    trace(
        state_root, epishu_id, "eff-9",
        "effect-start",
        fields={"note": "hello", "token": "TOPSECRET"},
        secrets=["TOPSECRET"],
    )
    path = state_root / "epishu" / epishu_id / "traces" / "eff-9.json"
    assert path.is_file(), "trace обязан быть записан"
    text = path.read_text(encoding="utf-8")
    assert "hello" in text
    assert "TOPSECRET" not in text


# ---------------------------------------------------------------------------
# upgrade старых установок
# ---------------------------------------------------------------------------


def test_upgrade_old_install(tmp_path):
    state_root = tmp_path / "var"
    base = state_root / "epishu" / "old"
    base.mkdir(parents=True)
    (base / "instance.toml").write_text('state = "dormant"\n', encoding="utf-8")
    (base / "wal").mkdir()  # частичная старая раскладка

    result = upgrade_layout(state_root, "old")
    assert result["status"] == "upgraded"
    for name in CORE3C_DIRS:
        directory = base / name
        assert directory.is_dir(), name
        assert stat.S_IMODE(directory.stat().st_mode) == 0o700
    assert (base / "claims.jsonl").is_file()
    assert (base / "settlement.jsonl").is_file()
    assert "claims.jsonl" in result["files_created"]

    again = upgrade_layout(state_root, "old")
    assert again["dirs_created"] == []
    assert again["files_created"] == []