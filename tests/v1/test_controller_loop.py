"""T3.1b2b: controller watch→claim→observe→reconcile→apply."""

from __future__ import annotations

from pathlib import Path

import pytest

from massaru.api_types import EpishuSpec
from massaru.awilu_package import load_package, materialize_package
from massaru.controller import Controller, ControllerError
from massaru.mcp_client import MCPClientError
from massaru.layout import epishu_dir


def _manifest():
    return {"schema_version": "1.0", "id": "golem", "prompt": "p.md",
            "tools": [], "limits": {"context": 10, "output": 10}}


def _state(tmp_path: Path):
    src = tmp_path / "src"; src.mkdir(); (src / "p.md").write_text("x")
    manifest = _manifest(); digest, _ = load_package(manifest, src)
    state = tmp_path / "state"
    dest = epishu_dir(state, "golem") / "materialized"
    materialize_package(manifest, src, dest, package_revision=1)
    spec = {"packageRef": "golem", "packageDigest": digest, "packageRevision": 1,
            "kind": "awilu", "readOnly": True}
    return state, spec


class Client:
    def __init__(self, page, claim):
        self.page = page; self.claim_obj = claim; self.watched = []; self.observed = []

    def watch(self, revision=1, count=100):
        self.watched.append(revision)
        return self.page

    def list(self):
        return self.page

    def claim(self, epishu, generation):
        return self.claim_obj

    def set_observed(self, epishu, phase, **kwargs):
        self.observed.append((epishu, phase, kwargs))
        return {}


def test_controller_ready_and_cursor(tmp_path):
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "golem", "generation": 1}], "revision": 2}
    claim = {"spec": spec, "status": {"phase": "Pending", "epoch": 1}, "resourceVersion": 5}
    client = Client(page, claim)
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 1
    assert ctrl.cursor == 2
    assert client.watched == [0]
    assert client.observed[0][1] == "Ready"
    assert client.observed[0][2]["resourceVersion"] == 5


def test_controller_410_uses_list(tmp_path):
    state, spec = _state(tmp_path)
    class Gone(Client):
        def watch(self, revision=1, count=100):
            raise MCPClientError(410, "gone", "stale")
    page = {"items": [{"id": "golem", "generation": 1}], "revision": 7}
    claim = {"spec": spec, "status": {"epoch": 1}, "resourceVersion": 8}
    client = Gone(page, claim)
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 1
    assert ctrl.cursor == 7


def test_controller_bad_page_is_error(tmp_path):
    state, _ = _state(tmp_path)
    client = Client({"changes": "nope", "revision": 2}, {})
    with pytest.raises(MCPClientError):
        Controller(client, state).run_once()


def test_missing_epoch_or_rv_fails_before_apply(tmp_path):
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "golem", "generation": 1}], "revision": 2}
    for claim in (
        {"spec": spec, "status": {}, "resourceVersion": 5},
        {"spec": spec, "status": {"epoch": 1}},
    ):
        client = Client(page, claim)
        with pytest.raises(ControllerError):
            Controller(client, state).run_once()
        assert client.observed == []


def test_bad_item_is_skipped_and_cursor_advances(tmp_path, caplog):
    """Битый элемент пропускается: контроллер не падает и не зацикливается."""
    import logging
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "golem", "generation": 1},
                        {"id": "", "generation": 1}], "revision": 9}
    claim = {"spec": spec, "status": {"epoch": 1}, "resourceVersion": 5}
    client = Client(page, claim)
    ctrl = Controller(client, state)
    with caplog.at_level(logging.ERROR):
        ctrl.run_once()
    assert ctrl.cursor == 9
    assert any("skip epishu change" in r.message for r in caplog.records)


def test_plan_error_is_logged_fail(tmp_path, caplog):
    import logging
    state, spec = _state(tmp_path)
    spec = dict(spec, packageDigest="sha256:" + "a" * 64)
    page = {"changes": [{"id": "golem", "generation": 1}], "revision": 2}
    claim = {"spec": spec, "status": {"epoch": 1}, "resourceVersion": 5}
    client = Client(page, claim)
    with caplog.at_level(logging.ERROR, logger="massaru.controller"):
        Controller(client, state).run_once()
    assert "FAIL reconcile" in caplog.text
    assert "digest_mismatch" in caplog.text


def test_epoch_zero_is_not_valid(tmp_path):
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "golem", "generation": 1}], "revision": 2}
    claim = {"spec": spec, "status": {"epoch": 0}, "resourceVersion": 5}
    client = Client(page, claim)
    with pytest.raises(ControllerError):
        Controller(client, state).run_once()
    assert client.observed == []


def test_delete_change_is_skipped(tmp_path):
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "golem", "generation": 1, "action": "delete"}], "revision": 2}
    claim = {"spec": spec, "status": {"phase": "Ready", "epoch": 1}, "resourceVersion": 5}
    client = Client(page, claim)
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 1  # change обработан (пропущен), курсор сдвинут
    assert client.observed == []
    assert ctrl.cursor == 2


def test_claim_404_is_skipped(tmp_path):
    state, spec = _state(tmp_path)
    page = {"changes": [{"id": "gone", "generation": 1}], "revision": 3}

    class Gone(Client):
        def claim(self, epishu, generation):
            raise MCPClientError(404, "not_found", "epishu gone")

    client = Gone(page, {})
    ctrl = Controller(client, state)
    assert ctrl.run_once() == 1
    assert ctrl.cursor == 3


def test_sync_applies_listed_items(tmp_path):
    state, spec = _state(tmp_path)
    page = {"items": [{"id": "golem", "generation": 1}], "revision": 7}
    claim = {"spec": spec, "status": {"phase": "Claimed", "epoch": 1}, "resourceVersion": 5}
    client = Client(page, claim)
    ctrl = Controller(client, state)
    assert ctrl.sync() == 1
    assert client.observed[0][1] == "Ready"
    assert ctrl.cursor == 7


def test_revision_reset_triggers_relist(tmp_path):
    """После рестарта store revision падает → контроллер делает list-синк."""
    state, spec = _state(tmp_path)
    claim = {"spec": spec, "status": {"phase": "Claimed", "epoch": 1}, "resourceVersion": 5}
    page = {"changes": [], "revision": 1}

    class Resetting(Client):
        def list(self):
            return {"items": [{"id": "golem", "generation": 1}], "revision": 11}

    client = Resetting(page, claim)
    ctrl = Controller(client, state)
    ctrl.cursor = 42
    assert ctrl.run_once() == 1
    assert client.observed[0][1] == "Ready"
    assert ctrl.cursor == 11
