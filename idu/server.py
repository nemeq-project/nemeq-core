"""HTTP-обёртка llm-gateway.

Слушает loopback: worker в той же cgroup ходит на `127.0.0.1:<port>`.
Наружу порт не выставляется — единственный egress к провайдерам делает
сам процесс gateway, а не worker.
"""

from __future__ import annotations

import errno
import json
import os
import socket
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .errors import GatewayError
from .gateway import CallRequest, Gateway

MAX_BODY = 8 * 1024 * 1024  # 8 МиБ: контекст сессии может быть крупным


class Handler(BaseHTTPRequestHandler):
    gateway: Gateway | None = None
    require_token: str | None = None
    token_agents: dict[str, str] | None = None

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # журнал — audit.jsonl, не stderr

    def _json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802
        if self.token_agents is not None:
            token = self.headers.get("X-Nemeq-Token") or ""
            if token not in self.token_agents:
                return self._json(401, {"code": "Unauthorized", "message": "valid token required"})
        if self.path == "/healthz":
            providers = sorted(self.gateway.config.providers) if self.gateway else []
            return self._json(200, {"status": "ok", "providers": providers})
        if self.path == "/metrics":
            body = (self.gateway.metrics.render() if self.gateway else "").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; version=0.0.4; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        return self._json(404, {"code": "NotFound", "message": "unknown path"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path != "/v1/call":
            return self._json(404, {"code": "NotFound", "message": "unknown path"})
        if self.gateway is None:
            return self._json(503, {"code": "Unavailable", "message": "gateway not bound"})
        if self.token_agents is not None:
            token = self.headers.get("X-Nemeq-Token") or ""
            bound_agent = self.token_agents.get(token)
            if bound_agent is None:
                return self._json(401, {"code": "Unauthorized", "message": "valid token required"})
        else:
            bound_agent = None

        length = int(self.headers.get("Content-Length", 0) or 0)
        if length <= 0 or length > MAX_BODY:
            return self._json(413, {"code": "TooLarge", "message": "body size"})
        try:
            payload = json.loads(self.rfile.read(length))
        except ValueError:
            return self._json(400, {"code": "BadRequest", "message": "invalid JSON"})

        try:
            if bound_agent is not None:
                if "agent" in payload and str(payload["agent"]) != bound_agent:
                    return self._json(403, {"code": "QatumDenied", "message": "token is bound to another agent"})
                payload["agent"] = bound_agent
            request = CallRequest(
                agent=str(payload["agent"]),
                messages=payload["messages"],
                provider=str(payload["provider"]),
                model=str(payload["model"]),
                tools=payload.get("tools"),
                max_tokens=payload.get("max_tokens"),
                timeout_s=payload.get("timeout_s"),
                idempotency_key=payload.get("idempotency_key"),
                grant_token=self.headers.get("X-Nemeq-Grant"),
                epoch=int(payload.get("epoch", 0) or 0),
                runtime_generation=int(payload.get("runtime_generation", 0) or 0),
                package_revision=int(payload.get("package_revision", 0) or 0),
            )
        except (KeyError, TypeError) as exc:
            return self._json(400, {"code": "BadRequest", "message": f"missing field: {exc}"})

        if not isinstance(request.messages, list) or not request.messages:
            return self._json(400, {"code": "BadRequest", "message": "messages must be non-empty"})

        try:
            result = self.gateway.call(request)
        except GatewayError as exc:  # конфигурационные отказы
            return self._json(503, exc.to_dict())
        except Exception as exc:  # noqa: BLE001 - наружу не выпускаем
            return self._json(500, {"code": "Internal", "message": str(exc)})

        status = 200 if result.ok else _http_status(result.error)
        return self._json(status, result.to_dict())


def _http_status(error: GatewayError | None) -> int:
    if error is None:
        return 200
    if error.code == "QatumDenied":
        return 403
    if error.code == "QuotaExceeded":
        return 429
    if error.code == "TimeoutUnknown":
        return 504
    if error.code == "IdempotencyConflict":
        return 409
    return 502


def serve(gateway: Gateway, host: str = "127.0.0.1", port: int = 8711, *, dry_run=None):
    """Блокирующий сервер. Возвращает объект, чтобы тесты могли shutdown()."""
    Handler.gateway = gateway
    if host not in ("127.0.0.1", "::1", "localhost"):
        raw = os.environ.get("NEMEQ_IDU_TOKENS", "")
        tokens: dict[str, str] = {}
        for item in raw.split(","):
            if ":" not in item:
                continue
            token, agent = item.split(":", 1)
            token, agent = token.strip(), agent.strip()
            if not token or not agent:
                raise SystemExit("NEMEQ_IDU_TOKENS: empty token/agent forbidden")
            tokens[token] = agent
        if not tokens:
            raise SystemExit("non-loopback bind requires NEMEQ_IDU_TOKENS=token:agent,...")
        if os.environ.get("NEMEQ_IDU_TLS_TERMINATED") != "1":
            raise SystemExit("non-loopback bind requires NEMEQ_IDU_TLS_TERMINATED=1 (TLS proxy)")
        Handler.token_agents = tokens
    else:
        Handler.token_agents = None
    server = ThreadingHTTPServer((host, port), Handler)
    if dry_run is not None:
        return server
    server.serve_forever()
    return server


class UnixHTTPServer(ThreadingHTTPServer):
    """HTTP-сервер на AF_UNIX. proto-профиль: Idu на UDS (APP §4.2a)."""

    address_family = socket.AF_UNIX
    allow_reuse_address = False

    def server_bind(self) -> None:
        # Пропускаем TCP-специфичный bind из HTTPServer: он делает
        # setsockopt(SO_REUSEADDR) и getfqdn(), что для AF_UNIX неприменимо.
        self.socket.bind(self.server_address)
        self.server_name = "nemeq-idu"
        self.server_port = 0


def _probe_connect(path: str) -> int | None:
    """Проверить сокет пробным connect.

    Возвращает None, если соединение установилось (слушатель жив), иначе
    errno ошибки — решение принимает prepare_uds.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(2)
    try:
        probe.connect(path)
    except OSError as exc:
        return exc.errno or -1
    else:
        return None
    finally:
        probe.close()


def prepare_uds(path: str, *, gid: int | None = None, mode: int = 0o660) -> None:
    """Подготовить путь сокета: создать каталог, убрать stale, защитить живой.

    Живой сокет не удаляем. Stale — только однозначный отказ слушателя
    (ECONNREFUSED/ENOENT). Любая другая ошибка пробы (EACCES, таймаут)
    означает «неизвестно» → запуск прерывается, путь остаётся.
    """
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        raise SystemExit(f"{path} exists and is not a socket")
    err = _probe_connect(path)
    if err is None:
        raise SystemExit(
            f"{path} is served by a live process; stop it before starting a new one"
        )
    if err not in (errno.ECONNREFUSED, errno.ENOENT):
        raise SystemExit(
            f"cannot probe {path} (errno {err}); refusing to remove a socket "
            "whose liveness is unknown"
        )
    os.unlink(path)


def serve_uds(
    gateway: Gateway,
    path: str,
    *,
    gid: int | None = None,
    mode: int = 0o660,
    dry_run=None,
):
    """Блокирующий UDS-сервер. Возвращает объект для тестов (dry_run)."""
    Handler.gateway = gateway
    Handler.token_agents = None
    prepare_uds(path, gid=gid, mode=mode)
    server = UnixHTTPServer(path, Handler)
    try:
        os.chmod(path, mode)
        if gid is not None:
            os.chown(path, -1, gid)
    except OSError as exc:
        server.server_close()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
        raise SystemExit(f"cannot set UDS permissions on {path}: {exc}") from exc
    if dry_run is not None:
        return server
    try:
        server.serve_forever()
    finally:
        server.server_close()
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass
    return server
