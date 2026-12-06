"""kisib-сервис (Subur-срез): JSON по Unix-сокету с проверкой peer uid.

Протокол (одна строка JSON → одна строка JSON):
  {"method":"init"|"put"|"get"|"list"|"delete"|"shred", "epishu":"...", ...}

Права: `NEMEQ_KISIB_UID_MAP` (`uid:actor,...`), fail-closed. Без записи для
peer uid — отказ `Denied`. Ключи/данные не логируются.

Сокет: `NEMEQ_KISIB_SOCK` (по умолчанию `/run/nemeq/kisib.sock`), 0600.
"""

from __future__ import annotations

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
from .kisib_caps import CapabilityStore

DEFAULT_SOCK = "/run/nemeq/kisib.sock"
_METHOD_OP = {
    "init": "write", "put": "write", "delete": "write",
    "get": "read", "list": "read", "shred": "shred",
}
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
    caps: CapabilityStore | None = None,
    audit_path: Path | None = None,
) -> dict:
    """Обработать один запрос. Возвращает ответ; исключения — наверх."""
    if uid not in uid_map:
        raise KisibDenied(f"uid {uid} has no grant")
    if not isinstance(request, dict):
        raise KisibError("request must be an object")
    method = request.get("method")
    epishu = request.get("epishu")
    op = _METHOD_OP.get(str(method))

    def _audit(allowed: bool, detail: str = "") -> None:
        if audit_path is None:
            return
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "ts": __import__("time").time(), "uid": uid, "actor": uid_map.get(uid, ""),
            "epishu": epishu if isinstance(epishu, str) else "", "method": method,
            "allowed": allowed, "detail": detail,
        }, ensure_ascii=False)
        with audit_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    if caps is not None:
        token = request.get("cap", "")
        if op is None or not caps.verify(str(token), str(epishu), op):
            _audit(False, "capability")
            raise KisibDenied(f"capability required for {epishu}/{op or method}")
    _audit(True)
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
               epishu_root: Path, keys_root: Path,
               caps: CapabilityStore | None = None,
               audit_path: Path | None = None) -> None:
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
                                epishu_root=epishu_root, keys_root=keys_root,
                                caps=caps, audit_path=audit_path)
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
          sock_mode: int = 0o600) -> None:
    if sock_mode not in (0o600, 0o660):
        raise SystemExit(f"invalid socket mode: {oct(sock_mode)} (0600|0660)")
    sock = sock_path or os.environ.get("NEMEQ_KISIB_SOCK", DEFAULT_SOCK)
    caps_path = os.environ.get("NEMEQ_KISIB_CAPS_PATH")
    caps = CapabilityStore(caps_path) if caps_path else None
    audit_env = os.environ.get("NEMEQ_KISIB_AUDIT")
    audit = Path(audit_env) if audit_env else None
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

    if stop is None:
        stop = threading.Event()
        def _term(_signum, _frame):
            stop.set()
            try:
                server.close()
            except OSError:
                pass
        signal.signal(signal.SIGTERM, _term)
        signal.signal(signal.SIGINT, _term)
    try:
        while stop is None or not stop.is_set():
            try:
                conn, _ = server.accept()
            except OSError:
                break
            _serve_one(conn, uid_map=mapping, epishu_root=root, keys_root=keys,
               caps=caps, audit_path=audit)
    finally:
        server.close()
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def main(argv: list[str] | None = None) -> int:
    """CLI-обёртка для systemd: --uds/--uid-map/--epishu-root/--keys-root."""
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


if __name__ == "__main__":
    raise SystemExit(main())
