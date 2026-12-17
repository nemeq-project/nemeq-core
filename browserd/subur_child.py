"""Browserd child adapter for `subur.worker` (G22-V1 / #393).

The Subur worker manager spawns this module for one browser task. It reads the
task/context/result paths from the manager environment, runs the browser worker
behind the SSRF/qatum guard, and writes the manager's claim file.
"""
from __future__ import annotations

import importlib
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any

from .errors import BrowserError


_SECRET_PARAM_RE = re.compile(r"(?i)(token|secret|password|passwd|api[_-]?key|key)=([^\s&]+)")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]+")


def _sanitize_url(url: Any) -> str:
    """Только схема://хост[:порт]/путь — без userinfo, query и fragment."""
    if not isinstance(url, str) or not url.strip():
        return ""
    from urllib.parse import urlsplit, urlunsplit
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return ""
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return ""
    netloc = parts.hostname
    if parts.port:
        netloc = f"{netloc}:{parts.port}"
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _sanitize_text(text: Any, limit: int = 200) -> str:
    """Убрать управляющие символы, секретные параметры и обрезать длину."""
    if not isinstance(text, str):
        return ""
    clean = _CONTROL_RE.sub(" ", text).strip()
    clean = _SECRET_PARAM_RE.sub(lambda m: f"{m.group(1)}=<redacted>", clean)
    return clean[:limit]


def _claim(result: Any) -> dict[str, Any]:
    url = _sanitize_url(getattr(result, "final_url", "") or "")
    title = _sanitize_text(getattr(result, "title", "") or "")
    label = title or url
    return {
        "status": "completed",
        "summary": f"browser_fetch {getattr(result, 'status', 0)}: {label}"[:300],
        "sources": [url] if url else [],
    }


def handle_task(worker: Any, task: str, context: dict[str, Any]) -> dict[str, Any]:
    """Run one task against an injected BrowserWorker-like object."""
    try:
        payload = json.loads(task)
        url = payload.get("url") if isinstance(payload, dict) else None
        method = (payload.get("method", "GET") if isinstance(payload, dict) else "GET")
    except ValueError:
        url, method = task, "GET"
    if not isinstance(url, str) or not url:
        return {"status": "failed", "summary": "browser task has no url",
                "reason": "bad_task"}
    epishu = context.get("epishu_id") or context.get("parent_epishu")
    if not isinstance(epishu, str) or not epishu.strip():
        # fail-closed: без identity из контекста не работаем под чужой/дефолтной личностью
        return {"status": "failed", "summary": "browser task has no epishu identity",
                "reason": "bad_task"}
    qatum = context.get("qatum")
    try:
        result = worker.fetch(epishu, url, qatum, request_id=context.get("request_id"),
                              method=method)
        return _claim(result)
    except BrowserError as exc:
        return {"status": "failed", "summary": f"{exc.code}: {exc.detail or ''}".strip(),
                "reason": str(exc.code or "browser_error")}
    except Exception as exc:  # noqa: BLE001 - always produce a claim
        return {"status": "failed", "summary": f"browser_failed: {type(exc).__name__}",
                "reason": type(exc).__name__}


def _load_factory():
    spec = os.environ.get("BROWSERD_WORKER_FACTORY", "")
    if not spec:
        raise BrowserError("browser_unavailable", "BROWSERD_WORKER_FACTORY not set", 503)
    module_name, _, func_name = spec.partition(":")
    factory = getattr(importlib.import_module(module_name), func_name)
    return factory()


def _write_result(path: str, claim: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + f".tmp-{os.getpid()}")
    tmp.write_text(json.dumps(claim, ensure_ascii=False, sort_keys=True), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, target)


def _check_netns() -> None:
    """If BROWSERD_NETNS is set, refuse unless already inside that netns."""
    wanted = os.environ.get("BROWSERD_NETNS", "")
    if not wanted:
        return
    target = Path("/var/run/netns") / wanted
    try:
        here = os.stat("/proc/self/ns/net")
        there = os.stat(target)
    except OSError as exc:
        raise BrowserError("netns_missing", str(exc), 503) from exc
    if (here.st_dev, here.st_ino) != (there.st_dev, there.st_ino):
        raise BrowserError("netns_required", f"not in {wanted}", 503)


def main() -> int:
    try:
        _check_netns()
    except BrowserError as exc:
        claim = {"status": "failed", "summary": exc.code, "reason": str(exc.code)}
        path = os.environ.get("NEMEQ_WORKER_RESULT_PATH", "")
        if path:
            _write_result(path, claim)
        return 1
    task = os.environ.get("NEMEQ_WORKER_TASK", "")
    context_path = os.environ.get("NEMEQ_WORKER_CONTEXT_PATH", "")
    result_path = os.environ.get("NEMEQ_WORKER_RESULT_PATH", "")
    try:
        context = json.loads(Path(context_path).read_text(encoding="utf-8")) if context_path else {}
        if not isinstance(context, dict):
            context = {}
        worker = _load_factory()
        claim = handle_task(worker, task, context)
    except Exception as exc:  # noqa: BLE001 - fail-closed claim
        claim = {"status": "failed", "summary": f"browserd subur child: {type(exc).__name__}",
                 "reason": type(exc).__name__}
    _write_result(result_path, claim)
    return 0 if claim.get("status") == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
