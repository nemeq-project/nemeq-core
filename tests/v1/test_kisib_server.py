"""kisib-сервис: dispatch, отказ по uid, roundtrip через сокет."""

from __future__ import annotations

import base64
import json
import socket
import threading
from pathlib import Path

import pytest

from massaru import kisib_server as srv
from massaru.kisib import KisibLocked


def _map() -> dict[int, str]:
    return {0: "root"}


def test_dispatch_roundtrip(tmp_path):
    req = {"method": "put", "epishu": "e1", "key": "k",
           "data": base64.b64encode(b"secret").decode(),
           "aad": base64.b64encode(b"pii").decode()}
    out = srv.dispatch(req, uid=0, uid_map=_map(),
                       epishu_root=tmp_path / "epishu", keys_root=tmp_path / "keys")
    assert out["ok"] is True
    got = srv.dispatch({"method": "get", "epishu": "e1", "key": "k"},
                       uid=0, uid_map=_map(),
                       epishu_root=tmp_path / "epishu", keys_root=tmp_path / "keys")
    assert base64.b64decode(got["data"]) == b"secret"


def test_dispatch_denied_uid(tmp_path):
    with pytest.raises(srv.KisibDenied):
        srv.dispatch({"method": "list", "epishu": "e1"}, uid=42, uid_map=_map(),
                     epishu_root=tmp_path / "epishu", keys_root=tmp_path / "keys")


def test_socket_roundtrip_and_shred(tmp_path):
    sock_path = tmp_path / "kisib.sock"
    stop = threading.Event()
    t = threading.Thread(target=srv.serve, kwargs=dict(
        sock_path=str(sock_path), uid_map=_map(),
        epishu_root=tmp_path / "epishu", keys_root=tmp_path / "keys", stop=stop),
        daemon=True)
    t.start()
    for _ in range(50):
        if sock_path.exists():
            break
        threading.Event().wait(0.05)

    def call(req: dict) -> dict:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
            c.connect(str(sock_path))
            c.sendall(json.dumps(req).encode() + b"\n")
            buf = b""
            while b"\n" not in buf:
                chunk = c.recv(65536)
                if not chunk:
                    break
                buf += chunk
            return json.loads(buf.split(b"\n", 1)[0])

    try:
        assert call({"method": "put", "epishu": "e2", "key": "n",
                     "data": base64.b64encode(b"x").decode()})["ok"] is True
        assert base64.b64decode(call({"method": "get", "epishu": "e2", "key": "n"})["data"]) == b"x"
        assert call({"method": "shred", "epishu": "e2"})["ok"] is True
        out = call({"method": "get", "epishu": "e2", "key": "n"})
        assert out["ok"] is False and out["code"] == "Locked"
    finally:
        stop.set()
        try:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as c:
                c.connect(str(sock_path))
        except OSError:
            pass


def test_main_parses_flags(tmp_path, monkeypatch):
    """systemd ExecStart: --uds/--uid-map/--epishu-root/--keys-root."""
    import massaru.kisib_server as srv
    captured: dict = {}

    def fake_serve(**kwargs):
        captured.update(kwargs)

    monkeypatch.setattr(srv, "serve", fake_serve)
    code = srv.main(["--uds", str(tmp_path / "k.sock"),
                     "--uid-map", "999:massaru",
                     "--epishu-root", str(tmp_path / "e"),
                     "--keys-root", str(tmp_path / "k")])
    assert code == 0
    assert captured["sock_path"] == str(tmp_path / "k.sock")
    assert captured["uid_map"] == {999: "massaru"}
    assert captured["epishu_root"] == str(tmp_path / "e")


def test_serve_fail_closed_without_uid_map(monkeypatch, tmp_path):
    import massaru.kisib_server as srv
    monkeypatch.delenv("NEMEQ_KISIB_UID_MAP", raising=False)
    with pytest.raises(SystemExit):
        srv.serve(sock_path=str(tmp_path / "k.sock"),
                  epishu_root=str(tmp_path / "e"), keys_root=str(tmp_path / "k"))


def test_main_rejects_bad_mode(tmp_path, monkeypatch):
    import massaru.kisib_server as srv
    with pytest.raises(SystemExit):
        srv.main(["--uds", str(tmp_path / "k.sock"), "--uid-map", "0:root",
                  "--mode", "zz"])
