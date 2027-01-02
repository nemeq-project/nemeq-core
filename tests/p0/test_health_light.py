"""Scan-free health tests for ``apiserver.health.store_status``.

Health reads only ``<store>/meta.json`` or a live ``health_status()``
snapshot; ``scan_store``/``store_fsck.verify`` are patched to raise.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

from apiserver.health import store_status
from massaru.store import Store


def _boom(*args, **kwargs):
    raise AssertionError("full store scan invoked from health path")


def _patch_no_scan(monkeypatch) -> None:
    # Import before patching store.scan_store: store_fsck binds scan_store at
    # import time, and a late import would capture the patched test function.
    import massaru.store_fsck  # noqa: F401

    monkeypatch.setattr("massaru.store.scan_store", _boom, raising=False)
    monkeypatch.setattr("massaru.store_fsck.verify", _boom, raising=False)


class FakeStore:
    def __init__(self, snapshot=None):
        self.snapshot = dict(snapshot or {
            "rev": 7, "last_hash": "sha256:abc",
            "fsck": "clean", "sandbox": {}})
        self.calls = 0

    def health_status(self):
        self.calls += 1
        return dict(self.snapshot)


def test_live_store_status_uses_health_status(monkeypatch):
    _patch_no_scan(monkeypatch)
    fake = FakeStore()

    status = store_status(store=fake, check_identity=False)

    assert fake.calls == 1
    assert status["rev"] == 7
    assert status["last_hash"] == "sha256:abc"
    assert status["fsck"] == "clean"
    assert status["sandbox"] == {}
    assert "errors" not in status


def test_meta_status_reads_only_meta(tmp_path, monkeypatch):
    store_dir = tmp_path / "store"
    (store_dir / "log").mkdir(parents=True)
    (store_dir / "anchor").mkdir()
    (store_dir / "log" / "000001.jsonl").write_bytes(b"x" * (1 << 20))
    for i in range(3):
        (store_dir / "anchor" / f"00000{i}.anchor").write_text("anchor")
    last = "sha256:" + "a" * 64
    (store_dir / "meta.json").write_text(
        json.dumps({"fmt": 1, "rev": 17, "last_hash": last}),
        encoding="utf-8")

    monkeypatch.setattr(
        "massaru.layout.resolve_all",
        lambda *a, **kw: SimpleNamespace(store=store_dir))
    _patch_no_scan(monkeypatch)

    status = store_status(check_identity=False)

    assert status["rev"] == 17
    assert status["last_hash"] == last
    assert status["fsck"] == "clean"
    assert "errors" not in status


def test_missing_meta_or_store_fails_closed(tmp_path, monkeypatch):
    _patch_no_scan(monkeypatch)

    absent = tmp_path / "absent"
    monkeypatch.setattr(
        "massaru.layout.resolve_all",
        lambda *a, **kw: SimpleNamespace(store=absent))
    status = store_status(check_identity=False)
    assert status["fsck"] == "missing"
    assert status["errors"]

    bare = tmp_path / "bare"
    bare.mkdir()
    monkeypatch.setattr(
        "massaru.layout.resolve_all",
        lambda *a, **kw: SimpleNamespace(store=bare))
    status = store_status(check_identity=False)
    assert status["fsck"] == "unavailable"
    assert status["errors"]
    assert isinstance(status["rev"], int)
    assert not isinstance(status["rev"], bool)
    assert isinstance(status["last_hash"], str)

    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "meta.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(
        "massaru.layout.resolve_all",
        lambda *a, **kw: SimpleNamespace(store=bad))
    status = store_status(check_identity=False)
    assert status["fsck"] == "unavailable"
    assert status["errors"]


def test_identity_mismatch_is_reported(tmp_path, monkeypatch):
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    fake = FakeStore()

    monkeypatch.setattr(
        "massaru.layout.resolve_all",
        lambda *a, **kw: SimpleNamespace(store=store_dir))
    info = SimpleNamespace(name="n", home_id="h1",
                           store_id="s1", instance_id="i1")
    monkeypatch.setattr("massaru.instance.load",
                        lambda *a, **kw: info)
    monkeypatch.setattr(
        "massaru.instance.check_store_identity",
        lambda *a, **kw: {"mismatch": True,
                          "detail": "store_id mismatch"})

    status = store_status(store=fake)

    assert status["identityMismatch"] is True
    assert status["detail"] == "store_id mismatch"
    assert status["rev"] == 7
    assert status["fsck"] == "clean"


def test_real_store_health_status_and_thirty_live_calls_without_scan(
        tmp_path, monkeypatch):
    store = Store(tmp_path / "store")
    store.put("grants/alpha", {"spec": {}, "status": {}}, expected_rev=0)

    monkeypatch.setattr("massaru.store.scan_store", _boom, raising=False)
    try:
        for _ in range(30):
            status = store_status(store=store, check_identity=False)
            assert status["rev"] == 1
            assert status["fsck"] == "clean"
            assert isinstance(status["last_hash"], str)
            assert status["last_hash"]
    finally:
        store.close()


def test_store_state_and_read_only_are_exposed():
    fake = FakeStore({"rev": 3, "last_hash": "sha256:x", "fsck": "dirty",
                      "store_state": "read-only", "read_only": True,
                      "sandbox": {}})
    status = store_status(store=fake, check_identity=False)
    assert status["store_state"] == "read-only"
    assert status["read_only"] is True
    assert status["fsck"] == "dirty"


def test_meta_path_missing_store_is_unavailable_not_clean(tmp_path, monkeypatch):
    _patch_no_scan(monkeypatch)
    absent = tmp_path / "absent"
    monkeypatch.setattr("massaru.layout.resolve_all",
                        lambda *a, **kw: SimpleNamespace(store=absent))
    status = store_status(check_identity=False)
    assert status["store_state"] == "unavailable"
    assert status["read_only"] is False
    assert status["fsck"] == "missing"


def test_identity_json_is_cached_instance_toml_reread_each_time(tmp_path, monkeypatch):
    store_dir = tmp_path / "store"
    store_dir.mkdir()
    monkeypatch.setattr("massaru.layout.resolve_all",
                        lambda *a, **kw: SimpleNamespace(store=store_dir))
    monkeypatch.setattr("massaru.instance.store_identity_path",
                        lambda resolved: store_dir / "identity.json")
    calls = {"read": 0, "load": 0, "check": 0}
    def fake_read(resolved):
        calls["read"] += 1
        return {"instance_id": "i1", "store_id": "s1"}
    def fake_load(resolved):
        calls["load"] += 1
        return SimpleNamespace(instance_id="i1", store_id="s1")
    def fake_check(resolved, info, *, stored=None):
        calls["check"] += 1
        assert stored == {"instance_id": "i1", "store_id": "s1"}
        return {"mismatch": False, "detail": ""}
    monkeypatch.setattr("massaru.instance.read_store_identity", fake_read)
    monkeypatch.setattr("massaru.instance.load", fake_load)
    monkeypatch.setattr("massaru.instance.check_store_identity", fake_check)
    fake = FakeStore()
    cache = {}
    first = store_status(store=fake, identity_cache=cache)
    second = store_status(store=fake, identity_cache=cache)
    assert "identityMismatch" not in first and "identityMismatch" not in second
    assert calls == {"read": 1, "load": 2, "check": 2}


def test_real_store_health_status_reports_read_only_and_closed(tmp_path):
    store = Store(tmp_path / "store")
    try:
        store._read_only = True  # fail-stop state (public flag is read-only)
        status = store.health_status()
        assert status["store_state"] == "read-only"
        assert status["read_only"] is True
        assert status["fsck"] == "dirty"
    finally:
        store.close()
    closed = store.health_status()
    assert closed["store_state"] == "unavailable"
    assert closed["fsck"] == "unavailable"
    assert closed["read_only"] is True
