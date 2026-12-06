"""nqctl kisib-cap: issue/list/revoke."""

from __future__ import annotations

import json

from massaru.kisib_caps import CapabilityStore
from nqctl.cli import main


def _run(tmp_path, *args):
    return main(["kisib-cap", *args, "--caps-path", str(tmp_path / "caps.jsonl")])


def test_issue_and_list(tmp_path, capsys):
    assert _run(tmp_path, "issue", "--epishu", "e1", "--ops", "read,write", "--ttl", "60") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["epishu"] == "e1" and out["ops"] == ["read", "write"]
    token = out["token"]

    assert _run(tmp_path, "list") == 0
    items = json.loads(capsys.readouterr().out)
    assert items and items[0]["epishu"] == "e1"

    store = CapabilityStore(tmp_path / "caps.jsonl")
    assert store.verify(token, "e1", "read") is True


def test_revoke_by_epishu(tmp_path, capsys):
    _run(tmp_path, "issue", "--epishu", "e1", "--ops", "read")
    capsys.readouterr()
    assert _run(tmp_path, "revoke", "--epishu", "e1") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["revoked"] == 1


def test_issue_requires_epishu(tmp_path, capsys):
    assert _run(tmp_path, "issue", "--ops", "read") == 40
    assert json.loads(capsys.readouterr().out)["title"] == "Invalid"
