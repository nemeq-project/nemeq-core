"""G19-R4 (#372): admin read-model — quotas + Hisabu usage, read-only."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from apiserver._testkit import API, call
from apiserver.bff_auth import TokenStore
from apiserver.handlers import Api
from apiserver.openapi import build_openapi
from apiserver.readmodel import read_hisabu_usage
from apiserver.server import make_server
from massaru.store import Store

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc).timestamp()
DAY = datetime(2026, 12, 17, 0, 0, tzinfo=timezone.utc).timestamp()
READ_MODEL = f"{API}/admin/read-model"

AURA = json.dumps([["installation", "inst-1"], ["agent", "aura"]])
MUDU = json.dumps([["installation", "inst-1"], ["agent", "mudu"]])

SCHEMA = """
CREATE TABLE reservations(
    reservation_id TEXT PRIMARY KEY,
    call_id TEXT, attempt_id INTEGER,
    scope_chain TEXT, agent TEXT, incarnation TEXT,
    estimated_tokens INTEGER, state TEXT,
    created_at REAL, sent_at REAL, expires_at REAL,
    policy_version TEXT,
    UNIQUE(call_id, attempt_id)
);
CREATE TABLE ledger(
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL, reservation_id TEXT, call_id TEXT, attempt_key TEXT,
    egress_call_id TEXT, legacy_ref TEXT, scope_chain TEXT,
    tokens_prompt INTEGER, tokens_completion INTEGER,
    tokens_reasoning INTEGER, tokens_cached INTEGER, total_tokens INTEGER,
    requests INTEGER, cost REAL, currency TEXT,
    pricing_version TEXT, policy_version TEXT, outcome TEXT
);
"""

ADMIN = {"name": "admin", "spec": {
    "subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]}}
ADMIN_GET = {"name": "admin-get", "spec": {
    "subject": "root-get", "role": "admin", "scope": "*", "verbs": ["get"]}}
USER = {"name": "user", "spec": {
    "subject": "vera", "role": "ops", "scope": "*", "verbs": ["get", "list"]}}
ADMIN_EPISHU = {"name": "admin-epishu", "spec": {
    "subject": "opsadmin", "role": "admin_epishu", "scope": "*", "verbs": ["*"]}}
SCOPED_ADMIN = {"name": "scoped-admin", "spec": {
    "subject": "scoped", "role": "admin", "scope": "epishu/aura", "verbs": ["*"]}}


def _quota(name: str, scope: str, tokens: int, cost: float) -> dict:
    return {
        "name": name,
        "spec": {"scope": scope, "tokens": tokens, "cost": cost, "concurrency": 2},
        "status": {"used": {"tokens": 3}, "limit": {"tokens": tokens}},
    }


def _make_hisabu_db(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    conn.executemany(
        "INSERT INTO reservations(reservation_id, call_id, attempt_id, scope_chain, "
        "estimated_tokens, state, created_at, expires_at) VALUES (?,?,?,?,?,?,?,?)",
        [
            ("r-reserved", "c1", 0, AURA, 20, "reserved", NOW - 10, NOW + 100),
            ("r-stale", "c2", 0, AURA, 60, "reserved", NOW - 500, NOW - 1),
            ("r-sent", "c3", 0, AURA, 30, "sent", NOW - 20, NOW + 90),
            ("r-unknown", "c4", 0, MUDU, 40, "unknown", NOW - 30, NOW + 80),
            ("r-committed", "c5", 0, AURA, 999, "committed", NOW - 40, NOW + 70),
            ("r-expired", "c6", 0, AURA, 888, "expired", NOW - 50, NOW - 2),
            ("r-aborted", "c7", 0, AURA, 777, "aborted", NOW - 60, NOW + 60),
        ],
    )
    conn.executemany(
        "INSERT INTO ledger(ts, scope_chain, tokens_prompt, tokens_completion, "
        "tokens_reasoning, tokens_cached, total_tokens, requests, cost, currency, "
        "outcome) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        [
            (DAY + 1, AURA, 100, 50, 10, 5, 160, 1, 0.5, "RUB", "ok"),
            (NOW - 1, AURA, 20, 0, 0, 0, 20, 1, 1.0, "RUB", "ok"),
            (DAY + 2, MUDU, 40, 0, 0, 0, 40, 1, 0.25, "RUB", "ok"),
            (DAY - 1, AURA, 999, 999, 999, 999, 2997, 9, 9.0, "RUB", "ok"),
            (NOW + 1, AURA, 777, 0, 0, 0, 777, 1, 7.0, "RUB", "ok"),
        ],
    )
    conn.commit()
    conn.close()


def _snapshot(root: Path) -> dict[str, str]:
    return {
        str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


@pytest.fixture()
def start_server(tmp_path: Path):
    started: list[tuple[object, Store, threading.Thread]] = []

    def _start(hisabu_db: Path | None, *, now: float = NOW,
               bff_auth: TokenStore | None = None, bff_kalam_id: str = ""):
        store = Store(tmp_path / "store")
        for grant in (ADMIN, ADMIN_GET, USER, ADMIN_EPISHU, SCOPED_ADMIN):
            store.put(f"grants/{grant['name']}", grant, expected_rev=0)
        store.put("quotas/q-a", _quota("q-a", "epishu/aura", 1000, 5.0),
                  expected_rev=0)
        store.put("quotas/q-b", _quota("q-b", "agent/mudu", 2000, 3.0),
                  expected_rev=0)
        store.flush()
        api = Api(store, lambda: store.list("grants/")[0],
                  hisabu_db=hisabu_db, clock=lambda: now)
        srv = make_server(api, port=0, openapi=build_openapi(),
                          bff_auth=bff_auth, bff_kalam_id=bff_kalam_id)
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        started.append((srv, store, thread))
        return srv, store

    yield _start
    for srv, store, thread in started:
        srv.shutdown()
        srv.server_close()
        thread.join(timeout=5)
        store.close()


def test_admin_read_model_returns_quota_and_hisabu_numbers(
        tmp_path: Path, start_server):
    db = tmp_path / "hisabu.sqlite"
    _make_hisabu_db(db)
    srv, _store = start_server(db)

    status, body = call(srv, "GET", READ_MODEL, actor="root")

    assert status == 200
    assert body["apiVersion"] == "nemeq.io/v1alpha1"
    assert body["kind"] == "AdminReadModel"
    assert body["readOnly"] is True
    assert body["generatedAt"] == "2026-12-17T12:00:00Z"
    assert body["window"]["since"] == DAY
    assert body["window"]["until"] == NOW
    assert body["window"]["sinceUTC"] == "2026-12-17T00:00:00Z"
    assert body["quotas"]["total"] == 2
    assert [item["name"] for item in body["quotas"]["items"]] == ["q-a", "q-b"]

    usage = body["usage"]
    assert usage["available"] is True
    assert usage["reason"] is None
    assert usage["totals"] == {
        "requests": 3,
        "prompt_tokens": 160,
        "completion_tokens": 50,
        "reasoning_tokens": 10,
        "cached_tokens": 5,
        "total_tokens": 220,
        "cost": 1.75,
        "cost_by_currency": {"RUB": 1.75},
        "currencies": ["RUB"],
        "invalid_scope_rows": 0,
    }
    assert [item["scope_chain_raw"] for item in usage["items"]] == [AURA, MUDU]
    aura = usage["items"][0]
    assert aura["scope_valid"] is True
    assert aura["scope_chain"] == [
        {"kind": "installation", "id": "inst-1"},
        {"kind": "agent", "id": "aura"},
    ]
    assert aura["requests"] == 2
    assert aura["total_tokens"] == 180
    assert aura["cost"] == 1.5
    assert aura["currencies"] == ["RUB"]

    reservations = usage["reservations"]
    assert reservations["active"] == {"requests": 3, "tokens": 90}
    assert reservations["by_state"] == {
        "reserved": {"requests": 1, "tokens": 20},
        "sent": {"requests": 1, "tokens": 30},
        "unknown": {"requests": 1, "tokens": 40},
    }
    assert reservations["stale_reserved"] == {"requests": 1, "tokens": 60}
    reserved = next(item for item in reservations["items"]
                    if item["state"] == "reserved")
    assert reserved["requests"] == 1
    assert reserved["tokens"] == 20
    assert reserved["stale_requests"] == 1
    assert reserved["stale_tokens"] == 60
    assert body["totals"] == {
        "quotas": 2,
        "requests": 3,
        "total_tokens": 220,
        "cost": 1.75,
        "reserved_requests": 3,
        "reserved_tokens": 90,
    }


def test_read_model_rbac_admin_only(tmp_path: Path, start_server):
    srv, _store = start_server(None)

    assert call(srv, "GET", READ_MODEL, actor="root-get")[0] == 200
    for actor in ("vera", "opsadmin", "scoped", "unknown"):
        assert call(srv, "GET", READ_MODEL, actor=actor)[0] == 403
    assert call(srv, "GET", READ_MODEL, actor="")[0] == 403
    assert call(srv, "POST", READ_MODEL, actor="root", body={})[0] == 405


def test_read_model_requires_bff_session(tmp_path: Path, start_server):
    tokens = TokenStore()
    tokens.add("admin-token", kalam_id="k1", actor="root")
    tokens.add("user-token", kalam_id="k1", actor="vera")
    srv, _store = start_server(None, bff_auth=tokens, bff_kalam_id="k1")

    assert call(srv, "GET", READ_MODEL, actor="root")[0] == 401
    assert call(srv, "GET", READ_MODEL, actor="root",
                headers_extra={"Authorization": "Bearer admin-token"})[0] == 200
    assert call(srv, "GET", READ_MODEL, actor="vera",
                headers_extra={"Authorization": "Bearer user-token"})[0] == 403


def test_read_model_is_read_only(tmp_path: Path, start_server):
    db = tmp_path / "hisabu.sqlite"
    _make_hisabu_db(db)
    srv, store = start_server(db)
    store.flush()
    store_before = _snapshot(tmp_path / "store")
    rev_before = store._rev
    db_before = hashlib.sha256(db.read_bytes()).hexdigest()

    status, _body = call(srv, "GET", READ_MODEL, actor="root")

    assert status == 200
    assert store._rev == rev_before
    assert _snapshot(tmp_path / "store") == store_before
    assert hashlib.sha256(db.read_bytes()).hexdigest() == db_before


def test_read_model_without_hisabu_db_still_lists_quotas(
        tmp_path: Path, start_server):
    srv, _store = start_server(tmp_path / "no-such.sqlite")

    status, body = call(srv, "GET", READ_MODEL, actor="root")

    assert status == 200
    assert body["quotas"]["total"] == 2
    assert body["usage"]["available"] is False
    assert body["usage"]["reason"] == "absent"
    assert body["usage"]["items"] == []
    assert body["usage"]["totals"]["requests"] == 0
    assert body["totals"]["reserved_requests"] == 0


def test_read_model_not_configured(tmp_path: Path, start_server):
    srv, _store = start_server(None)

    status, body = call(srv, "GET", READ_MODEL, actor="root")

    assert status == 200
    assert body["usage"]["available"] is False
    assert body["usage"]["reason"] == "not_configured"


def test_usage_window_and_invalid_scope_chain(tmp_path: Path):
    db = tmp_path / "hisabu.sqlite"
    _make_hisabu_db(db)
    conn = sqlite3.connect(db)
    conn.executemany(
        "INSERT INTO ledger(ts, scope_chain, tokens_prompt, tokens_completion, "
        "tokens_reasoning, tokens_cached, total_tokens, requests, cost, currency) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        [
            (DAY, AURA, 10, 0, 0, 0, 10, None, 1.0, "USD"),
            (NOW, AURA, 5, 0, 0, 0, 5, 3, 0.5, "USD"),
            (DAY + 0.5, "not-json", 7, 0, 0, 0, 7, 2, 0.25, "USD"),
        ],
    )
    conn.commit()
    conn.close()

    usage = read_hisabu_usage(db, since=DAY, until=NOW)

    assert usage["available"] is True
    assert usage["totals"]["requests"] == 9
    assert usage["totals"]["prompt_tokens"] == 182
    assert usage["totals"]["total_tokens"] == 242
    assert usage["totals"]["invalid_scope_rows"] == 1
    invalid = [item for item in usage["items"] if not item["scope_valid"]]
    assert len(invalid) == 1
    assert invalid[0]["scope_chain"] is None
    assert invalid[0]["scope_chain_raw"] == "not-json"


def test_usage_schema_mismatch_is_reported(tmp_path: Path):
    db = tmp_path / "bad-schema.sqlite"
    conn = sqlite3.connect(db)
    conn.executescript("CREATE TABLE ledger(ts REAL); CREATE TABLE reservations(x);")
    conn.commit()
    conn.close()

    usage = read_hisabu_usage(db, since=DAY, until=NOW)

    assert usage["available"] is False
    assert usage["reason"] == "schema"
    assert "ledger.scope_chain" in usage["detail"]
    assert usage["items"] == []
    assert usage["totals"]["requests"] == 0

def test_read_model_matches_real_hisabu(tmp_path: Path):
    """Integration check: read the real G19-R1 (#369) Hisabu database."""
    import hisabu

    db = tmp_path / "hisabu.sqlite"
    chain = (
        hisabu.Scope("installation", "inst-1"),
        hisabu.Scope("agent", "aura"),
    )
    policies = hisabu.Policies({
        chain[0]: hisabu.Quota(max_tokens_per_day=100000, max_requests_per_day=1000),
        chain[1]: hisabu.Quota(max_tokens_per_day=1000, max_requests_per_day=10),
    })
    store = hisabu.Hisabu(db, policies=policies, policy_version="v1",
                          clock=lambda: NOW)
    reservation = store.reserve(call_id="c1", attempt_id=0, scope_chain=chain,
                                estimated_tokens=100, ttl_s=120)
    store.mark_sent(reservation.reservation_id)
    store.commit(
        reservation.reservation_id,
        usage=hisabu.Usage(prompt_tokens=40, completion_tokens=10,
                           reasoning_tokens=5, cached_tokens=2,
                           cost=0.5, currency="RUB"),
        pricing_version="p1",
    )
    store.reserve(call_id="c2", attempt_id=0, scope_chain=chain,
                  estimated_tokens=25, ttl_s=200)
    summary = store.usage(chain[1], since=0)
    store.close()

    usage = read_hisabu_usage(db, since=DAY, until=NOW)

    assert usage["available"] is True
    assert usage["totals"]["requests"] == summary.requests
    assert usage["totals"]["total_tokens"] == summary.total_tokens
    assert usage["totals"]["cost"] == summary.cost
    assert usage["totals"]["currencies"] == [summary.currency]
    assert usage["reservations"]["active"] == {
        "requests": summary.reserved_requests,
        "tokens": summary.reserved_tokens,
    }
    assert usage["items"][0]["scope_valid"] is True
    assert usage["items"][0]["scope_chain"] == [
        {"kind": "installation", "id": "inst-1"},
        {"kind": "agent", "id": "aura"},
    ]



def test_readmodel_quota_allowlist_no_secrets(tmp_path: Path, start_server):
    """Секретные/неизвестные поля quota.spec/status не попадают в read-model."""
    srv, store = start_server(None)
    store.put("quotas/q-secret", {
        "name": "q-secret",
        "spec": {
            "scope": "agent/x", "tokens": 10, "cost": 1.0, "concurrency": 2,
            "secret": "s3cr3t", "token": "tok", "api_key": "k",
            "extra_field": "x", "nested": {"secret": "n", "ok": 1},
        },
        "status": {"used": {"tokens": 1, "access_tokens": "AT-SECRET",
                            "refresh_tokens": "RT-SECRET"},
                   "limit": {"tokens": 10}, "secret": "s2", "token": "t2"},
    }, expected_rev=0)
    store.flush()
    status, body = call(srv, "GET", READ_MODEL, actor="root")
    assert status == 200
    item = next(i for i in body["quotas"]["items"] if i["name"] == "q-secret")
    dumped = json.dumps(item)
    assert "s3cr3t" not in dumped and '"s2"' not in dumped and '"tok"' not in dumped
    assert '"secret"' not in dumped and '"token"' not in dumped and '"api_key"' not in dumped
    assert set(item["spec"]) == {"scope", "tokens", "cost", "concurrency"}
    assert set(item["status"]) == {"used", "limit"}
    assert item["spec"]["tokens"] == 10
    assert item["status"]["used"] == {"tokens": 1}
    assert "AT-SECRET" not in dumped and "RT-SECRET" not in dumped
    assert "access_tokens" not in dumped and "refresh_tokens" not in dumped
    assert "extra_field" not in item["spec"] and "nested" not in item["spec"]


def test_readmodel_cost_by_currency_no_cross_currency_sum(tmp_path: Path, start_server):
    """USD+RUB не суммируются в одно число: cost=None, cost_by_currency по валютам."""
    db = tmp_path / "hisabu.sqlite"
    _make_hisabu_db(db)
    conn = sqlite3.connect(db)
    conn.execute(
        "INSERT INTO ledger(ts, scope_chain, tokens_prompt, tokens_completion, "
        "tokens_reasoning, tokens_cached, total_tokens, requests, cost, currency) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (NOW - 1, AURA, 10, 0, 0, 0, 10, 1, 2.0, "USD"),
    )
    conn.commit()
    conn.close()
    srv, _store = start_server(db)
    status, body = call(srv, "GET", READ_MODEL, actor="root")
    assert status == 200
    totals = body["usage"]["totals"]
    assert totals["cost"] is None
    assert totals["cost_by_currency"] == {"RUB": 1.75, "USD": 2.0}
    assert set(totals["currencies"]) == {"RUB", "USD"}
    aura = next(i for i in body["usage"]["items"] if i["scope_chain_raw"] == AURA)
    assert aura["cost"] is None
    assert aura["cost_by_currency"] == {"RUB": 1.5, "USD": 2.0}
    # общий cost при смешанных валютах не суммируется
    assert body["totals"]["cost"] is None
