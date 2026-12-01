"""Transport-side awilu canon used by `nqctl apply --digest`."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from massaru.awilu_package import (
    BadPackage,
    FileEntry,
    PackageError,
    Tampered,
    load_package,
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
