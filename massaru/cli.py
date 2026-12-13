"""CLI for the Nemeq massaru v1.

Read-only commands:
    python -m massaru [--state-root DIR] list
    python -m massaru [--state-root DIR] inspect <epishu-id>

Lifecycle (nemeq-core#105, #109):
    python -m massaru [--state-root DIR] install [--id ID] <zi> <su>
    python -m massaru [--state-root DIR] run [--cgroup-root DIR] [--request-id ID] <epishu-id>
    python -m massaru [--state-root DIR] sleep [--cgroup-root DIR] [--request-id ID] <epishu-id>
    python -m massaru [--state-root DIR] stop [--grace S] <epishu-id>
    python -m massaru [--state-root DIR] commit [--request-id ID] <epishu-id>
    python -m massaru [--state-root DIR] export <epishu-id>

bind_model/assign_endpoint remain explicit skeletons and exit 20 without
touching the filesystem (следующий шаг, nemeq-core#110).
"""

from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path
from typing import Any

from . import NOT_IMPLEMENTED_EXIT, SCHEMA, VERSION
from .layout import resolve_state_root
from .lifecycle import (
    LifecycleError,
    commit_epishu,
    export_epishu,
    install_epishu,
    run_epishu,
    sleep_epishu,
    stop_epishu,
)
from .store import inspect_instance, list_instances

LIFECYCLE_COMMANDS = (
    "bind_model",
    "assign_endpoint",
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
        help="install zi+su (verify digest pins, lay out 02b)",
    )
    install_parser.add_argument("zi")
    install_parser.add_argument("su")
    install_parser.add_argument(
        "--id",
        default=None,
        help="epishu id (default: manifest.name of the zi image)",
    )

    run_parser = subparsers.add_parser(
        "run",
        parents=[common],
        help="run epishu (worker in a dedicated cgroup)",
    )
    run_parser.add_argument("epishu_id")
    run_parser.add_argument(
        "--cgroup-root",
        default=None,
        help="cgroup v2 root (default: $NEMEQ_CG_ROOT or /sys/fs/cgroup/nemeq-epishu)",
    )
    run_parser.add_argument(
        "--request-id",
        default=None,
        help="idempotency key (TTL-store state/installation/dedupe.json)",
    )

    stop_parser = subparsers.add_parser(
        "stop",
        parents=[common],
        help="stop epishu (SIGTERM + wait_down)",
    )
    stop_parser.add_argument("epishu_id")
    stop_parser.add_argument(
        "--grace", type=float, default=5.0,
        help="wait_down timeout in seconds (default: 5.0)",
    )
    stop_parser.add_argument(
        "--cgroup-root",
        default=None,
        help="cgroup v2 root (default: $NEMEQ_CG_ROOT or /sys/fs/cgroup/nemeq-epishu)",
    )

    sleep_parser = subparsers.add_parser(
        "sleep",
        parents=[common],
        help="sleep epishu (WAL commit + stop; cgroup empty)",
    )
    sleep_parser.add_argument("epishu_id")
    sleep_parser.add_argument(
        "--grace", type=float, default=5.0,
        help="wait_down timeout in seconds (default: 5.0)",
    )
    sleep_parser.add_argument(
        "--cgroup-root",
        default=None,
        help="cgroup v2 root (default: $NEMEQ_CG_ROOT or /sys/fs/cgroup/nemeq-epishu)",
    )
    sleep_parser.add_argument(
        "--request-id",
        default=None,
        help="idempotency key (TTL-store state/installation/dedupe.json)",
    )

    commit_parser = subparsers.add_parser(
        "commit",
        parents=[common],
        help="append a WAL commit record (fsync before ack)",
    )
    commit_parser.add_argument("epishu_id")
    commit_parser.add_argument(
        "--request-id",
        default=None,
        help="idempotency key (TTL-store state/installation/dedupe.json)",
    )

    export_parser = subparsers.add_parser(
        "export",
        parents=[common],
        help="pack the instance into <state-root>/exports/",
    )
    export_parser.add_argument("epishu_id")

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
    serve_parser.add_argument(
        "--api-url",
        default=None,
        help="control-plane API base URL; controller reconciles via API "
             "(store-unify), MCP not required",
    )
    serve_parser.add_argument(
        "--actor",
        default=None,
        help="actor for --api-url (default: $NEMEQ_ACTOR or 'massaru')",
    )

    bind_parser = subparsers.add_parser(
        "bind_model",
        parents=[common],
        help="bind a model to an epishu (skeleton: not implemented)",
    )
    bind_parser.add_argument("epishu_id")
    bind_parser.add_argument("model")

    assign_parser = subparsers.add_parser(
        "assign_endpoint",
        parents=[common],
        help="assign an endpoint to an epishu (skeleton: not implemented)",
    )
    assign_parser.add_argument("epishu_id")
    assign_parser.add_argument("endpoint")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    state_root = resolve_state_root(
        getattr(args, "state_root", None)
    )

    if args.command == "list":
        emit(
            {
                "schema": SCHEMA,
                "epishu": list_instances(state_root),
            }
        )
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
        emit({"schema": SCHEMA, **payload})
        return 0

    if args.command == "serve":
        from .serve import serve_loop
        return serve_loop(
            state_root, once=args.once, interval=args.interval,
            mcp_sock=args.mcp_sock,
            api_url=getattr(args, "api_url", None),
            actor=getattr(args, "actor", None),
        )

    if args.command == "install":
        try:
            payload = install_epishu(
                state_root,
                Path(args.zi),
                Path(args.su),
                epishu_id=args.id,
            )
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "install",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "install", **payload})
        return 0

    if args.command == "run":
        try:
            payload = run_epishu(
                state_root, args.epishu_id, cgroup_root=args.cgroup_root,
                request_id=args.request_id,
            )
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "run",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "run", **payload})
        return 0

    if args.command == "stop":
        try:
            payload = stop_epishu(
                state_root, args.epishu_id, grace=args.grace,
                cgroup_root=args.cgroup_root,
            )
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "stop",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "stop", **payload})
        return 0

    if args.command == "sleep":
        try:
            payload = sleep_epishu(
                state_root, args.epishu_id, grace=args.grace,
                cgroup_root=args.cgroup_root, request_id=args.request_id,
            )
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "sleep",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "sleep", **payload})
        return 0

    if args.command == "commit":
        try:
            payload = commit_epishu(
                state_root, args.epishu_id, request_id=args.request_id,
            )
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "commit",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "commit", **payload})
        return 0

    if args.command == "export":
        try:
            payload = export_epishu(state_root, args.epishu_id)
        except LifecycleError as exc:
            emit(
                {
                    "schema": SCHEMA,
                    "command": "export",
                    "status": "error",
                    "code": exc.code,
                    "error": exc.message,
                }
            )
            return exc.status
        emit({"schema": SCHEMA, "command": "export", **payload})
        return 0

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
