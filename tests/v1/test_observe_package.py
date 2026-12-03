"""T3.1b2a: observe_package + package-backed reconcile."""

from __future__ import annotations

from pathlib import Path

from massaru.api_types import EpishuSpec
from massaru.layout import epishu_dir
from massaru.observe import observe_package
from massaru.reconcile import ObservedEpishu, reconcile


def _layout(tmp_path: Path, digest: str | None, revision: int | str | None = 1) -> Path:
    state = tmp_path / "state"
    base = epishu_dir(state, "golem")
    (base / "materialized").mkdir(parents=True)
    if digest is not None:
        (base / ".materialized.package-digest").write_text(digest + "\n")
    if revision is not None:
        (base / ".materialized.package-revision").write_text(str(revision) + "\n")
    return state


def _plan(tmp_path: Path, spec: EpishuSpec, digest=None, revision=None):
    state = _layout(tmp_path, digest, revision)
    obs = observe_package(state, "golem", spec)
    return reconcile("golem", spec, observed=ObservedEpishu(
        layout_exists=True, package=obs)), obs


def test_observe_package_ready(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=2)
    plan, obs = _plan(tmp_path, spec, digest, 2)
    assert obs.layout_ok and obs.digest == digest and obs.revision == 2
    assert plan.status.phase == "Ready"
    assert plan.status.package_digest == digest


def test_layout_missing(tmp_path: Path) -> None:
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64)
    state = tmp_path / "state"
    obs = observe_package(state, "golem", spec)
    plan = reconcile("golem", spec, observed=ObservedEpishu(package=obs))
    assert plan.error == "package_error" or plan.error == "layout_missing"


def test_digest_mismatch(tmp_path: Path) -> None:
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64,
                      package_revision=1)
    plan, _ = _plan(tmp_path, spec, "sha256:" + "b" * 64, 1)
    assert plan.error == "digest_mismatch"


def test_revision_mismatch(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=2)
    plan, _ = _plan(tmp_path, spec, digest, 1)
    assert plan.error == "revision_mismatch"


def test_missing_revision_marker_is_error_not_ready(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=1)
    plan, obs = _plan(tmp_path, spec, digest, None)
    assert not obs.layout_ok
    assert plan.error == "package_error"


def test_invalid_revision_marker_is_error(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=1)
    plan, obs = _plan(tmp_path, spec, digest, "x")
    assert not obs.layout_ok
    assert plan.error == "package_error"
