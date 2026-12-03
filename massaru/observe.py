"""Read-only package observation for the massaru controller (T3.1b2a)."""

from __future__ import annotations

from pathlib import Path

from .api_types import EpishuSpec
from .layout import epishu_dir, safe_epishu_id
from .reconcile import PackageObservation

MATERIALIZED_DIR = "materialized"


def _marker(materialized: Path) -> Path:
    # materialize_package() writes a sibling marker: .<dest>.package-digest
    return materialized.parent / f".{materialized.name}.package-digest"


def observe_package(state_root: Path, name: str, spec: EpishuSpec) -> PackageObservation:
    """Observe layout/digest/revision without touching the object or spec."""
    try:
        safe_epishu_id(name)
    except ValueError as exc:
        return PackageObservation(error=f"invalid name: {exc}")
    base = epishu_dir(state_root, name)
    materialized = base / MATERIALIZED_DIR
    marker = _marker(materialized)
    if not base.is_dir() or not materialized.is_dir():
        return PackageObservation(layout_ok=False, revision=spec.package_revision,
                                  error="")
    if not marker.is_file():
        return PackageObservation(layout_ok=False, revision=spec.package_revision,
                                  error="package digest marker missing")
    try:
        digest = marker.read_text(encoding="utf-8").strip()
    except OSError as exc:
        return PackageObservation(layout_ok=False, revision=spec.package_revision,
                                  error=f"cannot read package digest: {exc}")
    if not digest.startswith("sha256:"):
        return PackageObservation(layout_ok=False, revision=spec.package_revision,
                                  error="invalid package digest marker")
    return PackageObservation(layout_ok=True, digest=digest,
                              revision=spec.package_revision)
