"""Awilu persona definitions (core #93).

Three canonical Awilu personas — Oktavia, Lira, Ada — as Epishu objects.
Each is a minimal read_only awilu that massaru can reconcile without
external image dependencies (no ziRef/suRef required for the persona
identity layer).

Usage::

    from massaru.personas import PERSONAS, create_epishu_body, update_status

    # Create via nqctl client or BFF API:
    for body in create_epishu_body():
        client.create("epishus", body)

    # Set phase=Ready through status subresource:
    for name in PERSONAS:
        client.replace_status("epishus", name, update_status(name))
"""

from __future__ import annotations

from typing import Any

__all__ = ["PERSONAS", "create_epishu_body", "update_status"]

# ── Persona definitions ──────────────────────────────────────────────────
# Each persona: (name, spec_fragment)
# spec_fragment fills into the Epishu spec; defaults (kind=awilu,
# readOnly=True) are applied by apiserver/resources.py::defaults().

PERSONAS: list[tuple[str, dict[str, Any]]] = [
    (
        "octavia",
        {
            "model": "octavia-v1",
            "description": "Oktavia — analytical persona, structured reasoning",
        },
    ),
    (
        "lira",
        {
            "model": "lira-v1",
            "description": "Lira — creative persona, generative exploration",
        },
    ),
    (
        "ada",
        {
            "model": "ada-v1",
            "description": "Ada — engineering persona, precise implementation",
        },
    ),
]


def create_epishu_body(name: str, spec_frag: dict[str, Any]) -> dict[str, Any]:
    """Build the POST body for a new Epishu (name + spec)."""
    return {
        "name": name,
        "spec": {
            "kind": "awilu",
            "readOnly": True,
            "quotas": {},
            "packageRevision": 1,
            **spec_frag,
        },
    }


def create_epishu_body_octavia() -> dict[str, Any]:
    return create_epishu_body("octavia", PERSONAS[0][1])


def create_epishu_body_lira() -> dict[str, Any]:
    return create_epishu_body("lira", PERSONAS[1][1])


def create_epishu_body_ada() -> dict[str, Any]:
    return create_epishu_body("ada", PERSONAS[2][1])


def create_all_epishu_bodies() -> list[dict[str, Any]]:
    """Return all three Epishu POST bodies in order: octavia, lira, ada."""
    return [create_epishu_body(name, frag) for name, frag in PERSONAS]


def update_status(name: str) -> dict[str, Any]:
    """Build the PUT /status body to set phase=Ready."""
    return {
        "status": {
            "phase": "Ready",
            "node": "",
            "session_ref": None,
            "conditions": [],
            "observed_generation": 1,
            "layout_path": "",
            "zi_digest": "",
            "su_digest": "",
            "package_digest": "",
            "package_revision": 0,
            "model": "",
        },
    }


def update_status_octavia() -> dict[str, Any]:
    body = update_status("octavia")
    body["status"]["model"] = "octavia-v1"
    return body


def update_status_lira() -> dict[str, Any]:
    body = update_status("lira")
    body["status"]["model"] = "lira-v1"
    return body


def update_status_ada() -> dict[str, Any]:
    body = update_status("ada")
    body["status"]["model"] = "ada-v1"
    return body
