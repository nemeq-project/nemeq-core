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
    status["store_state"] = "unavailable"
    status.setdefault("errors", []).append(reason)
    return status


def _bad_rev(value: object) -> bool:
    """True when *value* is not an int >= 0 (bools rejected)."""
    return not isinstance(value, int) or isinstance(value, bool) or value < 0


def _bad_hash(value: object) -> bool:
    """True when *value* is not a non-empty str."""
    return not isinstance(value, str) or not value


_STORE_STATES = frozenset({"clean", "read-only", "unavailable"})


def _state_from_fsck(fsck: str) -> str:
    """Legacy fsck -> normalized state for old callers/snapshots."""
    if fsck == "clean":
        return "clean"
    if fsck == "dirty":
        return "read-only"
    return "unavailable"


def store_status(check_identity: bool = True, *, store=None,
                 state_root: str | None = None,
                 identity_cache: dict | None = None) -> dict:
    """Return scan-free store health without claiming an integrity check.

    ``store_state`` is the authoritative state: ``clean``, ``read-only``
    (fail-stop) or ``unavailable``. ``read_only`` mirrors the fail-stop flag;
    ``fsck`` is a legacy field (``clean``/``dirty``/``missing``/``unavailable``)
    and does NOT mean the journal/anchors were verified. The full integrity
    check is explicit: ``Store.fsck()`` / ``massaru.store_fsck.verify()``.

    The no-Store ``meta.json`` path is a **startup-only fallback** (used by
    ``identity_snapshot`` and tests); live ``/healthz`` must inject the open
    ``Store`` and uses ``Store.health_status()``. Failures are collected in
    ``errors`` (list[str]); nothing is raised.
    """
    status = {"rev": 0, "last_hash": "", "fsck": "clean",
              "store_state": "clean", "read_only": False, "sandbox": {}}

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
        state = snap.get("store_state")
        if state is None:
            state = _state_from_fsck(fsck)
        if state not in _STORE_STATES:
            return _fail(status, f"health_status: invalid store_state {state!r}")
        read_only = snap.get("read_only", state == "read-only")
        if not isinstance(read_only, bool):
            return _fail(status, "health_status: invalid read_only")
        status.update(rev=rev, last_hash=last, fsck=fsck,
                      store_state=state, read_only=read_only)
        if isinstance(snap.get("sandbox"), dict):
            status["sandbox"] = dict(snap["sandbox"])
        errs = snap.get("errors")
        if isinstance(errs, list) and all(isinstance(e, str) for e in errs):
            status["errors"] = list(errs)
        if check_identity:
            _check_identity(status, resolved, identity_cache=identity_cache)
        return status

    try:
        store_dir = resolved.store
        if not store_dir.is_dir():
            status["fsck"] = "missing"
            status["store_state"] = "unavailable"
            status.setdefault("errors", []).append(
                f"store dir missing: {store_dir}")
            return status
    except Exception as exc:
        return _fail(status, f"store dir: {exc}")

    # Startup-only fallback path: no live Store was injected, so read just
    # meta.json. Live /healthz passes store=... and never enters this branch.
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
        status["store_state"] = "clean"
        status["read_only"] = False

    if check_identity:
        _check_identity(status, resolved, identity_cache=identity_cache)

    return status


def _check_identity(status: dict, resolved, *,
                    identity_cache: dict | None = None) -> None:
    """Cheap instance-vs-store identity check; failures are fail-closed.

    ``instance.toml`` is re-read on every call (a tampered config must be
    detected), while the authoritative store-side ``identity.json`` is
    cached in ``identity_cache`` (or per-call only when no cache is supplied).
    """
    try:
        from massaru.instance import (
            check_store_identity, load, read_store_identity, store_identity_path,
        )

        info = load(resolved)
        stored = None
        if identity_cache is not None:
            key = str(store_identity_path(resolved))
            if key not in identity_cache:
                identity_cache[key] = read_store_identity(resolved)
            stored = identity_cache[key]
        check = check_store_identity(resolved, info, stored=stored)
        if isinstance(check, dict) and check.get("mismatch"):
            status["identityMismatch"] = True
            status["detail"] = check.get("detail", "")
    except Exception as exc:
        _fail(status, f"identity: {exc}")
