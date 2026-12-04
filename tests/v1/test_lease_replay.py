"""T4.2: durable replay/revoke."""

from __future__ import annotations

from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from massaru.lease import (
    InvalidLease, LeaseReplayError, LeaseService, LeaseStore, StaleEpoch,
)


def _svc(tmp_path: Path):
    return LeaseService(LeaseStore(tmp_path / "leases"), Ed25519PrivateKey.generate())


def _issue(svc, **over):
    data = dict(actor="massaru", subject_key="golem", epishu="golem",
                session_id="s1", epoch=1, runtime_generation=1,
                package_revision=1, request_id="r1", ttl_s=300, now=1000.0)
    data.update(over)
    return svc.issue(**data)


def _verify(svc, lease, **over):
    data = dict(subject_key="golem", epoch=1, runtime_generation=1,
                package_revision=1, now=1001.0)
    data.update(over)
    return svc.verify(lease, **data)


def test_issue_and_replay_idempotent(tmp_path):
    svc = _svc(tmp_path)
    first = _issue(svc)
    second = _issue(svc)
    assert first.signature == second.signature
    assert len(svc.store.records()) == 1
    assert _verify(svc, first) == first


def test_revoke_blocks_verify_and_replay(tmp_path):
    svc = _svc(tmp_path)
    lease = _issue(svc)
    svc.revoke("r1", "sleep")
    with pytest.raises(InvalidLease):
        _verify(svc, lease)
    with pytest.raises(LeaseReplayError):
        _issue(svc)


def test_persisted_after_restart(tmp_path):
    key = Ed25519PrivateKey.generate()
    store = LeaseStore(tmp_path / "leases")
    svc = LeaseService(store, key)
    lease = _issue(svc)
    svc2 = LeaseService(LeaseStore(tmp_path / "leases"), key)
    assert _verify(svc2, lease) == lease
    svc2.revoke("r1", "stop")
    with pytest.raises(InvalidLease):
        LeaseService(LeaseStore(tmp_path / "leases"), key).verify(
            lease, subject_key="golem", epoch=1,
            runtime_generation=1, package_revision=1, now=1001.0)


def test_revoke_session_all(tmp_path):
    svc = _svc(tmp_path)
    a = _issue(svc, request_id="r1")
    b = _issue(svc, request_id="r2")
    svc.revoke_session("s1", "sleep")
    for lease in (a, b):
        with pytest.raises(InvalidLease):
            _verify(svc, lease)


def test_stale_epoch_still_rejected(tmp_path):
    svc = _svc(tmp_path)
    lease = _issue(svc)
    with pytest.raises(StaleEpoch):
        _verify(svc, lease, epoch=2)


def test_concurrent_issue_same_request_id_single_lease(tmp_path):
    """8 потоков с одним request_id → один и тот же лиз, одна запись issued."""
    import threading
    from massaru.lease import LeaseService, LeaseStore

    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    service = LeaseService(LeaseStore(tmp_path / "leases"), Ed25519PrivateKey.generate())
    out = []
    lock = threading.Lock()

    def worker():
        lease = service.issue(actor="massaru", subject_key="golem", epishu="golem",
                              session_id="s1", epoch=1, runtime_generation=1,
                              package_revision=1, request_id="same-req")
        with lock:
            out.append(lease.signature)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(out) == 8
    assert len(set(out)) == 1, "concurrent issue created different leases"
    issued = [r for r in service.store.records() if r.get("type") == "issued"]
    assert len(issued) == 1


def test_records_skips_corrupted_line(tmp_path):
    """Битая строка в журнале не роняет чтение (обрыв записи)."""
    from massaru.lease import LeaseStore

    store = LeaseStore(tmp_path / "leases")
    store.revoke("r1", "test")
    with store.path.open("a", encoding="utf-8") as fh:
        fh.write('{"type": "revoked", "bad"\n')
    recs = store.records()
    assert any(r.get("request_id") == "r1" for r in recs)


def test_derive_ed25519_key_deterministic():
    from massaru.lease import _derive_ed25519_key
    a = _derive_ed25519_key("seed")
    assert len(a) == 32 and a == _derive_ed25519_key("seed")
    assert a != _derive_ed25519_key("other")


def test_revoked_lease_raises_revoked_lease(tmp_path):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from massaru.lease import LeaseService, LeaseStore, RevokedLease
    import pytest as _pytest

    svc = LeaseService(LeaseStore(tmp_path / "l"), Ed25519PrivateKey.generate())
    lease = svc.issue(actor="massaru", subject_key="golem", epishu="golem",
                      session_id="s1", epoch=1, runtime_generation=1,
                      package_revision=1, request_id="rv-1")
    svc.revoke("rv-1", "sleep")
    with _pytest.raises(RevokedLease):
        svc.verify(lease, subject_key="golem", epoch=1,
                   runtime_generation=1, package_revision=1)
