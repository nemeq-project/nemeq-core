"""Тесты Mudu: выбор модели, fallback, unknown, контракт, стык с Idu."""

from __future__ import annotations

import json
import threading
import time
import urllib.request
from pathlib import Path

import pytest

from idu.authz import StaticAuthorizer
from idu.config import GatewayConfig, ProviderConfig, Secret
from idu.gateway import Gateway
from idu.server import serve as serve_idu
from mudu.client import IduClient, IduError, IduTimeout
from mudu.config import load_config
from mudu.gateway import Mudu
from mudu.server import serve as serve_mudu

TOML = """
[gateway]
port = 0
default_profile = "default"

[gateway.idu]
base_url = "http://127.0.0.1:1"
agent = "mudu"
timeout_s = 5

[[models]]
provider = "deepseek"
model = "deepseek-chat"
context_window = 64000
price_in_per_mtok = 0.2
price_out_per_mtok = 0.8
tags = ["fast", "cheap"]

[[models]]
provider = "routerai"
model = "deepseek/deepseek-v4.1-flash"
context_window = 1000000
price_in_per_mtok = 1.0
price_out_per_mtok = 3.0
tags = ["fast", "cheap", "long"]

[[models]]
provider = "polza"
model = "gpt-6-luna-pro"
context_window = 1000000
price_in_per_mtok = 10.0
price_out_per_mtok = 30.0
tags = ["strong", "censor"]

[profiles.default]
version = 1

[[profiles.default.steps]]
id = "generate"
tags = ["cheap"]
min_context = 32000

[profiles.verify]
version = 2

[[profiles.verify.steps]]
id = "generate"
tags = ["cheap"]

[[profiles.verify.steps]]
id = "check"
kind = "verify"
tags = ["strong", "censor"]
on_fail = "reject"
"""


class FakeIdu:
    """Минимальный Idu-клиент: пишет вызовы, отдаёт заданный сценарий."""

    def __init__(self, responses=None):
        self.responses = list(responses or [])
        self.calls: list[dict] = []

    def call(self, **kwargs):
        self.calls.append(kwargs)
        if not self.responses:
            return {
                "ok": True,
                "text": "ok",
                "provider": kwargs["provider"],
                "model": kwargs["model"],
                "usage": {"total_tokens": 7},
                "cost_rub": 0.01,
            }
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def catalog(self):
        return {"models": []}


@pytest.fixture
def cfg(tmp_path: Path):
    path = tmp_path / "mudu.toml"
    path.write_text(TOML, encoding="utf-8")
    return load_config(path)


def _turn(mudu: Mudu, **overrides):
    payload = {
        "request_id": "req-1",
        "messages": [{"role": "user", "content": "привет"}],
        "profile": {"name": "default", "version": 1},
        "budget": {"max_tokens": 128, "seconds": 30},
        "idempotency_key": "idem-1",
    }
    payload.update(overrides)
    return mudu.turn(payload)


def test_chooses_cheapest_matching(cfg):
    mudu = Mudu(cfg, FakeIdu())
    status, body = _turn(mudu)
    assert status == 200
    step = body["trace"]["steps"][0]
    assert step["selected"]["provider"] == "deepseek"
    assert step["selected"]["model"] == "deepseek-chat"
    assert step["actual"]["model"] == "deepseek-chat"
    assert body["status"] == "ok"


def test_allowlist_filters(cfg):
    mudu = Mudu(cfg, FakeIdu())
    status, body = _turn(mudu, allow={"models": ["routerai/*"]})
    assert status == 200
    assert body["trace"]["steps"][0]["selected"]["provider"] == "routerai"


def test_min_context_filters(cfg, tmp_path):
    # Профиль требует 200k контекста, у deepseek-chat только 64k → нет кандидатов.
    big = TOML.replace("min_context = 32000", "min_context = 200000")
    path = tmp_path / "big.toml"
    path.write_text(big, encoding="utf-8")
    mudu = Mudu(load_config(path), FakeIdu())
    status, body = mudu.turn({
        "messages": [{"role": "user", "content": "hi"}],
        "profile": {"name": "default"},
        "allow": {"models": ["deepseek/*"]},
    })
    assert status == 502
    assert body["trace"]["error"] == "NoModelCandidates"


def test_idempotency_key_per_step(cfg):
    fake = FakeIdu()
    mudu = Mudu(cfg, fake)
    _turn(mudu)
    assert fake.calls[0]["idempotency_key"] == "idem-1:generate"


def test_fallback_on_pre_execution_denial(cfg):
    fake = FakeIdu([
        IduError(code="QatumDenied", message="no", status=403),
        {"ok": True, "text": "second", "provider": "routerai",
         "model": "deepseek/deepseek-v4.1-flash", "usage": {"total_tokens": 5}},
    ])
    mudu = Mudu(cfg, fake)
    status, body = _turn(mudu)
    assert status == 200
    assert body["text"] == "second"
    step = body["trace"]["steps"][0]
    assert step["actual"]["provider"] == "routerai"
    assert len(step["attempts"]) == 1


def test_timeout_is_unknown_without_retry(cfg):
    fake = FakeIdu([IduTimeout(5)])
    mudu = Mudu(cfg, fake)
    status, body = _turn(mudu)
    assert status == 504
    assert body["status"] == "unknown"
    assert len(fake.calls) == 1  # слепого повтора нет


def test_profile_version_mismatch(cfg):
    mudu = Mudu(cfg, FakeIdu())
    status, body = _turn(mudu, profile={"name": "default", "version": 9})
    assert status == 409
    assert body["code"] == "ProfileVersionMismatch"


def test_verify_step_rejects(cfg):
    fake = FakeIdu([
        {"ok": True, "text": "draft", "provider": "deepseek", "model": "deepseek-chat",
         "usage": {"total_tokens": 3}},
        {"ok": True, "text": "FAIL: лор нарушен", "provider": "polza",
         "model": "gpt-6-luna-pro", "usage": {"total_tokens": 4}},
    ])
    mudu = Mudu(cfg, fake)
    status, body = mudu.turn({
        "messages": [{"role": "user", "content": "hi"}],
        "profile": {"name": "verify", "version": 2},
    })
    assert status == 502
    assert body["trace"]["error"] == "VerifyRejected"
    assert body["trace"]["steps"][1]["verdict"] == "FAIL"


# ── стык с настоящим Idu (fake provider) ─────────────────────────────────────

def _idu_gateway(tmp_path: Path) -> Gateway:
    provider = ProviderConfig(
        name="routerai",
        base_url="http://fake",
        api_key=Secret("k"),
        default_model="deepseek/deepseek-v4.1-flash",
        price_input_per_mtok=1.0,
        price_output_per_mtok=3.0,
    )
    cfg = GatewayConfig(providers={"routerai": provider})
    return Gateway(
        cfg,
        authorizer=StaticAuthorizer({"mudu": {"llm.call"}}),
        transport=FakeTransport(),
    )


class FakeTransport:
    def __init__(self):
        self.calls = []

    def post_json(self, url, headers, payload, timeout):
        self.calls.append(payload)
        return 200, {
            "id": "x",
            "model": payload["model"],
            "choices": [{"index": 0, "message": {"role": "assistant", "content": "pong"},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5},
        }


def test_mudu_to_idu_http(tmp_path):
    idu = serve_idu(_idu_gateway(tmp_path), host="127.0.0.1", port=0, dry_run=True)
    threading.Thread(target=idu.serve_forever, daemon=True).start()
    base = "http://%s:%s" % idu.server_address[:2]

    toml = TOML.replace('base_url = "http://127.0.0.1:1"', f'base_url = "{base}"')
    path = tmp_path / "m.toml"
    path.write_text(toml, encoding="utf-8")
    mudu = Mudu(load_config(path), IduClient(base_url=base, agent="mudu", timeout_s=5))

    server = serve_mudu(mudu, host="127.0.0.1", port=0, dry_run=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    mbase = "http://%s:%s" % server.server_address[:2]

    req = urllib.request.Request(
        mbase + "/v1/turn",
        data=json.dumps({
            "messages": [{"role": "user", "content": "ping"}],
            "profile": {"name": "default", "version": 1},
            "allow": {"models": ["routerai/*"]},
            "idempotency_key": "i-1",
        }).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=10) as response:
        body = json.loads(response.read())
    assert response.status == 200
    assert body["text"] == "pong"
    assert body["trace"]["steps"][0]["actual"]["provider"] == "routerai"
    assert body["trace"]["steps"][0]["tokens"] == 5

    try:
        server.shutdown(); server.server_close()
        idu.shutdown(); idu.server_close()
    finally:
        pass


def test_metrics_endpoint(tmp_path):
    """P2 #79: /metrics Mudu — nq_mudu_* семейства."""
    import urllib.request
    from mudu.gateway import Mudu as _Mudu
    from mudu.server import serve as serve_mudu

    path = tmp_path / "m.toml"
    path.write_text(TOML, encoding="utf-8")
    mudu = _Mudu(load_config(path), FakeTransport())
    server = serve_mudu(mudu, host="127.0.0.1", port=0, dry_run=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = "http://%s:%s" % server.server_address[:2]
    try:
        with urllib.request.urlopen(base + "/metrics", timeout=5) as resp:
            body = resp.read().decode()
        assert resp.status == 200
        assert "nq_mudu_up 1" in body
        assert "nq_mudu_models" in body
    finally:
        server.shutdown()
        server.server_close()


def test_payload_agent_is_forwarded_to_idu(cfg):
    fake = FakeIdu()
    mudu = Mudu(cfg, fake)
    status, _body = _turn(mudu, agent="selftest")
    assert status == 200
    assert fake.calls[0]["agent"] == "selftest"
