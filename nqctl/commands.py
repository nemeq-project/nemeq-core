from __future__ import annotations

import json
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any, Tuple

from massaru.awilu_package import (
    PackageError,
    load_package,
    materialize_package,
    package_digest,
    remove_materialized,
    scan_package,
)
from massaru.staging import (
    ACTIVE_PHASES,
    STOPPED_PHASES,
    StagingError,
    resolve_staging_root,
    stage_package,
)

from .client import Client, ApiError
from .manifest import ManifestError, load_manifest

PLURAL: dict[str, str] = {
    "zi": "zis", "su": "sus", "epishu": "epishus",
    "session": "sessions", "grant": "grants",
    "quota": "quotas", "model": "models",
}

_KIND_MAP: dict[str, str] = {
    "zis": "Zi", "sus": "Su", "epishus": "Epishu",
    "sessions": "Session", "grants": "Grant",
    "quotas": "Quota", "models": "Model",
}


def plural_of(kind: str) -> str:
    if not isinstance(kind, str):
        raise ValueError(f"unknown kind: {kind!r}")
    key = kind.strip()
    if key in PLURAL:
        return PLURAL[key]
    if key in _KIND_MAP:
        return key
    lowered = key.lower()
    if lowered in PLURAL:
        return PLURAL[lowered]
    if lowered in _KIND_MAP:
        return lowered
    raise ValueError(f"unknown kind: {kind!r}")


def _kind_name(plural: str) -> str:
    return _KIND_MAP.get(plural, plural.capitalize())


def cmd_health(client: Client) -> Tuple[int, str]:
    try:
        result = client.health()
        return 0, json.dumps(result, sort_keys=True)
    except ApiError as exc:
        return render_error(exc)


def cmd_get(client: Client, kind: str, name: str | None = None) -> Tuple[int, str]:
    try:
        plural = plural_of(kind)
        if name is None:
            result = client.list(plural)
            items = result.get("items", [])
            return 0, "\n".join(json.dumps(obj, sort_keys=True) for obj in items)
        result = client.get(plural, name)
        return 0, json.dumps(result, sort_keys=True)
    except ApiError as exc:
        return render_error(exc)
    except ValueError as exc:
        return 400, json.dumps({"title": "Invalid", "detail": str(exc)}, sort_keys=True)


def cmd_describe(client: Client, kind: str, name: str) -> Tuple[int, str]:
    try:
        plural = plural_of(kind)
        result = client.get(plural, name)
        meta = result.get("metadata", {})
        spec = result.get("spec", {})
        status = result.get("status", {})
        lines = [
            f"Name: {meta.get('name', '')}",
            f"Kind: {_kind_name(plural)}",
            f"ResourceVersion: {meta.get('resourceVersion', '')}",
            f"Generation: {meta.get('generation', '')}",
            "",
            "Spec:",
            json.dumps(spec, sort_keys=True, indent=2),
            "",
            "Status:",
            json.dumps(status, sort_keys=True, indent=2),
        ]
        return 0, "\n".join(lines)
    except ApiError as exc:
        return render_error(exc)
    except ValueError as exc:
        return 400, json.dumps({"title": "Invalid", "detail": str(exc)}, sort_keys=True)


def _rmtree_writable(path: Path) -> None:
    """Remove a materialized tree; symlink-safe helper lives in the canon."""
    remove_materialized(path)


def _package_body(manifest_text: str, *, manifest_path: Path, digest: str,
                  package_dir: str | None, staging_root: str | None,
                  package_revision: int = 1) -> dict:
    try:
        manifest = load_manifest(manifest_text)
    except ManifestError as exc:
        raise ValueError(exc.detail) from exc
    if not isinstance(manifest, dict):
        raise ValueError("package manifest must be an object")
    source = Path(package_dir) if package_dir else Path(manifest_path).parent
    root = resolve_staging_root(staging_root)
    root.mkdir(parents=True, exist_ok=True)
    loaded_digest, validated = load_package(manifest, source, expected_digest=digest)

    def digest_fn(path: Path) -> str:
        return package_digest(validated, scan_package(path))

    holder = Path(tempfile.mkdtemp(prefix=".materialize-", dir=root))
    materialized = holder / "pkg"
    try:
        actual = materialize_package(
            manifest, source, materialized,
            package_revision=package_revision,
        )
        if actual != loaded_digest:
            raise PackageError("materialized digest differs from loaded package")
        # Staging consumes the verified materialization, not the mutable
        # source tree; the marker lives outside the tree.
        stage_package(materialized, root, digest=loaded_digest, digest_fn=digest_fn)
    finally:
        _rmtree_writable(holder)
    return {
        "apiVersion": "nemeq.io/v1alpha1",
        "kind": "Epishu",
        "metadata": {"name": validated["id"]},
        "spec": {
            "packageRef": validated["id"],
            "packageDigest": loaded_digest,
            "kind": "awilu",
            "readOnly": True,
        },
    }


def cmd_apply(
    client: Client,
    manifest: str,
    *,
    manifest_path: Path | None = None,
    digest: str | None = None,
    package_dir: str | None = None,
    staging_root: str | None = None,
) -> Tuple[int, str]:
    try:
        if digest is not None:
            if manifest_path is None:
                raise ValueError("package apply requires manifest path")
            body = _package_body(
                manifest,
                manifest_path=manifest_path,
                digest=digest,
                package_dir=package_dir,
                staging_root=staging_root,
            )
        else:
            body = load_manifest(manifest)
    except ManifestError as exc:
        return 400, json.dumps({"title": "Invalid", "detail": exc.detail}, sort_keys=True)
    except (ValueError, PackageError, StagingError) as exc:
        return 400, json.dumps(
            {"title": "Invalid", "detail": str(exc)}, sort_keys=True
        )
    if not isinstance(body, dict):
        return 400, json.dumps({"title": "Invalid", "detail": "manifest must be object"}, sort_keys=True)
    kind = body.get("kind", "")
    try:
        plural = plural_of(kind)
    except ValueError as exc:
        return 400, json.dumps({"title": "Invalid", "detail": str(exc)}, sort_keys=True)
    try:
        result = client.create(plural, body)
        return 201, json.dumps(result, sort_keys=True)
    except ApiError as exc:
        if exc.status == 409:
            try:
                name = (body.get("metadata") or {}).get("name", "")
                existing = client.get(plural, name)
                if "packageDigest" in (body.get("spec") or {}):
                    old_spec = existing.get("spec") or {}
                    old_digest = old_spec.get("packageDigest")
                    new_digest = body["spec"]["packageDigest"]
                    if old_digest == new_digest:
                        return 200, json.dumps(existing, sort_keys=True)
                    if not old_digest:
                        raise ApiError(409, {
                            "title": "Conflict",
                            "detail": "existing Epishu has no packageDigest",
                        })
                    phase = (existing.get("status") or {}).get("phase")
                    if phase in ACTIVE_PHASES:
                        raise ApiError(409, {
                            "title": "ReinstallRequiresStop",
                            "detail": f"cannot replace package on {phase} Epishu",
                        })
                    if phase not in STOPPED_PHASES:
                        raise ApiError(409, {
                            "title": "StateUnknown",
                            "detail": f"cannot safely replace package in {phase!r}",
                        })
                    old_rev = old_spec.get("packageRevision", 1)
                    if not isinstance(old_rev, int) or isinstance(old_rev, bool):
                        old_rev = 1
                    target_rev = old_rev + 1
                    if digest is not None and manifest_path is not None:
                        body = _package_body(
                            manifest,
                            manifest_path=manifest_path,
                            digest=digest,
                            package_dir=package_dir,
                            staging_root=staging_root,
                            package_revision=target_rev,
                        )
                    body["spec"]["packageRevision"] = target_rev
                rv = existing.get("metadata", {}).get("resourceVersion", "")
                body["metadata"]["resourceVersion"] = rv
                result = client.replace(plural, name, body)
                return 200, json.dumps(result, sort_keys=True)
            except ApiError as e:
                return render_error(e)
        return render_error(exc)


def cmd_watch(client: Client, kind: str, from_rev: int = 0, limit: int = 100) -> Tuple[int, str]:
    try:
        plural = plural_of(kind)
        result = client.watch(plural, from_rev=from_rev, limit=limit)
        items = result.get("items", [])
        return 0, "\n".join(json.dumps(obj, sort_keys=True) for obj in items)
    except ApiError as exc:
        return render_error(exc)
    except ValueError as exc:
        return 400, json.dumps({"title": "Invalid", "detail": str(exc)}, sort_keys=True)


def cmd_init_personas(client: Client) -> Tuple[int, str]:
    """Create the three Awilu personas via BFF (POST /v1/epishus, PUT /v1/epishus/:name/status).

    Returns (0, JSON) on success, or error code + JSON on failure.
    """
    from massaru.personas import (
        PERSONAS,
        create_epishu_body,
    )

    results: list[dict] = []
    created_names: list[str] = []

    for name, spec_frag in PERSONAS:
        body = create_epishu_body(name, spec_frag)
        spec = body["spec"]
        try:
            result = client.bff_create_epishu(name, spec)
            created_names.append(name)
        except ApiError as exc:
            if exc.status == 409:
                # Already exists — проверяем текущий статус
                try:
                    existing = client.list("epishus")
                    for item in (existing.get("items") or []):
                        if item.get("metadata", {}).get("name") == name:
                            phase = (item.get("status") or {}).get("phase", "Pending")
                            results.append({
                                "epishu": name,
                                "phase": phase,
                                "status_code": 200,
                                "idempotent": True,
                            })
                            break
                    continue
                except ApiError:
                    pass
                results.append({
                    "epishu": name,
                    "phase": "already_exists",
                    "status_code": exc.status,
                })
                continue
            return exc.status, json.dumps(
                {"title": "PersonaCreateFailed", "epishu": name, "detail": str(exc)},
                sort_keys=True,
            )
        results.append({
            "epishu": name,
            "phase": "Pending",
            "status_code": 201,
        })

    # Set phase=Ready for all created personas via BFF
    for name in created_names:
        try:
            client.bff_update_status(name, "Ready")
            for r in results:
                if r["epishu"] == name:
                    r["phase"] = "Ready"
                    r["status_code"] = 200
        except ApiError as exc:
            return exc.status, json.dumps(
                {"title": "PersonaStatusFailed", "epishu": name, "detail": str(exc)},
                sort_keys=True,
            )

    return 0, json.dumps(
        {"ok": True, "personas": results},
        sort_keys=True,
    )


def render_error(exc: ApiError) -> Tuple[int, str]:
    return (exc.status, json.dumps(exc.problem, sort_keys=True))
