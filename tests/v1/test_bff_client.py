"""D3 BFF HTTPS client."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from apiserver.bff_auth import AuthError
from apiserver.bff_client import BffClient


class FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status = status
        self._body = body

    def read(self):
        return self._body


class FakeConn:
    last = None
    status = 200
    body = b'{"ok": true}'

    def __init__(self, host, port, timeout=None, context=None):
        self.host, self.port = host, port
        self.context = context
        self.seen = None
        FakeConn.last = self

    def request(self, method, path, body=None, headers=None):
        self.seen = {"method": method, "path": path, "body": body, "headers": headers}

    def getresponse(self):
        return FakeResponse(self.status, self.body)

    def close(self):
        pass


def _client(**over):
    data = dict(base_url="https://k1.example/api", token="t", allowed_hosts={"k1.example"},
                actor="root", canary="canary-1")
    data.update(over)
    return BffClient(**data)


def test_https_client_context_headers_canary():
    with patch("apiserver.bff_client.http.client.HTTPSConnection", FakeConn):
        status, body = _client().request("GET", "/v1/meta")
    assert status == 200 and body["ok"] is True
    assert FakeConn.last.seen["path"] == "/api/v1/meta"
    headers = FakeConn.last.seen["headers"]
    assert headers["Authorization"] == "Bearer t"
    assert headers["X-Nemeq-Actor"] == "root"
    assert headers["X-Nemeq-Canary"] == "canary-1"
    assert FakeConn.last.context.check_hostname is True


def test_redirect_denied():
    class Redirect(FakeConn):
        status = 302
    with patch("apiserver.bff_client.http.client.HTTPSConnection", Redirect):
        with pytest.raises(AuthError) as exc:
            _client().request("GET", "/v1/meta")
    assert exc.value.status == 403


def test_bad_url_and_missing_token():
    with pytest.raises(AuthError):
        _client(base_url="http://k1.example")
    with pytest.raises(AuthError):
        _client(token="")
