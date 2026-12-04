"""T4.2 lease HTTP API."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from apiserver._testkit import API, call
from apiserver.handlers import Api
from apiserver.openapi import build_openapi
from apiserver.server import make_server
from massaru.store import Store


def _server(tmp_path, monkeypatch):
    key = tmp_path / "lease.key"
    key.write_bytes(b"k" * 32)
    monkeypatch.setenv("NEMEQ_LEASE_KEY", str(key))
    store = Store(tmp_path / "store")
    store.put("grants/admin", {"name": "admin", "spec": {
        "subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]}},
        expected_rev=0)
    store.put("grants/massaru", {"name": "massaru", "spec": {
        "subject": "massaru", "role": "ops", "scope": "*",
        "verbs": ["create", "get", "list", "delete"]}}, expected_rev=0)
    api = Api(store, lambda: store.list("grants/")[0], lease_root=tmp_path)
    srv = make_server(api, port=0, openapi=build_openapi())
    import threading
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    return srv, store, thread


def _body(name="r1"):
    return {"name": name, "metadata": {"name": name}, "spec": {
        "actor": "massaru", "subject_key": "golem", "epishu": "golem",
        "session_id": "s1", "epoch": 1, "runtime_generation": 1,
        "package_revision": 1, "ttl_s": 300,
    }}


def test_lease_create_get_delete_list(tmp_path, monkeypatch):
    srv, store, thread = _server(tmp_path, monkeypatch)
    try:
        status, created = call(srv, "POST", f"{API}/leases", _body())
        assert status == 201, created
        assert created["status"]["revoked"] is False
        status, got = call(srv, "GET", f"{API}/leases/r1")
        assert status == 200 and got["metadata"]["name"] == "r1"
        status, listed = call(srv, "GET", f"{API}/leases")
        assert status == 200 and any(i["metadata"]["name"] == "r1" for i in listed["items"])
        status, deleted = call(srv, "DELETE", f"{API}/leases/r1?reason=sleep")
        assert status == 200 and deleted["status"]["revoked"] is True
        status, again = call(srv, "DELETE", f"{API}/leases/r1?reason=sleep")
        assert status == 200 and again["status"]["revoked"] is True
    finally:
        srv.shutdown(); srv.server_close(); thread.join(timeout=5); store.close()


def test_lease_rbac_non_massaru_denied(tmp_path, monkeypatch):
    srv, store, thread = _server(tmp_path, monkeypatch)
    try:
        status, _ = call(srv, "POST", f"{API}/leases", _body(), actor="nobody")
        assert status == 403
    finally:
        srv.shutdown(); srv.server_close(); thread.join(timeout=5); store.close()


def test_lease_revoke_unknown_is_404(tmp_path, monkeypatch):
    srv, store, thread = _server(tmp_path, monkeypatch)
    try:
        status, body = call(srv, "DELETE", f"{API}/leases/nope?reason=sleep")
        assert status == 404, body
    finally:
        srv.shutdown(); srv.server_close(); thread.join(timeout=5); store.close()


def test_lease_create_invalid_spec_is_400(tmp_path, monkeypatch):
    srv, store, thread = _server(tmp_path, monkeypatch)
    try:
        body = {"name": "bad", "metadata": {"name": "bad"},
                "spec": {"actor": "massaru"}}
        status, resp = call(srv, "POST", f"{API}/leases", body)
        # Admission валидирует REQUIRED_SPEC до контроллера → 422.
        assert status == 422, resp
    finally:
        srv.shutdown(); srv.server_close(); thread.join(timeout=5); store.close()
