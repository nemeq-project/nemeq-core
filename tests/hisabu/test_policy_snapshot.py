"""G19 #371c: one shared Hisabu policy snapshot for Idu and harness clients."""

from __future__ import annotations

import json

import pytest

from hisabu import Policies, Quota, Scope, write_policy_snapshot, read_policy_snapshot
from hisabu.errors import InvalidConfig
from idu.quota import QuotaStore
from idu.errors import QuotaStoreUnavailable


def _snapshot(path, version="shared-1"):
    policies = Policies({
        Scope("installation", "nemeq"): Quota(max_tokens_per_day=10000, max_requests_per_day=100),
        Scope("subsystem", "idu"): Quota(max_tokens_per_day=8000, max_requests_per_day=80),
        Scope("subsystem", "harness"): Quota(max_tokens_per_day=6000, max_requests_per_day=60),
        Scope("agent", "awilu-1"): Quota(max_tokens_per_day=3000, max_requests_per_day=30),
    })
    write_policy_snapshot(path, policies, version)
    return policies


def test_snapshot_roundtrip(tmp_path):
    path = tmp_path / "hisabu-policy.json"
    policies = _snapshot(path)
    loaded, version = read_policy_snapshot(path)
    assert version == "shared-1"
    assert loaded[Scope("agent", "awilu-1")].max_requests_per_day == 30
    assert loaded[Scope("subsystem", "harness")].max_tokens_per_day == 6000
    assert json.loads(path.read_text())["version"] == "shared-1"


def test_readonly_idu_keeps_shared_version(tmp_path):
    path = tmp_path / "hisabu-policy.json"
    _snapshot(path)
    db = tmp_path / "hisabu.sqlite"
    q = QuotaStore(db, policy_snapshot=path)
    r = q.reserve("awilu-1", 10)
    assert r.estimated_tokens == 10
    assert q._hisabu.policy_version == "shared-1"
    # second client opened with the same snapshot sees the same version
    q2 = QuotaStore(db, policy_snapshot=path)
    q2.mark_sent(r.reservation_id)
    assert q2._hisabu.policy_version == "shared-1"


def test_snapshot_missing_agent_fails_closed(tmp_path):
    path = tmp_path / "hisabu-policy.json"
    _snapshot(path)
    q = QuotaStore(tmp_path / "hisabu.sqlite", policy_snapshot=path)
    with pytest.raises(QuotaStoreUnavailable):
        q.reserve("unknown-agent", 10)


def test_bad_snapshot_shape(tmp_path):
    path = tmp_path / "bad.json"
    path.write_text("{}")
    with pytest.raises(InvalidConfig):
        read_policy_snapshot(path)
