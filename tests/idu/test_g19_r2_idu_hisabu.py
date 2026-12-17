"""G19-R2: Idu → Hisabu — реальный резерв, единый ledger, 429, импорт."""

from __future__ import annotations

import json
import threading

import pytest

from conftest import FakeTransport, read_ledger, read_reservations
from idu.authz import StaticAuthorizer
from idu.config import load_config
from idu.errors import QuotaStoreUnavailable
from idu.gateway import CallRequest, Gateway
from idu.quota import Quota, QuotaStore, Usage

DAY = 1_800_000_000.0


def make_request(**over):
    data = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
    }
    data.update(over)
    return CallRequest(**data)


class BlockingTransport(FakeTransport):
    def __init__(self) -> None:
        super().__init__()
        self.started = threading.Event()
        self.release = threading.Event()

    def post_json(self, url, headers, payload, timeout):
        self.started.set()
        self.release.wait(10)
        return super().post_json(url, headers, payload, timeout)


class BrokenQuota:
    def would_deny(self, agent, estimated_tokens):
        return QuotaStoreUnavailable("database is busy")

    def reserve(self, *args, **kwargs):
        raise AssertionError("reserve must not be called")


def build_gateway(cfg, quota, transport, clock=lambda: DAY):
    return Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        quota=quota,
        clock=clock,
    )


def test_two_gateway_processes_share_reservation_and_limit(cfg):
    """Два gateway на одном Hisabu: активный резерв виден второму (гонки нет)."""
    clock = lambda: DAY  # noqa: E731
    quota1 = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_requests_per_day=1)},
        clock=clock,
        max_call_timeout_s=30.0,
    )
    quota2 = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_requests_per_day=1)},
        clock=clock,
        max_call_timeout_s=30.0,
    )
    transport1 = BlockingTransport()
    gateway1 = build_gateway(cfg, quota1, transport1, clock)
    results: list = []
    thread = threading.Thread(
        target=lambda: results.append(gateway1.call(make_request())),
        daemon=True,
    )
    thread.start()
    assert transport1.started.wait(10)
    transport2 = FakeTransport()
    gateway2 = build_gateway(cfg, quota2, transport2, clock)
    second = gateway2.call(
        make_request(messages=[{"role": "user", "content": "другое значение"}])
    )
    assert second.error.code == "QuotaExceeded"
    assert transport2.calls == []
    assert read_reservations(cfg.hisabu_path)[0]["state"] == "sent"
    transport1.release.set()
    thread.join(10)
    assert results and results[0].ok


def test_quota_store_unavailable_is_fail_closed_and_http_503(cfg):
    from idu.server import _http_status

    error = QuotaStoreUnavailable("database is busy")
    assert error.retryable is True
    gateway = build_gateway(cfg, BrokenQuota(), FakeTransport())
    result = gateway.call(make_request())
    assert result.error.code == "QuotaStoreUnavailable"
    assert _http_status(result.error) == 503
    assert gateway.transport.calls == []


def test_legacy_ledger_import_parity(tmp_path):
    legacy = tmp_path / "ledger.jsonl"
    rows = [
        {"ts": DAY, "request_id": "req-1", "agent": "vera", "status": "ok",
         "prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15,
         "cost_rub": 0.25},
        {"ts": DAY, "request_id": "req-2", "agent": "vera", "status": "error",
         "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
    ]
    legacy.write_text(
        "\n".join(json.dumps(row, ensure_ascii=False) for row in rows) + "\n",
        encoding="utf-8",
    )
    store = QuotaStore(
        tmp_path / "hisabu.sqlite",
        {"vera": Quota(max_tokens_per_day=1000)},
        clock=lambda: DAY,
        max_call_timeout_s=1.0,
    )
    report = store.import_legacy(legacy, source_id="idu")
    assert report.imported == 2
    assert report.legacy_tokens == 15
    assert report.ledger_total_tokens == 15
    summary = store.usage("vera", since=0)
    assert summary.total_tokens == 15
    assert summary.requests == 2
    # Повторный импорт не удваивает единый ledger.
    again = store.import_legacy(legacy, source_id="idu")
    assert again.imported == 0
    assert again.duplicates == 2
    assert store.usage("vera", since=0).requests == 2


def test_load_config_parses_hisabu_and_quotas(tmp_path, monkeypatch):
    monkeypatch.setenv("TEST_IDU_KEY", "sk-test")
    config = tmp_path / "idu.toml"
    config.write_text(
        """
[gateway]
hisabu_path = "/tmp/hisabu.sqlite"
installation = "inst-1"
subsystem = "idu-1"
default_timeout_s = 30

[gateway.quotas.vera]
max_requests_per_day = 7
max_tokens_per_call = 500

[gateway.quota_default]
max_tokens_per_day = 9000

[providers.routerai]
base_url = "https://routerai.example/api/v1"
api_key_env = "TEST_IDU_KEY"
""",
        encoding="utf-8",
    )
    parsed = load_config(config)
    assert str(parsed.hisabu_path) == "/tmp/hisabu.sqlite"
    assert parsed.installation == "inst-1"
    assert parsed.subsystem == "idu-1"
    assert parsed.quotas["vera"].max_requests_per_day == 7
    assert parsed.quotas["vera"].max_tokens_per_call == 500
    assert parsed.quota_default.max_tokens_per_day == 9000


def test_build_autoimports_legacy_jsonl_once(tmp_path, monkeypatch):
    from idu.__main__ import build

    monkeypatch.setenv("NEMEQ_IDU_DEV", "1")
    monkeypatch.setenv("TEST_IDU_KEY", "sk-test")
    legacy = tmp_path / "ledger.jsonl"
    legacy.write_text(
        json.dumps({"ts": DAY, "request_id": "req-1", "agent": "vera",
                    "total_tokens": 10}) + "\n",
        encoding="utf-8",
    )
    config_path = tmp_path / "idu.toml"
    config_path.write_text(
        f"""
[gateway]
ledger_path = "{legacy}"
capd_state_path = "{tmp_path / 'capd.json'}"
audit_path = "{tmp_path / 'audit.jsonl'}"

[providers.routerai]
base_url = "https://routerai.example/api/v1"
api_key_env = "TEST_IDU_KEY"
""",
        encoding="utf-8",
    )
    first = build(load_config(config_path))
    assert first.quota.db_path == legacy.with_suffix(".hisabu.sqlite")
    assert first.quota.usage("vera").total_tokens == 10
    first.quota.close()
    second = build(load_config(config_path))
    assert second.quota.usage("vera").total_tokens == 10
    assert second.quota.usage("vera").requests == 1
    second.quota.close()


def test_http_429_and_retry_after_on_hisabu_limit(cfg):
    import urllib.error
    import urllib.request
    from idu.server import serve

    quota = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_requests_per_day=1)},
        clock=lambda: DAY,
        max_call_timeout_s=30.0,
    )
    gateway = build_gateway(cfg, quota, FakeTransport(), clock=lambda: DAY)
    server = serve(gateway, host="127.0.0.1", port=0, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    payload = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
        "request_id": "http-req-1",
        "attempt_id": 0,
    }

    def post():
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/call",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(request) as response:
                return response.status, dict(response.headers)
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers)

    try:
        assert post()[0] == 200
        status, headers = post()
        assert status == 429
        assert "Retry-After" in headers
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_different_policy_config_fails_closed(tmp_path):
    path = tmp_path / "hisabu.sqlite"
    first = QuotaStore(
        path, {"vera": Quota(max_requests_per_day=10)},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    first.reserve("vera", 1, ttl=10, call_id="c1")
    second = QuotaStore(
        path, {"vera": Quota(max_requests_per_day=20)},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    with pytest.raises(QuotaStoreUnavailable):
        second.reserve("vera", 1, ttl=10, call_id="c2")


def test_legacy_import_priority_idu_over_harness(tmp_path):
    harness = tmp_path / "harness.jsonl"
    idu = tmp_path / "idu.jsonl"
    harness.write_text(
        json.dumps({"ts": DAY, "request_id": "h-1", "agent": "vera",
                    "total_tokens": 10, "egress_call_id": "eg-1"}) + "\n",
        encoding="utf-8",
    )
    idu.write_text(
        json.dumps({"ts": DAY, "request_id": "i-1", "agent": "vera",
                    "total_tokens": 12, "egress_call_id": "eg-1"}) + "\n",
        encoding="utf-8",
    )
    store = QuotaStore(
        tmp_path / "hisabu.sqlite", {"vera": Quota()},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    first = store.import_legacy(harness, source_id="harness")
    second = store.import_legacy(idu, source_id="idu")
    assert first.imported == 1
    assert second.imported == 1
    assert second.replaced == 1
    rows = read_ledger(tmp_path / "hisabu.sqlite")
    assert len(rows) == 1
    assert rows[0]["total_tokens"] == 12
    assert rows[0]["legacy_ref"] == "idu:1"


def test_commit_records_outcome_and_egress_call_id(tmp_path):
    store = QuotaStore(
        tmp_path / "hisabu.sqlite", {"vera": Quota()},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    reservation = store.reserve("vera", 10, ttl=10, call_id="c1")
    store.mark_sent(reservation.reservation_id)
    store.commit(
        reservation.reservation_id,
        usage=Usage(),
        outcome="failed",
        egress_call_id="eg-1",
    )
    rows = read_ledger(tmp_path / "hisabu.sqlite")
    assert len(rows) == 1
    assert rows[0]["outcome"] == "failed"
    assert rows[0]["egress_call_id"] == "eg-1"
    assert rows[0]["requests"] == 1


def test_server_request_id_and_attempt_id_reach_hisabu(cfg):
    import urllib.request
    from idu.server import serve

    transport = FakeTransport()
    quota = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_requests_per_day=10)},
        clock=lambda: DAY,
        max_call_timeout_s=30.0,
    )
    gateway = build_gateway(cfg, quota, transport, clock=lambda: DAY)
    server = serve(gateway, host="127.0.0.1", port=0, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    payload = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
        "request_id": "rid-1",
        "attempt_id": 2,
    }
    try:
        request = urllib.request.Request(
            f"http://{host}:{port}/v1/call",
            data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(request) as response:
            assert response.status == 200
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    rows = read_ledger(cfg.hisabu_path)
    assert rows[0]["call_id"] == "rid-1"
    assert rows[0]["attempt_key"] == "rid-1:2"
    reservations = read_reservations(cfg.hisabu_path)
    assert reservations[0]["attempt_id"] == 2


def test_would_deny_sees_other_process_reservation(tmp_path):
    path = tmp_path / "hisabu.sqlite"
    first = QuotaStore(
        path, {"vera": Quota(max_requests_per_day=1)},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    second = QuotaStore(
        path, {"vera": Quota(max_requests_per_day=1)},
        clock=lambda: DAY, max_call_timeout_s=1.0,
    )
    first.reserve("vera", 1, ttl=10, call_id="c1")
    denied = second.would_deny("vera", 1)
    assert denied is not None
    assert denied.code == "QuotaExceeded"
    assert denied.retry_after is not None
