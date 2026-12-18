import json
from pathlib import Path

from massaru.awilu_package import load_package, scan_package, package_digest
from massaru.observe import observe_package
from massaru.package_layout import materialize_package_layout
from massaru.staging import stage_package


def test_materialize_staged_aura_layout(tmp_path):
    source = tmp_path / "aura"
    source.mkdir()
    (source / "prompt.md").write_text("persona", encoding="utf-8")
    manifest = {"schema_version": "1", "id": "aura", "prompt": "prompt.md",
                "tools": [], "limits": {"context": 131072, "output": 8192}}
    (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    digest, _ = load_package(manifest, source)
    staging = tmp_path / "staging"
    stage_package(source, staging, digest=digest,
                  digest_fn=lambda p: package_digest(manifest, scan_package(p)),
                  lock=False)
    state = tmp_path / "state"
    dest = materialize_package_layout(state, "aura", digest, staging_root=staging)
    assert dest is not None and (dest / "prompt.md").exists()
    spec = type("S", (), {"kind": "awilu", "package_ref": "aura",
                         "package_digest": digest, "package_revision": 1})()
    obs = observe_package(state, "aura", spec)
    assert obs.layout_ok and obs.digest == digest and obs.revision == 1
