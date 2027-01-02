"""Lightweight health status for the Massaru store.

``store_status`` backs the apiserver health endpoint. It never scans the
journal: it reads only ``<store>/meta.json`` (or a live ``Store``
snapshot via ``health_status()``), so the cost of a health check is
independent of store size. The full integrity check remains a separate,
explicitly invoked step (``massaru.store_fsck.verify`` / ``Store.fsck``).

Project imports are performed inside the function body so tests can
monkeypatch them.
"""

from __future__ import annotations

import json
import os

__all__ = ["store_status"]


def _fail(status: dict, reason: str) -> dict:
    """Mark status as unavailable and record a short reason."""
    status["fsck"] = "unavailable"
    status.setdefault("errors", []).append(reason)
    return status


def _bad_rev(value: object) -> bool:
    """True when *value* is not an int >= 0 (bools rejected)."""
    return not isinstance(value, int) or isinstance(value, bool) or value < 0


def _bad_hash(value: object) -> bool:
    """True when *value* is not a non-empty str."""
    return not isinstance(value, str) or not value


def store_status(check_identity: bool = True, *, store=None,
                 state_root: str | None = None) -> dict:
    """Return ``{"rev", "last_hash", "fsck", "sandbox"}`` (+ ``errors``).

    ``fsck`` is ``clean`` on success, ``missing`` when the store directory
    is absent, ``unavailable`` when the status source fails, or whatever
    string the injected store itself reports. Failures are collected in
    ``errors`` (list[str]); nothing is raised.
    """
    status = {"rev": 0, "last_hash": "", "fsck": "clean", "sandbox": {}}

    try:
        from massaru.layout import resolve_all

        resolved = resolve_all(state_root=state_root)
    except Exception as exc:
        return _fail(status, f"resolve_all: {exc}")

    if store is not None:
        try:
            snap = store.health_status()
        except Exception as exc:
            return _fail(status, f"health_status: {exc}")
        if not isinstance(snap, dict):
            return _fail(status, "health_status: snapshot is not a dict")
        rev, last = snap.get("rev"), snap.get("last_hash")
        fsck = snap.get("fsck")
        if _bad_rev(rev) or _bad_hash(last) or not isinstance(fsck, str):
            return _fail(status, "health_status: invalid snapshot fields")
        status.update(rev=rev, last_hash=last, fsck=fsck)
        if isinstance(snap.get("sandbox"), dict):
            status["sandbox"] = dict(snap["sandbox"])
        errs = snap.get("errors")
        if isinstance(errs, list) and all(isinstance(e, str) for e in errs):
            status["errors"] = list(errs)
        if check_identity:
            _check_identity(status, resolved)
        return status

    try:
        store_dir = resolved.store
        if not store_dir.is_dir():
            status["fsck"] = "missing"
            status.setdefault("errors", []).append(
                f"store dir missing: {store_dir}")
            return status
    except Exception as exc:
        return _fail(status, f"store dir: {exc}")

    meta_path = os.path.join(str(store_dir), "meta.json")
    meta_ok = True
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        if not isinstance(meta, dict):
            raise ValueError("not a JSON object")
        if _bad_rev(meta.get("rev")) or _bad_hash(meta.get("last_hash")):
            raise ValueError("invalid rev/last_hash")
    except Exception as exc:
        meta_ok = False
        _fail(status, f"meta.json: {exc}")
    if meta_ok:
        status["rev"] = meta["rev"]
        status["last_hash"] = meta["last_hash"]
        status["fsck"] = "clean"

    if check_identity:
        _check_identity(status, resolved)

    return status


def _check_identity(status: dict, resolved) -> None:
    """Cheap instance-vs-store identity check; failures are fail-closed."""
    try:
        from massaru.instance import load, check_store_identity

        info = load(resolved)
        check = check_store_identity(resolved, info)
        if isinstance(check, dict) and check.get("mismatch"):
            status["identityMismatch"] = True
            status["detail"] = check.get("detail", "")
    except Exception as exc:
        _fail(status, f"identity: {exc}")
