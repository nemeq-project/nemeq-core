"""kisib-сервис (Subur-срез): JSON по Unix-сокету с проверкой peer uid.

Протокол (одна строка JSON → одна строка JSON):
  {"method":"init"|"put"|"get"|"list"|"delete"|"shred", "epishu":"...", ...}

Права: `NEMEQ_KISIB_UID_MAP` (`uid:actor,...`), fail-closed. Без записи для
peer uid — отказ `Denied`. Ключи/данные не логируются.

Сокет: `NEMEQ_KISIB_SOCK` (по умолчанию `/run/nemeq/kisib.sock`), 0600.

Entrypoint (CLI):
  python -m massaru.kisib_server \\
      --uds /run/nemeq-proto/kisib.sock \\
      --uid-map 999:massaru \\
      [--mode 0660]
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import signal
import socket
import struct
import sys
import threading
from pathlib import Path
from typing import Any

from .kisib import KisibError, KisibLocked, KisibTampered, KisibVault

DEFAULT_SOCK = "/run/nemeq/kisib.sock"
MAX_REQUEST = 4 * 1024 * 1024


class KisibDenied(Exception):
    pass


def parse_uid_map(raw: str) -> dict[int, str]:
    mapping: dict[int, str] = {}
    for pair in (raw or "").split(","):
        pair = pair.strip()
        if not pair:
            continue
        uid_s, _, actor = pair.partition(":")
        try:
            mapping[int(uid_s.strip())] = actor.strip()
        except ValueError as exc:
            raise SystemExit(f"NEMEQ_KISIB_UID_MAP: invalid uid in {pair!r}") from exc
    return mapping


def _vault(request: dict, epishu_root: Path, keys_root: Path) -> KisibVault:
    epishu = request.get("epishu")
    if not isinstance(epishu, str) or not epishu:
        raise KisibError("missing epishu")
    return KisibVault(epishu, epishu_root, keys_root)


def dispatch(
    request: Any,
    *,
    uid: int,
    uid_map: dict[int, str],
    epishu_root: Path,
    keys_root: Path,
) -> dict:
    """Обработать один запрос. Возвращает ответ; исключения — наверх."""
    if uid not in uid_map:
        raise KisibDenied(f"uid {uid} has no grant")
    if not isinstance(request, dict):
        raise KisibError("request must be an object")
    method = request.get("method")
    vault = _vault(request, epishu_root, keys_root)
    if method == "init":
        vault.init()
        return {"ok": True, "epishu": request["epishu"]}
    if method == "put":
        key = request.get("key")
        if not isinstance(key, str) or not key:
            raise KisibError("missing key")
        data = base64.b64decode(request.get("data", ""), validate=True)
        aad = base64.b64decode(request.get("aad", ""), validate=True)
        out = vault.put(key, data, aad=aad)
        return {"ok": True, **out}
    if method == "get":
        key = request.get("key")
        if not isinstance(key, str) or not key:
            raise KisibError("missing key")
        return {"ok": True, "key": key,
                "data": base64.b64encode(vault.get(key)).decode()}
    if method == "list":
        return {"ok": True, "keys": vault.list()}
    if method == "delete":
        key = request.get("key")
        if not isinstance(key, str) or not key:
            raise KisibError("missing key")
        return {"ok": True, "deleted": vault.delete(key), "key": key}
    if method == "shred":
        vault.shred()
        return {"ok": True, "shredded": True}
    raise KisibError(f"unknown method: {method!r}")


def _peer_uid(conn: socket.socket) -> int:
    creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                            struct.calcsize("3i"))
    _pid, uid, _gid = struct.unpack("3i", creds)
    return uid


def _serve_one(conn: socket.socket, *, uid_map: dict[int, str],
               epishu_root: Path, keys_root: Path) -> None:
    try:
        uid = _peer_uid(conn)
        raw = b""
        while b"\n" not in raw and len(raw) < MAX_REQUEST:
            chunk = conn.recv(65536)
            if not chunk:
                break
            raw += chunk
        request = json.loads(raw.split(b"\n", 1)[0])
        try:
            response = dispatch(request, uid=uid, uid_map=uid_map,
                                epishu_root=epishu_root, keys_root=keys_root)
        except KisibDenied as exc:
            response = {"ok": False, "code": "Denied", "detail": str(exc)}
        except KisibLocked as exc:
            response = {"ok": False, "code": "Locked", "detail": str(exc)}
        except KisibTampered as exc:
            response = {"ok": False, "code": "Tampered", "detail": str(exc)}
        except (KisibError, ValueError, KeyError) as exc:
            response = {"ok": False, "code": "BadRequest", "detail": str(exc)}
        conn.sendall(json.dumps(response, ensure_ascii=False).encode() + b"\n")
    except Exception:  # noqa: BLE001 - сервис не должен падать от одного клиента
        pass
    finally:
        try:
            conn.close()
        except OSError:
            pass


def serve(*, sock_path: str | None = None, uid_map: dict[int, str] | None = None,
          epishu_root: str | Path | None = None,
          keys_root: str | Path | None = None,
          stop: threading.Event | None = None,
          sock_mode: int = 0o600,
          _server_ref: list | None = None) -> None:
    if sock_mode not in (0o600, 0o660):
        raise SystemExit(f"invalid socket mode: {oct(sock_mode)} (0600|0660)")
    sock = sock_path or os.environ.get("NEMEQ_KISIB_SOCK", DEFAULT_SOCK)
    mapping = uid_map if uid_map is not None else parse_uid_map(
        os.environ.get("NEMEQ_KISIB_UID_MAP", ""))
    if not mapping:
        raise SystemExit("NEMEQ_KISIB_UID_MAP is empty: fail-closed")
    root = Path(epishu_root or os.environ.get("NEMEQ_KISIB_EPISHU_ROOT",
                str(Path.home() / ".nemeq" / "epishu")))
    keys = Path(keys_root or os.environ.get("NEMEQ_KISIB_KEYS_ROOT",
                str(Path.home() / ".nemeq" / "keys")))
    path = Path(sock)
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    server.bind(str(path))
    os.chmod(path, sock_mode)
    server.listen(8)
    print(f"kisib: listening {path}", file=sys.stderr, flush=True)

    # External reference for graceful _shutdown() from outside
    if _server_ref is not None:
        _server_ref[0] = server

    if stop is None:
        stop = threading.Event()
        def _term(_signum, _frame):
            stop.set()
            _shutdown(server)
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
    try:
        while stop is None or not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                break
            _serve_one(conn, uid_map=mapping, epishu_root=root, keys_root=keys)
    finally:
        server.close()
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def _shutdown(sock: socket.socket | None) -> None:
    """Разбудить blocking accept() — EINTR через shutdown."""
    try:
        sock.shutdown(socket.SHUT_RD)
    except OSError:
        pass


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m massaru.kisib_server",
        description="kisib-сервис: JSON по Unix-сокету с проверкой peer uid",
    )
    parser.add_argument(
        "--uds", default=None,
        help="путь Unix-сокета (default: env NEMEQ_KISIB_SOCK or /run/nemeq/kisib.sock)",
    )
    parser.add_argument(
        "--uid-map", default=None,
        help="allowlist uid:actor,... (required, fail-closed)",
    )
    parser.add_argument(
        "--mode", default="0600",
        help="права сокета (default: 0600, разрешено 0660)",
    )
    parser.add_argument(
        "--epishu-root", default=None,
        help="корень epishu-каталогов (default: env или ~/.nemeq/epishu)",
    )
    parser.add_argument(
        "--keys-root", default=None,
        help="корень KEK-ключей (default: env или ~/.nemeq/keys)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI-обёртка для systemd: --uds/--uid-map/--epishu-root/--keys-root/--mode."""
    import argparse

    parser = argparse.ArgumentParser(prog="kisib-server")
    parser.add_argument("--uds", "--sock", dest="sock", default=None,
                        help="Unix-сокет (default NEMEQ_KISIB_SOCK)")
    parser.add_argument("--uid-map", default=None,
                        help="uid:actor,... (default NEMEQ_KISIB_UID_MAP)")
    parser.add_argument("--epishu-root", default=None)
    parser.add_argument("--keys-root", default=None)
    parser.add_argument("--mode", default="0600",
                        help="права сокета: 0600 (default) или 0660")
    args = parser.parse_args(argv)
    try:
        sock_mode = int(args.mode, 8)
    except ValueError as exc:
        raise SystemExit(f"--mode must be octal: {args.mode!r}") from exc
    serve(
        sock_path=args.sock,
        uid_map=parse_uid_map(args.uid_map) if args.uid_map else None,
        epishu_root=args.epishu_root,
        keys_root=args.keys_root,
        sock_mode=sock_mode,
    )
    return 0


def main_cli() -> None:
    """Enhanced CLI entrypoint: --uds/--uid-map/--mode, SIGTERM graceful, fail-closed."""
    parser = _build_parser()
    args = parser.parse_args()

    # Fail-closed: --uid-map обязателен
    uid_map_raw = args.uid_map
    if not uid_map_raw:
        uid_map_raw = os.environ.get("NEMEQ_KISIB_UID_MAP")
    if not uid_map_raw:
        parser.error("--uid-map is required (fail-closed)")

    uid_map = parse_uid_map(uid_map_raw)
    try:
        sock_mode = int(args.mode, 8)
    except ValueError as exc:
        sys.exit(f"--mode: invalid octal: {args.mode!r}")

    stop = threading.Event()
    server_ref: list[socket.socket | None] = [None]

    def _sigterm(_signum: int, _frame: Any) -> None:
        stop.set()
        _shutdown(server_ref[0])

    signal.signal(signal.SIGTERM, _sigterm)

    serve(
        sock_path=args.uds,
        uid_map=uid_map,
        epishu_root=args.epishu_root,
        keys_root=args.keys_root,
        stop=stop,
        sock_mode=sock_mode,
        _server_ref=server_ref,
    )


if __name__ == "__main__":
    main_cli()
