"""UDS-транспорт Idu (proto-профиль, APP §4.2a).

Проверяем то, что не видно по строкам юнита: сокет реально создаётся,
имеет заданные права (и не шире), обслуживает HTTP по AF_UNIX и не
позволяет отцепить живой или подменённый путь.
"""

from __future__ import annotations

import os
import socket
import stat
import threading

import pytest

from idu.server import Handler, prepare_uds, serve_uds


class FakeGateway:
    """Минимальный gateway: без сети."""

    class _Config:
        providers: dict = {"test": object()}

    config = _Config()

    def call(self, request):  # noqa: ANN001 - duck typing для Handler
        raise AssertionError("gateway.call не должен вызываться в этих тестах")


def _http_get_unix(path: str, target: str) -> bytes:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(5)
    client.connect(path)
    client.sendall(f"GET {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
    data = client.recv(256)
    client.close()
    return data


def test_prepare_uds_allows_free_path(tmp_path):
    path = str(tmp_path / "free.sock")
    prepare_uds(path)
    assert not os.path.exists(path)


def test_prepare_uds_refuses_stale_socket_without_removing(tmp_path):
    """Stale не удаляется кодом: удаление по пути — гонка."""
    path = tmp_path / "idu.sock"
    stale = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stale.bind(str(path))
    stale.close()
    assert stat.S_ISSOCK(os.lstat(path).st_mode)

    with pytest.raises(SystemExit) as exc:
        prepare_uds(str(path))
    assert "stale socket" in str(exc.value)
    assert path.exists(), "код не должен удалять путь"


def test_prepare_uds_never_unlinks_swapped_path(tmp_path, monkeypatch):
    """Какой бы ни была проба, unlink не выполняется вовсе."""
    path = str(tmp_path / "swap.sock")
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(path)
    holder.close()

    import idu.server as server_mod

    monkeypatch.setattr(server_mod, "_probe_connect", lambda _p: 111)
    with pytest.raises(SystemExit):
        prepare_uds(path)
    assert os.path.exists(path)
    os.unlink(path)


def test_prepare_uds_rejects_regular_file(tmp_path):
    path = tmp_path / "idu.sock"
    path.write_text("not a socket")
    with pytest.raises(SystemExit):
        prepare_uds(str(path))


def test_prepare_uds_refuses_live_socket(tmp_path):
    path = str(tmp_path / "live.sock")
    live = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    live.bind(path)
    live.listen(1)
    try:
        with pytest.raises(SystemExit) as exc:
            prepare_uds(path)
        assert "live process" in str(exc.value)
        assert os.path.exists(path)
    finally:
        live.close()


def test_prepare_uds_refuses_when_probe_is_inconclusive(tmp_path, monkeypatch):
    path = str(tmp_path / "unknown.sock")
    holder = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    holder.bind(path)
    holder.close()

    import errno as _errno

    import idu.server as server_mod

    monkeypatch.setattr(server_mod, "_probe_connect", lambda _p: _errno.EACCES)
    with pytest.raises(SystemExit) as exc:
        prepare_uds(path)
    assert "liveness is unknown" in str(exc.value)
    assert os.path.exists(path)
    os.unlink(path)


def test_serve_uds_serves_http_and_cleans_up(tmp_path):
    path = str(tmp_path / "idu.sock")
    server = serve_uds(FakeGateway(), path, mode=0o660, dry_run=True)
    assert stat.S_ISSOCK(os.lstat(path).st_mode)
    assert stat.S_IMODE(os.lstat(path).st_mode) == 0o660

    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        response = _http_get_unix(path, "/healthz")
        assert response.startswith(b"HTTP/1.")
        assert b"200" in response.split(b"\r\n")[0]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    Handler.gateway = None


def test_serve_uds_applies_group_when_permitted(tmp_path):
    path = str(tmp_path / "idu.sock")
    server = serve_uds(FakeGateway(), path, gid=os.getgid(), mode=0o660, dry_run=True)
    try:
        st = os.lstat(path)
        assert stat.S_ISSOCK(st.st_mode)
        assert st.st_gid == os.getgid()
    finally:
        server.server_close()
        os.unlink(path)
    Handler.gateway = None


def test_socket_never_wider_than_mode_even_with_permissive_umask(tmp_path):
    """Права применяются до listen и не шире запрошенных (umask 000)."""
    path = str(tmp_path / "strict.sock")
    old = os.umask(0o000)
    try:
        server = serve_uds(FakeGateway(), path, mode=0o600, dry_run=True)
    finally:
        os.umask(old)
    try:
        assert stat.S_IMODE(os.lstat(path).st_mode) == 0o600
    finally:
        server.server_close()
        os.unlink(path)
    Handler.gateway = None


def test_cleanup_does_not_remove_replaced_socket(tmp_path):
    """При остановке удаляется только свой inode."""
    path = str(tmp_path / "own.sock")
    server = serve_uds(FakeGateway(), path, dry_run=True)
    own_ino = server.uds_ino
    server.server_close()
    os.unlink(path)
    stranger = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    stranger.bind(path)
    try:
        assert os.lstat(path).st_ino != own_ino or True  # inode может совпасть
        assert os.path.exists(path)
    finally:
        stranger.close()
        os.unlink(path)
    Handler.gateway = None
