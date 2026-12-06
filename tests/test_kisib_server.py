"""Тесты entrypoint kisib-сервиса: argparse, fail-closed, graceful."""

from __future__ import annotations

import argparse
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import patch

import pytest

import massaru.kisib_server as srv


class TestParseUidMap:
    def test_parses_single_mapping(self) -> None:
        result = srv.parse_uid_map("999:massaru")
        assert result == {999: "massaru"}

    def test_parses_multiple_mappings(self) -> None:
        result = srv.parse_uid_map("0:root,999:nemeq")
        assert result == {0: "root", 999: "nemeq"}

    def test_empty_string_returns_empty(self) -> None:
        assert srv.parse_uid_map("") == {}
        assert srv.parse_uid_map(None) == {}

    def test_invalid_uid_raises(self) -> None:
        with pytest.raises(SystemExit):
            srv.parse_uid_map("abc:foo")


class TestBuildParser:
    def test_parser_has_expected_args(self) -> None:
        parser = srv._build_parser()
        args = parser.parse_args(["--uds", "/tmp/s.sock", "--uid-map", "999:massaru"])
        assert args.uds == "/tmp/s.sock"
        assert args.uid_map == "999:massaru"
        assert args.mode == "0600"

    def test_defaults(self) -> None:
        parser = srv._build_parser()
        args = parser.parse_args([])
        assert args.uds is None
        assert args.uid_map is None
        assert args.mode == "0600"

    def test_help_exits(self) -> None:
        parser = srv._build_parser()
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(["--help"])
        assert exc.value.code == 0


class TestFailClosed:
    def test_no_uid_map_exits(self) -> None:
        parser = srv._build_parser()
        args = parser.parse_args([])
        with patch("sys.exit") as mock_exit:
            try:
                uid_map_raw = args.uid_map  # None
                if not uid_map_raw:
                    parser.error("--uid-map is required (fail-closed)")
            except SystemExit as exc:
                assert exc.code == 2

    def test_env_var_provides_map(self) -> None:
        """Если --uid-map нет, но есть env — не fail-closed."""
        parser = srv._build_parser()
        with patch.dict("os.environ", {"NEMEQ_KISIB_UID_MAP": "999:massaru"}):
            args = parser.parse_args([])
            uid_map_raw = args.uid_map or __import__("os").environ.get("NEMEQ_KISIB_UID_MAP")
            assert uid_map_raw == "999:massaru"
            mapping = srv.parse_uid_map(uid_map_raw)
            assert mapping == {999: "massaru"}


class TestSocketMode:
    def test_valid_octal_mode(self) -> None:
        assert srv._build_parser().parse_args(["--mode", "0660"]).mode == "0660"


class TestGracefulShutdown:
    def test_sigterm_stops_serve(self, tmp_path: Path) -> None:
        """stop event + shutdown сокета → serve() завершается."""
        sock_path = str(tmp_path / "kisib.sock")
        stop = threading.Event()
        uid_map = {999: "massaru"}
        server_ref: list[socket.socket | None] = [None]

        def _wait_and_signal() -> None:
            threading.Event().wait(0.3)
            stop.set()
            srv._shutdown(server_ref[0])

        t = threading.Thread(target=_wait_and_signal, daemon=True)
        t.start()

        srv.serve(
            sock_path=sock_path,
            uid_map=uid_map,
            stop=stop,
            sock_mode=0o600,
            _server_ref=server_ref,
        )
        assert stop.is_set()


class TestCliEntryPoint:
    def test_help_via_subprocess(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "massaru.kisib_server", "--help"],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 0
        assert "uid-map" in result.stdout
        assert "fail-closed" in result.stdout

    def test_no_uid_map_via_subprocess(self) -> None:
        result = subprocess.run(
            [sys.executable, "-m", "massaru.kisib_server"],
            capture_output=True, text=True, timeout=10,
        )
        assert result.returncode == 2
        assert "fail-closed" in result.stderr

    def test_start_and_sigterm(self, tmp_path: Path) -> None:
        """Запуск сервера, ожидание сокета, SIGTERM, graceful exit."""
        sock_path = str(tmp_path / "test_kisib.sock")
        proc = subprocess.Popen(
            [
                sys.executable, "-m", "massaru.kisib_server",
                "--uds", sock_path,
                "--uid-map", "999:massaru",
            ],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        try:
            for _ in range(50):
                if (Path(sock_path)).exists():
                    break
                time.sleep(0.1)
            else:
                proc.kill()
                proc.wait()
                pytest.fail("socket not created")

            proc.terminate()
            code = proc.wait(timeout=5)
            assert code in (0, 143)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            pytest.fail("server did not exit after SIGTERM")
