"""D3 middleware: bearer/actor/cross-Kalam at HTTP boundary."""

from __future__ import annotations

import threading

from apiserver._testkit import API, call
from apiserver.bff_auth import TokenStore
from apiserver.handlers import Api
from apiserver.openapi import build_openapi
from apiserver.server import make_server
from massaru.store import Store


def _server(tmp_path):
    store = Store(tmp_path / "store")
    store.put("grants/admin", {"name": "admin", "spec": {
        "subject": "root", "role": "admin", "scope": "*", "verbs": ["*"]}},
        expected_rev=0)
    tokens = TokenStore()
    tokens.add("good", kalam_id="k1", actor="root")
    tokens.add("other", kalam_id="k2", actor="root")
    api = Api(store, lambda: store.list("grants/")[0])
    srv = make_server(api, port=0, openapi=build_openapi(),
                      bff_auth=tokens, bff_kalam_id="k1")
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, store, t


def _call(srv, token=None, actor="root"):
    headers = {"X-Nemeq-Actor": actor}
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return call(srv, "GET", f"{API}/leases", headers_extra=headers)


def test_middleware_401_403_and_valid(tmp_path):
    srv, store, t = _server(tmp_path)
    try:
        assert _call(srv, None)[0] == 401
        assert _call(srv, "bad")[0] == 401
        assert _call(srv, "good", actor="other")[0] == 403
        assert _call(srv, "other")[0] == 403
        assert _call(srv, "good")[0] == 200
    finally:
        srv.shutdown(); srv.server_close(); t.join(timeout=5); store.close()
