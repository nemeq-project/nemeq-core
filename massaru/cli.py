"""CLI for the Nemeq massaru v1 skeleton.

Read-only commands:
    python -m massaru [--state-root DIR] list
    python -m massaru [--state-root DIR] inspect <epishu-id>

Lifecycle commands are explicit skeletons and exit 20 without touching the
filesystem.  This keeps the v1 read-only promise enforceable while the
massaru lifecycle lands in later PRs.
"""

from __future__ import annotations

from pathlib import Path

import argparse
import json
import math
import sys
from typing import Any

from . import NOT_IMPLEMENTED_EXIT, SCHEMA, VERSION
from .layout import resolve_state_root
from .store import inspect_instance, list_instances

LIFECYCLE_COMMANDS = (
    "install",
    "run",
    "sleep",
    "stop",
    "commit",
    "bind_model",
)


def emit(payload: dict[str, Any]) -> None:
    print(
        json.dumps(payload, ensure_ascii=False, sort_keys=True),
        flush=True,
    )


def positive_interval(raw: str) -> float:
    try:
        value = float(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("interval must be a number") from exc
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("interval must be finite and > 0")
    return value


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--state-root",
        default=argparse.SUPPRESS,
        help="var-zone root (default: resolved from NEMEQ_HOME)",
    )

    parser = argparse.ArgumentParser(
        prog="python -m massaru",
        description="Nemeq massaru v1 skeleton (read-only)",
        parents=[common],
    )
    parser.add_argument(
        "--version", action="version", version=f"massaru {VERSION}"
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser(
        "list", parents=[common], help="list installed epishu"
    )

    inspect_parser = subparsers.add_parser(
        "inspect", parents=[common], help="inspect one epishu"
    )
    inspect_parser.add_argument("epishu_id")

    install_parser = subparsers.add_parser(
        "install",
        parents=[common],
        help="install zi+su (digest-pinned images)",
    )
    install_parser.add_argument("zi")
    install_parser.add_argument("su")

    for name in ("run", "sleep", "stop", "commit"):
        command_parser = subparsers.add_parser(
            name,
            parents=[common],
            help=f"{name} epishu (skeleton: not implemented)",
        )
        command_parser.add_argument("epishu_id")
        command_parser.add_argument("--system", action="store_true")

    wait_parser = subparsers.add_parser(
        "wait_down", parents=[common], help="wait until the unit's cgroup is empty"
    )
    wait_parser.add_argument("--timeout", type=float, default=30.0)
    wait_parser.add_argument("--system", action="store_true")

    serve_parser = subparsers.add_parser(
        "serve",
        parents=[common],
        help="run massaru controller loop (T3.1)",
    )
    serve_parser.add_argument("--once", action="store_true")
    serve_parser.add_argument("--interval", type=positive_interval, default=5.0)
    serve_parser.add_argument(
        "--mcp-sock",
        default=None,
        help="MCP data-plane UDS; enables controller loop",
    )

    bind_parser = subparsers.add_parser(
        "bind_model",
        parents=[common],
        help="bind a model to an epishu (skeleton: not implemented)",
    )
    bind_parser.add_argument("epishu_id")
    bind_parser.add_argument("model")

    return parser


INSTALL_MANIFEST = "INSTALL.json"


def _attach_images(payload: dict, state_root: str) -> None:
    """Добавить digest zi/su из INSTALL.json (issue #105, list/inspect)."""
    from . import install as install_mod
    from .layout import PathError, resolve_all

    try:
        resolved = resolve_all(state_root=state_root, allow_outside_home=True)
    except PathError:
        return
    manifest = install_mod.read_manifest(resolved.home)
    if manifest.get("images"):
        payload["images"] = manifest["images"]
    if manifest.get("layout_version") is not None:
        payload["layout_version"] = manifest["layout_version"]


def _cmd_lifecycle(args, state_root: str) -> int:
    from . import lifecycle
    from .layout import PathError, resolve_all

    try:
        resolved = resolve_all(state_root=state_root, allow_outside_home=True)
    except PathError as exc:
        emit({"schema": SCHEMA, "status": 2, "error": str(exc)})
        return 2
    unit = lifecycle.unit_name(resolved.instance)
    if args.command == "wait_down":
        result = lifecycle.wait_down(unit, system=args.system,
                                     timeout=args.timeout)
        emit({"schema": SCHEMA, **result})
        return 0 if result["status"] == "down" else 1
    result = lifecycle.control(unit, "start" if args.command == "run" else "stop",
                               system=getattr(args, "system", False))
    emit({"schema": SCHEMA, "status": "ok" if result["returncode"] == 0 else "failed",
          "unit": unit, **result})
    return 0 if result["returncode"] == 0 else 2


def _cmd_install(args, state_root: str) -> int:
    """Установить инстанс из образов zi/su (issue #105).

    Digest проверяется по manifest.json образа (``images.verify_image``);
    повторная установка тех же digest — 409 duplicate. В ``INSTALL.json``
    рядом с layout-манифестом пишутся digest образов.
    """
    from . import install as install_mod
    from .images import ImageError, verify_image
    from .layout import PathError, lib_dir, resolve_all

    try:
        resolved = resolve_all(state_root=state_root, allow_outside_home=True)
    except PathError as exc:
        emit({"schema": SCHEMA, "status": 2, "error": str(exc)})
        return 2

    images: dict[str, str] = {}
    for kind, path in (("zi", args.zi), ("su", args.su)):
        try:
            _manifest, digest = verify_image(Path(path), kind)
        except ImageError as exc:
            emit({"schema": SCHEMA, "status": 422, "error": str(exc)})
            return 2
        images[kind] = digest

    existing = install_mod.read_manifest(resolved.home)
    if existing.get("images"):
        if existing["images"] == images:
            emit({"schema": SCHEMA, "status": 409, "error": "already installed",
                  "home": str(resolved.home), "images": images})
            return 0
        emit({"schema": SCHEMA, "status": 409,
              "error": "different zi/su digest already installed",
              "home": str(resolved.home), "installed": existing["images"],
              "images": images})
        return 0

    try:
        payload = install_mod.install(resolved)
    except install_mod.InstallError as exc:
        emit({"schema": SCHEMA, "status": exc.code, "error": exc.message,
              "preflight": exc.details})
        return exc.code

    manifest = install_mod.read_manifest(resolved.home)
    manifest["images"] = images
    target = lib_dir(resolved.home) / INSTALL_MANIFEST
    target.parent.mkdir(parents=True, exist_ok=True)
    import json as _json

    target.write_text(_json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                      encoding="utf-8")
    emit({"schema": SCHEMA, "status": 201, "home": str(resolved.home),
          "images": images, "manifest": str(target)})
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_root = resolve_state_root(
        getattr(args, "state_root", None)
    )

    if args.command == "list":
        payload = {
            "schema": SCHEMA,
            "epishu": list_instances(state_root),
        }
        _attach_images(payload, state_root)
        emit(payload)
        return 0

    if args.command == "inspect":
        try:
            payload = inspect_instance(state_root, args.epishu_id)
        except ValueError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "error": str(exc),
                    "epishu_id": args.epishu_id,
                }
            )
            return 2
        if payload is None:
            emit(
                {
                    "schema": SCHEMA,
                    "status": "not_found",
                    "epishu_id": args.epishu_id,
                }
            )
            return 1
        data = {"schema": SCHEMA, **payload}
        _attach_images(data, state_root)
        emit(data)
        return 0

    if args.command == "install":
        return _cmd_install(args, state_root)

    if args.command == "serve":
        from .serve import serve_loop
        return serve_loop(
            state_root, once=args.once, interval=args.interval,
            mcp_sock=args.mcp_sock,
        )

    if args.command in ("run", "stop", "wait_down"):
        return _cmd_lifecycle(args, state_root)

    if args.command in LIFECYCLE_COMMANDS:
        emit(
            {
                "schema": SCHEMA,
                "command": args.command,
                "status": "not_implemented",
                "read_only": True,
            }
        )
        return NOT_IMPLEMENTED_EXIT

    emit({"schema": SCHEMA, "error": "unknown command"})
    return 2


if __name__ == "__main__":
    sys.exit(main())
