"""HTTP-обёртка llm-gateway.

Слушает loopback: worker в той же cgroup ходит на `127.0.0.1:<port>`.
Наружу порт не выставляется — единственный egress к провайдерам делает
сам процесс gateway, а не worker.
"""

from __future__ import annotations

import errno
import fcntl
import json
import os
import socket
import stat
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .errors import GatewayError, QuotaExceeded
from .gateway import CallRequest, Gateway

MAX_BODY = 8 * 1024 * 1024  # 8 МиБ: контекст сессии может быть крупным


class Handler(BaseHTTPRequestHandler):
    gateway: Gateway | None = None
    require_token: str | None = None
    token_agents: dict[str, str] | None = None

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003
        pass  # журнал — audit.jsonl, не stderr

    def _json(self, status: int, payload: dict,
              headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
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
        if self.path == "/v1/catalog":
            # Каталог для Mudu: только разрешённые провайдеры и модели.
            # health пока «unprobed» — активные пробы появятся отдельно;
            # не выдавать это за подтверждённую доступность.
            models = []
            if self.gateway is not None:
                for provider in self.gateway.config.providers.values():
                    if not provider.default_model:
                        continue
                    models.append(
                        {
                            "provider": provider.name,
                            "model": provider.default_model,
                            "context_window": provider.context_window,
                            "price_in_per_mtok": provider.price_input_per_mtok,
                            "price_out_per_mtok": provider.price_output_per_mtok,
                            "health": "unprobed",
                            "tags": list(provider.tags),
                        }
                    )
            return self._json(200, {"models": models})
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
            request_kwargs = {
                "agent": str(payload["agent"]),
                "messages": payload["messages"],
                "provider": str(payload["provider"]),
                "model": str(payload["model"]),
                "tools": payload.get("tools"),
                "max_tokens": payload.get("max_tokens"),
                "timeout_s": payload.get("timeout_s"),
                "idempotency_key": payload.get("idempotency_key"),
                "grant_token": self.headers.get("X-Nemeq-Grant"),
                "epoch": int(payload.get("epoch", 0) or 0),
                "runtime_generation": int(payload.get("runtime_generation", 0) or 0),
                "package_revision": int(payload.get("package_revision", 0) or 0),
            }
            if payload.get("request_id") is not None:
                request_id = payload["request_id"]
                if not isinstance(request_id, str) or not request_id:
                    return self._json(400, {"code": "BadRequest", "message": "request_id must be a non-empty string"})
                request_kwargs["request_id"] = request_id
            attempt_raw = payload.get("attempt_id", 0)
            if isinstance(attempt_raw, bool) or not isinstance(attempt_raw, int) or attempt_raw < 0:
                return self._json(400, {"code": "BadRequest", "message": "attempt_id must be a non-negative integer"})
            request_kwargs["attempt_id"] = attempt_raw
            request = CallRequest(**request_kwargs)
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
        headers: dict[str, str] = {}
        if (status == 429 and isinstance(result.error, QuotaExceeded)
                and result.error.retry_after):
            headers["Retry-After"] = str(max(1, int(result.error.retry_after)))
        return self._json(status, result.to_dict(), headers=headers)


def _http_status(error: GatewayError | None) -> int:
    if error is None:
        return 200
    if error.code == "QatumDenied":
        return 403
    if error.code == "QuotaExceeded":
        return 429
    if error.code == "QuotaStoreUnavailable":
        return 503
    if error.code == "BudgetDenied":
        return 402
    if error.code == "TimeoutUnknown":
        return 504
    if error.code in (
        "IdempotencyConflict",
        "StaleEpoch",
        "LeaseConflict",
        "ReservationConflict",
        "ReservationExpired",
        "ReservationUnknown",
    ):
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
    """HTTP-сервер на AF_UNIX. proto-профиль: Idu на UDS (APP §4.2a).

    Права применяются в server_bind — то есть ДО listen (server_activate).
    Сокет, который ещё не слушает, подключить нельзя, поэтому окно, где
    путь существует с широкими правами, недоступно снаружи.
    """

    address_family = socket.AF_UNIX
    allow_reuse_address = False
    uds_mode: int = 0o660
    uds_gid: int | None = None
    uds_ino: int | None = None

    def __init__(self, address, handler, *, mode: int = 0o660, gid: int | None = None,
                 bind_and_activate: bool = True) -> None:
        self.uds_mode = mode
        self.uds_gid = gid
        super().__init__(address, handler, bind_and_activate)

    def server_bind(self) -> None:
        # TCP-специфичный bind из HTTPServer неприменим к AF_UNIX.
        old_umask = os.umask(0o077)
        try:
            self.socket.bind(self.server_address)
        finally:
            os.umask(old_umask)
        self.server_name = "nemeq-idu"
        self.server_port = 0
        self._apply_uds_perms()

    def _apply_uds_perms(self) -> None:
        path = self.server_address
        # follow_symlinks=False: права не уходят на цель подменённой ссылки.
        os.chmod(path, self.uds_mode, follow_symlinks=False)
        if self.uds_gid is not None:
            os.chown(path, -1, self.uds_gid, follow_symlinks=False)
        self.uds_ino = os.lstat(path).st_ino

    def server_activate(self) -> None:
        super().server_activate()  # listen — только после прав


def _probe_connect(path: str) -> int | None:
    """Проверить сокет пробным connect.

    None — соединение установилось (слушатель жив), иначе errno ошибки.
    """
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(2)
    try:
        probe.connect(path)
    except OSError as exc:
        return exc.errno or -1
    finally:
        probe.close()
    return None


def prepare_uds(path: str, *, gid: int | None = None, mode: int = 0o660) -> None:
    """Проверить путь сокета перед bind. НИЧЕГО не удаляет.

    Удаление stale-сокета по пути — принципиально гонка (lstat → unlink
    между проверкой и удалением путь может быть подменён, а inode
    переиспользован). Поэтому очистку выполняет тот, кто владеет запуском:
    в proto-профиле это systemd (`ExecStartPre=-rm -f <sock>`), а не код.

    Живой сокет → отказ (не отцепляем работающий сервер от пути).
    Мёртвый stale → отказ с подсказкой удалить явно.
    Не-сокет на месте пути → отказ.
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
            f"cannot probe {path} (errno {err}); refusing to start while "
            "the socket liveness is unknown"
        )
    raise SystemExit(
        f"stale socket at {path}; remove it explicitly "
        "(proto profile: ExecStartPre=-/usr/bin/rm -f) — auto-removal is unsafe"
    )


def serve_uds(
    gateway: Gateway,
    path: str,
    *,
    gid: int | None = None,
    mode: int = 0o660,
    dry_run=None,
):
    """Блокирующий UDS-сервер.

    Единый lifecycle: подготовка → bind с правами → listen → обслуживание →
    снятие своего сокета. Всё под flock на `<path>.lock`, поэтому два
    процесса не готовят путь одновременно. В finally удаляется только
    сокет, созданный этим процессом (сверка inode).
    """
    Handler.gateway = gateway
    Handler.token_agents = None

    lock_fd = os.open(f"{path}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    server: UnixHTTPServer | None = None
    keep = dry_run is not None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        prepare_uds(path, gid=gid, mode=mode)
        # Права и inode пишутся в server_bind (до listen), listen — в
        # server_activate внутри конструктора.
        server = UnixHTTPServer(path, Handler, mode=mode, gid=gid)
        if keep:
            return server
        server.serve_forever()
        return server
    finally:
        if server is not None and not keep:
            # Путь сокета не удаляем: владелец очистки — запуск (systemd
            # ExecStartPre/ExecStopPost). unlink по пути в процессе — TOCTOU,
            # и inode переиспользуется, поэтому сверка ino не гарантия.
            server.server_close()
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)
