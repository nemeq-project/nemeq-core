"""nqctl kisib: CLI поверх massaru.kisib (VAULT_v0.1 §7)."""

from __future__ import annotations

import json
from pathlib import Path

from nqctl.cli import main


def _args(tmp_path: Path, action: str, *extra: str) -> list[str]:
    return ["kisib", "epi-cli", action, "--epishu-root", str(tmp_path / "epishu"),
            "--keys-root", str(tmp_path / "keys"), *extra]


def test_cli_roundtrip(tmp_path, capsys):
    assert main(_args(tmp_path, "init")) == 0
    assert main(_args(tmp_path, "put", "--key", "note", "--data", "hello", "--aad", "pii")) == 0
    capsys.readouterr()
    assert main(_args(tmp_path, "list")) == 0
    assert json.loads(capsys.readouterr().out) == ["note"]
    assert main(_args(tmp_path, "delete", "--key", "note")) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["deleted"] is True


def test_cli_get_outputs_bytes(tmp_path, capsysbinary):
    assert main(_args(tmp_path, "put", "--key", "n", "--data", "payload")) == 0
    capsysbinary.readouterr()
    assert main(_args(tmp_path, "get", "--key", "n")) == 0
    captured = capsysbinary.readouterr()
    assert captured.out == b"payload\n"


def test_cli_shred_exit_41(tmp_path, capsys):
    assert main(_args(tmp_path, "put", "--key", "n", "--data", "x")) == 0
    capsys.readouterr()
    assert main(_args(tmp_path, "shred")) == 0
    capsys.readouterr()
    assert main(_args(tmp_path, "get", "--key", "n")) == 41
    err = json.loads(capsys.readouterr().out)
    assert err["title"] == "Locked"
