"""kisib capability broker: issue/verify/revoke/durable/expiry."""

from __future__ import annotations

import time

from massaru.kisib_caps import CapabilityStore, CapError
import pytest


def test_issue_verify(tmp_path):
    caps = CapabilityStore(tmp_path / "caps.jsonl")
    issued = caps.issue("e1", ["read", "write"], ttl=60, actor="test")
    token = issued["token"]
    assert caps.verify(token, "e1", "read") is True
    assert caps.verify(token, "e1", "write") is True
    assert caps.verify(token, "e1", "shred") is False
    assert caps.verify(token, "e2", "read") is False
    assert caps.verify("bad", "e1", "read") is False


def test_revoke_and_durability(tmp_path):
    path = tmp_path / "caps.jsonl"
    caps = CapabilityStore(path)
    issued = caps.issue("e1", ["read"], ttl=60)
    token = issued["token"]
    assert caps.revoke(issued["cap_id"]) is True
    assert caps.verify(token, "e1", "read") is False

    again = CapabilityStore(path)  # «рестарт»
    assert again.verify(token, "e1", "read") is False


def test_expiry(tmp_path):
    caps = CapabilityStore(tmp_path / "c.jsonl")
    issued = caps.issue("e1", ["read"], ttl=0)
    assert caps.verify(issued["token"], "e1", "read") is False


def test_unknown_op_rejected(tmp_path):
    caps = CapabilityStore()
    with pytest.raises(CapError):
        caps.issue("e1", ["delete"])


def test_revoke_epishu(tmp_path):
    caps = CapabilityStore()
    a = caps.issue("e1", ["read"])
    b = caps.issue("e1", ["write"])
    assert caps.revoke_epishu("e1") == 2
    assert caps.verify(a["token"], "e1", "read") is False
    assert caps.verify(b["token"], "e1", "write") is False


def test_revoke_by_other_instance_visible(tmp_path):
    """Отзыв через другой экземпляр (CLI) виден сервису без рестарта."""
    path = tmp_path / "caps.jsonl"
    service = CapabilityStore(path)
    issued = service.issue("e1", ["read"], ttl=60)
    cli = CapabilityStore(path)
    assert cli.revoke(issued["cap_id"]) is True
    assert service.verify(issued["token"], "e1", "read") is False
