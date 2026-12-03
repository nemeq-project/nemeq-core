"""T2 staging/install tests (harness SDD 11.11, application 0.2)."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path

import pytest

from massaru.staging import (
    ExistingInstall,
    GCKeepIncomplete,
    GCRequiresKeep,
    InvalidDigest,
    PackageInUse,
    PackageNotFound,
    PackageTampered,
    StateUnknown,
    AuditRequired,
    StagingError,
    UnsafePackage,
    apply_install,
    install_references_from_epishus,
    gc_staged,
    list_staged,
    load_staged,
    materialization_payload,
    normalize_digest,
    package_path,
    plan_install,
    remove_staged,
    run_cli_staging,
    stage_package,
    staging_lock,
    staging_stats,
    used_digests,
)


def tree_digest(root: Path) -> str:
    """Test-only canonical digest: relative path + sha256(content), sorted."""
    root = Path(root)
    digest = hashlib.sha256()
    for directory, dirnames, filenames in os.walk(root):
        dirnames.sort()
        filenames.sort()
        base = Path(directory)
        for name in filenames:
            path = base / name
            rel = path.relative_to(root).as_posix()
            digest.update(rel.encode("utf-8"))
            digest.update(b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
            digest.update(b"\n")
    return "sha256:" + digest.hexdigest()


def make_source(root: Path, files: dict[str, bytes] | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    source = root / "source"
    source.mkdir()
    for name, data in (files or {"prompt.md": b"golem prompt", "body/a.txt": b"a"}).items():
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return source


def chmod_tree(root: Path) -> None:
    for directory, dirnames, filenames in os.walk(root):
        for name in dirnames:
            try:
                os.chmod(Path(directory) / name, 0o700)
            except OSError:
                pass
        for name in filenames:
            try:
                os.chmod(Path(directory) / name, 0o600)
            except OSError:
                pass
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass


@pytest.fixture()
def staging_root(tmp_path: Path) -> Path:
    root = tmp_path / "staging"
    yield root
    chmod_tree(root)


def test_normalize_digest_accepts_bare_and_prefixed() -> None:
    bare = "a" * 64
    assert normalize_digest(bare) == "sha256:" + bare
    assert normalize_digest("sha256:" + bare.upper()) == "sha256:" + bare
    for bad in ("", "sha256:", "a" * 63, "z" * 64, None):
        with pytest.raises(InvalidDigest):
            normalize_digest(bad)  # type: ignore[arg-type]


def test_stage_package_publishes_verified_tree(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)

    package = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    assert package.digest == digest
    assert package.root.is_dir()
    assert package.meta_path.is_file()
    assert (package.root / "prompt.md").read_bytes() == b"golem prompt"
    assert (package.root / "body" / "a.txt").read_bytes() == b"a"
    assert package.root.stat().st_mode & 0o777 == 0o500
    assert (package.root / "prompt.md").stat().st_mode & 0o777 == 0o400
    meta = json.loads(package.meta_path.read_text(encoding="utf-8"))
    assert meta["digest"] == digest
    assert "revision" not in meta
    assert str(source) not in package.meta_path.read_text(encoding="utf-8")

    loaded = load_staged(staging_root, digest, digest_fn=tree_digest)
    assert loaded.digest == digest
    assert not hasattr(loaded, "revision")


def test_stage_is_idempotent_and_does_not_overwrite(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    first = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    before = (first.root / "prompt.md").read_bytes()

    second = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    assert second.root == first.root
    assert (second.root / "prompt.md").read_bytes() == before
    assert len(list_staged(staging_root)) == 1


def test_tampered_copy_is_rejected(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    package = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    target = package.root / "prompt.md"
    os.chmod(target, 0o600)
    target.write_bytes(b"tampered")

    with pytest.raises(PackageTampered):
        load_staged(staging_root, digest, digest_fn=tree_digest)


def test_wrong_digest_never_publishes(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    wrong = "sha256:" + "0" * 64

    with pytest.raises(PackageTampered):
        stage_package(source, staging_root, digest=wrong, digest_fn=tree_digest)

    assert not package_path(staging_root, wrong).exists()
    assert not list_staged(staging_root)


def test_symlink_is_rejected(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    (source / "link").symlink_to(source / "prompt.md")
    digest = tree_digest(source)

    with pytest.raises(UnsafePackage):
        stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    assert not package_path(staging_root, digest).exists()


def test_plan_install_policy() -> None:
    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64

    created = plan_install(None, digest=digest_a)
    assert (created.action, created.package_revision, created.status) == ("create", 1, 201)

    same = plan_install(
        ExistingInstall("golem", digest_a, 1, "Active"), digest=digest_a
    )
    assert (same.action, same.package_revision) == ("noop", 1)

    for phase in ("Active", "Paused", "Fencing", "Unknown"):
        rejected = plan_install(
            ExistingInstall("golem", digest_a, 1, phase), digest=digest_b
        )
        assert rejected.action == "reject"
        assert rejected.status == 409
        assert rejected.reason == "ReinstallRequiresStop"

    for phase in ("Created", "Queued", "Done", "Failed", "Dead"):
        reinstalled = plan_install(
            ExistingInstall("golem", digest_a, 2, phase), digest=digest_b
        )
        assert reinstalled.action == "reinstall"
        assert reinstalled.package_revision == 3

    invalid = plan_install(
        ExistingInstall("golem", digest_a, 1, "Pending"), digest=digest_b
    )
    assert (invalid.action, invalid.status, invalid.reason) == (
        "reject",
        422,
        "InvalidPhase",
    )


def test_apply_install_rejects_active_before_staging(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest_b = tree_digest(source)
    digest_a = "sha256:" + "a" * 64

    with pytest.raises(PackageInUse):
        apply_install(
            source,
            staging_root,
            digest=digest_b,
            digest_fn=tree_digest,
            existing=ExistingInstall("golem", digest_a, 1, "Active"),
        )
    assert not package_path(staging_root, digest_b).exists()


def test_noop_restages_lost_staging(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    remove_staged(staging_root, digest, references=(), references_complete=True)

    result = apply_install(
        source,
        staging_root,
        digest=digest,
        digest_fn=tree_digest,
        existing=ExistingInstall("golem", digest, 1, "Paused"),
    )
    assert result.plan.action == "noop"
    assert result.package.digest == digest


def test_remove_refuses_active_and_is_idempotent(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    active = (ExistingInstall("golem", digest, 1, "Active"),)
    with pytest.raises(PackageInUse):
        remove_staged(
            staging_root, digest, references=active, references_complete=True
        )
    with pytest.raises(StateUnknown):
        remove_staged(staging_root, digest)
    with pytest.raises(StateUnknown):
        remove_staged(staging_root, digest, references=(), references_complete=False)
    assert package_path(staging_root, digest).is_dir()

    done = (ExistingInstall("golem", digest, 1, "Done"),)
    assert remove_staged(
        staging_root, digest, references=done, references_complete=True
    ) is True
    assert not package_path(staging_root, digest).exists()
    assert remove_staged(
        staging_root, digest, references=done, references_complete=True
    ) is False


def test_atomic_failure_leaves_no_target(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)

    def fail_replace(src: Path, dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", fail_replace)
    with pytest.raises(OSError):
        stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    assert not package_path(staging_root, digest).exists()
    tmp_root = staging_root / "tmp"
    assert not tmp_root.exists() or not any(tmp_root.iterdir())


def test_list_staged_is_read_only(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    before = package_path(staging_root, digest).stat().st_mtime_ns
    items = list_staged(staging_root)
    after = package_path(staging_root, digest).stat().st_mtime_ns

    assert [item.digest for item in items] == [digest]
    assert before == after


def test_missing_package_is_not_found(staging_root: Path) -> None:
    with pytest.raises(PackageNotFound):
        load_staged(staging_root, "sha256:" + "c" * 64, digest_fn=tree_digest)


def test_gc_without_keep_is_fail_closed(staging_root: Path) -> None:
    with pytest.raises(GCRequiresKeep):
        gc_staged(staging_root, [])


def test_staging_stats_and_gc(staging_root: Path, tmp_path: Path) -> None:
    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    first_root.mkdir()
    second_root.mkdir()
    first = make_source(first_root, {"prompt.md": b"one"})
    second = make_source(second_root, {"prompt.md": b"two"})
    first_digest = tree_digest(first)
    second_digest = tree_digest(second)
    stage_package(first, staging_root, digest=first_digest, digest_fn=tree_digest)
    stage_package(second, staging_root, digest=second_digest, digest_fn=tree_digest)

    stats = staging_stats(staging_root)
    assert stats["packages"] == 2
    assert stats["bytes"] > 0

    dry = gc_staged(
        staging_root, [first_digest],
        used=[first_digest], complete=True, dry_run=True,
    )
    assert dry == [second_digest]
    assert package_path(staging_root, second_digest).is_dir()

    removed = gc_staged(
        staging_root, [first_digest], used=[first_digest], complete=True
    )
    assert removed == [second_digest]
    assert package_path(staging_root, first_digest).is_dir()
    assert not package_path(staging_root, second_digest).exists()
    assert staging_stats(staging_root)["packages"] == 1


def test_staging_cli_adapter(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    code, payload = run_cli_staging("list", staging_root)
    assert code == 0
    assert payload["packages"][0]["digest"] == digest

    code, payload = run_cli_staging("stats", staging_root)
    assert code == 0
    assert payload["packages"] == 1

    code, payload = run_cli_staging("gc", staging_root, keep=[], dry_run=True)
    assert code == 409
    assert payload["title"] == "GCRequiresKeep"

    code, payload = run_cli_staging(
        "gc", staging_root, keep=[digest],
        used=[digest], complete=True, dry_run=True,
    )
    assert code == 0
    assert payload["removed"] == []
    assert package_path(staging_root, digest).is_dir()

    active = (ExistingInstall("golem", digest, 1, "Active"),)
    code, payload = run_cli_staging(
        "remove", staging_root, digest=digest,
        references=active, references_complete=True,
    )
    assert code == 409
    assert payload["title"] == "ReinstallRequiresStop"

    done = (ExistingInstall("golem", digest, 1, "Done"),)
    code, payload = run_cli_staging(
        "remove", staging_root, digest=digest,
        references=done, references_complete=True,
    )
    assert code == 0
    assert payload["removed"] is True


def test_nqctl_staging_stats(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nqctl.cli import main

    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(staging_root))

    assert main(["staging", "stats", "--root", str(staging_root)]) == 0


def test_materialization_payload_has_no_source(staging_root: Path, tmp_path: Path) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    package = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    payload = materialization_payload(
        package, epishu="golem", package_revision=1
    )
    assert payload == {
        "epishu": "golem",
        "digest": digest,
        "packageRevision": 1,
        "materialized": True,
    }
    assert "path" not in payload


def test_staging_does_not_own_install_revision(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    package = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    assert not hasattr(package, "revision")
    meta = json.loads(package.meta_path.read_text(encoding="utf-8"))
    assert "revision" not in meta

    # The install revision is computed from the Epishu state, not staging.
    plan = plan_install(
        ExistingInstall("golem", "sha256:" + "a" * 64, 2, "Done"), digest=digest
    )
    assert plan.action == "reinstall"
    assert plan.package_revision == 3


def test_source_change_after_copy_does_not_change_published(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import massaru.staging as staging

    source = make_source(tmp_path)
    digest = tree_digest(source)
    original_copy = staging._copy_tree

    def copy_then_mutate(src: Path, dst: Path) -> None:
        original_copy(src, dst)
        (src / "prompt.md").write_bytes(b"changed after copy")

    monkeypatch.setattr(staging, "_copy_tree", copy_then_mutate)
    package = stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    assert (package.root / "prompt.md").read_bytes() == b"golem prompt"


def test_tamper_between_verify_and_publish_is_removed(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import massaru.staging as staging

    source = make_source(tmp_path)
    digest = tree_digest(source)
    real_replace = staging.os.replace

    def tamper_then_replace(src: Path, dst: Path) -> None:
        pkg = Path(src) / "package"
        os.chmod(pkg, 0o700)
        target = pkg / "prompt.md"
        os.chmod(target, 0o600)
        target.write_bytes(b"tampered in window")
        real_replace(src, dst)

    monkeypatch.setattr(staging.os, "replace", tamper_then_replace)
    with pytest.raises(PackageTampered):
        stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    assert not package_path(staging_root, digest).exists()


def test_remove_force_requires_and_writes_audit(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    with pytest.raises(AuditRequired):
        remove_staged(staging_root, digest, force=True)
    assert package_path(staging_root, digest).is_dir()

    assert remove_staged(
        staging_root, digest, force=True,
        actor="versta", reason="operator cleanup",
    ) is True
    assert not package_path(staging_root, digest).exists()
    record = json.loads(
        (staging_root / "audit.jsonl").read_text(encoding="utf-8").splitlines()[-1]
    )
    assert record["action"] == "staging.remove"
    assert record["actor"] == "versta"
    assert record["digest"] == digest
    assert record["reason"] == "operator cleanup"
    assert record["forced"] is True


def test_cli_remove_unknown_phase_is_fail_closed(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    code, payload = run_cli_staging("remove", staging_root, digest=digest)
    assert code == 409
    assert payload["title"] == "StateUnknown"
    assert package_path(staging_root, digest).is_dir()


def test_remove_without_complete_references_is_fail_closed(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from nqctl.cli import main

    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    monkeypatch.setenv("NEMEQ_STAGING_ROOT", str(staging_root))

    code = main([
        "staging", "remove", "--root", str(staging_root), "--digest", digest,
    ])
    assert code == 409
    assert package_path(staging_root, digest).is_dir()


def test_remove_rejects_other_active_epishu_with_same_digest(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    refs = (
        ExistingInstall("golem", digest, 1, "Done"),
        ExistingInstall("golem-2", digest, 1, "Active"),
    )
    with pytest.raises(PackageInUse):
        remove_staged(
            staging_root, digest, references=refs, references_complete=True
        )
    assert package_path(staging_root, digest).is_dir()


def test_remove_rejects_unknown_reference_phase(
    staging_root: Path, tmp_path: Path
) -> None:
    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
    refs = (ExistingInstall("golem", digest, 1, "WeirdPhase"),)
    with pytest.raises(StateUnknown):
        remove_staged(
            staging_root, digest, references=refs, references_complete=True
        )
    assert package_path(staging_root, digest).is_dir()


def test_gc_rejects_incomplete_keep(
    staging_root: Path, tmp_path: Path
) -> None:
    first = make_source(tmp_path / "first")
    second = make_source(tmp_path / "second", {"prompt.md": b"second"})
    first_digest = tree_digest(first)
    second_digest = tree_digest(second)
    stage_package(first, staging_root, digest=first_digest, digest_fn=tree_digest)
    stage_package(second, staging_root, digest=second_digest, digest_fn=tree_digest)

    with pytest.raises(GCKeepIncomplete):
        gc_staged(
            staging_root,
            [first_digest],
            used=[first_digest, second_digest],
            complete=True,
        )
    assert package_path(staging_root, first_digest).is_dir()
    assert package_path(staging_root, second_digest).is_dir()


def test_gc_does_not_follow_spoofed_metadata(
    staging_root: Path, tmp_path: Path
) -> None:
    first = make_source(tmp_path / "first")
    second = make_source(tmp_path / "second", {"prompt.md": b"second"})
    first_digest = tree_digest(first)
    second_digest = tree_digest(second)
    stage_package(first, staging_root, digest=first_digest, digest_fn=tree_digest)
    stage_package(second, staging_root, digest=second_digest, digest_fn=tree_digest)

    # Point first's metadata at second's digest.  GC must not delete second
    # by following the spoofed value, and first must be left untouched.
    meta = package_path(staging_root, first_digest) / "meta.json"
    data = json.loads(meta.read_text(encoding="utf-8"))
    data["digest"] = second_digest
    meta.write_text(json.dumps(data), encoding="utf-8")

    removed = gc_staged(
        staging_root, [second_digest], used=[second_digest], complete=True
    )
    assert removed == []
    assert package_path(staging_root, first_digest).is_dir()
    assert package_path(staging_root, second_digest).is_dir()


def test_install_references_from_api_snapshot() -> None:
    digest = "sha256:" + "a" * 64
    items = [
        {"metadata": {"name": "golem"},
         "spec": {"packageDigest": digest},
         "status": {"packageDigest": digest, "packageRevision": 2,
                    "phase": "Done"}},
        {"metadata": {"name": "golem-2"},
         "spec": {"packageDigest": digest},
         "status": {"packageDigest": digest, "packageRevision": 1,
                    "phase": "Active"}},
    ]
    refs = install_references_from_epishus(items)
    assert [r.epishu for r in refs] == ["golem", "golem-2"]
    assert used_digests(refs) == (digest,)


def test_install_references_missing_digest_fail_closed() -> None:
    with pytest.raises(StateUnknown):
        install_references_from_epishus([
            {"metadata": {"name": "golem"}, "spec": {},
             "status": {"phase": "Done"}},
        ])


def test_install_references_reject_status_spec_mismatch() -> None:
    digest_a = "sha256:" + "a" * 64
    digest_b = "sha256:" + "b" * 64
    with pytest.raises(StateUnknown):
        install_references_from_epishus([
            {"metadata": {"name": "golem"},
             "spec": {"packageDigest": digest_a},
             "status": {"packageDigest": digest_b, "phase": "Done"}},
        ])


def test_staging_lock_serializes_staging(
    staging_root: Path, tmp_path: Path
) -> None:
    import threading

    source = make_source(tmp_path)
    digest = tree_digest(source)
    done = threading.Event()

    def worker() -> None:
        stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)
        done.set()

    from massaru.staging import staging_lock

    with staging_lock(staging_root):
        thread = threading.Thread(target=worker)
        thread.start()
        assert not done.wait(0.2)
    assert done.wait(2.0)
    thread.join(timeout=2.0)


def test_forced_remove_fsyncs_audit_dir_before_remove(
    staging_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import massaru.staging as staging

    source = make_source(tmp_path)
    digest = tree_digest(source)
    stage_package(source, staging_root, digest=digest, digest_fn=tree_digest)

    calls: list[str] = []
    orig_fsync = staging._fsync_dir
    orig_rmtree = staging._rmtree

    def fsync(path: Path) -> None:
        if Path(path) == staging_root:
            calls.append("fsync_dir")
        orig_fsync(path)

    def rmtree(path: Path) -> None:
        calls.append("remove")
        orig_rmtree(path)

    monkeypatch.setattr(staging, "_fsync_dir", fsync)
    monkeypatch.setattr(staging, "_rmtree", rmtree)
    remove_staged(
        staging_root, digest, force=True,
        actor="versta", reason="durable-order test",
    )
    assert calls.index("fsync_dir") < calls.index("remove")
    assert (staging_root / "audit.jsonl").is_file()
