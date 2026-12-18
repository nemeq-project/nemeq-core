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


def _mkpkg(root, name, text):
    source = root / name
    source.mkdir(parents=True)
    (source / "prompt.md").write_text(text, encoding="utf-8")
    manifest = {"schema_version": "1", "id": name, "prompt": "prompt.md",
                "tools": [], "limits": {"context": 131072, "output": 8192}}
    (source / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    digest, _ = load_package(manifest, source)
    return source, manifest, digest


def _stage(source, manifest, digest, staging):
    stage_package(source, staging, digest=digest,
                  digest_fn=lambda p: package_digest(manifest, scan_package(p)),
                  lock=False)


def test_materialize_layout_replace_on_reinstall(tmp_path):
    """Блокер Ады: переход digest/revision → новый layout при allow_replace=True."""
    staging = tmp_path / "staging"
    s1, m1, d1 = _mkpkg(tmp_path, "v1", "one")
    _stage(s1, m1, d1, staging)
    state = tmp_path / "state"
    materialize_package_layout(state, "aura", d1, package_revision=1, staging_root=staging)
    s2, m2, d2 = _mkpkg(tmp_path, "v2", "two")
    _stage(s2, m2, d2, staging)
    dest = materialize_package_layout(state, "aura", d2, package_revision=2,
                                      staging_root=staging, allow_replace=True)
    assert dest is not None and (dest / "prompt.md").read_text() == "two"
    spec = type("S", (), {"kind": "awilu", "package_ref": "aura",
                         "package_digest": d2, "package_revision": 2})()
    obs = observe_package(state, "aura", spec)
    assert obs.layout_ok and obs.digest == d2 and obs.revision == 2


def test_materialize_layout_refuses_replace_for_active(tmp_path):
    """Активный Epishu (allow_replace=False) — старый layout цел, BadPackage."""
    import pytest
    from massaru.awilu_package import BadPackage
    from massaru.package_layout import layout_update_allowed
    assert layout_update_allowed("Running") is False
    assert layout_update_allowed("Failed") is True
    staging = tmp_path / "staging"
    s1, m1, d1 = _mkpkg(tmp_path, "v1", "one")
    _stage(s1, m1, d1, staging)
    state = tmp_path / "state"
    materialize_package_layout(state, "aura", d1, package_revision=1, staging_root=staging)
    s2, m2, d2 = _mkpkg(tmp_path, "v2", "two")
    _stage(s2, m2, d2, staging)
    with pytest.raises(BadPackage):
        materialize_package_layout(state, "aura", d2, package_revision=2,
                                   staging_root=staging, allow_replace=False)
    spec = type("S", (), {"kind": "awilu", "package_ref": "aura",
                         "package_digest": d1, "package_revision": 1})()
    obs = observe_package(state, "aura", spec)
    assert obs.layout_ok and obs.digest == d1 and obs.revision == 1
