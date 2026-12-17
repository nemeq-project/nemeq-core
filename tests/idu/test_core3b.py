"""Тесты core#3b (llm-gateway/awilu-egress): lease, reservation,
usage ledger без текста, детерминированный effect_id + дедуп повтора,
fencing-эпоха (старый epoch → 409).

Мутанты (tests/mutations/core3b.json, tools/mutation_core3b.py):
no lease check, no reservation rollback, no epoch check, ledger with text —
каждый должен падать на конкретном тесте ниже.
"""

from __future__ import annotations

import json
import threading
import urllib.error

import pytest

from conftest import FakeTransport, read_jsonl, read_ledger
from idu.authz import StaticAuthorizer
from idu.effect import EffectStore, args_digest, effect_id
from idu.epoch import EpochGate
from idu.errors import QuotaExceeded, ReservationExpired, ReservationUnknown
from idu.gateway import CallRequest, Gateway
from idu.lease import LeaseConflict, LeaseStore, LeaseUnknown
from idu.quota import Quota, QuotaStore, Usage

DAY = 1_800_000_000.0  # фиксированная метка внутри суток UTC
MSG = [{"role": "user", "content": "сколько будет 2+2"}]


def make_request(**over):
    data = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": MSG,
    }
    data.update(over)
    return CallRequest(**data)


class Clock:
    def __init__(self, start: float = DAY) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


# ---------------------------------------------------------------------------
# LeaseStore: ttl, продление, освобождение, конфликт
# ---------------------------------------------------------------------------


def test_lease_acquire_release():
    clock = Clock()
    store = LeaseStore(clock=clock)
    lease = store.acquire("vera", "routerai", "m1", ttl=10)
    assert lease.agent == "vera"
    assert store.active("routerai", "m1") is lease
    assert store.release(lease.lease_id) is True
    assert store.active("routerai", "m1") is None
    # Повторное освобождение — no-op.
    assert store.release(lease.lease_id) is False


def test_lease_conflict_other_agent():
    clock = Clock()
    store = LeaseStore(clock=clock)
    store.acquire("vera", "routerai", "m1", ttl=10)
    with pytest.raises(LeaseConflict) as exc_info:
        store.acquire("pavel", "routerai", "m1", ttl=10)
    assert exc_info.value.code == "LeaseConflict"
    assert exc_info.value.holder == "vera"
    # Другая пара — не конфликт.
    other = store.acquire("pavel", "routerai", "m2", ttl=10)
    assert other.agent == "pavel"


def test_lease_renew_extends_and_same_agent_refreshes():
    clock = Clock()
    store = LeaseStore(clock=clock, default_ttl_s=10)
    lease = store.acquire("vera", "routerai", "m1")
    clock.now += 5
    renewed = store.renew(lease.lease_id, ttl=20)
    assert renewed.expires_at == DAY + 5 + 20
    # Свой агент — продление, а не конфликт.
    again = store.acquire("vera", "routerai", "m1", ttl=10)
    assert again.lease_id == lease.lease_id
    assert again.expires_at == DAY + 5 + 10
    with pytest.raises(LeaseConflict):
        store.acquire("pavel", "routerai", "m1", ttl=10)


def test_lease_expired_does_not_block_and_renew_of_gone_fails():
    clock = Clock()
    store = LeaseStore(clock=clock)
    lease = store.acquire("vera", "routerai", "m1", ttl=10)
    assert store.get(lease.lease_id) == lease  # живой лиз виден
    clock.now += 11
    assert store.get(lease.lease_id) is None
    with pytest.raises(LeaseUnknown):
        store.renew(lease.lease_id)
    with pytest.raises(LeaseUnknown):
        store.renew("lease_nope")
    # Истёкший лиз не блокирует пару: новый агент берёт её.
    fresh = store.acquire("pavel", "routerai", "m1", ttl=10)
    assert fresh.agent == "pavel"
    assert fresh.lease_id != lease.lease_id


# ---------------------------------------------------------------------------
# Reservation: commit / rollback / истечение
# ---------------------------------------------------------------------------


def _store(tmp_path, clock):
    return QuotaStore(
        tmp_path / "hisabu.sqlite",
        {"vera": Quota(max_tokens_per_day=100)},
        clock=clock,
        max_call_timeout_s=1.0,
    )


def test_reservation_commit_closes_reserve(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    reservation = store.reserve("vera", 80, ttl=10, call_id="c1")
    with pytest.raises(QuotaExceeded):
        store.reserve("vera", 30, ttl=10, call_id="c2")  # 80 активен + 30 > 100
    store.commit(reservation.reservation_id, usage=Usage(prompt_tokens=60))
    # Факт в ledger; активный резерв снят: ровно 100 проходит.
    store.reserve("vera", 40, ttl=10, call_id="c3")


def test_reservation_rollback_frees_quota(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    reservation = store.reserve("vera", 80, ttl=10, call_id="c1")
    with pytest.raises(QuotaExceeded):
        store.reserve("vera", 30, ttl=10, call_id="c2")
    store.abort(reservation.reservation_id)
    # Откачен → место свободно.
    store.reserve("vera", 30, ttl=10, call_id="c3")


def test_lease_to_dict_roundtrip():
    store = LeaseStore(clock=Clock())
    lease = store.acquire("vera", "routerai", "m1", ttl=10)
    dumped = lease.to_dict()
    assert dumped["lease_id"] == lease.lease_id
    assert dumped["agent"] == "vera"
    assert dumped["provider"] == "routerai"
    assert dumped["model"] == "m1"
    assert dumped["expires_at"] == lease.expires_at


def test_quota_ledger_is_scoped_by_agent_and_window(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    first = store.reserve("vera", 10, ttl=10, call_id="c1")
    store.commit(first.reservation_id, usage=Usage(prompt_tokens=10))
    foreign = store.reserve("pavel", 7, ttl=10, call_id="c2")
    store.commit(foreign.reservation_id, usage=Usage(prompt_tokens=7))
    requests, tokens = store.usage_since("vera", _day_start(DAY))
    assert (requests, tokens) == (1, 10)
    assert store.usage_since("pavel", _day_start(DAY)) == (1, 7)
    assert store.usage_since("vera", DAY + 1) == (0, 0)


def _day_start(now: float) -> float:
    import datetime
    dt = datetime.datetime.fromtimestamp(now, datetime.timezone.utc)
    return dt.replace(hour=0, minute=0, second=0, microsecond=0).timestamp()


def test_reservation_unknown_and_expiry(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    reservation = store.reserve("vera", 80, ttl=10, call_id="c1")
    with pytest.raises(ReservationUnknown):
        store.abort("res_nope")
    with pytest.raises(ReservationUnknown):
        store.commit("res_nope", usage=Usage(prompt_tokens=1))
    clock.now += 11
    with pytest.raises(ReservationExpired):
        store.commit(reservation.reservation_id, usage=Usage(prompt_tokens=1))
    # expired-резерв не откатывается и не откатывается в aborted.
    with pytest.raises(ReservationExpired):
        store.abort(reservation.reservation_id)
    fresh = store.reserve("vera", 10, ttl=5, call_id="c2")
    clock.now += 6
    with pytest.raises(ReservationExpired):
        store.abort(fresh.reservation_id)
    # Истёкший резерв в квоте не числится.
    store.reserve("vera", 95, ttl=10, call_id="c3")


# ---------------------------------------------------------------------------
# effect_id: детерминированный, чувствителен к аргументам и эпохе
# ---------------------------------------------------------------------------


def test_effect_id_deterministic():
    a = effect_id("vera", "routerai", "m", MSG, None, None, 0)
    b = effect_id("vera", "routerai", "m", MSG, None, None, 0)
    assert a == b and len(a) == 64
    # Другой awilu / provider / model / содержимое / epoch — другой ключ.
    assert effect_id("pavel", "routerai", "m", MSG, None, None, 0) != a
    assert effect_id("vera", "other", "m", MSG, None, None, 0) != a
    assert effect_id("vera", "routerai", "m2", MSG, None, None, 0) != a
    assert effect_id("vera", "routerai", "m", [{"role": "user", "content": "иное"}], None, None, 0) != a
    assert effect_id("vera", "routerai", "m", MSG, [{"name": "read"}], None, 0) != a
    assert effect_id("vera", "routerai", "m", MSG, None, 512, 0) != a
    assert effect_id("vera", "routerai", "m", MSG, None, None, 1) != a


def test_args_digest_is_content_only():
    d1 = args_digest(MSG, None, None)
    d2 = args_digest(MSG, None, None)
    assert d1 == d2
    assert args_digest([{"role": "user", "content": "иное"}], None, None) != d1


def test_effect_store_pending_and_replace():
    store = EffectStore()
    assert store.get("k") is None
    store.put_pending("k")
    assert store.get("k") == {"pending": True}
    store.put("k", {"request_id": "r1", "ok": True})
    assert store.get("k") == {"request_id": "r1", "ok": True}


# ---------------------------------------------------------------------------
# Gateway: повтор не дублирует; ledger без текста, с id и cost
# ---------------------------------------------------------------------------


def test_repeat_effect_not_duplicated(gateway, cfg):
    first = gateway.call(make_request())
    second = gateway.call(make_request())
    assert first.ok and second.ok
    assert second.text == first.text
    # Провайдер вызван один раз; ledger — одна запись.
    assert len(gateway.transport.calls) == 1
    assert len(read_ledger(cfg.hisabu_path)) == 1


def test_repeat_after_epoch_change_runs_again(cfg):
    gate = EpochGate()
    transport = FakeTransport()
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        epoch_gate=gate,
        clock=lambda: DAY,
    )
    first = gw.call(make_request(epoch=0))
    assert first.ok
    gate.advance("vera")  # fencing: epoch 1
    second = gw.call(make_request(epoch=1))
    assert second.ok
    assert len(transport.calls) == 2


def test_provider_error_repeat_retries(cfg):
    """Транзиентная ошибка провайдера не кэшируется: повтор исполняется."""
    transport = FakeTransport(status=500, body={"error": {"message": "boom"}})
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        clock=lambda: DAY,
    )
    first = gw.call(make_request())
    second = gw.call(make_request())
    assert first.error.code == "LLMError"
    assert second.error.code == "LLMError"
    assert len(transport.calls) == 2


def test_transport_errors_are_502_and_not_cached(cfg):
    """URLError (не таймаут) и OSError — 502, резерв откатан, повтор исполняется."""
    for exc in (urllib.error.URLError(ValueError("bad gw")),
                ConnectionResetError("reset")):
        clock = Clock()
        transport = FakeTransport(exc=exc)
        gw = Gateway(
            cfg,
            authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
            transport=transport,
            quota=QuotaStore(cfg.hisabu_path, clock=clock),
            clock=clock,
        )
        first = gw.call(make_request())
        second = gw.call(make_request())
        assert first.error.code == "LLMError" and first.error.retryable
        assert second.error.code == "LLMError"
        assert len(transport.calls) == 2


def test_provider_error_with_quota_rolls_back(cfg):
    """Отказ провайдера (500) при активном резерве: резерв откачен."""
    clock = Clock()
    transport = FakeTransport(status=500, body={"error": {"message": "boom"}})
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        quota=QuotaStore(cfg.hisabu_path, clock=clock),
        clock=clock,
    )
    first = gw.call(make_request())
    assert first.error.code == "LLMError"
    # Откат снял резерв: оценка проходит заново (квота цела).
    again = gw.call(make_request(messages=[{"role": "user", "content": "иное"}]))
    assert again.error.code == "LLMError"
    assert len(transport.calls) == 2


def test_inflight_repeat_is_timeout_unknown(cfg):
    """Пока эффект исполняется, повтор без ключа — unknown, не дубль."""
    transport = BlockingTransport()
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        clock=lambda: DAY,
    )
    results: list = []
    thread = threading.Thread(target=lambda: results.append(gw.call(make_request())),
                              daemon=True)
    thread.start()
    assert transport.started.wait(10)
    second = gw.call(make_request())
    assert not second.ok
    assert second.error.code == "TimeoutUnknown"
    transport.release.set()
    thread.join(10)
    assert results and results[0].ok
    assert len(transport.calls) == 1


def test_lease_conflict_rolls_back_reservation(cfg):
    """Конфликт лиза: резерв второго агента откатывается, квота свободна."""
    clock = Clock()
    transport = BlockingTransport()
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}, "pavel": {"llm.call"}}),
        transport=transport,
        quota=QuotaStore(cfg.hisabu_path,
                         {"vera": Quota(max_tokens_per_day=100),
                          "pavel": Quota(max_tokens_per_day=100)},
                         clock=clock),
        lease=LeaseStore(clock=clock),
        clock=clock,
    )
    results: list = []
    thread = threading.Thread(
        target=lambda: results.append(gw.call(make_request(agent="vera"))),
        daemon=True,
    )
    thread.start()
    assert transport.started.wait(10)
    second = gw.call(make_request(agent="pavel"))
    assert second.error.code == "LeaseConflict"
    # Резерв павела откачен: его квота цела.
    transport.release.set()
    thread.join(10)
    third = gw.call(make_request(agent="pavel"))
    assert third.ok
    assert len(transport.calls) == 2


def test_expired_reservation_does_not_break_call(cfg):
    """Резерв истёк до commit после mark_sent: поздний commit пишет факт."""
    clock = Clock()

    class SlowTransport(FakeTransport):
        def post_json(self, url, headers, payload, timeout):
            clock.now += 1000  # резерв (ttl=timeout_s) истёк
            return super().post_json(url, headers, payload, timeout)

    store = QuotaStore(cfg.hisabu_path, clock=clock)
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=SlowTransport(),
        quota=store,
        clock=clock,
    )
    result = gw.call(make_request())
    assert result.ok
    rows = read_ledger(cfg.hisabu_path)
    assert len(rows) == 1
    assert rows[0]["outcome"] == "reconciled"
    assert rows[0]["total_tokens"] == 15


def test_close_reservation_tolerates_missing_and_no_price(cfg):
    """_close_reservation без резерва/квоты — no-op; цена без тарифов — None."""
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=FakeTransport(),
        clock=lambda: DAY,
    )
    gw._close_reservation(None)  # no резерва — no-op
    store = QuotaStore(cfg.hisabu_path, clock=lambda: DAY)
    gw2 = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=FakeTransport(),
        quota=store,
        clock=lambda: DAY,
    )
    reservation = store.reserve("vera", 10)
    clock = Clock()
    clock.now += 1000
    gw2.quota = QuotaStore(cfg.hisabu_path, clock=clock)
    gw2._close_reservation(reservation)  # истёк — проглочено, не падает
    from idu.config import ProviderConfig, Secret
    from idu.quota import Usage
    bare = ProviderConfig(name="x", base_url="http://x", api_key=Secret("sk-x"))
    assert gw._cost(bare, Usage(prompt_tokens=5)) is None


def test_ledger_without_text_and_with_ids(cfg):
    clock = Clock()
    lease = LeaseStore(clock=clock)
    transport = FakeTransport()
    store = QuotaStore(cfg.hisabu_path, clock=clock)
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        quota=store,
        lease=lease,
        clock=clock,
    )
    gw.call(make_request(messages=[{"role": "user", "content": "секрет 2+2"}]))
    rows = read_ledger(cfg.hisabu_path)
    assert len(rows) == 1
    entry = rows[0]
    assert entry["call_id"].startswith("req_")
    assert json.loads(entry["scope_chain"])[-1] == ["agent", "vera"]
    assert entry["cost"] > 0
    assert entry["total_tokens"] == 15
    dumped = json.dumps(rows, ensure_ascii=False)
    # P-01/MET-02: ни текста промпта, ни ключа провайдера.
    assert "секрет" not in dumped
    assert "2+2" not in dumped
    assert "sk-test-SECRET-123" not in dumped


# ---------------------------------------------------------------------------
# Gateway + lease: конфликт 409 на вызове; свой агент не блокируется
# ---------------------------------------------------------------------------


class BlockingTransport(FakeTransport):
    """Держит первый вызов внутри post_json до release."""

    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def post_json(self, url, headers, payload, timeout):
        self.started.set()
        assert self.release.wait(10)
        return super().post_json(url, headers, payload, timeout)


def _dual_agent_gateway(cfg, transport, clock):
    return Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}, "pavel": {"llm.call"}}),
        transport=transport,
        lease=LeaseStore(clock=clock),
        clock=clock,
    )


def test_gateway_lease_conflict_is_409(cfg):
    clock = Clock()
    transport = BlockingTransport()
    gw = _dual_agent_gateway(cfg, transport, clock)
    results: list = []
    thread = threading.Thread(
        target=lambda: results.append(gw.call(make_request(agent="vera"))), daemon=True
    )
    thread.start()
    assert transport.started.wait(10)
    second = gw.call(make_request(agent="pavel"))
    assert not second.ok
    assert second.error.code == "LeaseConflict"
    transport.release.set()
    thread.join(10)
    assert results and results[0].ok
    # Лиз снят после завершения: павел теперь проходит (отказ был
    # транзиентным, ключ эффекта не задет).
    third = gw.call(make_request(agent="pavel"))
    assert third.ok
    assert len(transport.calls) == 2


def test_gateway_same_agent_concurrent_no_conflict(cfg):
    clock = Clock()
    transport = BlockingTransport()
    gw = _dual_agent_gateway(cfg, transport, clock)
    results: list = []

    def run(content: str):
        results.append(
            gw.call(make_request(agent="vera",
                                 messages=[{"role": "user", "content": content}]))
        )

    first = threading.Thread(target=run, args=("один",), daemon=True)
    first.start()
    assert transport.started.wait(10)
    second = threading.Thread(target=run, args=("два",), daemon=True)
    second.start()
    transport.release.set()
    first.join(10)
    second.join(10)
    assert len(results) == 2
    assert all(r.ok for r in results)
    assert len(transport.calls) == 2


# ---------------------------------------------------------------------------
# Epoch: старый epoch → 409 StaleEpoch; повтор старого эффекта — дедуп
# ---------------------------------------------------------------------------


def test_stale_epoch_rejected(cfg):
    gate = EpochGate()
    gate.advance("vera")  # current = 1
    transport = FakeTransport()
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        epoch_gate=gate,
        clock=lambda: DAY,
    )
    result = gw.call(make_request(epoch=0))
    assert not result.ok
    assert result.error.code == "StaleEpoch"
    assert result.error.retryable is False
    assert transport.calls == []
    ok = gw.call(make_request(epoch=1))
    assert ok.ok


def test_repeat_with_stale_epoch_is_dedup_not_409(cfg):
    """Дедуп стоит ДО fencing: повтор того же эффекта (тот же старый
    epoch) возвращает сохранённый исход, а не новый отказ."""
    gate = EpochGate()
    transport = FakeTransport()
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        epoch_gate=gate,
        clock=lambda: DAY,
    )
    first = gw.call(make_request(epoch=0))
    assert first.ok
    gate.advance("vera")
    repeat = gw.call(make_request(epoch=0))
    assert repeat.ok
    assert repeat.text == first.text
    assert len(transport.calls) == 1
