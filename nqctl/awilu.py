"""CLI реестра внешних инкарнаций (G17-R5 / #348): ``nqctl awilu ...``.

Тонкая обёртка над :class:`massaru.bindings.BindingRegistry`: печатает JSON,
коды отказа — как у остальных локальных команд nqctl (409 конфликт,
2 not_found, 5 epoch/cas, 3 corrupt, 1 input).
"""

from __future__ import annotations

import json
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

from massaru.bindings import (
    BindError,
    BindingNotFound,
    BindingRegistry,
    BindingRevoked,
    SecondAttach,
)
from massaru.epochs import EpochConflict, EpochError, EpochMismatch

EXIT_OK = 0
EXIT_INPUT = 1
EXIT_NOT_FOUND = 2
EXIT_CORRUPT = 3
EXIT_EPOCH = 5
EXIT_CONFLICT = 409


def _payload(value: Any) -> Any:
    if is_dataclass(value):
        return asdict(value)
    if isinstance(value, list):
        return [_payload(item) for item in value]
    return value


def _code_for(exc: BaseException) -> int:
    if isinstance(exc, BindingNotFound):
        return EXIT_NOT_FOUND
    if isinstance(exc, (SecondAttach, BindingRevoked)):
        return EXIT_CONFLICT
    if isinstance(exc, BindError):
        if exc.code in {"not_active", "incarnation_mismatch"}:
            return EXIT_CONFLICT
        return EXIT_CORRUPT if exc.code == "corrupt" else EXIT_INPUT
    if isinstance(exc, (EpochMismatch, EpochConflict)):
        return EXIT_EPOCH
    if isinstance(exc, EpochError):
        return EXIT_CORRUPT if exc.code == "corrupt" else EXIT_EPOCH
    return EXIT_INPUT


_REQUIRED = {
    "digest": (),
    "attach": ("epishu_id", "awilu_slug", "harness", "host"),
    "reconnect": ("epishu_id", "harness", "host"),
    "heartbeat": ("epishu_id", "incarnation_id", "epoch"),
    "detach": ("epishu_id", "incarnation_id"),
    "revoke": ("epishu_id",),
    "expire": (),
    "list": (),
    "incarnations": (),
}


def run_cli_awilu(state_root: str | Path | None = None, **kwargs: Any) -> tuple[int, dict]:
    """Выполнить действие над реестром. Возврат: (код, JSON-payload)."""
    action = str(kwargs.get("awilu_action") or "")
    if action not in _REQUIRED:
        return EXIT_INPUT, {"title": "InvalidInput", "detail": f"unknown action: {action}"}
    if action == "digest":
        path = kwargs.get("package_path")
        if not isinstance(path, str) or not path:
            return EXIT_INPUT, {"title": "InvalidInput", "detail": "package directory required"}
        try:
            manifest = json.loads((Path(path) / "manifest.json").read_text(encoding="utf-8"))
            from massaru.awilu_package import load_package
            digest, validated = load_package(manifest, Path(path))
            return EXIT_OK, {"id": validated["id"], "digest": digest,
                             "display_name": validated.get("display_name", "")}
        except Exception as exc:  # noqa: BLE001 - local CLI error
            return EXIT_INPUT, {"title": "InvalidInput", "detail": str(exc)}
    missing = [name for name in _REQUIRED[action]
               if kwargs.get(name) is None or kwargs.get(name) == ""]
    if missing:
        return EXIT_INPUT, {"title": "InvalidInput",
                            "detail": "missing: " + ", ".join(missing)}
    try:
        epoch_value = int(kwargs["epoch"]) if kwargs.get("epoch") is not None else None
    except (TypeError, ValueError):
        return EXIT_INPUT, {"title": "InvalidInput", "detail": "epoch must be int"}
    if state_root is not None:
        root = Path(state_root)
    else:
        from massaru.layout import resolve_state_root

        root = resolve_state_root()
    registry = BindingRegistry(root)
    try:
        if action == "attach":
            return EXIT_OK, {
                "binding": _payload(
                    registry.attach(
                        epishu_id=kwargs["epishu_id"],
                        awilu_slug=kwargs["awilu_slug"],
                        harness=kwargs["harness"],
                        host=kwargs["host"],
                        workspace=kwargs.get("workspace") or "",
                        session_id=kwargs.get("session_id") or "",
                    )
                )
            }
        if action == "reconnect":
            return EXIT_OK, {
                "binding": _payload(
                    registry.reconnect(
                        epishu_id=kwargs["epishu_id"],
                        harness=kwargs["harness"],
                        host=kwargs["host"],
                        session_id=kwargs.get("session_id") or "",
                    )
                )
            }
        if action == "heartbeat":
            return EXIT_OK, {
                "binding": _payload(
                    registry.heartbeat(
                        epishu_id=kwargs["epishu_id"],
                        incarnation_id=kwargs["incarnation_id"],
                        epoch=epoch_value,
                        session_id=kwargs.get("session_id") or "",
                    )
                )
            }
        if action == "detach":
            return EXIT_OK, {
                "binding": _payload(
                    registry.detach(
                        epishu_id=kwargs["epishu_id"],
                        incarnation_id=kwargs["incarnation_id"],
                    )
                )
            }
        if action == "revoke":
            return EXIT_OK, {"binding": _payload(registry.revoke(epishu_id=kwargs["epishu_id"]))}
        if action == "expire":
            return EXIT_OK, {"expired": _payload(registry.expire())}
        if action == "list":
            return EXIT_OK, {
                "bindings": _payload(
                    registry.bindings(
                        awilu_slug=kwargs.get("awilu_slug"),
                        status=kwargs.get("status"),
                    )
                )
            }
        if action == "incarnations":
            return EXIT_OK, {
                "incarnations": _payload(
                    registry.bindings(awilu_slug=kwargs.get("awilu_slug"))
                )
            }
        return EXIT_INPUT, {"title": "InvalidInput", "detail": f"unknown action: {action}"}
    except (BindError, EpochError) as exc:
        return _code_for(exc), {
            "title": exc.code,
            "detail": exc.detail or str(exc),
        }
    except (KeyError, TypeError, ValueError) as exc:
        return EXIT_INPUT, {"title": "InvalidInput", "detail": str(exc)}


def print_cli_awilu(args: Any) -> int:
    code, payload = run_cli_awilu(
        state_root=getattr(args, "state_root", None),
        awilu_action=getattr(args, "awilu_action", None),
        epishu_id=getattr(args, "epishu_id", None),
        awilu_slug=getattr(args, "awilu_slug", None),
        harness=getattr(args, "harness", None),
        host=getattr(args, "host", None),
        workspace=getattr(args, "workspace", None),
        session_id=getattr(args, "session_id", None),
        incarnation_id=getattr(args, "incarnation_id", None),
        epoch=getattr(args, "epoch", None),
        status=getattr(args, "status", None),
        package_path=getattr(args, "path", None),
    )
    print(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    return code
