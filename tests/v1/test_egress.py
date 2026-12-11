"""core#3b: lease, reservation, ledger, effect_id, epoch."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from massaru.egress import (Conflict, EgressError, EgressGateway, QuotaExceeded,
                           StaleEpoch, effect_id)


def gw(tmp_path: Path, **kw) -> EgressGateway:
    options = {"current_epoch": 7, "max_tokens": 100,
               "max_cost_rub": 10.0, "reservation_ttl_s": 60}
    options.update(kw)
    return EgressGateway(tmp_path, **options)


def test_lease_conflict_and_release(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner-a", ttl_s=60)
    with pytest.raises(Conflict) as exc:
        g.acquire_lease("a1", "openai", "m1", "owner-b", ttl_s=60)
    assert exc.value.status == 409
    g.release_lease(lease.lease_id, "owner-a")
    again = g.acquire_lease("a1", "openai", "m1", "owner-b", ttl_s=60)
    assert again.owner == "owner-b"


def test_lease_renew_and_owner_check(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner-a", ttl_s=60, now=1000)
    renewed = g.renew_lease(lease.lease_id, "owner-a", ttl_s=120, now=1010)
    assert renewed.expires_at == 1130
    with pytest.raises(Conflict):
        g.renew_lease(lease.lease_id, "other", now=1010)


def test_reservation_quota_and_cancel(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner")
    first = g.reserve(lease.lease_id, 80, 5.0)
    with pytest.raises(QuotaExceeded):
        g.reserve(lease.lease_id, 30, 1.0)
    g.cancel_reservation(first.reservation_id)
    second = g.reserve(lease.lease_id, 90, 9.0)
    assert second.reservation_id != first.reservation_id


def test_reservation_expiry_returns_budget(tmp_path: Path) -> None:
    g = gw(tmp_path, reservation_ttl_s=1)
    lease = g.acquire_lease("a1", "openai", "m1", "owner", now=1000)
    reservation = g.reserve(lease.lease_id, 90, 9.0, now=1000)
    assert g.expire_reservations(now=1002) == 1
    with pytest.raises(Conflict):
        g.commit(reservation.reservation_id, epoch=7, effect="e0",
                 prompt_tokens=1, completion_tokens=1, cost_rub=0.1,
                 request_id="r0", now=1002)


def test_commit_ledger_and_dedupe(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner")
    r1 = g.reserve(lease.lease_id, 20, 1.0)
    entry = g.commit(r1.reservation_id, epoch=7, effect="e1",
                     prompt_tokens=5, completion_tokens=7, cost_rub=0.5,
                     request_id="r1")
    assert entry["prompt_tokens"] == 5 and entry["completion_tokens"] == 7
    assert g.usage("e1")["cost_rub"] == 0.5

    r2 = g.reserve(lease.lease_id, 20, 1.0)
    duplicate = g.commit(r2.reservation_id, epoch=7, effect="e1",
                         prompt_tokens=5, completion_tokens=7, cost_rub=0.5,
                         request_id="r2")
    assert duplicate["duplicate"] is True
    totals = json.loads((tmp_path / "usage.json").read_text())["totals"]
    assert totals["tokens"] == 12 and totals["cost_rub"] == 0.5
    ledger = list((tmp_path / "usage").glob("*.jsonl"))
    assert ledger and "prompt_text" not in ledger[0].read_text(encoding="utf-8")


def test_stale_epoch_rejected(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner")
    r = g.reserve(lease.lease_id, 10, 1.0)
    with pytest.raises(StaleEpoch) as exc:
        g.commit(r.reservation_id, epoch=6, effect="e2", prompt_tokens=1,
                 completion_tokens=1, cost_rub=0.1, request_id="r")
    assert exc.value.status == 409
    assert not (tmp_path / "usage").exists() or not list((tmp_path / "usage").glob("*.jsonl"))


def test_overrun_flag(tmp_path: Path) -> None:
    g = gw(tmp_path)
    lease = g.acquire_lease("a1", "openai", "m1", "owner")
    r = g.reserve(lease.lease_id, 5, 1.0)
    entry = g.commit(r.reservation_id, epoch=7, effect="e3", prompt_tokens=10,
                     completion_tokens=10, cost_rub=2.0, request_id="r")
    assert entry["overrun"] is True


def test_effect_id_deterministic_and_epoch_sensitive() -> None:
    a = effect_id("a1", "openai", "m1", "digest", 7)
    b = effect_id("a1", "openai", "m1", "digest", 7)
    c = effect_id("a1", "openai", "m1", "digest", 8)
    assert a == b and a != c
    with pytest.raises(EgressError):
        effect_id("a1", "openai", "m1", "", 7)


def test_reconcile_expires_stale_lease_and_reservation(tmp_path: Path) -> None:
    g = gw(tmp_path, reservation_ttl_s=1)
    lease = g.acquire_lease("a1", "openai", "m1", "owner", ttl_s=1, now=1000)
    g.reserve(lease.lease_id, 10, 1.0, now=1000)
    assert g.reconcile(now=1002) == {"leases_expired": 1,
                                     "reservations_expired": 1}
    # после reconcile тот же ключ снова свободен
    assert g.acquire_lease("a1", "openai", "m1", "other", now=1002).owner == "other"
