"""Тесты HTTP-обёртки: health, metrics, call, отказы."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request

import pytest

from conftest import FakeTransport
from idu.audit import AuditLog
from idu.authz import StaticAuthorizer
from idu.gateway import Gateway
from idu.metrics import Metrics
from idu.server import serve
from idu.transport import UrllibTransport


@pytest.fixture
def running(cfg):
    gateway = Gateway(
        cfg,
        authorizer=StaticAuthorizer({"vera": {"llm.call"}}),
        transport=FakeTransport(),
        audit=AuditLog(cfg.audit_path),
        metrics=Metrics(),
    )
    server = serve(gateway, host="127.0.0.1", port=0, dry_run=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    yield f"http://{host}:{port}"
    server.shutdown()
    server.server_close()


def _post(base, path, payload, token=None):
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["X-Nemeq-Token"] = token
    request = urllib.request.Request(base + path, data=body, method="POST", headers=headers)
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def _get(base, path):
    with urllib.request.urlopen(base + path, timeout=5) as response:
        return response.status, response.read().decode()


def test_healthz(running):
    status, body = _get(running, "/healthz")
    assert status == 200
    assert json.loads(body)["status"] == "ok"


def test_call_ok(running):
    status, body = _post(
        running,
        "/v1/call",
        {
            "agent": "vera",
            "provider": "routerai",
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert status == 200
    assert body["ok"] is True
    assert body["text"] == "привет"


def test_call_denied_is_403(running):
    status, body = _post(
        running,
        "/v1/call",
        {
            "agent": "stranger",
            "provider": "routerai",
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    assert status == 403
    assert body["error"]["code"] == "QatumDenied"


def test_metrics_endpoint(running):
    _post(
        running,
        "/v1/call",
        {
            "agent": "vera",
            "provider": "routerai",
            "model": "m",
            "messages": [{"role": "user", "content": "hi"}],
        },
    )
    status, text = _get(running, "/metrics")
    assert status == 200
    assert "nq_idu_llm_requests_total" in text


def test_bad_json_is_400(running):
    request = urllib.request.Request(
        running + "/v1/call",
        data=b"{oops",
        method="POST",
        headers={"Content-Type": "application/json"},
    )
    try:
        urllib.request.urlopen(request, timeout=5)
    except urllib.error.HTTPError as exc:
        assert exc.code == 400


def test_token_bound_to_agent(cfg):
    import os
    from conftest import FakeTransport
    from idu.audit import AuditLog
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway
    from idu.metrics import Metrics
    from idu.server import serve

    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=FakeTransport(), audit=AuditLog(cfg.audit_path), metrics=Metrics())
    os.environ["NEMEQ_IDU_TOKENS"] = "t1:vera"
    os.environ["NEMEQ_IDU_TLS_TERMINATED"] = "1"
    server = None
    try:
        server = serve(gw, host="0.0.0.0", port=0, dry_run=True)
        import threading
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        base = f"http://{host}:{port}"
        status, body = _post(base, "/v1/call", {"agent": "other", "provider": "routerai", "model": "m", "messages": [{"role": "user", "content": "hi"}]}, token="t1")
        assert status == 403
    finally:
        if server is not None:
            server.shutdown(); server.server_close()
        os.environ.pop("NEMEQ_IDU_TOKENS", None)
        os.environ.pop("NEMEQ_IDU_TLS_TERMINATED", None)


def test_empty_token_rejected(cfg):
    import os
    import pytest
    from conftest import FakeTransport
    from idu.audit import AuditLog
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway
    from idu.metrics import Metrics
    from idu.server import serve

    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=FakeTransport(), audit=AuditLog(cfg.audit_path), metrics=Metrics())
    os.environ["NEMEQ_IDU_TOKENS"] = ":vera"
    try:
        with pytest.raises(SystemExit):
            serve(gw, host="0.0.0.0", port=0, dry_run=True)
    finally:
        os.environ.pop("NEMEQ_IDU_TOKENS", None)
        os.environ.pop("NEMEQ_IDU_TLS_TERMINATED", None)


def test_get_requires_token_on_non_loopback(cfg):
    import os, threading, urllib.error
    from conftest import FakeTransport
    from idu.audit import AuditLog
    from idu.authz import StaticAuthorizer
    from idu.gateway import Gateway
    from idu.metrics import Metrics
    from idu.server import serve

    gw = Gateway(cfg, authorizer=StaticAuthorizer({"vera": {"llm.call"}}), transport=FakeTransport(), audit=AuditLog(cfg.audit_path), metrics=Metrics())
    os.environ["NEMEQ_IDU_TOKENS"] = "t1:vera"
    os.environ["NEMEQ_IDU_TLS_TERMINATED"] = "1"
    server = serve(gw, host="0.0.0.0", port=0, dry_run=True)
    try:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        host, port = server.server_address
        try:
            urllib.request.urlopen(f"http://{host}:{port}/healthz", timeout=5)
            assert False, "expected 401"
        except urllib.error.HTTPError as exc:
            assert exc.code == 401
    finally:
        server.shutdown(); server.server_close()
        os.environ.pop("NEMEQ_IDU_TOKENS", None)
        os.environ.pop("NEMEQ_IDU_TLS_TERMINATED", None)
