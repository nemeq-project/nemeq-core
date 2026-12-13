"""store-unify: контроллер читает Epishu через control-plane API.

Фейковый сервер повторяет форму apiserver (API_SCHEMA.md §4/§6a):
watch-страница ``{items:[{type,rev,object}], metadata:{nextRev}}``,
list-страница envelope-ов, GET объекта и PUT /status с CAS-токеном.
Мутант «игнорирует --api-url и читает MCP-store» ловится
test_serve_api_url_mode_reconciles (tests/mutations/store_unify.json).
"""

from __future__ import annotations

import json
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from massaru import serve
from massaru.api_client import ApiDataClient
from massaru.awilu_package import load_package, materialize_package
from massaru.controller import Controller
from massaru.layout import epishu_dir
from massaru.mcp_client import MCPClientError

PREFIX = "/apis/nemeq.io/v1alpha1/epishus"


def _state(tmp_path: Path):
    src = tmp_path / "src"; src.mkdir(); (src / "p.md").write_text("x")
    manifest = {"schema_version": "1.0", "id": "golem", "prompt": "p.md",
                "tools": [], "limits": {"context": 10, "output": 10}}
    digest, _ = load_package(manifest, src)
    state = tmp_path / "state"
    dest = epishu_dir(state, "golem") / "materialized"
    materialize_package(manifest, src, dest, package_revision=1)
    spec = {"packageRef": "golem", "packageDigest": digest, "packageRevision": 1,
            "kind": "awilu", "readOnly": True}
    return state, spec


class FakeControlPlane:
    """apiserver-совместимый фейк: watch page, list, get, status PUT."""

    def __init__(self, spec: dict):
        self.spec = spec
        self.status_writes: list[dict] = []
        self.deleted = False
        self.actor = ""
        self.envelope = {
            "apiVersion": "nemeq.io/v1alpha1",
            "kind": "Epishu",
            "metadata": {"name": "golem", "uid": "u1",
                        "resourceVersion": "2-abcd1234", "generation": 1},
            "spec": spec,
            "status": {},
        }

    def handle(self, method: str, path: str, query: dict,
               body: dict | None, actor: str) -> tuple[int, dict]:
        self.actor = actor
        if not actor:
            return 403, {"title": "Forbidden", "reason": "no_actor"}
        if method == "GET" and path == PREFIX and query.get("watch"):
            if self.deleted:
                return 200, {"items": [{"type": "DELETED", "rev": 3, "object": None}],
                             "metadata": {"nextRev": 3,
                                          "fromRev": int(query.get("fromRev", "0") or 0),
                                          "limit": 100}}
            # DELETED-событие (object=null) должно отфильтроваться адаптером.
            events = [
                {"type": "DELETED", "rev": 1, "object": None},
                {"type": "ADDED", "rev": 2, "object": self.envelope},
            ]
            return 200, {"items": events,
                         "metadata": {"nextRev": 2,
                                      "fromRev": int(query.get("fromRev", "0") or 0),
                                      "limit": int(query.get("limit", "100") or 100)}}
        if method == "GET" and path == PREFIX:
            items = [] if self.deleted else [self.envelope]
            return 200, {"apiVersion": "nemeq.io/v1alpha1", "kind": "EpishuList",
                         "metadata": {"continue": ""}, "items": items}
        if method == "GET" and path == PREFIX + "/golem":
            if self.deleted:
                return 404, {"title": "NotFound"}
            return 200, self.envelope
        if method == "PUT" and path == PREFIX + "/golem/status":
            self.status_writes.append(body or {})
            return 200, {"status": (body or {}).get("status", {})}
        return 404, {"title": "NotFound"}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args) -> None:
        pass

    def _reply(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _plane(self) -> FakeControlPlane:
        return self.server.plane  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        path, _, raw = self.path.partition("?")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        actor = self.headers.get("X-Nemeq-Actor", "")
        status, payload = self._plane().handle("GET", path, query, None, actor)
        self._reply(status, payload)

    def do_PUT(self) -> None:
        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length)) if length else None
        path, _, raw = self.path.partition("?")
        query = {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}
        actor = self.headers.get("X-Nemeq-Actor", "")
        status, payload = self._plane().handle("PUT", path, query, body, actor)
        self._reply(status, payload)


@pytest.fixture
def plane(tmp_path: Path):
    state, spec = _state(tmp_path)
    fake = FakeControlPlane(spec)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    srv.plane = fake  # type: ignore[attr-defined]
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield fake, f"http://127.0.0.1:{srv.server_address[1]}", state
    srv.shutdown()
    srv.server_close()
    thread.join(timeout=5)


def test_watch_maps_api_events_to_changes(plane):
    _, url, _ = plane
    page = ApiDataClient(url, actor="massaru").watch(0, 100)
    assert page == {"changes": [{"id": "golem", "generation": 1}], "revision": 2}


def test_list_maps_envelopes(plane):
    _, url, _ = plane
    page = ApiDataClient(url, actor="massaru").list()
    assert page["items"] == [{"id": "golem", "generation": 1}]
    # list-страница не несёт journal-rev → курсор сбрасывается в 0,
    # следующий watch переливает весь журнал (post-restart recovery).
    assert page["revision"] == 0


def test_controller_ready_via_api(plane):
    """Полный путь: watch → claim(get) → reconcile → set_observed(PUT status)."""
    fake, url, state = plane
    ctrl = Controller(ApiDataClient(url, actor="massaru"), state)
    assert ctrl.run_once() == 1
    assert ctrl.cursor == 2
    assert len(fake.status_writes) == 1
    body = fake.status_writes[0]
    assert body["status"]["phase"] == "Ready"
    assert body["status"]["observedGeneration"] == 1
    assert body["status"]["epoch"] == 1
    # CAS-токен из claim-time, полный "rev-uid8".
    assert body["metadata"]["resourceVersion"] == "2-abcd1234"


def test_actor_is_required(plane):
    _, url, _ = plane
    with pytest.raises(MCPClientError) as exc:
        ApiDataClient(url, actor="")
    assert exc.value.status == 400


def test_actor_env_is_used(plane, monkeypatch):
    fake, url, _ = plane
    monkeypatch.setenv("NEMEQ_ACTOR", "ops")
    from nqctl.client import resolve_actor
    ApiDataClient(url, actor=resolve_actor(None) or "massaru").list()
    assert fake.actor == "ops"


def test_serve_api_url_mode_reconciles(plane, monkeypatch):
    """serve --api-url: MCP не требуется; phase=Ready после apply_plan.

    Мутант SU-M1 (``if api_url:`` → ``if False:``) роняет этот тест:
    контроллер уходит в snapshot-режим и не пишет status вовсе.
    """
    fake, url, state = plane

    def _no_mcp(*args, **kwargs):
        raise AssertionError("MCP must not be used with --api-url")

    monkeypatch.setattr(serve, "McpDataClient", _no_mcp)
    assert serve.serve_loop(state, once=True, api_url=url) == 0
    assert fake.status_writes, "controller must write status via API"
    assert all(w["status"]["phase"] == "Ready" for w in fake.status_writes)
    assert any(w["status"]["observedGeneration"] == 1 for w in fake.status_writes)


def test_deleted_epishu_is_not_reconciled_and_status_is_404(plane) -> None:
    """Удаление не теряется: DELETED не вызывает apply/status, а claim даёт 404.

    Семантика: удалённый Epishu исчезает из list (контроллер не reconcile-ит
    несуществующий объект), запоздалый claim/set_observed получает NotFound,
    и контроллер переживает это без падения.
    """
    fake, url, state = plane
    fake.deleted = True
    client = ApiDataClient(url, actor="massaru")
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 0  # ничего не reconcile-ится
    assert fake.status_writes == []
    with pytest.raises(MCPClientError) as exc:
        client.claim("golem", 1)
    assert exc.value.status == 404
