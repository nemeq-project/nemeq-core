from __future__ import annotations

import json
import os
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs

from .errors import Problem, problem, from_store_error, CONTENT_TYPE
from .routes import parse_request, Route
from .handlers import Api
from .bff_auth import AuthError, TokenStore, authenticate


DEFAULT_PORT: int = 8448


def port_from_env() -> int:
    try:
        return int(os.environ.get("NEMEQ_API_PORT", str(DEFAULT_PORT)))
    except (ValueError, TypeError):
        return DEFAULT_PORT


class Metrics:
    def __init__(self) -> None:
        self._counts: dict[str, int] = {}
        self._lock = threading.Lock()

    def inc(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counts[name] = self._counts.get(name, 0) + value

    def render(self) -> str:
        with self._lock:
            lines: list[str] = []
            for name in sorted(self._counts):
                lines.append(f"# TYPE {name} counter\n")
                lines.append(f"{name} {self._counts[name]}\n")
        return "".join(lines)


class Handler(BaseHTTPRequestHandler):
    api: Api | None = None
    metrics: Metrics | None = None

    def log_message(self, fmt: str, *args: Any) -> None:
        pass

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_problem(self, p: Problem) -> None:
        body = json.dumps(p.to_dict()).encode()
        self.send_response(p.status)
        self.send_header("Content-Type", CONTENT_TYPE)
        if p.headers:
            for k, v in p.headers.items():
                self.send_header(k, v)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")

    def _dispatch(self, method: str) -> None:
        path, _, raw_query = self.path.partition("?")
        query = parse_qs(raw_query, keep_blank_values=True)
        if path == "/healthz":
            status = self.server.store_status
            if self.server.store_status_fn is not None:
                try:
                    status = self.server.store_status_fn()
                except Exception as exc:  # noqa: BLE001 - health не падает
                    status = {"fsck": "unavailable", "store_state": "unavailable",
                              "read_only": False, "errors": [str(exc)]}
            code, payload = health_payload(self.server.identity, status)
            return self._send_json(code, payload)
        if path == "/openapi.json":
            return self._send_json(200, self.server.openapi)
        if path == "/metrics":
            body = (self.metrics.render() if self.metrics else "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            route, verb = parse_request(method, path, query)
        except Problem as p:
            return self._send_problem(p)
        actor = self.headers.get("X-Nemeq-Actor", "")
        kalam = ""
        if self.server.bff_auth is not None:
            try:
                rec = authenticate(
                    dict(self.headers.items()), self.server.bff_auth,
                    kalam_id=self.server.bff_kalam_id, actor=actor,
                )
                actor = rec.actor
                kalam = rec.kalam_id
            except AuthError as exc:
                return self._send_problem(problem(exc.status, exc.detail or exc.reason, exc.reason))
        body: dict = {}
        if method in ("POST", "PUT"):
            length = int(self.headers.get("Content-Length", 0))
            if length > 2 * 1024 * 1024:
                return self._send_problem(problem(413, "body exceeds 2 MiB", "TooLarge"))
            raw = self.rfile.read(length) if length else b""
            if raw:
                try:
                    body = json.loads(raw)
                except (json.JSONDecodeError, ValueError):
                    return self._send_problem(problem(400, "invalid JSON", "BadRequest"))
        api = self.api
        if api is None:
            return self._send_problem(problem(503, "no api bound", "Unavailable"))
        try:
            if verb == "get":
                result = api.get(route.plural, route.name, actor=actor)
            elif verb == "list":
                result = api.list(
                    route.plural,
                    limit=route.limit,
                    continue_token=route.continue_token,
                    actor=actor,
                )
            elif verb == "read_model":
                result = api.read_model(actor=actor)
            elif verb == "watch":
                payload = api.watch_page(
                    route.plural,
                    from_rev=route.from_rev,
                    limit=route.limit or 100,
                    actor=actor,
                )
                if self.metrics is not None:
                    self.metrics.inc("nq_api_requests_total")
                return self._send_json(200, payload)
            elif verb == "create":
                result = api.create(route.plural, body, actor=actor, kalam=kalam)
            elif verb == "update":
                result = api.update(route.plural, route.name, body, actor=actor)
            elif verb == "status":
                result = api.replace_status(route.plural, route.name, body, actor=actor)
            elif verb == "delete":
                rv = query.get("expectedRv", [None])[0] or query.get("expected_rv", [None])[0]
                result = api.delete(route.plural, route.name, expected_rv=rv,
                                   actor=actor, kalam=kalam)
            else:
                return self._send_problem(problem(405, "unknown verb", "MethodNotAllowed"))
        except Problem as p:
            return self._send_problem(p)
        except Exception as exc:
            return self._send_problem(from_store_error(exc))
        status = 201 if verb == "create" else 200
        if self.metrics is not None:
            self.metrics.inc("nq_api_requests_total")
            if status >= 400:
                self.metrics.inc("nq_api_errors_total")
        self._send_json(status, result)


def health_payload(identity: dict | None, store_status: dict | None) -> tuple[int, dict]:
    """`/healthz` как ИНВАРИАНТ, а не проверка доступности (§9.3).

    Возвращает `{instance, home_id, store_id, instance_id, rev, last_hash,
    fsck, store_state, read_only, sandbox}` из памяти живого процесса.
    ``fsck`` — legacy-поле fail-stop, НЕ результат проверки журнала; истинное
    состояние — ``store_state`` (clean/read-only/unavailable). Идентификаторы читаются при
    старте (§6.1), а не на каждый запрос: подмена `instance.toml` на диске
    отражается на СЛЕДУЮЩЕМ старте, и это нормативное поведение.

    Код 5 (`IDENTITY_MISMATCH`) — когда identity не согласована. «Сервис
    лежит» и «identity разъехалась» — разные состояния, и клиент обязан их
    различать: недоступность не доказывает, что данные целы.
    """
    identity = identity or {}
    store_status = store_status or {}

    # Сервер без инстанса ОБЯЗАН отличаться от здорового (§9.3): клиент,
    # получивший `ok`, не должен принимать «инстанса нет» за «всё хорошо».
    # Поэтому явный маркер, а не тот же 200/ok, что у живого инстанса.
    if not identity:
        return 200, {
            "status": "no-instance",
            "detail": "no instance.toml bound to this process",
        }

    required = ("instance", "home_id", "store_id", "instance_id")
    missing = [k for k in required if not identity.get(k)]
    if missing:
        return 503, {
            "status": "unavailable",
            "code": 5,
            "title": "IdentityMismatch",
            "missing": missing,
        }

    revoked = bool(store_status.get("identityMismatch"))
    if revoked:
        return 503, {
            "status": "identity-mismatch",
            "code": 5,
            "title": "IdentityMismatch",
            "detail": store_status.get("detail", "store_id differs from instance.toml"),
        }

    fsck = store_status.get("fsck", "clean")
    store_state = store_status.get("store_state")
    if store_state is None:
        store_state = ("clean" if fsck == "clean"
                       else "read-only" if fsck == "dirty" else "unavailable")
    read_only = bool(store_status.get("read_only", store_state == "read-only"))
    payload = {
        "status": "ok" if store_state == "clean" and fsck == "clean" else "degraded",
        "instance": identity["instance"],
        "home_id": identity["home_id"],
        "store_id": identity["store_id"],
        "instance_id": identity["instance_id"],
        "rev": int(store_status.get("rev", 0)),
        "last_hash": store_status.get("last_hash", ""),
        "fsck": fsck,
        "store_state": store_state,
        "read_only": read_only,
        "sandbox": store_status.get("sandbox", {}),
    }
    return (200 if payload["status"] == "ok" else 503), payload


class Server(ThreadingHTTPServer):
    """HTTP-сервер с привязанным OpenAPI-документом."""
    daemon_threads: bool = True
    openapi: dict = {}
    identity: dict = {}
    store_status: dict = {}
    # Функция живого состояния стора: `rev`/`last_hash` меняются при каждой
    # записи, поэтому их нельзя кэшировать на старте (§9.3).
    store_status_fn: object = None
    bff_auth: TokenStore | None = None
    bff_kalam_id: str = ""


def make_server(api: Api, host: str = "127.0.0.1", port: int | None = None,
                openapi: dict | None = None, *,
                identity: dict | None = None,
                store_status: dict | None = None,
                store_status_fn=None,
                bff_auth: TokenStore | None = None,
                bff_kalam_id: str = "") -> Server:
    """Создать сервер; port=None -> DEFAULT_PORT, port=0 -> эфемерный порт.

    `identity` — снимок идентичности при СТАРТЕ по протоколу «лок → чтение →
    решение» (§6.1); `store_status_fn` — живой scan-free снимок открытого
    Store на каждый запрос. `/healthz` не запускает полный fsck: он остаётся
    в `Store.fsck()` / `store_fsck.verify()`.
    """
    p = DEFAULT_PORT if port is None else port
    srv = Server((host, p), Handler)
    srv.openapi = openapi or {}
    srv.identity = identity or {}
    srv.store_status = store_status or {}
    srv.store_status_fn = store_status_fn
    srv.bff_auth = bff_auth
    srv.bff_kalam_id = bff_kalam_id
    Handler.api = api
    Handler.metrics = Metrics()
    return srv


def serve(api: Api, host: str | None = None, port: int | None = None,
          openapi: dict | None = None, *,
          identity: dict | None = None,
          store_status: dict | None = None,
          store_status_fn=None,
          bff_auth: TokenStore | None = None,
          bff_kalam_id: str = "") -> None:
    """Запустить блокирующий сервер на host/port (или NEMEQ_API_HOST/port_from_env)."""
    h = host or os.environ.get("NEMEQ_API_HOST", "127.0.0.1")
    p = port_from_env() if port is None else port
    srv = make_server(api, host=h, port=p, openapi=openapi,
                      bff_auth=bff_auth, bff_kalam_id=bff_kalam_id,
                      identity=identity, store_status=store_status,
                      store_status_fn=store_status_fn)
    print(f"listening on http://{h}:{p}", flush=True)
    srv.serve_forever()
