"""T3.1b2a: observe_package + package-backed reconcile."""

from __future__ import annotations

from pathlib import Path

from massaru.api_types import EpishuSpec
from massaru.layout import epishu_dir
from massaru.observe import observe_package
from massaru.reconcile import ObservedEpishu, reconcile


def _layout(tmp_path: Path, digest: str | None) -> Path:
    state = tmp_path / "state"
    base = epishu_dir(state, "golem")
    (base / "materialized").mkdir(parents=True)
    if digest is not None:
        (base / ".materialized.package-digest").write_text(digest + "\n")
    return state


def test_observe_package_ready(tmp_path: Path) -> None:
    digest = "sha256:" + "a" * 64
    state = _layout(tmp_path, digest)
    spec = EpishuSpec(package_ref="golem", package_digest=digest, package_revision=2)
    obs = observe_package(state, "golem", spec)
    assert obs.layout_ok and obs.digest == digest and obs.revision == 2
    plan = reconcile("golem", spec, observed=ObservedEpishu(layout_exists=True, package=obs))
    assert plan.status.phase == "Ready"
    assert plan.status.package_digest == digest


def test_observe_package_missing_digest_is_failed(tmp_path: Path) -> None:
    state = _layout(tmp_path, None)
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64)
    obs = observe_package(state, "golem", spec)
    assert not obs.layout_ok and obs.error
    plan = reconcile("golem", spec, observed=ObservedEpishu(layout_exists=True, package=obs))
    assert plan.status.phase == "Failed"
    assert plan.error in ("package_error", "layout_missing")


def test_package_digest_and_revision_mismatch(tmp_path: Path) -> None:
    state = _layout(tmp_path, "sha256:" + "b" * 64)
    spec = EpishuSpec(package_ref="golem", package_digest="sha256:" + "a" * 64,
                      package_revision=2)
    obs = observe_package(state, "golem", spec)
    plan = reconcile("golem", spec, observed=ObservedEpishu(layout_exists=True, package=obs))
    assert plan.status.phase == "Failed"
    assert plan.error == "digest_mismatch"
