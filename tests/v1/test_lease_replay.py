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
