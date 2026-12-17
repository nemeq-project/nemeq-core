"""Контракт Hisabu: reserve/commit/abort/sweep/reconcile, лимиты, TTL, версии."""

from __future__ import annotations

import math
import sqlite3
from datetime import datetime, timezone

import pytest

from hisabu import (
    MAX_INT,
    DbBusy,
    Hisabu,
    InvalidConfig,
    InvalidUsage,
    Policies,
    PolicyMissing,
    PolicyStale,
    Quota,
    QuotaExceeded,
    ReservationConflict,
    ReservationExpired,
    ReservationUnknown,
    Usage,
    encode_scope_chain,
)
from tests.hisabu.helpers import (
    AGENT,
    CHAIN,
    INCARNATION,
    INSTALLATION,
    OTHER_AGENT,
    SHORT_CHAIN,
    SUBSYSTEM,
    Clock,
    make_hisabu,
    make_policies,
)



def _ledger_rows(h: Hisabu) -> list[sqlite3.Row]:
    conn = sqlite3.connect(str(h.path))
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute("SELECT * FROM ledger ORDER BY seq").fetchall()
    finally:
        conn.close()


def test_reserve_commit_ledger_and_usage(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    reservation = h.reserve(
        call_id="req-1",
        attempt_id=0,
        scope_chain=CHAIN,
        estimated_tokens=100,
    )
    assert reservation.state == "reserved"
    assert reservation.call_id == "req-1"
    assert reservation.attempt_id == 0
    assert reservation.attempt_key == "req-1:0"
    assert reservation.agent == AGENT.id
    assert reservation.incarnation == INCARNATION.id
    assert reservation.estimated_tokens == 100
    assert reservation.policy_version == "v1"
    assert reservation.expires_at == pytest.approx(clock.now + h.default_ttl_s)

    h.mark_sent(reservation.reservation_id)
    usage = Usage(
        prompt_tokens=10,
        completion_tokens=5,
        reasoning_tokens=2,
        cached_tokens=3,
        cost=0.25,
        currency="RUB",
    )
    h.commit(reservation.reservation_id, usage=usage, pricing_version="p1")

    summary = h.usage(AGENT)
    assert summary.requests == 1
    assert summary.prompt_tokens == 10
    assert summary.completion_tokens == 5
    assert summary.reasoning_tokens == 2
    assert summary.cached_tokens == 3
    assert summary.total_tokens == 17
    assert summary.cost == 0.25
    assert summary.currency == "RUB"
    assert summary.reserved_requests == 0
    assert summary.reserved_tokens == 0
    assert summary.policy_version == "v1"
    assert h.usage(INSTALLATION).total_tokens == 17
    assert h.usage(OTHER_AGENT).requests == 0

    rows = _ledger_rows(h)
    assert len(rows) == 1
    row = rows[0]
    assert row["reservation_id"] == reservation.reservation_id
    assert row["call_id"] == "req-1"
    assert row["attempt_key"] == "req-1:0"
    assert row["egress_call_id"] is None
    assert row["legacy_ref"] is None
    assert row["scope_chain"] == encode_scope_chain(CHAIN)
    assert (row["tokens_prompt"], row["tokens_completion"], row["tokens_reasoning"]) == (10, 5, 2)
    assert row["tokens_cached"] == 3
    assert row["total_tokens"] == 17
    assert row["requests"] == 1
    assert row["cost"] == 0.25
    assert row["currency"] == "RUB"
    assert row["pricing_version"] == "p1"
    assert row["policy_version"] == "v1"
    assert row["outcome"] == "ok"

    # Ретрай reserve/commit не создаёт второй резерв и вторую строку ledger.
    with pytest.raises(ReservationConflict):
        h.reserve(call_id="req-1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=999)
    again = h.reserve(
        call_id="req-1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=100
    )
    assert again.reservation_id == reservation.reservation_id
    assert again.state == "committed"
    assert again.estimated_tokens == 100
    h.commit(reservation.reservation_id, usage=usage, pricing_version="p1")
    assert len(_ledger_rows(h)) == 1
    assert h.usage(AGENT).requests == 1
    with pytest.raises(ReservationConflict):
        h.commit(
            reservation.reservation_id,
            usage=Usage(prompt_tokens=11),
            pricing_version="p1",
        )
    with pytest.raises(ReservationConflict):
        h.commit(reservation.reservation_id, usage=usage, pricing_version="p2")


def test_idempotent_attempt_and_new_attempt(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    first = h.reserve(call_id="same", attempt_id=0, scope_chain=SHORT_CHAIN, estimated_tokens=100)
    retry = h.reserve(call_id="same", attempt_id=0, scope_chain=SHORT_CHAIN, estimated_tokens=100)
    assert retry.reservation_id == first.reservation_id
    assert retry.attempt_key == "same:0"
    assert h.usage(AGENT).reserved_requests == 1
    assert h.usage(AGENT).reserved_tokens == 100

    second = h.reserve(call_id="same", attempt_id=1, scope_chain=SHORT_CHAIN, estimated_tokens=50)
    assert second.reservation_id != first.reservation_id
    assert second.attempt_key == "same:1"
    assert h.usage(AGENT).reserved_requests == 2
    assert h.usage(AGENT).reserved_tokens == 150

    h.mark_sent(first.reservation_id)
    h.commit(first.reservation_id, usage=Usage(prompt_tokens=10))
    assert h.usage(AGENT).requests == 1
    assert h.usage(AGENT).reserved_requests == 1
    assert h.usage(AGENT).reserved_tokens == 50
    with pytest.raises(ReservationConflict):
        h.reserve(call_id="same", attempt_id=0, scope_chain=SHORT_CHAIN, estimated_tokens=1)
    again = h.reserve(call_id="same", attempt_id=0, scope_chain=SHORT_CHAIN, estimated_tokens=100)
    assert again.reservation_id == first.reservation_id
    assert again.state == "committed"


def test_quota_chain_parent_limit_and_child_limit(tmp_path, clock):
    parent_db = tmp_path / "parent"
    parent = make_hisabu(
        parent_db,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN,
            tokens_day=100,
            requests_day=None,
            tokens_call=None,
            overrides={AGENT: Quota(max_tokens_per_day=1000)},
        ),
    )
    parent.reserve(call_id="p1", scope_chain=SHORT_CHAIN, estimated_tokens=60)
    with pytest.raises(QuotaExceeded) as exc:
        parent.reserve(call_id="p2", scope_chain=SHORT_CHAIN, estimated_tokens=50)
    assert exc.value.scope == INSTALLATION
    assert exc.value.metric == "tokens_per_day"
    assert exc.value.used == 60
    assert exc.value.requested == 50
    assert exc.value.retry_after is not None
    assert parent.usage(INSTALLATION).reserved_requests == 1
    assert parent.usage(INSTALLATION).reserved_tokens == 60

    child_db = tmp_path / "child"
    child = make_hisabu(
        child_db,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN,
            tokens_day=10_000,
            requests_day=None,
            tokens_call=None,
            overrides={AGENT: Quota(max_tokens_per_day=100)},
        ),
    )
    child.reserve(call_id="c1", scope_chain=SHORT_CHAIN, estimated_tokens=60)
    with pytest.raises(QuotaExceeded) as exc:
        child.reserve(call_id="c2", scope_chain=SHORT_CHAIN, estimated_tokens=50)
    assert exc.value.scope == AGENT
    assert exc.value.metric == "tokens_per_day"
    assert exc.value.used == 60
    assert exc.value.requested == 50


def test_max_tokens_per_call_exact_and_zero(tmp_path, clock):
    h = make_hisabu(
        tmp_path / "percall",
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN,
            tokens_day=None,
            requests_day=None,
            tokens_call=100,
        ),
    )
    h.reserve(call_id="ok", scope_chain=SHORT_CHAIN, estimated_tokens=100)
    with pytest.raises(QuotaExceeded) as exc:
        h.reserve(call_id="too-many", scope_chain=SHORT_CHAIN, estimated_tokens=101)
    assert exc.value.metric == "max_tokens_per_call"
    assert exc.value.used == 0
    assert exc.value.requested == 101
    assert exc.value.retry_after is None

    zero = make_hisabu(
        tmp_path / "zero",
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN,
            tokens_day=None,
            requests_day=None,
            tokens_call=0,
        ),
    )
    zero.reserve(call_id="zero-ok", scope_chain=SHORT_CHAIN, estimated_tokens=0)
    with pytest.raises(QuotaExceeded):
        zero.reserve(call_id="zero-no", scope_chain=SHORT_CHAIN, estimated_tokens=1)

    unlimited = make_hisabu(
        tmp_path / "unlimited",
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN,
            tokens_day=None,
            requests_day=None,
            tokens_call=None,
        ),
    )
    unlimited.reserve(call_id="big", scope_chain=SHORT_CHAIN, estimated_tokens=10**12)


def test_policy_missing_fail_closed(tmp_path, clock):
    no_policies = Hisabu(tmp_path / "none" / "hisabu.sqlite", clock=clock)
    with pytest.raises(PolicyMissing) as exc:
        no_policies.reserve(call_id="x", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.scope is None
    assert no_policies.usage(AGENT).reserved_requests == 0

    incomplete = make_hisabu(
        tmp_path / "incomplete",
        clock=clock,
        policies=Policies({scope: Quota() for scope in CHAIN if scope != INCARNATION}),
    )
    with pytest.raises(PolicyMissing) as exc:
        incomplete.reserve(call_id="x", scope_chain=CHAIN, estimated_tokens=1)
    assert exc.value.scope == INCARNATION

    only_agent = make_hisabu(
        tmp_path / "only-agent",
        clock=clock,
        policies=Policies({AGENT: Quota()}),
    )
    with pytest.raises(PolicyMissing) as exc:
        only_agent.reserve(call_id="x", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.scope == INSTALLATION


def test_policy_version_recorded_and_stale_snapshot(tmp_path, clock):
    h1 = make_hisabu(tmp_path / "versions", clock=clock, policy_version="v1")
    existing = h1.reserve(call_id="old", scope_chain=SHORT_CHAIN, estimated_tokens=10)

    h2 = Hisabu(
        h1.path,
        policies=make_policies(tokens_day=5000),
        policy_version="v2",
        clock=clock,
    )
    # Конструктор не перезаписывает версию в БД: новый снапшот — через set_policies.
    with pytest.raises(PolicyStale) as exc:
        h2.reserve(call_id="new", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.current == "v2" and exc.value.expected == "v1"
    h2.set_policies(make_policies(tokens_day=5000), version="v2")

    with pytest.raises(PolicyStale) as exc:
        h1.reserve(call_id="stale", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.current == "v1" and exc.value.expected == "v2"
    # Ретрай уже созданного резерва остаётся идемпотентным.
    assert h1.reserve(call_id="old", scope_chain=SHORT_CHAIN, estimated_tokens=10).reservation_id == (
        existing.reservation_id
    )

    fresh = h2.reserve(call_id="new", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert fresh.policy_version == "v2"
    h1.mark_sent(existing.reservation_id)
    h1.commit(existing.reservation_id, usage=Usage(prompt_tokens=4))
    h2.commit(fresh.reservation_id, usage=Usage(prompt_tokens=2))
    rows = _ledger_rows(h1)
    assert [row["policy_version"] for row in rows] == ["v1", "v2"]
    assert h1.usage(AGENT).requests == 2


def test_revoke_and_lowered_limit(tmp_path, clock):
    h = make_hisabu(
        tmp_path,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=100, requests_day=None, tokens_call=None
        ),
        policy_version="v1",
    )
    old = h.reserve(call_id="old", scope_chain=SHORT_CHAIN, estimated_tokens=80)
    h.set_policies(
        make_policies(
            chain=SHORT_CHAIN, tokens_day=0, requests_day=None, tokens_call=None
        ),
        version="v2",
    )
    with pytest.raises(QuotaExceeded):
        h.reserve(call_id="revoked", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    h.mark_sent(old.reservation_id)
    h.commit(old.reservation_id, usage=Usage(prompt_tokens=80))
    assert h.usage(AGENT).total_tokens == 80
    assert h.usage(AGENT).policy_version == "v2"

    h.set_policies(
        make_policies(
            chain=SHORT_CHAIN, tokens_day=50, requests_day=None, tokens_call=None
        ),
        version="v3",
    )
    with pytest.raises(QuotaExceeded) as exc:
        h.reserve(call_id="still-over", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.metric == "tokens_per_day"
    assert exc.value.used == 80
    assert exc.value.requested == 1


def test_utc_midnight_window_and_retry_after(tmp_path):
    midnight = datetime(2027, 1, 15, tzinfo=timezone.utc).timestamp()
    clock = Clock(midnight + 86_400 - 10)

    h = make_hisabu(
        tmp_path / "window",
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=None, requests_day=1, tokens_call=None
        ),
    )
    first = h.reserve(call_id="before", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    h.mark_sent(first.reservation_id)
    h.commit(first.reservation_id, usage=Usage(prompt_tokens=1))
    with pytest.raises(QuotaExceeded) as exc:
        h.reserve(call_id="denied", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.metric == "requests_per_day"
    assert exc.value.used == 1
    assert exc.value.requested == 1
    assert exc.value.retry_after == pytest.approx(10.0, abs=0.01)
    clock.advance(20)
    h.reserve(call_id="after", scope_chain=SHORT_CHAIN, estimated_tokens=1)

    clock2 = Clock(midnight + 86_400 - 10)
    cross = make_hisabu(
        tmp_path / "cross",
        clock=clock2,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=100, requests_day=None, tokens_call=None
        ),
    )
    cross.reserve(call_id="before", scope_chain=SHORT_CHAIN, estimated_tokens=60)
    clock2.advance(20)
    with pytest.raises(QuotaExceeded) as exc:
        cross.reserve(call_id="after", scope_chain=SHORT_CHAIN, estimated_tokens=50)
    assert exc.value.used == 60
    assert exc.value.requested == 50


def test_abort_commit_idempotency_and_state_rules(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    aborted = h.reserve(call_id="aborted", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.abort(aborted.reservation_id, reason="provider not called")
    assert h.reserve(call_id="aborted", scope_chain=SHORT_CHAIN, estimated_tokens=10).state == (
        "aborted"
    )
    h.abort(aborted.reservation_id)  # идемпотентно
    with pytest.raises(ReservationConflict):
        h.commit(aborted.reservation_id, usage=Usage())
    with pytest.raises(ReservationConflict):
        h.mark_sent(aborted.reservation_id)
    assert h.usage(AGENT).requests == 0

    sent = h.reserve(call_id="sent", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.mark_sent(sent.reservation_id)
    with pytest.raises(ReservationConflict):
        h.abort(sent.reservation_id)
    assert h.reserve(call_id="sent", scope_chain=SHORT_CHAIN, estimated_tokens=10).state == "sent"

    done = h.reserve(call_id="done", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.commit(done.reservation_id, usage=Usage(prompt_tokens=5))
    h.commit(done.reservation_id, usage=Usage(prompt_tokens=5))  # идемпотентно
    assert h.usage(AGENT).requests == 1
    with pytest.raises(ReservationConflict):
        h.commit(done.reservation_id, usage=Usage(prompt_tokens=6))
    with pytest.raises(ReservationConflict):
        h.commit(done.reservation_id, usage=Usage(prompt_tokens=5), pricing_version="p2")
    with pytest.raises(ReservationConflict):
        h.abort(done.reservation_id)
    with pytest.raises(ReservationConflict):
        h.mark_sent(done.reservation_id)

    for action in (h.abort, h.mark_sent):
        with pytest.raises(ReservationUnknown):
            action("res_does_not_exist")
    with pytest.raises(ReservationUnknown):
        h.commit("res_does_not_exist", usage=Usage())


def test_sweep_expires_reserved_and_unknown_holds_slot(tmp_path, clock):
    h = make_hisabu(
        tmp_path,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=100, requests_day=None, tokens_call=None
        ),
    )
    expired = h.reserve(
        call_id="expired", scope_chain=SHORT_CHAIN, estimated_tokens=60, ttl_s=120
    )
    clock.advance(121)
    swept = h.sweep()
    assert [(item.reservation_id, item.state) for item in swept] == [
        (expired.reservation_id, "expired")
    ]
    with pytest.raises(ReservationExpired):
        h.commit(expired.reservation_id, usage=Usage(prompt_tokens=1))
    with pytest.raises(ReservationExpired):
        h.abort(expired.reservation_id)
    with pytest.raises(ReservationExpired):
        h.mark_sent(expired.reservation_id)
    assert h.sweep() == []

    sent = h.reserve(
        call_id="sent", scope_chain=SHORT_CHAIN, estimated_tokens=100, ttl_s=120
    )
    h.mark_sent(sent.reservation_id)
    clock.advance(121)
    swept = h.sweep()
    assert [(item.reservation_id, item.state) for item in swept] == [
        (sent.reservation_id, "unknown")
    ]
    with pytest.raises(QuotaExceeded) as exc:
        h.reserve(call_id="blocked", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert exc.value.used == 100
    assert h.usage(AGENT).reserved_tokens == 100
    h.commit(sent.reservation_id, usage=Usage(prompt_tokens=40))
    assert h.usage(AGENT).requests == 1
    assert h.usage(AGENT).total_tokens == 40
    assert _ledger_rows(h)[-1]["outcome"] == "reconciled"
    clock.advance(1)
    h.reserve(call_id="now-ok", scope_chain=SHORT_CHAIN, estimated_tokens=1)


def test_late_commit_without_explicit_sweep(tmp_path, clock):
    h = make_hisabu(
        tmp_path,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=None, requests_day=None, tokens_call=None
        ),
    )
    late_sent = h.reserve(call_id="late-sent", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.mark_sent(late_sent.reservation_id)
    clock.advance(301)
    h.commit(late_sent.reservation_id, usage=Usage(prompt_tokens=3))
    assert _ledger_rows(h)[0]["outcome"] == "reconciled"

    late_reserved = h.reserve(
        call_id="late-reserved", scope_chain=SHORT_CHAIN, estimated_tokens=10
    )
    clock.advance(301)
    with pytest.raises(ReservationExpired):
        h.commit(late_reserved.reservation_id, usage=Usage(prompt_tokens=1))
    assert h.reserve(call_id="late-reserved", scope_chain=SHORT_CHAIN, estimated_tokens=10).state == (
        "expired"
    )

    mark_after = h.reserve(call_id="mark-after", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    clock.advance(301)
    with pytest.raises(ReservationExpired):
        h.mark_sent(mark_after.reservation_id)
    assert h.reserve(call_id="mark-after", scope_chain=SHORT_CHAIN, estimated_tokens=10).state == (
        "expired"
    )

    sent_abort = h.reserve(call_id="sent-abort", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.mark_sent(sent_abort.reservation_id)
    clock.advance(301)
    with pytest.raises(ReservationConflict):
        h.abort(sent_abort.reservation_id)

    abort_after = h.reserve(call_id="abort-after", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    clock.advance(301)
    with pytest.raises(ReservationExpired):
        h.abort(abort_after.reservation_id)

    reconcile_after = h.reserve(
        call_id="reconcile-after", scope_chain=SHORT_CHAIN, estimated_tokens=10
    )
    clock.advance(301)
    with pytest.raises(ReservationExpired):
        h.reconcile(
            reconcile_after.reservation_id,
            outcome="consumed",
            usage=Usage(prompt_tokens=1),
        )
    assert len(_ledger_rows(h)) == 1


def test_reconcile_unknown_consumed_and_not_consumed(tmp_path, clock):
    h = make_hisabu(
        tmp_path,
        clock=clock,
        policies=make_policies(
            chain=SHORT_CHAIN, tokens_day=None, requests_day=None, tokens_call=None
        ),
    )
    unknown = h.reserve(call_id="unknown", scope_chain=SHORT_CHAIN, estimated_tokens=50)
    h.mark_sent(unknown.reservation_id)
    clock.advance(301)
    assert h.sweep()[0].state == "unknown"
    h.reconcile(unknown.reservation_id, outcome="consumed", usage=Usage(prompt_tokens=5))
    assert h.usage(AGENT).requests == 1
    assert h.usage(AGENT).total_tokens == 5
    assert _ledger_rows(h)[0]["outcome"] == "reconciled"
    h.reconcile(unknown.reservation_id, outcome="consumed", usage=Usage(prompt_tokens=5))
    with pytest.raises(ReservationConflict):
        h.reconcile(unknown.reservation_id, outcome="consumed", usage=Usage(prompt_tokens=6))
    with pytest.raises(ReservationConflict):
        h.reconcile(unknown.reservation_id, outcome="not_consumed")

    free = h.reserve(call_id="free", scope_chain=SHORT_CHAIN, estimated_tokens=50)
    h.mark_sent(free.reservation_id)
    clock.advance(301)
    h.sweep()
    h.reconcile(free.reservation_id, outcome="not_consumed")
    h.reconcile(free.reservation_id, outcome="not_consumed")  # идемпотентно
    assert h.reserve(call_id="free", scope_chain=SHORT_CHAIN, estimated_tokens=50).state == (
        "expired"
    )
    with pytest.raises(ReservationExpired):
        h.commit(free.reservation_id, usage=Usage())
    with pytest.raises(ReservationExpired):
        h.reconcile(free.reservation_id, outcome="consumed", usage=Usage())

    active = h.reserve(call_id="active", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.mark_sent(active.reservation_id)
    with pytest.raises(ReservationConflict):
        h.reconcile(active.reservation_id, outcome="consumed", usage=Usage())
    with pytest.raises(ReservationConflict):
        h.reconcile(active.reservation_id, outcome="not_consumed")

    late_sent = h.reserve(call_id="late-sent", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h.mark_sent(late_sent.reservation_id)
    clock.advance(301)
    h.reconcile(late_sent.reservation_id, outcome="consumed", usage=Usage(prompt_tokens=2))
    assert h.usage(AGENT).requests == 2

    with pytest.raises(InvalidConfig):
        h.reconcile(late_sent.reservation_id, outcome="maybe", usage=Usage())
    with pytest.raises(InvalidUsage):
        h.reconcile(unknown.reservation_id, outcome="consumed")
    with pytest.raises(InvalidUsage):
        h.reconcile(free.reservation_id, outcome="not_consumed", usage=Usage(prompt_tokens=1))
    with pytest.raises(ReservationUnknown):
        h.reconcile("res_missing", outcome="not_consumed")


def test_usage_since_scope_and_reserved_counts(tmp_path, clock):
    h = make_hisabu(
        tmp_path,
        clock=clock,
        policies=make_policies(
            chain=CHAIN, tokens_day=None, requests_day=None, tokens_call=None
        ),
    )
    first = h.reserve(call_id="one", scope_chain=CHAIN, estimated_tokens=10)
    h.mark_sent(first.reservation_id)
    h.commit(
        first.reservation_id,
        usage=Usage(prompt_tokens=10, cost=1.0, currency="RUB"),
    )
    clock.advance(100)
    second = h.reserve(call_id="two", scope_chain=CHAIN, estimated_tokens=10)
    h.mark_sent(second.reservation_id)
    h.commit(
        second.reservation_id,
        usage=Usage(prompt_tokens=20, cost=2.0, currency="RUB"),
    )
    reserved = h.reserve(call_id="three", scope_chain=CHAIN, estimated_tokens=30)

    all_usage = h.usage(AGENT)
    assert all_usage.requests == 2
    assert all_usage.total_tokens == 30
    assert all_usage.cost == 3.0
    assert all_usage.currency == "RUB"
    assert all_usage.reserved_requests == 1
    assert all_usage.reserved_tokens == 30
    assert all_usage.policy_version == "v1"

    window = h.usage(AGENT, since=clock.now - 50)
    assert window.requests == 1
    assert window.total_tokens == 20
    assert window.reserved_requests == 1  # reserved_* — текущие активные резервы
    assert window.reserved_tokens == 30
    assert h.usage(INSTALLATION).total_tokens == 30
    assert h.usage(OTHER_AGENT).total_tokens == 0
    assert h.reserve(call_id="three", scope_chain=CHAIN, estimated_tokens=30).reservation_id == (
        reserved.reservation_id
    )


def test_ttl_and_config_validation(tmp_path, clock):
    with pytest.raises(InvalidConfig):
        Hisabu(
            tmp_path / "bad-ttl" / "hisabu.sqlite",
            policies=make_policies(),
            default_ttl_s=100,
            max_call_timeout_s=120,
            clock=clock,
        )
    h = make_hisabu(tmp_path / "ttl", clock=clock)
    with pytest.raises(InvalidConfig):
        h.reserve(call_id="short", scope_chain=CHAIN, estimated_tokens=1, ttl_s=119)
    reservation = h.reserve(
        call_id="exact", scope_chain=CHAIN, estimated_tokens=1, ttl_s=120
    )
    assert reservation.expires_at == pytest.approx(clock.now + 120)
    for bad in (-1, math.nan, math.inf, True):
        with pytest.raises(InvalidConfig):
            h.reserve(call_id="bad-ttl", scope_chain=CHAIN, estimated_tokens=1, ttl_s=bad)
    with pytest.raises(InvalidConfig):
        h.reserve(call_id="bad-ttl", scope_chain=CHAIN, estimated_tokens=1, ttl_s="120")
    for bad in (-1, True, 1.5):
        with pytest.raises(InvalidConfig):
            Hisabu(
                tmp_path / f"bad-busy-{bad}" / "hisabu.sqlite",
                policies=make_policies(),
                busy_timeout_ms=bad,
                clock=clock,
            )


def test_invalid_usage_inputs_leave_no_rows(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    for value in (-1, True, 1.5, MAX_INT + 1):
        with pytest.raises(InvalidUsage):
            h.reserve(call_id="bad", scope_chain=CHAIN, estimated_tokens=value)
    for call_id in ("", "a" * 513, "bad\nid", 1):
        with pytest.raises(InvalidUsage):
            h.reserve(call_id=call_id, scope_chain=CHAIN, estimated_tokens=1)
    for attempt in (-1, True, 1.5):
        with pytest.raises(InvalidUsage):
            h.reserve(call_id="bad-attempt", attempt_id=attempt, scope_chain=CHAIN, estimated_tokens=1)
    with pytest.raises(InvalidConfig):
        h.reserve(call_id="bad-chain", scope_chain=(AGENT,), estimated_tokens=1)
    assert h.usage(AGENT).requests == 0
    assert h.usage(AGENT).reserved_requests == 0

    good = h.reserve(call_id="good", scope_chain=CHAIN, estimated_tokens=1)
    h.mark_sent(good.reservation_id)
    with pytest.raises(InvalidUsage):
        h.commit(good.reservation_id, usage=object())  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.commit(good.reservation_id, usage=Usage(), pricing_version=1)  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.abort(good.reservation_id, reason=1)  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.set_policies(make_policies(), version=1)  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.set_policies(None, version="v2")  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.usage(AGENT, since=math.inf)
    with pytest.raises(InvalidConfig):
        h.usage("agent")  # type: ignore[arg-type]
    with pytest.raises(InvalidConfig):
        h.sweep(now=math.nan)
    h.commit(good.reservation_id, usage=Usage(prompt_tokens=1))
    assert h.usage(AGENT).requests == 1


def test_ledger_has_no_prompt_text_or_message_columns(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock)
    r = h.reserve(call_id="secret-call", scope_chain=SHORT_CHAIN, estimated_tokens=5)
    h.commit(r.reservation_id, usage=Usage(prompt_tokens=2), pricing_version="p1")
    conn = sqlite3.connect(str(h.path))
    try:
        ledger_columns = {row[1] for row in conn.execute("PRAGMA table_info(ledger)")}
        reservation_columns = {
            row[1] for row in conn.execute("PRAGMA table_info(reservations)")
        }
    finally:
        conn.close()
    assert {"seq", "ts", "reservation_id", "attempt_key", "scope_chain", "total_tokens",
            "pricing_version", "policy_version", "outcome"} <= ledger_columns
    assert {"text", "messages", "prompt", "response"} & ledger_columns == set()
    assert {"reservation_id", "call_id", "attempt_id", "scope_chain", "state",
            "expires_at", "policy_version"} <= reservation_columns


def test_db_busy_and_retry(tmp_path, clock):
    h = make_hisabu(tmp_path, clock=clock, busy_timeout_ms=50)
    blocker = sqlite3.connect(str(h.path), isolation_level=None, timeout=0)
    try:
        blocker.execute("BEGIN IMMEDIATE")
        with pytest.raises(DbBusy) as exc:
            h.reserve(
                call_id="busy", scope_chain=SHORT_CHAIN, estimated_tokens=1
            )
        assert exc.value.retryable is True
        assert exc.value.code == "DbBusy"
        blocker.execute("ROLLBACK")
    finally:
        blocker.close()
    reservation = h.reserve(call_id="busy", scope_chain=SHORT_CHAIN, estimated_tokens=1)
    assert reservation.state == "reserved"


def test_two_instances_share_one_ledger(tmp_path, clock):
    h1 = make_hisabu(tmp_path / "shared", clock=clock)
    h2 = Hisabu(
        h1.path,
        policies=make_policies(),
        policy_version="v1",
        clock=clock,
    )
    r1 = h1.reserve(call_id="r1", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h1.commit(r1.reservation_id, usage=Usage(prompt_tokens=10))
    assert h2.usage(AGENT).requests == 1
    r2 = h2.reserve(call_id="r2", scope_chain=SHORT_CHAIN, estimated_tokens=10)
    h2.commit(r2.reservation_id, usage=Usage(prompt_tokens=5))
    assert h1.usage(AGENT).requests == 2
    assert h1.usage(AGENT).total_tokens == 15
    assert len(_ledger_rows(h1)) == 2


def test_reserve_same_key_different_params_is_conflict(tmp_path):
    """Повтор (call_id, attempt_id) с другим estimated_tokens/scope_chain — конфликт, не обход квоты."""
    clock = Clock()
    h = make_hisabu(tmp_path, clock=clock)
    first = h.reserve(call_id="c-1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=100)
    # тот же ключ и те же параметры — идемпотентно
    again = h.reserve(call_id="c-1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=100)
    assert again.reservation_id == first.reservation_id
    with pytest.raises(ReservationConflict) as exc:
        h.reserve(call_id="c-1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=10)
    assert exc.value.reservation_id == first.reservation_id
    with pytest.raises(ReservationConflict):
        h.reserve(call_id="c-1", attempt_id=0, scope_chain=SHORT_CHAIN, estimated_tokens=100)
    # новый attempt_id — новая платная попытка (резерв создаётся)
    nxt = h.reserve(call_id="c-1", attempt_id=1, scope_chain=CHAIN, estimated_tokens=100)
    assert nxt.reservation_id != first.reservation_id


def test_huge_int_values_raise_hisabu_errors_not_overflow(tmp_path):
    """Огромные int (10**10000) в ttl/часах/cost не роняют OverflowError."""
    clock = Clock()
    h = make_hisabu(tmp_path, clock=clock)
    huge = 10 ** 10000
    with pytest.raises(InvalidConfig):
        h.reserve(call_id="c-h1", attempt_id=0, scope_chain=CHAIN, estimated_tokens=10, ttl_s=huge)
    with pytest.raises(InvalidUsage):
        Usage(cost=huge)
    bad_clock = Hisabu(tmp_path / "badclock.sqlite", policies=make_policies(), clock=lambda: huge)
    with pytest.raises(InvalidConfig):
        bad_clock.reserve(call_id="c-h2", attempt_id=0, scope_chain=CHAIN, estimated_tokens=10)
