"""G20 V1: materialize a staged awilu package into the Epishu layout."""
from __future__ import annotations

import json
from pathlib import Path

from .awilu_package import BadPackage, load_package, materialize_package
from .layout import epishu_dir, safe_epishu_id
from .staging import load_staged, resolve_staging_root


def materialize_package_layout(
    state_root: str | Path,
    name: str,
    digest: str,
    *,
    package_revision: int = 1,
    staging_root: str | Path | None = None,
) -> Path | None:
    """Copy a verified staged package into state/epishu/<name>/materialized.

    Returns the materialized path, or None when there is no package digest.
    The staging tree is verified by load_staged; materialize_package verifies
    the copy and writes the digest/revision markers expected by observe_package.
    """
    if not digest:
        return None
    safe_epishu_id(name)
    root = Path(staging_root) if staging_root is not None else resolve_staging_root()

    def digest_fn(tree: Path) -> str:
        manifest = json.loads((tree / "manifest.json").read_text(encoding="utf-8"))
        return load_package(manifest, tree)[0]

    pkg = load_staged(root, digest, digest_fn=digest_fn)
    manifest = json.loads((pkg.root / "manifest.json").read_text(encoding="utf-8"))
    dest = epishu_dir(Path(state_root), name) / "materialized"
    materialize_package(manifest, pkg.root, dest, expected_digest=digest,
                        package_revision=package_revision)
    return dest
