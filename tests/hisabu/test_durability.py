"""Durability: SQLite/WAL, режимы файлов, kill -9 и повторное открытие."""

from __future__ import annotations

import os
import signal
import sqlite3
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from hisabu import Hisabu, Policies, PolicyMissing, Quota, Scope, Usage
from tests.hisabu.helpers import AGENT, INSTALLATION, SHORT_CHAIN, Clock, make_hisabu, make_policies

REPO = Path(__file__).resolve().parents[2]

KILL_SCRIPT = r"""
import os
import signal
import sys

from hisabu import Hisabu, Policies, Quota, Scope, Usage

path, mode = sys.argv[1], sys.argv[2]
inst = Scope("installation", "inst")
agent = Scope("agent", "vera")
chain = (inst, agent)
policies = Policies({inst: Quota(), agent: Quota()})
h = Hisabu(
    path,
    policies=policies,
    policy_version="v1",
    clock=lambda: 1_800_000_000.0,
)
r = h.reserve(
    call_id="kill9",
    attempt_id=0,
    scope_chain=chain,
    estimated_tokens=10,
)
print(r.reservation_id)
sys.stdout.flush()
if mode == "reserve":
    os.kill(os.getpid(), signal.SIGKILL)
h.mark_sent(r.reservation_id)
h.commit(
    r.reservation_id,
    usage=Usage(prompt_tokens=3),
    pricing_version="p1",
)
print("committed")
sys.stdout.flush()
if mode == "commit":
    os.kill(os.getpid(), signal.SIGKILL)
"""


def _mode(path: Path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


def test_schema_permissions_wal_and_full_sync(tmp_path, ):
    clock = Clock()
    h = make_hisabu(tmp_path / "fresh" / "state", clock=clock)
    try:
        assert _mode(h.path) == 0o600
        assert _mode(h.path.parent) == 0o700
        r = h.reserve(call_id="one", scope_chain=SHORT_CHAIN, estimated_tokens=1)
        h.mark_sent(r.reservation_id)
        h.commit(r.reservation_id, usage=Usage(prompt_tokens=1))
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(h.path) + suffix)
            if candidate.exists():
                assert _mode(candidate) == 0o600, candidate

        conn = sqlite3.connect(str(h.path))
        try:
            assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2  # FULL
            tables = {
                row[0]
                for row in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            assert {"reservations", "ledger", "meta"} <= tables
            meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
            assert meta["policy_version"] == "v1"
            ledger_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(ledger)")
            }
            reservation_columns = {
                row[1] for row in conn.execute("PRAGMA table_info(reservations)")
            }
        finally:
            conn.close()
        assert {"call_id", "attempt_id", "scope_chain", "sent_at", "expires_at"} <= (
            reservation_columns
        )
        assert {"seq", "reservation_id", "attempt_key", "egress_call_id", "legacy_ref",
                "tokens_cached", "requests", "cost", "currency", "pricing_version",
                "policy_version", "outcome"} <= ledger_columns
    finally:
        h.close()


def test_existing_db_file_is_chmodded(tmp_path):
    path = tmp_path / "pre" / "hisabu.sqlite"
    path.parent.mkdir()
    path.touch()
    os.chmod(path, 0o644)
    h = Hisabu(path, policies=make_policies(), policy_version="v1", clock=Clock())
    try:
        assert _mode(path) == 0o600
    finally:
        h.close()


def _run_kill_child(db: Path, mode: str) -> str:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    proc = subprocess.run(
        [sys.executable, "-c", KILL_SCRIPT, str(db), mode],
        cwd=str(REPO),
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == -signal.SIGKILL, (
        proc.returncode,
        proc.stdout,
        proc.stderr,
    )
    lines = [line for line in proc.stdout.splitlines() if line.strip()]
    assert lines, proc.stderr
    return lines[0].strip()


@pytest.mark.parametrize(
    ("mode", "expected_state", "expected_requests", "expected_tokens"),
    [
        ("reserve", "committed", 1, 3),
        ("commit", "committed", 1, 3),
    ],
)
def test_kill9_then_reopen_and_replay(tmp_path, mode, expected_state, expected_requests, expected_tokens):
    db = tmp_path / f"kill9-{mode}" / "hisabu.sqlite"
    reservation_id = _run_kill_child(db, mode)

    h = Hisabu(
        db,
        policies=Policies({INSTALLATION: Quota(), AGENT: Quota()}),
        policy_version="v1",
        clock=lambda: 1_800_000_000.0,
    )
    try:
        # Резерв существовал до kill -9; повторный reserve по той же паре
        # возвращает его же (reserve идемпотентен, второй записи нет).
        replayed = h.reserve(
            call_id="kill9",
            attempt_id=0,
            scope_chain=SHORT_CHAIN,
            estimated_tokens=10,
        )
        assert replayed.reservation_id == reservation_id
        if mode == "reserve":
            assert replayed.state == "reserved"
            h.mark_sent(reservation_id)
            h.commit(
                reservation_id,
                usage=Usage(prompt_tokens=3),
                pricing_version="p1",
            )
        assert replayed.state == expected_state or h.reserve(
            call_id="kill9",
            attempt_id=0,
            scope_chain=SHORT_CHAIN,
            estimated_tokens=10,
        ).state == expected_state
        summary = h.usage(AGENT)
        assert summary.requests == expected_requests
        assert summary.total_tokens == expected_tokens
    finally:
        h.close()


def test_reopen_without_policies_can_read_ledger_but_cannot_reserve(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    r = h.reserve(call_id="done", scope_chain=SHORT_CHAIN, estimated_tokens=5)
    h.mark_sent(r.reservation_id)
    h.commit(r.reservation_id, usage=Usage(prompt_tokens=7))
    h.close()

    reopened = Hisabu(h.path, clock=clock)
    try:
        assert reopened.usage(AGENT).requests == 1
        assert reopened.usage(AGENT).total_tokens == 7
        replayed = reopened.reserve(
            call_id="done", scope_chain=SHORT_CHAIN, estimated_tokens=5
        )
        assert replayed.reservation_id == r.reservation_id
        assert replayed.state == "committed"
        with pytest.raises(PolicyMissing):
            reopened.reserve(call_id="new", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    finally:
        reopened.close()
