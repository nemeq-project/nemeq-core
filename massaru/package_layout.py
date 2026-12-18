"""G20 V1: materialize a staged awilu package into the Epishu layout."""
from __future__ import annotations

import json
from pathlib import Path

from .awilu_package import BadPackage, load_package, materialize_package, remove_materialized
from .layout import epishu_dir, safe_epishu_id
from .staging import load_staged, resolve_staging_root

# Активный Epishu обновлять нельзя (reinstall — только для остановленного).
ACTIVE_PHASES: frozenset[str] = frozenset({"Running", "Active"})


def layout_update_allowed(phase: str | None) -> bool:
    return str(phase or "") not in ACTIVE_PHASES


def _recorded(dest: Path) -> tuple[str, int]:
    marker = dest.parent / f".{dest.name}.package-digest"
    rev_marker = dest.parent / f".{dest.name}.package-revision"
    try:
        recorded = marker.read_text(encoding="utf-8").strip()
        rev = int(rev_marker.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return "", 0
    return recorded, rev


def materialize_package_layout(
    state_root: str | Path,
    name: str,
    digest: str,
    *,
    package_revision: int = 1,
    staging_root: str | Path | None = None,
    allow_replace: bool = False,
) -> Path | None:
    """Copy a verified staged package into state/epishu/<name>/materialized.

    Returns the materialized path, or None when there is no package digest.
    The staging tree is verified by load_staged; materialize_package verifies
    the copy and writes the digest/revision markers expected by observe_package.
    При другом digest/revision существующий layout заменяется только при
    allow_replace=True (controller разрешает это лишь для неактивного Epishu);
    иначе — BadPackage, старый layout остаётся нетронутым.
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
    if dest.exists():
        recorded, recorded_rev = _recorded(dest)
        if (recorded == digest and recorded_rev == package_revision):
            # тот же пакет — materialize_package вернёт digest без изменений
            materialize_package(manifest, pkg.root, dest, expected_digest=digest,
                                package_revision=package_revision)
            return dest
        if not allow_replace:
            raise BadPackage(f"destination exists but does not verify: {dest}")
        # Замена: убираем старые маркеры и дерево, затем атомарная публикация
        # materialize_package (tmp → rename, свежие маркеры).
        for marker in (dest.parent / f".{dest.name}.package-digest",
                       dest.parent / f".{dest.name}.package-revision"):
            try:
                marker.unlink()
            except FileNotFoundError:
                pass
        remove_materialized(dest)
    materialize_package(manifest, pkg.root, dest, expected_digest=digest,
                        package_revision=package_revision)
    return dest
