"""CLI transport: apply package manifest stages files and creates packageRef."""

from __future__ import annotations

import json
from pathlib import Path

from massaru.awilu_package import package_digest, scan_package
from nqctl.commands import cmd_apply


class FakeClient:
    def __init__(self) -> None:
        self.body = None

    def create(self, plural: str, body: dict) -> dict:
        self.body = body
        return {"apiVersion": "nemeq.io/v1alpha1", "kind": "Epishu",
                "metadata": {"name": body["metadata"]["name"]},
                "spec": body["spec"], "status": {}}


def manifest_text() -> str:
    return """schema_version: '1'
id: golem
prompt: prompt.md
tools:
  - name: memory.recall
    capability: memory.recall
    args_schema: {query: string}
limits: {context: 131072, output: 8192}
"""


def package(tmp_path: Path) -> tuple[Path, Path, str]:
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "prompt.md").write_bytes(b"persona")
    (root / "body").mkdir()
    (root / "body" / "a.txt").write_bytes(b"a")
    manifest = root / "golem.yaml"
    manifest.write_text(manifest_text(), encoding="utf-8")
    digest = package_digest(
        {
            "schema_version": "1", "id": "golem", "prompt": "prompt.md",
            "tools": [{"name": "memory.recall", "capability": "memory.recall",
                       "args_schema": {"query": "string"}}],
            "limits": {"context": 131072, "output": 8192},
        },
        scan_package(root),
    )
    return manifest, root, digest


def test_cli_apply_package_stages_and_sets_package_fields(
    tmp_path: Path, monkeypatch
) -> None:
    manifest, root, digest = package(tmp_path)
    staging = tmp_path / "staging"
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(staging))
    client = FakeClient()

    code, out = cmd_apply(
        client,
        manifest.read_text(encoding="utf-8"),
        manifest_path=manifest,
        digest=digest,
        package_dir=str(root),
    )
    assert code == 201, out
    assert client.body["spec"]["packageRef"] == "golem"
    assert client.body["spec"]["packageDigest"] == digest
    assert (staging / "packages" / digest.split(":", 1)[1]).is_dir()


class ConflictClient:
    def __init__(self, phase: str):
        self.phase = phase
        self.body = None
        self.replaced = None

    def create(self, plural, body):
        from nqctl.client import ApiError
        raise ApiError(409, {"title": "Conflict", "detail": "exists"})

    def get(self, plural, name):
        return {
            "metadata": {"name": name, "resourceVersion": "7"},
            "spec": {"packageRef": "golem",
                     "packageDigest": "sha256:" + "b" * 64,
                     "packageRevision": 1},
            "status": {"phase": self.phase},
        }

    def replace(self, plural, name, body):
        if self.phase in ("Active", "Paused", "Fencing", "Unknown"):
            raise AssertionError("active Epishu must not be replaced")
        self.replaced = body
        return {"metadata": {"name": name}, "spec": body["spec"]}


def test_cli_apply_new_digest_on_active_is_rejected(
    tmp_path: Path, monkeypatch
) -> None:
    manifest, root, digest = package(tmp_path)
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(tmp_path / "staging"))
    client = ConflictClient("Active")
    code, out = cmd_apply(
        client, manifest.read_text(encoding="utf-8"),
        manifest_path=manifest, digest=digest, package_dir=str(root),
    )
    assert code == 409
    assert json.loads(out)["title"] == "ReinstallRequiresStop"
    assert client.replaced is None


def test_cli_apply_new_digest_on_stopped_bumps_revision(
    tmp_path: Path, monkeypatch
) -> None:
    import nqctl.commands as commands

    manifest, root, digest = package(tmp_path)
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(tmp_path / "staging"))
    revisions = []
    original = commands.materialize_package
    def wrapped(*args, **kwargs):
        revisions.append(kwargs.get("package_revision"))
        return original(*args, **kwargs)
    monkeypatch.setattr(commands, "materialize_package", wrapped)
    client = ConflictClient("Done")
    code, _ = cmd_apply(
        client, manifest.read_text(encoding="utf-8"),
        manifest_path=manifest, digest=digest, package_dir=str(root),
    )
    assert code == 200
    assert client.replaced["spec"]["packageRevision"] == 2
    assert client.replaced["spec"]["packageDigest"] == digest
    assert revisions[-1] == 2


def test_cmd_apply_uses_materialized_tree(
    tmp_path: Path, monkeypatch
) -> None:
    import nqctl.commands as commands

    manifest, root, digest = package(tmp_path)
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(tmp_path / "staging"))
    called = {"materialize": 0}
    original = commands.materialize_package

    def wrapped(*args, **kwargs):
        called["materialize"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(commands, "materialize_package", wrapped)
    client = FakeClient()
    code, out = cmd_apply(
        client, manifest.read_text(encoding="utf-8"),
        manifest_path=manifest, digest=digest, package_dir=str(root),
    )
    assert code == 201, out
    assert called["materialize"] == 1
    assert client.body["spec"]["packageDigest"] == digest


def test_cli_apply_cleans_materialize_temp(tmp_path: Path, monkeypatch) -> None:
    manifest, root, digest = package(tmp_path)
    staging = tmp_path / "staging"
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(staging))
    client = FakeClient()
    code, out = cmd_apply(
        client, manifest.read_text(encoding="utf-8"),
        manifest_path=manifest, digest=digest, package_dir=str(root),
    )
    assert code == 201, out
    assert not list(staging.glob(".materialize-*"))
