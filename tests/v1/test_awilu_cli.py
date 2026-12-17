"""G17-R5 / #348: CLI ``nqctl awilu`` поверх реестра инкарнаций."""

from __future__ import annotations

import json
from pathlib import Path

from nqctl.awilu import run_cli_awilu


def _attach(root: Path, **over):
    args = dict(
        awilu_action="attach",
        epishu_id="ep-1",
        awilu_slug="hugin",
        harness="opencode",
        host="host-a",
        workspace="/ws",
        session_id="s-1",
    )
    args.update(over)
    return run_cli_awilu(state_root=root, **args)


def test_cli_attach_then_list(tmp_path: Path) -> None:
    code, payload = _attach(tmp_path)
    assert code == 0
    assert payload["binding"]["generation"] == 1
    assert payload["binding"]["status"] == "active"

    code, listed = run_cli_awilu(
        state_root=tmp_path, awilu_action="list", status="active"
    )
    assert code == 0
    assert [item["epishu_id"] for item in listed["bindings"]] == ["ep-1"]


def test_cli_second_attach_is_conflict(tmp_path: Path) -> None:
    _attach(tmp_path)
    code, payload = _attach(tmp_path, host="host-b")
    assert code == 409
    assert payload["title"] == "second_attach"


def test_cli_heartbeat_and_detach(tmp_path: Path) -> None:
    _, payload = _attach(tmp_path)
    incarnation_id = payload["binding"]["incarnation_id"]

    code, beat = run_cli_awilu(
        state_root=tmp_path,
        awilu_action="heartbeat",
        epishu_id="ep-1",
        incarnation_id=incarnation_id,
        epoch=1,
    )
    assert code == 0
    assert beat["binding"]["generation"] == 1

    code, detached = run_cli_awilu(
        state_root=tmp_path,
        awilu_action="detach",
        epishu_id="ep-1",
        incarnation_id=incarnation_id,
    )
    assert code == 0
    assert detached["binding"]["status"] == "sleep"


def test_cli_stale_epoch_is_rejected(tmp_path: Path) -> None:
    _attach(tmp_path)
    code, payload = run_cli_awilu(
        state_root=tmp_path,
        awilu_action="heartbeat",
        epishu_id="ep-1",
        incarnation_id="whatever",
        epoch=0,
    )
    assert code == 409
    assert payload["title"] == "incarnation_mismatch"


def test_cli_unknown_binding_is_not_found(tmp_path: Path) -> None:
    code, payload = run_cli_awilu(
        state_root=tmp_path, awilu_action="revoke", epishu_id="ep-9"
    )
    assert code == 2
    assert payload["title"] == "not_found"


def test_cli_outputs_json(tmp_path: Path, capsys) -> None:
    from nqctl.cli import main

    assert main(["awilu", "attach", "--state-root", str(tmp_path),
                 "--epishu-id", "ep-1", "--awilu-slug", "hugin",
                 "--harness", "opencode", "--host", "host-a"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["binding"]["epishu_id"] == "ep-1"
