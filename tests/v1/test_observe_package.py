"""T3.1b2a: observe_package via the real materialize path."""

from __future__ import annotations

from pathlib import Path

from massaru.api_types import EpishuSpec
from massaru.awilu_package import load_package, materialize_package
from massaru.layout import epishu_dir
from massaru.observe import observe_package
from massaru.reconcile import ObservedEpishu, reconcile


def _manifest():
    return {
        "schema_version": "1.0", "id": "golem", "prompt": "p.md",
        "tools": [], "limits": {"context": 10, "output": 10},
    }


def _materialize(tmp_path: Path, revision: int = 1):
    source = tmp_path / "src"
    source.mkdir()
    (source / "p.md").write_text("persona")
    manifest = _manifest()
    digest, _ = load_package(manifest, source)
    state = tmp_path / "state"
    dest = epishu_dir(state, "golem") / "materialized"
    materialize_package(manifest, source, dest, package_revision=revision)
    return state, digest


def _plan(state, spec):
    obs = observe_package(state, "golem", spec)
    return reconcile("golem", spec, observed=ObservedEpishu(package=obs)), obs


def test_materialize_to_observe_ready_without_manual_markers(tmp_path: Path) -> None:
    state, digest = _materialize(tmp_path, revision=2)
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=2)
    plan, obs = _plan(state, spec)
    assert obs.layout_ok and obs.revision == 2 and obs.digest == digest
    assert plan.status.phase == "Ready"


def test_layout_missing(tmp_path: Path) -> None:
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64)
    plan, obs = _plan(tmp_path / "state", spec)
    assert not obs.layout_ok
    assert plan.error == "layout_missing"


def test_digest_mismatch(tmp_path: Path) -> None:
    state, _ = _materialize(tmp_path)
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64,
                      package_revision=1)
    plan, obs = _plan(state, spec)
    assert obs.layout_ok
    assert plan.error == "digest_mismatch"


def test_revision_mismatch(tmp_path: Path) -> None:
    state, digest = _materialize(tmp_path, revision=1)
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=2)
    plan, _ = _plan(state, spec)
    assert plan.error == "revision_mismatch"


def test_missing_revision_marker_is_error_not_ready(tmp_path: Path) -> None:
    state, digest = _materialize(tmp_path)
    (epishu_dir(state, "golem") / ".materialized.package-revision").unlink()
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=1)
    plan, obs = _plan(state, spec)
    assert not obs.layout_ok
    assert plan.error == "package_error"


def test_invalid_revision_marker_is_error(tmp_path: Path) -> None:
    state, digest = _materialize(tmp_path)
    (epishu_dir(state, "golem") / ".materialized.package-revision").write_text("x")
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=1)
    plan, obs = _plan(state, spec)
    assert not obs.layout_ok
    assert plan.error == "package_error"
