"""Transport-side awilu canon used by `nqctl apply --digest`."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from massaru.awilu_package import (
    BadPackage,
    FileEntry,
    PackageError,
    Tampered,
    canonical_json,
    load_package,
    materialize_package,
    package_digest,
    scan_package,
)


def manifest() -> dict:
    return {
        "schema_version": "1",
        "id": "golem",
        "prompt": "prompt.md",
        "tools": [{"name": "memory.recall", "capability": "memory.recall",
                   "args_schema": {"query": "string"}}],
        "limits": {"context": 131072, "output": 8192},
    }


def source(tmp_path: Path) -> Path:
    root = tmp_path / "pkg"
    root.mkdir()
    (root / "prompt.md").write_bytes(b"persona")
    return root


def test_digest_changes_with_files_and_is_stable(tmp_path: Path) -> None:
    root = source(tmp_path)
    files = scan_package(root)
    first = package_digest(manifest(), files)
    assert first.startswith("sha256:")
    assert package_digest(manifest(), list(reversed(files))) == first
    (root / "prompt.md").write_bytes(b"tampered")
    assert package_digest(manifest(), scan_package(root)) != first


def test_load_expected_digest(tmp_path: Path) -> None:
    root = source(tmp_path)
    digest, validated = load_package(manifest(), root)
    assert validated["id"] == "golem"
    assert load_package(manifest(), root, expected_digest=digest)[0] == digest
    with pytest.raises(Tampered):
        load_package(manifest(), root, expected_digest="sha256:" + "0" * 64)


def test_unknown_field_and_bad_tool(tmp_path: Path) -> None:
    root = source(tmp_path)
    bad = manifest()
    bad["provider"] = "x"
    with pytest.raises(PackageError):
        load_package(bad, root)
    bad = manifest()
    bad["tools"] = [{"name": "x"}]
    with pytest.raises(PackageError):
        load_package(bad, root)


def test_symlink_and_hardlink_rejected(tmp_path: Path) -> None:
    root = source(tmp_path)
    (root / "link").symlink_to(root / "prompt.md")
    with pytest.raises(BadPackage):
        scan_package(root)


def test_file_entry_hash_validation() -> None:
    with pytest.raises(BadPackage):
        package_digest(manifest(), [FileEntry("a", "bad", 1)])


def test_jcs_utf16_key_order_golden() -> None:
    # U+10000 (UTF-16 D800 DC00) sorts before U+E000 by UTF-16 code units;
    # UTF-8 would order them the other way.
    assert canonical_json({"\uE000": 1, "\U00010000": 2}) == (
        '{"\U00010000":2,"\uE000":1}'.encode("utf-8")
    )


def test_json_numbers_are_ieee754_safe() -> None:
    assert canonical_json(2**53 - 1) == str(2**53 - 1).encode()
    with pytest.raises(PackageError):
        canonical_json(2**53)
    with pytest.raises(PackageError):
        canonical_json(-(2**53))
    import math
    with pytest.raises(PackageError):
        canonical_json(math.nan)
    with pytest.raises(PackageError):
        canonical_json(math.inf)


def test_jcs_number_golden_vectors() -> None:
    cases = {
        0.1: b"0.1",
        -0.0: b"0",
        1.0: b"1",
        1e-7: b"1e-7",
        1e-6: b"0.000001",
        1.5e-7: b"1.5e-7",
        1.2345e-5: b"0.000012345",
        1e20: b"100000000000000000000",
        1e21: b"1e+21",
    }
    for value, expected in cases.items():
        assert canonical_json(value) == expected


def test_manifest_with_float_schema_digest(tmp_path: Path) -> None:
    m = manifest()
    m["tools"][0]["args_schema"] = {"minimum": 0.1, "exclusiveMaximum": 1e-7}
    root = source(tmp_path)
    digest, _ = load_package(m, root)
    assert digest.startswith("sha256:")


def test_materialize_and_t2_stage_share_canon(tmp_path: Path) -> None:
    from massaru.staging import stage_package

    root = source(tmp_path)
    digest, _ = load_package(manifest(), root)
    dest = tmp_path / "materialized"
    assert materialize_package(manifest(), root, dest) == digest
    assert (dest / "prompt.md").read_bytes() == b"persona"
    assert (dest / "prompt.md").stat().st_mode & 0o777 == 0o400

    staging = tmp_path / "staging"
    assert not (dest / ".package-digest").exists()
    assert (tmp_path / f".{dest.name}.package-digest").is_file()
    package = stage_package(
        dest, staging, digest=digest,
        digest_fn=lambda p: package_digest(manifest(), scan_package(p)),
    )
    assert package.digest == digest
    assert (package.root / "prompt.md").read_bytes() == b"persona"


def test_materialize_existing_dest_verifies_tree(tmp_path: Path) -> None:
    root = source(tmp_path)
    dest = tmp_path / "materialized"
    digest = materialize_package(manifest(), root, dest)
    os.chmod(dest / "prompt.md", 0o600)
    (dest / "prompt.md").write_bytes(b"tampered")
    with pytest.raises(BadPackage):
        materialize_package(manifest(), root, dest)


def test_materialize_rejects_symlink_parent_component(tmp_path: Path) -> None:
    root = source(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "prompt.md").write_bytes(b"evil")
    (root / "linkdir").symlink_to(outside, target_is_directory=True)
    manifest2 = manifest()
    manifest2["x-link"] = "ignored"
    with pytest.raises(BadPackage):
        materialize_package(manifest2, root, tmp_path / "out")


def test_materialize_removes_dest_on_post_publish_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import massaru.awilu_package as pkg

    root = source(tmp_path)
    dest = tmp_path / "materialized"
    original = pkg._materialized_digest
    calls = {"n": 0}

    def failing(path: Path, manifest: dict) -> str:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise Tampered("injected post-publish failure")
        return original(path, manifest)

    monkeypatch.setattr(pkg, "_materialized_digest", failing)
    with pytest.raises(Tampered):
        pkg.materialize_package(manifest(), root, dest)
    assert not dest.exists()


def test_marker_name_reserved_in_source(tmp_path: Path) -> None:
    root = source(tmp_path)
    (root / ".package-digest").write_text("sha256:" + "0" * 64)
    with pytest.raises(BadPackage):
        load_package(manifest(), root)


def test_materialize_rebuilds_unmarked_destination(tmp_path: Path) -> None:
    root = source(tmp_path)
    dest = tmp_path / "materialized"
    digest = materialize_package(manifest(), root, dest)
    marker = tmp_path / f".{dest.name}.package-digest"
    marker.unlink()
    assert materialize_package(manifest(), root, dest) == digest
    assert (dest / "prompt.md").read_bytes() == b"persona"
    assert marker.is_file()


def test_materialize_crash_before_dest_rename_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import massaru.awilu_package as pkg

    root = source(tmp_path)
    dest = tmp_path / "materialized"
    real_replace = os.replace
    calls = {"n": 0}

    def fail_dest_replace(src, dst):
        calls["n"] += 1
        if calls["n"] == 3:  # both markers succeeded; kill before dest
            raise OSError("injected kill")
        return real_replace(src, dst)

    monkeypatch.setattr(pkg.os, "replace", fail_dest_replace)
    with pytest.raises(OSError):
        pkg.materialize_package(manifest(), root, dest)
    assert not dest.exists()
    assert not (tmp_path / f".{dest.name}.package-digest").exists()
    assert not (tmp_path / f".{dest.name}.package-revision").exists()

    monkeypatch.setattr(pkg.os, "replace", real_replace)
    assert pkg.materialize_package(manifest(), root, dest).startswith("sha256:")


def test_remove_materialized_does_not_chmod_symlink_target(
    tmp_path: Path,
) -> None:
    import massaru.awilu_package as pkg

    root = source(tmp_path)
    dest = tmp_path / "materialized"
    materialize_package(manifest(), root, dest)
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.txt").write_bytes(b"keep")
    os.chmod(external, 0o755)
    os.chmod(dest, 0o700)
    (dest / "link").symlink_to(external, target_is_directory=True)

    pkg._remove_materialized(dest)
    assert not dest.exists()
    assert external.is_dir()
    assert (external / "keep.txt").read_bytes() == b"keep"
    assert external.stat().st_mode & 0o777 == 0o755


def test_remove_materialized_intermediate_symlink_target_untouched(
    tmp_path: Path,
) -> None:
    import massaru.awilu_package as pkg

    root = source(tmp_path)
    dest = tmp_path / "materialized"
    materialize_package(manifest(), root, dest)
    external = tmp_path / "external"
    external.mkdir()
    (external / "keep.txt").write_bytes(b"keep")
    os.chmod(external, 0o755)
    body = dest / "body"
    body.symlink_to(external, target_is_directory=True)

    pkg._remove_materialized(dest)
    assert not dest.exists()
    assert external.stat().st_mode & 0o777 == 0o755
    assert (external / "keep.txt").read_bytes() == b"keep"


def _skill(**overrides) -> dict:
    entry = {
        "name": "memory-recall",
        "version": "1.0.0",
        "digest": "sha256:" + "a" * 64,
        "instructions": "Use memory.recall before answering about the past.",
        "tools": [{"name": "memory.recall", "qatum": "memory.recall"}],
        "knowledge": ["knowledge/memory.md"],
    }
    entry.update(overrides)
    return entry


def test_manifest_skill_registry_is_checked_against_tools(tmp_path: Path) -> None:
    root = source(tmp_path)
    good = manifest()
    good["skills"] = [_skill()]
    _, validated = load_package(good, root)
    assert validated["skills"][0]["name"] == "memory-recall"

    missing = manifest()
    missing["skills"] = [_skill(tools=[{"name": "missing.tool",
                                        "qatum": "memory.recall"}])]
    with pytest.raises(PackageError, match="not registered"):
        load_package(missing, root)

    mismatch = manifest()
    mismatch["skills"] = [_skill(tools=[{"name": "memory.recall",
                                         "qatum": "memory.other"}])]
    with pytest.raises(PackageError, match="!="):
        load_package(mismatch, root)

    runtime = manifest()
    entry = _skill()
    entry["runtime"] = {"loop": True}
    runtime["skills"] = [entry]
    with pytest.raises(PackageError, match="instruction-only"):
        load_package(runtime, root)
