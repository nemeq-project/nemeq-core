"""Тесты ядра gateway: успех, отказы, таймаут, аудит, квоты."""

from __future__ import annotations

import pytest

from conftest import FakeTransport, read_jsonl, read_ledger, read_reservations
from idu.authz import StaticAuthorizer
from idu.gateway import CallRequest, Gateway, llm_fn
from idu.quota import Quota, QuotaStore


def make_request(**over):
    data = {
        "agent": "vera",
        "provider": "routerai",
        "model": "deepseek/deepseek-v4.1-flash",
        "messages": [{"role": "user", "content": "сколько будет 2+2"}],
    }
    data.update(over)
    return CallRequest(**data)


def test_ok_call_returns_text_and_usage(gateway):
    result = gateway.call(make_request())
    assert result.ok
    assert result.text == "привет"
    assert result.usage.prompt_tokens == 10
    assert result.usage.completion_tokens == 5
    assert result.usage.total_tokens == 15


def test_ok_call_writes_audit_without_prompt(gateway, cfg):
    gateway.call(make_request())
    entries = read_jsonl(cfg.audit_path)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["status"] == "ok"
    assert entry["agent"] == "vera"
    assert entry["prompt_sha256"]
    # P-01/MET-02: текста промпта и ключа в аудите нет
    dumped = cfg.audit_path.read_text(encoding="utf-8")
    assert "2+2" not in dumped
    assert "sk-test-SECRET-123" not in dumped


def test_ok_call_writes_ledger(gateway, cfg):
    gateway.call(make_request())
    rows = read_ledger(cfg.hisabu_path)
    assert len(rows) == 1
    assert rows[0]["total_tokens"] == 15
    assert rows[0]["outcome"] == "ok"


def test_denied_by_capability(cfg):
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({}),
        transport=FakeTransport(),
        clock=lambda: 1_800_000_000.0,
    )
    result = gw.call(make_request())
    assert not result.ok
    assert result.error.code == "QatumDenied"
    assert gw.transport.calls == []  # провайдер не вызывался


def test_quota_per_call_blocks(gateway):
    gateway.quota.quotas["vera"] = Quota(max_tokens_per_call=1)
    result = gateway.call(make_request())
    assert not result.ok
    assert result.error.code == "QuotaExceeded"
    assert gateway.transport.calls == []


def test_daily_quota_blocks_second_call(gateway):
    gateway.quota.quotas["vera"] = Quota(max_requests_per_day=1)
    first = gateway.call(make_request())
    assert first.ok
    # Второй вызов ДРУГОГО содержимого: идентичный повтор дедуплицируется
    # по effect_id (core#3b), поэтому для квоты нужен новый эффект.
    second = gateway.call(make_request(messages=[{"role": "user", "content": "иное"}]))
    assert not second.ok
    assert second.error.code == "QuotaExceeded"
    assert len(gateway.transport.calls) == 1


def test_timeout_is_unknown_not_retryable(cfg):
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer(
            {"vera": {"llm.call"}}
        ),
        transport=FakeTransport(exc=TimeoutError()),
        quota=QuotaStore(cfg.ledger_path, clock=lambda: 1_800_000_000.0),
        clock=lambda: 1_800_000_000.0,
    )
    result = gw.call(make_request(timeout_s=7.5))
    assert result.error.code == "TimeoutUnknown"
    assert result.error.retryable is False
    assert "7.5" in result.error.message


def test_provider_500_is_retryable(cfg):
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer(
            {"vera": {"llm.call"}}
        ),
        transport=FakeTransport(status=500, body={"error": {"message": "boom"}}),
        clock=lambda: 1_800_000_000.0,
    )
    result = gw.call(make_request())
    assert result.error.code == "LLMError"
    assert result.error.retryable is True


def test_provider_400_is_not_retryable(cfg):
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer(
            {"vera": {"llm.call"}}
        ),
        transport=FakeTransport(status=400, body={"error": {"message": "bad"}}),
        clock=lambda: 1_800_000_000.0,
    )
    result = gw.call(make_request())
    assert result.error.code == "LLMError"
    assert result.error.retryable is False


def test_request_payload_shape(gateway):
    gateway.call(make_request(tools=[{"name": "read"}], max_tokens=512))
    call = gateway.transport.calls[0]
    assert call["url"].endswith("/chat/completions")
    assert call["headers"]["Authorization"].startswith("Bearer ")
    assert call["payload"]["tools"] == [{"name": "read"}]
    assert call["payload"]["max_tokens"] == 512
    assert call["payload"]["stream"] is False


def test_cost_computed(gateway):
    result = gateway.call(make_request())
    # 10 prompt * 30/1e6 + 5 completion * 120/1e6 = 0.0003 + 0.0006
    assert result.cost_rub == pytest.approx(0.0009)


def test_llm_fn_adapter(gateway):
    fn = llm_fn(
        gateway,
        {"agent": "vera", "provider": "routerai", "model": "m", "max_tokens": 64},
    )
    reply = fn([{"role": "user", "content": "hi"}], tools=None)
    assert reply["ok"] is True
    assert reply["text"] == "привет"

def test_idempotent_repeat_does_not_call_provider(gateway):
    req = make_request(idempotency_key="op-1")
    first = gateway.call(req)
    second = gateway.call(req)
    assert first.ok and second.ok
    assert len(gateway.transport.calls) == 1
    assert second.text == first.text


def test_max_tokens_per_call_enforced(gateway):
    result = gateway.call(make_request(max_tokens=999_999))
    assert not result.ok
    assert result.error.code == "QuotaExceeded"
    assert gateway.transport.calls == []


def test_in_flight_returns_to_zero(gateway):
    gateway.call(make_request())
    assert "nq_idu_llm_in_flight 0" in gateway.metrics.render()


def test_cache_not_shared_between_agents(gateway):
    denied = gateway.call(make_request(agent="stranger", idempotency_key="k1"))
    assert denied.error.code == "QatumDenied"
    ok = gateway.call(make_request(agent="vera", idempotency_key="k1"))
    assert ok.ok
    assert len(gateway.transport.calls) == 1


def test_timeout_cached_per_key(cfg):
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway

    transport = FakeTransport(exc=TimeoutError())
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        clock=lambda: 1_800_000_000.0,
    )
    first = gw.call(make_request(idempotency_key="t1"))
    second = gw.call(make_request(idempotency_key="t1"))
    assert first.error.code == "TimeoutUnknown"
    assert second.error.code == "TimeoutUnknown"
    assert len(transport.calls) == 1


def test_idempotency_conflict_on_different_request(gateway):
    first = gateway.call(make_request(idempotency_key="k2"))
    assert first.ok
    second = gateway.call(make_request(idempotency_key="k2", model="other-model"))
    assert second.error.code == "IdempotencyConflict"
    assert len(gateway.transport.calls) == 1


def test_url_error_timeout_is_unknown(cfg):
    import urllib.error
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway

    transport = FakeTransport(exc=urllib.error.URLError(TimeoutError("timed out")))
    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=transport, clock=lambda: 1_800_000_000.0)
    result = gw.call(make_request())
    assert result.error.code == "TimeoutUnknown"


def test_cache_hit_writes_audit(gateway, cfg):
    from conftest import read_jsonl
    gateway.call(make_request(idempotency_key="k3"))
    gateway.call(make_request(idempotency_key="k3"))
    entries = read_jsonl(cfg.audit_path)
    assert [e["status"] for e in entries] == ["ok", "cached"]


def test_cached_error_keeps_error_code_in_audit(cfg):
    import urllib.error
    from conftest import FakeTransport, read_jsonl
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway

    transport = FakeTransport(exc=urllib.error.URLError(TimeoutError("t")))
    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=transport, clock=lambda: 1_800_000_000.0)
    gw.call(make_request(idempotency_key="e1"))
    gw.call(make_request(idempotency_key="e1"))
    entries = read_jsonl(cfg.audit_path)
    assert entries[-1]["status"] == "cached"
    assert entries[-1]["error_code"] == "TimeoutUnknown"


def _make_grant(private_key, public_key, *, agent="vera", model="m", exp=None, epoch=0, gen=0, service_id="idu", fencing=1, provider="routerai"):
    import base64, json, time
    payload = {
        "subject": agent, "scope": "llm.call", "model": model,
        "exp": exp or (time.time() + 300), "epoch": epoch,
        "runtime_generation": gen, "service_id": service_id, "fencing_token": fencing,
        "provider": provider,
    }
    raw = json.dumps(payload, sort_keys=True).encode()
    b64 = base64.urlsafe_b64encode(raw).decode().rstrip("=")
    sig = private_key.sign(b64.encode("ascii"))
    return b64 + "." + base64.urlsafe_b64encode(sig).decode().rstrip("=")


def test_grant_required(cfg):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway

    private = Ed25519PrivateKey.generate()
    public = private.public_key()
    gw = Gateway(
        cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=FakeTransport(),
        grant_public_key=public, require_grant=True, service_id="idu", fencing_token=1,
        clock=lambda: 1_800_000_000.0,
    )
    denied = gw.call(make_request())
    assert denied.error.code == "QatumDenied"

    token = _make_grant(private, public, model="deepseek/deepseek-v4.1-flash")
    ok = gw.call(make_request(grant_token=token))
    assert ok.ok


def test_grant_rejects_forged_and_expired(cfg):
    import time
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway

    private = Ed25519PrivateKey.generate()
    other = Ed25519PrivateKey.generate()
    public = private.public_key()
    gw = Gateway(
        cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=FakeTransport(),
        grant_public_key=public, require_grant=True, service_id="idu", fencing_token=1,
        clock=lambda: 1_800_000_000.0,
    )
    forged = _make_grant(other, other.public_key(), model="deepseek/deepseek-v4.1-flash")
    assert gw.call(make_request(grant_token=forged)).error.code == "QatumDenied"

    expired = _make_grant(private, public, model="deepseek/deepseek-v4.1-flash", exp=time.time() - 10)
    assert gw.call(make_request(grant_token=expired)).error.code == "QatumDenied"


def test_file_cache_survives_restart(cfg, tmp_path):
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.cache import FileCache
    from idu.gateway import Gateway

    transport = FakeTransport()
    cache_path = tmp_path / "cache.jsonl"
    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=transport, cache=FileCache(cache_path), clock=lambda: 1_800_000_000.0)
    gw.call(make_request(idempotency_key="r1"))
    assert len(transport.calls) == 1

    gw2 = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=transport, cache=FileCache(cache_path), clock=lambda: 1_800_000_000.0)
    gw2.call(make_request(idempotency_key="r1"))
    assert len(transport.calls) == 1


def test_build_enables_grant_and_file_cache(cfg, tmp_path, monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    from cryptography.hazmat.primitives import serialization
    import base64
    from idu.__main__ import build
    from idu.config import load_config

    private = Ed25519PrivateKey.generate()
    pub_path = tmp_path / "pub.b64"
    pub_path.write_text(base64.urlsafe_b64encode(private.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)).decode())
    monkeypatch.setenv("NEMEQ_IDU_REQUIRE_GRANT", "1")
    monkeypatch.setenv("NEMEQ_IDU_PUBKEY", str(pub_path))
    monkeypatch.setenv("NEMEQ_IDU_CACHE_PATH", str(tmp_path / "cache.jsonl"))
    monkeypatch.setenv("NEMEQ_IDU_SERVICE_ID", "idu")
    monkeypatch.setenv("NEMEQ_IDU_FENCING_TOKEN", "1")
    gw = build(cfg, "/tmp/capd.json")
    assert gw.require_grant is True
    assert gw.grant_public_key is not None
    assert gw.cache.__class__.__name__ == "FileCache"


def test_pending_result_does_not_call_provider(cfg, tmp_path):
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.cache import FileCache
    from idu.gateway import Gateway

    transport = FakeTransport()
    cache = FileCache(tmp_path / "c.jsonl")
    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=transport, cache=cache, clock=lambda: 1_800_000_000.0)
    fp = gw._fingerprint(make_request(idempotency_key="p1"))
    cache.put_pending(("vera", "p1"), fp)
    result = gw.call(make_request(idempotency_key="p1"))
    assert result.error.code == "TimeoutUnknown"
    assert transport.calls == []


def test_timeout_leaves_reservation_unknown(cfg):
    """Таймаут после mark_sent: слот не освобождён, ложного факта нет."""
    import urllib.error
    from conftest import FakeTransport
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway
    from idu.quota import QuotaStore

    transport = FakeTransport(exc=urllib.error.URLError(TimeoutError("t")))
    quota = QuotaStore(
        cfg.hisabu_path,
        {"vera": Quota(max_requests_per_day=1)},
        clock=lambda: 1_800_000_000.0,
    )
    gw = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=transport,
        quota=quota,
        clock=lambda: 1_800_000_000.0,
    )
    first = gw.call(make_request())
    assert first.error.code == "TimeoutUnknown"
    reservations = read_reservations(cfg.hisabu_path)
    assert len(reservations) == 1
    assert reservations[0]["state"] == "sent"
    assert read_ledger(cfg.hisabu_path) == []
    second = gw.call(make_request(
        messages=[{"role": "user", "content": "другое значение"}]
    ))
    assert second.error.code == "QuotaExceeded"
    assert len(transport.calls) == 1


def test_production_check_fails_without_grant_env(tmp_path, monkeypatch):
    import pytest
    from idu.__main__ import main

    config = tmp_path / "idu.toml"
    config.write_text(f'[gateway]\naudit_path = "{tmp_path / "a.jsonl"}"\nledger_path = "{tmp_path / "l.jsonl"}"\ncapd_state_path = "{tmp_path / "c.json"}"\n[providers.xray]\nbase_url = "http://127.0.0.1:1"\napi_key_env = "X"\n', encoding="utf-8")
    monkeypatch.setenv("X", "1")
    monkeypatch.delenv("NEMEQ_IDU_DEV", raising=False)
    monkeypatch.delenv("NEMEQ_IDU_REQUIRE_GRANT", raising=False)
    monkeypatch.delenv("NEMEQ_IDU_PUBKEY", raising=False)
    monkeypatch.delenv("NEMEQ_IDU_CACHE_PATH", raising=False)
    with pytest.raises(SystemExit):
        main(["--config", str(config), "--check"])


def test_metric_includes_agent_label(gateway):
    gateway.call(make_request())
    rendered = gateway.metrics.render()
    assert 'nq_idu_llm_requests_total{agent="vera"' in rendered


def test_metric_agent_label_is_normalized(tmp_path):
    """Произвольный/длинный agent не плодит ряды метрики: label нормализуется в other."""
    from idu.gateway import _metric_agent
    assert _metric_agent("selftest") == "selftest"
    assert _metric_agent("vera") == "vera"
    # regex-допустимые, но неизвестные значения сводятся к other (не плодят ряды)
    assert _metric_agent("agent-1") == "other"
    assert _metric_agent("agent-2") == "other"
    assert _metric_agent("vera-1") == "other"
    assert _metric_agent("a" * 100) == "other"
    assert _metric_agent("bad agent") == "other"
    assert _metric_agent("UPPER") == "other"
    assert _metric_agent(None) == "other"
    assert _metric_agent("x" * 33) == "other"


def test_execute_exception_not_masked_by_finally(gateway):
    """_execute бросил исключение — оно пробрасывается, pending-ключ снимается (не UnboundLocalError)."""
    def boom(request):
        raise RuntimeError("provider crashed")

    gateway._execute = boom
    with pytest.raises(RuntimeError, match="provider crashed"):
        gateway.call(make_request())
    # pending-ключ снят (повтор не получит TimeoutUnknown)
    eid = __import__("idu.gateway", fromlist=["effect_id"]).effect_id(
        "vera", "routerai", "deepseek/deepseek-v4.1-flash",
        [{"role": "user", "content": "сколько будет 2+2"}], None, None, 0,
    )
    assert gateway.effects.get(eid) is None
