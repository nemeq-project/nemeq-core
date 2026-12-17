"""W2-1/W2-2 e2e: квота (окно, retry_after, независимость агентов) и
egress-бюджет (overspend-блок до вызова, 402, сверка ledger, идемпотентность).

Критерии приёмки:
- в пределах лимита ok; за лимитом 429 + Retry-After; после сброса окна ok;
- overspend блокируется ДО вызова провайдера (транспорт не дёргается);
- ledger сходится: сумма списаний = сумма фактических вызовов;
- повторный effect_id не списывает дважды.
"""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from conftest import FakeTransport
from idu.audit import AuditLog
from idu.authz import StaticAuthorizer
from idu.gateway import CallRequest, Gateway
from idu.metrics import Metrics
from idu.quota import Quota, QuotaStore
from idu.server import serve
from massaru.egress import EgressGateway

DAY = 1_800_000_000.0  # фиксированная метка внутри суток UTC


class MutableClock:
    """Часы, которые тест двигает вручную (сброс окна)."""

    def __init__(self, t: float) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def make_request(**over):
    data = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
    }
    data.update(over)
    return CallRequest(**data)


def build(cfg, clock, **over):
    quotas = {"vera": Quota(max_requests_per_day=1)}
    quotas.update(over.pop("quotas", {}))
    quota = QuotaStore(cfg.hisabu_path, quotas, clock=clock)
    return Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}, "zera": {"llm.call"}}),
        transport=FakeTransport(),
        quota=quota,
        audit=AuditLog(cfg.audit_path, clock=clock),
        metrics=Metrics(),
        clock=clock,
    )


# ── W2-1: квота per-agent, окно, retry_after ─────────────────────────────────


def test_within_limit_ok_over_429_reset_ok(cfg):
    clock = MutableClock(DAY)
    gw = build(cfg, clock)
    assert gw.call(make_request()).ok
    result = gw.call(make_request())
    assert not result.ok
    assert result.error.code == "QuotaExceeded"
    assert result.error.retry_after is not None and result.error.retry_after > 0
    # Сброс окна: следующие сутки UTC.
    clock.t = DAY + 86_400
    assert gw.call(make_request()).ok


def test_agents_independent_counters(cfg):
    clock = MutableClock(DAY)
    gw = build(cfg, clock, quotas={"vera": Quota(max_requests_per_day=1),
                                   "zera": Quota(max_requests_per_day=1)})
    assert gw.call(make_request(agent="vera")).ok
    blocked = gw.call(make_request(agent="vera"))
    assert not blocked.ok and blocked.error.code == "QuotaExceeded"
    # Другой агент (другой Kalam) не затронут чужим расходом.
    assert gw.call(make_request(agent="zera")).ok


def test_http_429_with_retry_after(cfg):
    clock = MutableClock(DAY)
    gw = build(cfg, clock)
    server = serve(gw, host="127.0.0.1", port=0, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    base = f"http://{host}:{port}"
    payload = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
    }

    def post():
        req = urllib.request.Request(
            base + "/v1/call",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, dict(resp.headers), resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), exc.read()

    try:
        status, _, _ = post()
        assert status == 200
        status, headers, body = post()
        assert status == 429
        assert "Retry-After" in headers
        data = json.loads(body)
        assert data["error"]["code"] == "QuotaExceeded"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ── W2-2: egress-бюджет end-to-end ───────────────────────────────────────────


def _egress_gateway(cfg, clock, tmp_path, **budget):
    options = {"current_epoch": 0, "max_tokens": 18, "max_cost_rub": 0.0,
               "reservation_ttl_s": 60}
    options.update(budget)
    egress = EgressGateway(tmp_path / "egress", **options)
    return Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=FakeTransport(),
        quota=None,
        audit=AuditLog(cfg.audit_path, clock=clock),
        metrics=Metrics(),
        clock=clock,
        egress=egress,
    )


def test_egress_overspend_blocked_before_call(cfg, tmp_path):
    # estimate = 4 токена (оценка промпта); лимит 18.
    # После первого вызова used=15; 15+4=19 > 18 → отказ ДО вызова.
    clock = MutableClock(DAY)
    gw = _egress_gateway(cfg, clock, tmp_path)
    transport = gw.transport  # type: ignore[attr-defined]
    assert gw.call(make_request()).ok
    assert len(transport.calls) == 1
    result = gw.call(make_request())
    assert not result.ok
    assert result.error.code == "QuotaExceeded"
    # Провайдер не дёргался повторно — overspend заблокирован.
    assert len(transport.calls) == 1


def test_egress_budget_denied_402(cfg, tmp_path):
    # Только стоимостной лимит: оценка стоимости 4/1e6*120 = 0.00048 > 0.0004.
    clock = MutableClock(DAY)
    gw = _egress_gateway(cfg, clock, tmp_path, max_tokens=0, max_cost_rub=0.0004)
    transport = gw.transport  # type: ignore[attr-defined]
    result = gw.call(make_request())
    assert not result.ok
    assert result.error.code == "BudgetDenied"
    assert len(transport.calls) == 0  # отказ оплаты — до вызова


def test_egress_ledger_reconciles(cfg, tmp_path):
    # Лимит 40: два разных вызова по 15 токенов проходят; сверка ledger.
    # Разные промпты → разные effect_id (иначе сработает дедупликация).
    clock = MutableClock(DAY)
    gw = _egress_gateway(cfg, clock, tmp_path, max_tokens=40)
    assert gw.call(make_request()).ok
    assert gw.call(make_request(
        messages=[{"role": "user", "content": "и ещё одно другое значение"}])
    ).ok
    usage = json.loads((tmp_path / "egress" / "usage.json").read_text())
    assert usage["totals"]["tokens"] == 30
    ledger = list((tmp_path / "egress" / "usage").glob("*.jsonl"))
    assert ledger
    total = 0
    for path in ledger:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line:
                entry = json.loads(line)
                total += entry["prompt_tokens"] + entry["completion_tokens"]
    # Сумма списаний = сумма фактических вызовов (2 × (10+5)).
    assert total == 30


def test_egress_effect_idempotent_no_double_charge(cfg, tmp_path):
    clock = MutableClock(DAY)
    egress = EgressGateway(tmp_path / "egress", current_epoch=0,
                           max_tokens=0, max_cost_rub=0.0)
    lease = egress.acquire_lease("vera", "routerai", "m", "vera")
    r = egress.reserve(lease.lease_id, 10, 0.0)
    egress.commit(r.reservation_id, epoch=0, effect="e-dup",
                  prompt_tokens=5, completion_tokens=5, cost_rub=0.0,
                  request_id="req-1")
    r2 = egress.reserve(lease.lease_id, 10, 0.0)
    dup = egress.commit(r2.reservation_id, epoch=0, effect="e-dup",
                        prompt_tokens=5, completion_tokens=5, cost_rub=0.0,
                        request_id="req-2")
    assert dup.get("duplicate") is True
    usage = json.loads((tmp_path / "egress" / "usage.json").read_text())
    assert usage["totals"]["tokens"] == 10  # не 20
